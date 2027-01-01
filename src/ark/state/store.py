"""Ark's state in /state: configuration, sources, run history and the caches of a run.

Every file is written atomically. A missing or damaged file reads as empty, so a broken state
shows as "not configured" or "no sources" instead of a crash loop. Secrets inside the source
list are encrypted with the key derived from ARK_SECRET_KEY.
"""

import contextlib
import logging
import threading
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any
from typing import Literal

from pydantic import TypeAdapter
from pydantic import ValidationError

from ark.errors import ArkError
from ark.logs import register_secret
from ark.models.config import BackupConfig
from ark.models.run import RunRecord
from ark.models.sources import SECRET_FIELDS
from ark.models.sources import Source
from ark.models.sources import secrets_of
from ark.state.atomic import read_json
from ark.state.atomic import write_json
from ark.state.lock import RunLock
from ark.state.secrets import SecretBox
from ark.timeutil import iso
from ark.timeutil import utcnow

log = logging.getLogger(__name__)
SOURCE_LIST = TypeAdapter(list[Source])
HISTORY_LIMIT = 500
RUNS = "runs.json"
# The record of the running run between phase changes, with its current progress.
LIVE_RUN = "run-live.json"
# How long a change to the source list waits for another process's change to finish.
SOURCES_LOCK_TIMEOUT = 30.0


@dataclass
class Reachability:
    reachable: bool | None = None
    error: str | None = None
    checked: str | None = None


@dataclass
class SourcesState:
    generation: int
    sources: list[Source]
    received: str
    confirmed: str
    reachability: dict[str, Reachability] = field(default_factory=dict)
    accept_shrink: list[str] = field(default_factory=list)


PutOutcome = Literal["stored", "confirmed", "stale"]


class StateStore:
    def __init__(self, root: Path, box: SecretBox | None) -> None:
        self.root = root
        self.box = box
        self._guard = threading.RLock()
        root.mkdir(parents=True, exist_ok=True)
        (root / "tmp").mkdir(exist_ok=True)

    @property
    def lock(self) -> RunLock:
        return RunLock(self.root / "run.lock")

    def _path(self, name: str) -> Path:
        return self.root / name

    @contextlib.contextmanager
    def _sources_locked(self) -> Iterator[None]:
        """Holds the thread guard and a file lock for a read, change and write of
        sources.json. The file lock covers other processes, such as the safety backup of a
        one-shot restore, which would otherwise write back an older list over the app's."""
        with self._guard:
            lock = RunLock(self.root / "sources.lock")
            if not lock.acquire(SOURCES_LOCK_TIMEOUT):
                raise ArkError("state_busy", "The source list is locked by another process.", 503)
            with lock:
                yield

    # Configuration

    def config(self) -> tuple[BackupConfig, str | None]:
        data = read_json(self._path("config.json"))
        if isinstance(data, dict):
            try:
                return BackupConfig.model_validate(data["config"]), data.get("received")
            except (KeyError, ValidationError):
                log.warning("The stored configuration is damaged; using the defaults.")
        return BackupConfig(), None

    def set_config(self, config: BackupConfig) -> str:
        received = iso(utcnow()) or ""
        with self._guard:
            write_json(
                self._path("config.json"), {"config": config.model_dump(), "received": received}
            )
        return received

    # Sources

    def sources(self, strict: bool = False) -> SourcesState | None:
        """The stored source list, or None when none was received or it cannot be read. With
        strict, a list whose credentials cannot be decrypted raises state_key instead, so a run
        fails rather than backing up no files while the list is still there."""
        data = read_json(self._path("sources.json"))
        if not isinstance(data, dict):
            return None
        try:
            raw = [self._decrypt_source(item) for item in data["sources"]]
            sources = SOURCE_LIST.validate_python(raw)
            state = SourcesState(
                generation=int(data["generation"]),
                sources=sources,
                received=data["received"],
                confirmed=data["confirmed"],
                reachability={
                    key: Reachability(**value)
                    for key, value in data.get("reachability", {}).items()
                },
                accept_shrink=list(data.get("accept_shrink", [])),
            )
        except ArkError as exc:
            if strict and exc.code == "state_key":
                raise ArkError(
                    "state_key",
                    "The stored source list cannot be decrypted with ARK_SECRET_KEY or"
                    " ARK_SECRET_KEY_PREVIOUS; the app's next source report stores it again.",
                ) from None
            log.warning("The stored source list cannot be read; it counts as missing.")
            return None
        except (KeyError, TypeError, ValueError, ValidationError):
            log.warning("The stored source list cannot be read; it counts as missing.")
            return None
        for source in sources:
            for secret in secrets_of(source):
                register_secret(secret)
        return state

    def _decrypt_source(self, item: dict[str, Any]) -> dict[str, Any]:
        item = dict(item)
        for name in SECRET_FIELDS:
            if name in item:
                if self.box is None:
                    raise ArkError("state_key", "No key to decrypt the stored sources.")
                item[name] = self.box.decrypt(item[name])
        return item

    def _encrypt_source(self, source: Source) -> dict[str, Any]:
        item = source.model_dump()
        for name in SECRET_FIELDS:
            if name in item:
                if self.box is None:
                    raise ArkError("state_key", "No key to encrypt the sources.")
                item[name] = self.box.encrypt(item[name])
        return item

    def _write_sources(self, state: SourcesState) -> None:
        write_json(
            self._path("sources.json"),
            {
                "generation": state.generation,
                "sources": [self._encrypt_source(source) for source in state.sources],
                "received": state.received,
                "confirmed": state.confirmed,
                "reachability": {key: value.__dict__ for key, value in state.reachability.items()},
                "accept_shrink": state.accept_shrink,
            },
        )

    def put_sources(self, generation: int, sources: list[Source]) -> PutOutcome:
        """Stores a newer list, confirms the same list, and refuses anything older."""
        now = iso(utcnow()) or ""
        with self._sources_locked():
            current = self.sources()
            if current is not None:
                same = SOURCE_LIST.dump_python(current.sources) == SOURCE_LIST.dump_python(sources)
                if generation < current.generation or (
                    generation == current.generation and not same
                ):
                    return "stale"
                if generation == current.generation:
                    current.confirmed = now
                    self._write_sources(current)
                    return "confirmed"
            kept = {} if current is None else current.reachability
            ids = {source.id for source in sources}
            state = SourcesState(
                generation=generation,
                sources=sources,
                received=now,
                confirmed=now,
                reachability={key: value for key, value in kept.items() if key in ids},
                accept_shrink=[]
                if current is None
                else [item for item in current.accept_shrink if item in ids],
            )
            self._write_sources(state)
            for source in sources:
                for secret in secrets_of(source):
                    register_secret(secret)
            return "stored"

    def update_sources(self, change: Callable[[SourcesState], None]) -> SourcesState | None:
        """Applies a change to the stored source state under the sources lock and writes it
        back."""
        with self._sources_locked():
            state = self.sources()
            if state is None:
                return None
            change(state)
            self._write_sources(state)
            return state

    def rewrite_secrets(self) -> None:
        """Re-encrypts the stored secrets with the current key after a key rotation."""
        with self._sources_locked():
            state = self.sources()
            if state is not None:
                self._write_sources(state)

    # Runs

    def runs(self) -> list[RunRecord]:
        """The run history with the live record of the running run folded in, so readers see
        its latest progress although runs.json is only rewritten on a phase change."""
        runs = self._history()
        live = self._live_run()
        if live is not None:
            for index, run in enumerate(runs):
                if run.id == live.id and run.state in ("queued", "running"):
                    # A live record from an earlier phase is older than the history entry.
                    if run.phase == live.phase:
                        runs[index] = live
                    break
        return runs

    def _history(self) -> list[RunRecord]:
        data = read_json(self._path(RUNS))
        if not isinstance(data, list):
            return []
        runs = []
        for item in data:
            try:
                runs.append(RunRecord.model_validate(item))
            except ValidationError:
                continue
        return runs

    def _live_run(self) -> RunRecord | None:
        data = read_json(self._path(LIVE_RUN))
        if not isinstance(data, dict):
            return None
        try:
            return RunRecord.model_validate(data)
        except ValidationError:
            return None

    def save_run(self, run: RunRecord) -> None:
        """Writes a run into the history and drops its live record, which the history entry
        now supersedes."""
        with self._guard:
            runs = [item for item in self._history() if item.id != run.id]
            runs.append(run)
            runs.sort(key=lambda item: item.started)
            write_json(
                self._path(RUNS),
                [item.model_dump() for item in runs[-HISTORY_LIMIT:]],
            )
            live = self._live_run()
            if live is not None and live.id == run.id:
                with contextlib.suppress(FileNotFoundError):
                    self._path(LIVE_RUN).unlink()

    def save_progress(self, run: RunRecord) -> None:
        """Writes the record of the running run to its own small file, so a progress update
        every few seconds does not rewrite the whole history."""
        with self._guard:
            write_json(self._path(LIVE_RUN), run.model_dump())

    def run_ids(self) -> set[str]:
        return {run.id for run in self.runs()}

    # Caches and bookkeeping kept as plain JSON documents

    def load(self, name: str) -> dict[str, Any]:
        data = read_json(self._path(f"{name}.json"))
        return data if isinstance(data, dict) else {}

    def save(self, name: str, value: dict[str, Any]) -> None:
        with self._guard:
            write_json(self._path(f"{name}.json"), value)

    def forget_files(self, paths: Mapping[str, Iterable[str]]) -> None:
        """Drops the file index entries of the given paths, keyed by source id, so the next run
        hashes those files again instead of comparing them with what the index recorded. A
        restore calls it for the files it wrote back into a source, whose entries still
        describe what the source held before. The caller holds the run lock."""
        index = self.load("file-index")
        changed = False
        for source_id, source_paths in paths.items():
            cached = index.get(source_id)
            if not isinstance(cached, dict):
                continue
            for path in source_paths:
                changed = cached.pop(path, None) is not None or changed
        if changed:
            self.save("file-index", index)
