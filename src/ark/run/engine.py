"""The run: two copy passes around a snapshot dump, then manifest, signed index, restore test,
cloud push and pruning. Every method here expects the caller to hold the run lock."""

import contextlib
import logging
import os
import shutil
import time
import uuid
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import IO
from typing import Any
from typing import Protocol

from ark.cloud.result import CLOUD_COPY
from ark.cloud.result import CloudRecord
from ark.cloud.result import SyncResult
from ark.crypto import signing
from ark.crypto.age import Written
from ark.crypto.age import write_stream
from ark.errors import ArkError
from ark.models.config import Retention
from ark.models.run import Issue
from ark.models.run import Phase
from ark.models.run import Progress
from ark.models.run import RunRecord
from ark.models.run import Trigger
from ark.models.sources import Source
from ark.models.sources import public_view
from ark.postgres.client import SnapshotDump
from ark.postgres.client import snapshot_dump
from ark.postgres.cluster import sweep_clusters
from ark.proc import LIMITS
from ark.proc import Limits
from ark.proc import file_chunks
from ark.proc import private_dir
from ark.proc import sweep_tmp_dirs
from ark.recovery.check import check_free_space
from ark.recovery.check import damaged_contents
from ark.recovery.check import restore_into_cluster
from ark.run.retention import prune
from ark.settings import Settings
from ark.sources.readers import Entry
from ark.sources.readers import SourceReader
from ark.sources.readers import Vanished
from ark.sources.readers import reader_for
from ark.state.store import StateStore
from ark.store.contents import ContentStore
from ark.store.layout import INDEX
from ark.store.layout import BackupIndex
from ark.store.layout import ContentRef
from ark.store.layout import Layout
from ark.store.layout import Manifest
from ark.store.layout import ManifestFile
from ark.store.layout import StoredFile
from ark.store.signed import write_index
from ark.timeutil import iso
from ark.timeutil import run_id_for
from ark.timeutil import utcnow

log = logging.getLogger(__name__)
ATTEMPTS = 3
ERROR_ISSUES = ("source_unreachable", "source_shrunk")
# Errors that end the whole run rather than failing one source: the backup folder cannot be
# written, so no other source can be copied either.
RUN_ERRORS = ("write_failed",)
RESTORE_TEST_DUMP = "restore-test-"
# The state document with the version of every object Ark uploaded or checked in the bucket.
CLOUD_OBJECTS = "cloud-objects"
PROGRESS_INTERVAL = 2.0
# The file index in /state: per source and path, the listing key of the file followed by the
# SHA-256 of its content, so an unchanged file is not read again.
CachedFile = list[str | int]
FileIndex = dict[str, dict[str, CachedFile]]


class Tracker:
    """Keeps a run's progress current. The run object is shared with the API, which shows it
    live; its state file is written at most every PROGRESS_INTERVAL seconds."""

    def __init__(self, flush: Callable[[], None], run: RunRecord | None = None) -> None:
        self.run = run
        self.flush = flush
        self._last = 0.0

    def begin(
        self,
        source: str | None,
        files_total: int | None,
        bytes_total: int | None,
        estimate: bool = False,
    ) -> None:
        if self.run is None:
            return
        self.run.progress = Progress(
            source=source,
            files_total=files_total,
            bytes_total=bytes_total,
            estimate=estimate,
            updated=iso(utcnow()) or "",
        )
        self._report(force=True)

    def advance(self, files: int = 0, size: int = 0) -> None:
        progress = self.run.progress if self.run is not None else None
        if progress is None:
            return
        progress.files_done += files
        progress.bytes_done += size
        self._report()

    def _report(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < PROGRESS_INTERVAL:
            return
        self._last = now
        if self.run is not None and self.run.progress is not None:
            self.run.progress.updated = iso(utcnow()) or ""
        self.flush()

    def counted(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        for chunk in chunks:
            self.advance(size=len(chunk))
            yield chunk


class CloudTier(Protocol):
    def sync(
        self, layout: Layout, record: CloudRecord | None = None, hide: bool = True
    ) -> SyncResult: ...


@dataclass
class SourceResult:
    files: dict[str, tuple[int, str]] = field(default_factory=dict)
    error: str | None = None
    new: int = 0
    # Files that changed during every read of the pass; the backup does not hold them.
    changing: list[str] = field(default_factory=list)

    def start_pass(self) -> None:
        """Forgets the failures of an earlier pass, so a source that the last pass read
        completely counts as read. The files add up over the passes: a file deleted during
        the dump was copied by the first pass and stays in the manifest."""
        self.error = None
        self.changing = []


@dataclass
class Copier:
    """Copies the files of the listed sources into the content store, one pass at a time."""

    store: ContentStore
    file_index: FileIndex
    issues: list[Issue]
    tracker: Tracker = field(default_factory=lambda: Tracker(lambda: None))

    def copy(self, source: Source, reader: SourceReader, result: SourceResult) -> None:
        """Copies one source. After a complete pass the file index of the source holds only
        the paths the listing named, so the paths of deleted files are forgotten."""
        result.start_pass()
        cached_paths = self.file_index.setdefault(source.id, {})
        entries = reader.list()
        self.tracker.begin(source.id, len(entries), sum(entry.size for entry in entries))
        for entry in entries:
            self._copy_one(source, reader, result, cached_paths, entry)
            self.tracker.advance(files=1, size=entry.size)
        self.file_index[source.id] = {
            entry.path: cached_paths[entry.path] for entry in entries if entry.path in cached_paths
        }

    def keep_sources(self, source_ids: set[str]) -> None:
        """Drops the file index of every source the list no longer names."""
        for source_id in set(self.file_index) - source_ids:
            del self.file_index[source_id]

    def _copy_one(
        self,
        source: Source,
        reader: SourceReader,
        result: SourceResult,
        cached_paths: dict[str, CachedFile],
        entry: Entry,
    ) -> None:
        cached = cached_paths.get(entry.path)
        if cached is not None and tuple(cached[:-1]) == entry.key:
            sha = str(cached[-1])
            ref = self.store.usable(sha)
            if ref is not None:
                result.files[entry.path] = (ref.size, sha)
                return
        try:
            ingested = self._ingest(reader, entry)
        except Vanished:
            # Deleted since the listing: the app removed it, so the backup does not hold it.
            cached_paths.pop(entry.path, None)
            return
        if ingested is None:
            cached_paths.pop(entry.path, None)
            result.changing.append(entry.path)
            return
        key, sha, ref, new = ingested
        if source.immutable and cached is not None and str(cached[-1]) != sha:
            self._changed_file(source, entry)
        cached_paths[entry.path] = [*key, sha]
        result.files[entry.path] = (ref.size, sha)
        if new:
            result.new += 1

    def _changed_file(self, source: Source, entry: Entry) -> None:
        if any(i.code == "changed_file" and i.source == source.id for i in self.issues):
            return
        self.issues.append(
            Issue(
                code="changed_file",
                source=source.id,
                message=f"Source {source.id}: {entry.path} changed although the source"
                " is declared immutable.",
            )
        )

    def _ingest(
        self, reader: SourceReader, entry: Entry
    ) -> tuple[tuple[str | int, ...], str, ContentRef, bool] | None:
        """Reads the file into the store and returns the key of the state that was read with
        its content, or None when the file changed during every attempt."""
        for _ in range(ATTEMPTS):
            with reader.open(entry) as handle:
                sha, ref, new = self.store.ingest(file_chunks(handle))
            key = reader.read_key(entry, ref.size)
            if key is not None:
                return key, sha, ref, new
        return None


@dataclass
class _Setup:
    """What a backup run loaded before it started copying."""

    retention: Retention
    sources: list[Source]
    accepted: set[str]
    store: ContentStore
    file_index: FileIndex
    counts: dict[str, int] = field(default_factory=dict)


class _PlainCopy:
    """The plaintext copy of the dump that the restore test restores, kept in /state/tmp. A
    failing write, such as a full /state, stops only this copy and becomes the reason the
    restore test fails; the backup itself is written either way."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle: IO[bytes] | None = None
        self.error: str | None = None

    def open(self, needed: int) -> None:
        """Creates the file once /state has room for `needed` bytes and some headroom."""
        try:
            check_free_space(self.path.parent, needed)
            self.handle = _private_file(self.path)
        except ArkError as exc:
            self.error = exc.message
        except OSError as exc:
            self._failed("cannot be created", exc)

    def write(self, chunk: bytes) -> None:
        if self.handle is None:
            return
        try:
            self.handle.write(chunk)
        except OSError as exc:
            self._failed("could not be written", exc)
            self.close()

    def close(self) -> None:
        handle, self.handle = self.handle, None
        if handle is None:
            return
        try:
            handle.close()
        except OSError as exc:
            self._failed("could not be written", exc)

    def remove(self) -> None:
        self.close()
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()

    def _failed(self, what: str, exc: OSError) -> None:
        if self.error is None:
            reason = exc.strerror or type(exc).__name__
            self.error = f"The plain copy of the dump for the restore test {what}: {reason}."


class Engine:
    def __init__(
        self,
        settings: Settings,
        state: StateStore,
        cloud: CloudTier | None = None,
        on_change: Callable[[RunRecord], None] | None = None,
        limits: Limits = LIMITS,
    ) -> None:
        self.settings = settings
        self.state = state
        self.layout = Layout(settings.backup_dir)
        self.cloud = cloud
        self.on_change = on_change
        self.limits = limits

    # Bookkeeping

    def new_run(self, trigger: Trigger, revision: str | None = None) -> RunRecord:
        now = utcnow()
        base = run_id_for(now)
        taken = self.state.run_ids() | {d.name for d in self.layout.backup_dirs()}
        run_id, number = base, 1
        while run_id in taken or any(name.startswith(f"{run_id}_") for name in taken):
            run_id = f"{base}-{number}"
            number += 1
        run = RunRecord(id=run_id, trigger=trigger, started=iso(now) or "", revision=revision)
        self.state.save_run(run)
        return run

    def _phase(self, run: RunRecord, phase: Phase | None) -> None:
        run.state = "running"
        run.phase = phase
        run.progress = None
        self.state.save_run(run)
        if self.on_change is not None:
            self.on_change(run)

    def _finish(self, run: RunRecord) -> RunRecord:
        """Marks the run finished. A record that cannot be saved is logged; the caller still
        gets the finished run, and the next start marks the stored record interrupted."""
        run.state = "failed" if run.failed else "succeeded"
        run.phase = None
        run.progress = None
        run.finished = iso(utcnow())
        try:
            self.state.save_run(run)
        except Exception:
            log.exception("The record of run %s could not be saved.", run.id)
        if self.on_change is not None:
            self.on_change(run)
        return run

    def _save_progress(self, run: RunRecord) -> None:
        """Publishes the progress of the running run. It is shown only while the run lasts,
        so a failing write to /state is logged and the run goes on; otherwise it would surface
        inside a source's copy and be blamed on that source."""
        try:
            self.state.save_progress(run)
        except OSError as exc:
            log.warning("The progress of %s cannot be saved: %s", run.id, exc.strerror or exc)
        if self.on_change is not None:
            self.on_change(run)

    def _dump_estimate(self) -> int | None:
        """The previous dump's size, which the progress of a dump is measured against."""
        for run in reversed(self.state.runs()):
            if run.dump_bytes:
                return run.dump_bytes
        return None

    def ok_ids(self) -> set[str]:
        """Backups that count as successful for retention: the run succeeded, or, for a backup
        the history no longer knows, its index says every source was read."""
        known = {run.id: run.state == "succeeded" for run in self.state.runs()}
        return {
            backup.id for backup in self.layout.backups() if known.get(backup.id, backup.index.ok)
        }

    def _content_store(self) -> ContentStore:
        """The content store with the saved catalog under the contents of every kept index.
        While an index cannot be read, an encrypted file nobody else names is kept as it is,
        since that index might name it."""
        kept, unreadable = self.layout.scan()
        return ContentStore(
            self.layout,
            self.state.load("contents"),
            self.settings.age_recipient,
            kept=kept,
            replace_orphans=not unreadable,
        )

    def _save_store(self, store: ContentStore, file_index: FileIndex) -> None:
        """Saves the catalog and the file index once store.sync() made the contents durable,
        so a run that fails later does not copy them again."""
        self.state.save("contents", store.dump_catalog())
        self.state.save("file-index", file_index)

    def _clean(self, store: ContentStore, keep: str) -> None:
        """Removes what an interrupted run or a stopped prune left behind: partial contents
        and run directories without an index. Membership is checked in the directory listing,
        because a stat that fails, for example on a read error, must not look like a missing
        index and delete a whole backup."""
        store.clean_incoming()
        for directory in self.layout.backup_dirs():
            if directory.name == keep:
                continue
            try:
                names = {child.name for child in directory.iterdir()}
            except OSError as exc:
                log.error("Cannot list the backup %s: %s", directory.name, exc)
                continue
            if INDEX not in names:
                log.info("Removing the incomplete backup %s.", directory.name)
                shutil.rmtree(directory, ignore_errors=True)

    def _sweep_tmp(self) -> None:
        """Removes what a killed run left in /state/tmp: the plaintext dump of a restore test,
        and throwaway clusters and cloud copies whose process is gone. Only the run, under the
        run lock, creates such dumps; a cluster or cloud copy another command still uses holds
        its lock and stays.
        The folder itself is narrowed to its owner."""
        try:
            tmp_dir = private_dir(self.settings.tmp_dir)
            for path in tmp_dir.glob(f"{RESTORE_TEST_DUMP}*.pgdump"):
                log.info("Removing %s, left by an interrupted run.", path.name)
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
            for name in sweep_clusters(tmp_dir):
                log.info("Removing the throwaway cluster %s, left by an interrupted run.", name)
            for name in sweep_tmp_dirs(tmp_dir, CLOUD_COPY):
                log.info("Removing the cloud copy %s, left by an interrupted command.", name)
        except OSError as exc:
            log.error("Cannot clean %s: %s", self.settings.tmp_dir, exc.strerror or exc)

    # The run

    def execute(
        self, run: RunRecord, restore_test: bool = False, housekeeping: bool = True
    ) -> RunRecord:
        """Runs a backup. Without housekeeping the run neither prunes nor pushes to the cloud,
        which keeps the backup a restore takes first quick and leaves every older backup in
        place; the next scheduled run catches up. Whatever goes wrong, the run ends failed
        with its record finished."""
        return self._guarded(run, lambda: self._execute(run, restore_test, housekeeping))

    def _guarded(self, run: RunRecord, work: Callable[[], None]) -> RunRecord:
        """Runs work and finishes the run in every outcome: an ArkError fails it with its
        code, any other error fails it with internal_error after logging the traceback."""
        try:
            work()
        except ArkError as exc:
            run.fail(exc.code, exc.message)
        except Exception:
            log.exception("The run %s failed unexpectedly.", run.id)
            run.fail("internal_error", "The run failed unexpectedly; see Ark's log.")
        return self._finish(run)

    def abandon(self, run: RunRecord) -> RunRecord:
        """Finishes a run that an unexpected error outside the engine left running, so its
        record and the status never show it running for good."""
        run.fail("internal_error", "The run failed unexpectedly; see Ark's log.")
        return self._finish(run)

    def _setup(self, run: RunRecord) -> _Setup:
        """Loads what the run works with and removes what an interrupted run left behind."""
        config, _ = self.state.config()
        sources_state = self.state.sources(strict=True)
        store = self._content_store()
        setup = _Setup(
            retention=config.retention,
            sources=list(sources_state.sources) if sources_state else [],
            accepted=set(sources_state.accept_shrink) if sources_state else set(),
            store=store,
            file_index=self.state.load("file-index"),
        )
        self._clean(store, run.id)
        return setup

    def _execute(self, run: RunRecord, restore_test: bool, housekeeping: bool) -> None:
        """The backup itself. A failure before the content store and the caches are loaded
        ends the run without pruning, since nothing is known about what to keep."""
        run_dir = self.layout.runs / run.id
        plain = _PlainCopy(self.settings.tmp_dir / f"{RESTORE_TEST_DUMP}{uuid.uuid4().hex}.pgdump")
        setup: _Setup | None = None
        index: BackupIndex | None = None
        try:
            setup = self._setup(run)
            index = self._backup(run, setup, plain if restore_test else None)
            if restore_test:
                self._phase(run, "restore-test")
                self._restore_test(run, index, plain)
            else:
                run.restore_test = "skipped"
        except ArkError as exc:
            run.fail(exc.code, exc.message)
        except Exception:
            log.exception("The run %s failed unexpectedly.", run.id)
            run.fail("internal_error", "The run failed unexpectedly; see Ark's log.")
        finally:
            plain.remove()
            if index is None:
                shutil.rmtree(run_dir, ignore_errors=True)
        if setup is None:
            return
        if not run.failed:
            self._record_counts(run, setup)
        if housekeeping:
            self._prune_and_push(run, setup.retention, setup.store, index is not None)
        else:
            self.state.save("contents", setup.store.dump_catalog())

    def _backup(self, run: RunRecord, setup: _Setup, plain: _PlainCopy | None) -> BackupIndex:
        """Copies, dumps, copies again and writes the signed index. With a plain copy, the
        dump is also written there for the restore test, which the caller runs once the index
        is known, so no failure of the test can remove the backup it tests."""
        tracker = Tracker(lambda: self._save_progress(run), run)
        self._sweep_tmp()
        sources = setup.sources
        copier = Copier(setup.store, setup.file_index, run.issues, tracker)
        results = {source.id: SourceResult() for source in sources}
        run_dir = self.layout.runs / run.id
        self._copy_pass(run, sources, copier, results)
        dump, written = self._dump(run, run_dir, tracker, plain)
        self._copy_pass(run, sources, copier, results)
        manifest_files, setup.counts = self._collect(run, sources, results)
        self._shrink_guard(run, setup.counts, setup.accepted)
        index = self._write_index(run, sources, manifest_files, setup.store, dump, written)
        run.files_new = sum(result.new for result in results.values())
        for issue in run.issues:
            if issue.code in ERROR_ISSUES:
                run.fail(issue.code, issue.message)
        return index

    def _copy_pass(
        self,
        run: RunRecord,
        sources: list[Source],
        copier: Copier,
        results: dict[str, SourceResult],
    ) -> None:
        """Copies every source once, makes the new contents durable and saves the caches."""
        self._phase(run, "copying")
        copied: set[str] = set()
        for source in sources:
            reader = reader_for(source, self.settings.sources_root)
            if reader is None:
                continue
            copied.add(source.id)
            try:
                copier.copy(source, reader, results[source.id])
            except ArkError as exc:
                if exc.code in RUN_ERRORS:
                    raise
                results[source.id].error = exc.message
            except OSError as exc:
                results[source.id].error = f"Source {source.id}: {exc.strerror or 'read error'}."
        copier.keep_sources(copied)
        copier.store.sync()
        self._save_store(copier.store, copier.file_index)

    def _dump(
        self, run: RunRecord, directory: Path, tracker: Tracker, plain: _PlainCopy | None
    ) -> tuple[SnapshotDump, Written]:
        """Dumps the database into directory. The plain copy for a restore test, when given,
        receives the plaintext as well; its failure only fails the restore test."""
        self._phase(run, "dumping")
        recipient = self.settings.age_recipient
        estimate = self._dump_estimate()
        if plain is not None:
            plain.open(estimate or 0)
        try:
            with snapshot_dump(self.settings.pg_bin, limits=self.limits) as (dump, chunks):
                tracker.begin(None, None, estimate, estimate=True)
                written = write_stream(
                    tracker.counted(chunks),
                    directory / f"dump.pgdump{self._suffix}",
                    recipient,
                    plain,
                )
        finally:
            if plain is not None:
                plain.close()
        run.postgres_version = dump.info.version
        run.dump_bytes = written.stored_size
        return dump, written

    @property
    def _suffix(self) -> str:
        return ".age" if self.settings.age_recipient else ""

    def _collect(
        self, run: RunRecord, sources: list[Source], results: dict[str, SourceResult]
    ) -> tuple[list[ManifestFile], dict[str, int]]:
        """The manifest entries and the file count of every source the last pass read
        completely; a source that failed and files that kept changing become issues."""
        manifest_files: list[ManifestFile] = []
        counts: dict[str, int] = {}
        for source in sources:
            result = results[source.id]
            if result.error is not None:
                run.issues.append(
                    Issue(code="source_unreachable", source=source.id, message=result.error)
                )
                continue
            # A file the first pass copied stays in the backup as that pass read it.
            missing = [path for path in result.changing if path not in result.files]
            if missing:
                run.issues.append(_changing_issue(source.id, missing))
            counts[source.id] = len(result.files)
            for path, (size, sha) in sorted(result.files.items()):
                manifest_files.append(
                    ManifestFile(source=source.id, path=path, size=size, sha256=sha)
                )
        return manifest_files, counts

    def _write_index(
        self,
        run: RunRecord,
        sources: list[Source],
        manifest_files: list[ManifestFile],
        store: ContentStore,
        dump: SnapshotDump,
        written: Written,
    ) -> BackupIndex:
        """Writes the manifest and the signed index, which completes the backup."""
        self._phase(run, "encrypting")
        suffix = self._suffix
        manifest = Manifest(
            id=run.id,
            created=run.started,
            sources=[public_view(source) for source in sources],
            files=manifest_files,
        )
        run_dir = self.layout.runs / run.id
        manifest_written = write_stream(
            [manifest.model_dump_json(indent=1).encode()],
            run_dir / f"manifest.json{suffix}",
            self.settings.age_recipient,
        )
        contents = {}
        for item in manifest_files:
            ref = store.catalog.get(item.sha256)
            if ref is None:
                raise ArkError("content_missing", f"A content of {item.path} went missing.")
            contents[item.sha256] = ref
        index = BackupIndex(
            id=run.id,
            kind="run",
            trigger=run.trigger,
            created=run.started,
            ok=not any(issue.code in ERROR_ISSUES for issue in run.issues),
            database=dump.database,
            postgres_version=dump.info.version,
            database_bytes=dump.database_bytes,
            row_counts=dump.row_counts,
            dump=_stored(f"dump.pgdump{suffix}", written),
            manifest=_stored(f"manifest.json{suffix}", manifest_written),
            files=len(manifest_files),
            contents=contents,
            recipient=self.settings.age_recipient,
        )
        write_index(run_dir, index, signing.load(self.settings.state_dir))
        run.files_total = len(manifest_files)
        return index

    def _shrink_history(self) -> dict[str, dict[str, int]]:
        """The file count of every source per successful run, as the shrink state keeps it."""
        history: dict[str, dict[str, int]] = {}
        for source_id, value in self.state.load("shrink").items():
            if isinstance(value, dict):
                history[source_id] = {
                    str(run_id): count for run_id, count in value.items() if isinstance(count, int)
                }
        return history

    def _kept_run_ids(self) -> set[str]:
        return {backup.id for backup in self.layout.backups() if backup.index.kind == "run"}

    def _shrink_guard(self, run: RunRecord, counts: dict[str, int], accepted: set[str]) -> None:
        """Flags a source that lists none of its files, or fewer than half of the most it
        listed in any kept run, so a source that loses a little every night is caught once
        the losses add up, before retention prunes the copies."""
        history = self._shrink_history()
        kept = self._kept_run_ids()
        for source_id, count in counts.items():
            if source_id in accepted:
                continue
            known = [
                value for run_id, value in history.get(source_id, {}).items() if run_id in kept
            ]
            before = max(known, default=0)
            if before <= 0:
                continue
            if count == 0 or count * 2 < before:
                run.issues.append(
                    Issue(
                        code="source_shrunk",
                        source=source_id,
                        message=f"Source {source_id} lists {count} files; a kept successful"
                        f" run had {before}.",
                    )
                )

    def _record_counts(self, run: RunRecord, setup: _Setup) -> None:
        """Adds this successful run's counts to the history of the kept runs. A listed source
        that could not be read keeps its history, so it is compared with that when it reads
        again; a source the list no longer names loses it. An accepted shrink starts the
        source's history again from this run. When the history or the source list cannot be
        written, such as while another process holds the sources lock, the run fails, since
        the next run would compare against a history without it."""
        listed = {source.id for source in setup.sources}
        try:
            self._save_counts(run.id, setup.counts, listed, setup.accepted)
        except ArkError as exc:
            run.fail(exc.code, exc.message)

    def _save_counts(
        self, run_id: str, counts: dict[str, int], listed: set[str], accepted: set[str]
    ) -> None:
        history = self._shrink_history()
        kept = self._kept_run_ids() | {run_id}
        recorded: dict[str, dict[str, int]] = {}
        for source_id in listed:
            previous = {} if source_id in accepted else history.get(source_id, {})
            entries = {key: value for key, value in previous.items() if key in kept}
            if source_id in counts:
                entries[run_id] = counts[source_id]
            if entries:
                recorded[source_id] = entries
        if recorded != history:
            self.state.save("shrink", recorded)
        if accepted:
            self.state.update_sources(
                lambda state: setattr(
                    state,
                    "accept_shrink",
                    [item for item in state.accept_shrink if item not in accepted],
                )
            )

    def _restore_test(self, run: RunRecord, index: BackupIndex, plain: _PlainCopy) -> None:
        try:
            if plain.error is not None:
                raise ArkError("restore_test_failed", plain.error)
            restore_into_cluster(
                self.settings.pg_bin,
                self.settings.tmp_dir,
                plain.path,
                [],
                index.row_counts,
                index.database_bytes,
                self.limits,
            )
            damaged = damaged_contents(self.layout, index)
            if damaged:
                raise ArkError(
                    "restore_test_failed",
                    f"{len(damaged)} contents of the backup are missing or damaged.",
                )
        except ArkError as exc:
            self._restore_test_failed(run, exc.message)
            return
        except Exception:
            log.exception("The restore test of %s failed unexpectedly.", run.id)
            self._restore_test_failed(run, "The restore test failed unexpectedly; see Ark's log.")
            return
        run.restore_test = "passed"

    @staticmethod
    def _restore_test_failed(run: RunRecord, message: str) -> None:
        run.restore_test = "failed"
        run.issues.append(Issue(code="restore_test_failed", message=message))
        run.fail("restore_test_failed", message)

    def _prune_and_push(
        self, run: RunRecord, retention: Retention, store: ContentStore, index_written: bool
    ) -> None:
        """Prunes, then pushes to the cloud. A run that wrote no index prunes backups but no
        contents, so the contents it copied stay for the next run. While an index cannot be
        read, nothing is pruned and the cloud push hides nothing."""
        hide = False
        try:
            self._phase(run, "pruning")
            ok_ids = self.ok_ids()
            if not run.failed and index_written:
                ok_ids.add(run.id)
            else:
                ok_ids.discard(run.id)
            result = prune(self.layout, retention, ok_ids, store, contents=index_written)
            self._report_unreadable(run, result.unreadable)
            hide = not result.unreadable
            self.state.save("contents", store.dump_catalog())
        except Exception:
            log.exception("Pruning failed.")
        if self.cloud is None:
            run.cloud = "off"
            return
        self._phase(run, "cloud")
        try:
            previous = self.state.load("cloud")
            # The result of the cloud check lived here once; it has its own document now.
            previous.pop("check_error", None)
            record = CloudRecord.from_state(previous, self.state.load(CLOUD_OBJECTS))
            pushed = self.cloud.sync(self.layout, record, hide=hide)
            self._save_cloud(previous, record, pushed)
            self._report_cloud(run, pushed)
        except ArkError as exc:
            run.cloud = "failed"
            run.issues.append(Issue(code="cloud_failed", message=exc.message))
        except Exception:
            log.exception("The cloud push failed unexpectedly.")
            run.cloud = "failed"
            run.issues.append(
                Issue(code="cloud_failed", message="The cloud push failed; see Ark's log.")
            )

    def _save_cloud(
        self, previous: dict[str, Any], record: CloudRecord, result: SyncResult
    ) -> None:
        """Records what the push confirmed, every backup named by its folder name. A backup
        the push did not reach keeps its earlier flag, and the index record keeps the backups
        Ark still knows, the newest 5000. The object record goes to its own document, so the
        status never reads it."""
        earlier = result.rename(previous.get("backups") or [])
        in_cloud = result.pushed | (earlier & result.pending)
        ever = sorted(result.rename(record.known) | result.pushed)[-5000:]
        indexes = {
            backup_id: result.indexes[backup_id] for backup_id in sorted(result.indexes)[-5000:]
        }
        state = dict(previous)
        state.update(backups=sorted(in_cloud), ever=ever, indexes=indexes, pushed=iso(utcnow()))
        self.state.save("cloud", state)
        self.state.save(CLOUD_OBJECTS, {"objects": result.objects})

    def _report_cloud(self, run: RunRecord, result: SyncResult) -> None:
        run.cloud = "pushed"
        if result.failed is not None:
            run.cloud = "failed"
            run.issues.append(Issue(code="cloud_failed", message=result.failed))
        skipped = {key: value for key, value in result.skipped.items() if value != result.failed}
        if skipped:
            run.cloud = "failed"
            names = "; ".join(f"{key} ({value})" for key, value in sorted(skipped.items()))
            run.issues.append(
                Issue(
                    code="cloud_failed",
                    message=f"Backups not pushed to the cloud tier: {names}. Run a verify to"
                    " move damaged contents aside; the next backup then copies them again.",
                )
            )
        if result.foreign:
            run.issues.append(
                Issue(
                    code="cloud_foreign",
                    message=f"The cloud tier holds {len(result.foreign)} backups this installation"
                    f" never pushed ({', '.join(result.foreign[:5])}); Ark never hides them. Bring"
                    " them back into the backup folder or remove them by hand once they are not"
                    " needed.",
                )
            )
        if result.unknown:
            run.issues.append(
                Issue(
                    code="cloud_index_unknown",
                    message="The cloud tier holds index versions Ark did not upload for"
                    f" {', '.join(sorted(set(result.unknown)))}; someone with the cloud key"
                    " wrote them. A restore from the cloud uses the versions Ark recorded.",
                )
            )

    def _report_unreadable(self, run: RunRecord, unreadable: list[str]) -> None:
        if unreadable:
            run.issues.append(
                Issue(
                    code="index_unreadable",
                    message=f"The index of {', '.join(unreadable)} cannot be read; Ark prunes"
                    " nothing and hides nothing in the cloud until it is repaired or removed.",
                )
            )

    # Pre-migration dumps

    def pre_migration(self, run: RunRecord) -> RunRecord:
        """Dumps the database before a migration and prunes the pre-migration dumps. Whatever
        goes wrong, the run ends failed with its record finished."""
        return self._guarded(run, lambda: self._pre_migration(run))

    def _pre_migration(self, run: RunRecord) -> None:
        assert run.revision is not None
        directory = self.layout.pre_migration / f"{run.id}_{run.revision}"
        written_index = False
        try:
            retention = self.state.config()[0].retention
            tracker = Tracker(lambda: self._save_progress(run), run)
            dump, written = self._dump(run, directory, tracker, None)
            suffix = self._suffix
            index = BackupIndex(
                id=run.id,
                kind="pre-migration",
                trigger=run.trigger,
                revision=run.revision,
                created=run.started,
                database=dump.database,
                postgres_version=dump.info.version,
                database_bytes=dump.database_bytes,
                row_counts=dump.row_counts,
                dump=_stored(f"dump.pgdump{suffix}", written),
                recipient=self.settings.age_recipient,
            )
            write_index(directory, index, signing.load(self.settings.state_dir))
            written_index = True
        finally:
            if not written_index:
                shutil.rmtree(directory, ignore_errors=True)
        try:
            self._phase(run, "pruning")
            result = prune(self.layout, retention, self.ok_ids(), None, contents=False)
            self._report_unreadable(run, result.unreadable)
        except Exception:
            log.exception("Pruning pre-migration dumps failed.")


def _private_file(path: Path) -> IO[bytes]:
    """Creates a new file only its owner can read, failing when the name exists, for the
    plaintext dump of a restore test."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    return os.fdopen(fd, "wb")


def _changing_issue(source_id: str, paths: list[str]) -> Issue:
    named = ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")
    return Issue(
        code="file_changing",
        source=source_id,
        message=f"Source {source_id}: {len(paths)} files changed during every read and are not"
        f" in this backup ({named}); exclude files the app writes continuously.",
    )


def _stored(name: str, written: Written) -> StoredFile:
    return StoredFile(
        name=name,
        sha256=written.sha256,
        size=written.size,
        stored_sha256=written.stored_sha256,
        stored_size=written.stored_size,
    )
