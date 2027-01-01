"""Runs, restore tests, pre-migration dumps, verify and restore against Postgres 18."""

import contextlib
import dataclasses
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import ark.run.engine as engine_module
from ark.cloud.result import CloudRecord
from ark.cloud.result import SyncResult
from ark.crypto import signing
from ark.errors import ArkError
from ark.models.config import BackupConfig
from ark.models.config import Retention
from ark.models.run import Progress
from ark.proc import Limits
from ark.restore.restore import Restore
from ark.run.runner import Runner
from ark.run.status import compute_problems
from ark.state.secrets import SecretBox
from ark.store import signed
from ark.store.layout import Manifest
from ark.timeutil import utcnow
from ark.verify.verify import verify
from tests.helpers import write
from tests.integration.conftest import Database
from tests.integration.support import backup
from tests.integration.support import local_source
from tests.integration.support import make_engine
from tests.integration.support import put_sources
from tests.integration.support import rewrite_manifest
from tests.integration.support import seed_files

pytestmark = pytest.mark.integration


def test_full_run_with_restore_test(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, {"id": "db", "kind": "database"}, local_source())
    run = backup(engine, restore_test=True)
    assert run.state == "succeeded", run.error
    assert run.restore_test == "passed"
    assert run.postgres_version is not None and run.postgres_version.startswith("18.")
    assert run.files_total == 7
    assert run.files_new == 6  # the duplicate is stored once
    directory = engine.layout.runs / run.id
    assert {p.name for p in directory.iterdir()} == {
        "dump.pgdump",
        "manifest.json",
        "index.json",
    }
    index = json.loads((directory / "index.json").read_text())
    assert index["row_counts"] == {"audit.events": 40, "public.customers": 250}
    assert "file-0" not in (directory / "index.json").read_text()

    again = backup(engine)
    assert again.state == "succeeded" and again.files_new == 0
    assert again.restore_test == "skipped"
    assert verify(engine.layout, [], utcnow()).ok


def test_files_changed_during_the_dump_are_held(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(tmp_path, database)
    root = seed_files(engine)
    put_sources(engine, 1, local_source())
    # The engine imports snapshot_dump without re-exporting it, which strict mypy flags.
    original = engine_module.snapshot_dump  # type: ignore[attr-defined]

    @contextlib.contextmanager
    def changing(pg_bin: Path, **kwargs: Any) -> Iterator[Any]:
        with original(pg_bin, **kwargs) as value:
            (root / "0" / "file-0").unlink()
            write(root / "new-during-dump", b"born during the dump")
            yield value

    monkeypatch.setattr(engine_module, "snapshot_dump", changing)
    run = backup(engine)
    assert run.state == "succeeded", run.error
    manifest = Manifest.model_validate_json(
        (engine.layout.runs / run.id / "manifest.json").read_text()
    )
    paths = {item.path for item in manifest.files}
    assert "0/file-0" in paths and "new-during-dump" in paths
    index = engine.layout.find(run.id)
    assert index is not None
    for ref in index.index.contents.values():
        assert engine.layout.content_path(ref.name).is_file()


def test_shrink_guard(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    root = seed_files(engine)
    put_sources(engine, 1, local_source())
    assert backup(engine).state == "succeeded"
    for path in list(root.rglob("file-*"))[:5]:
        path.unlink()
    shrunk = backup(engine)
    assert shrunk.state == "failed"
    assert shrunk.error is not None and shrunk.error.code == "source_shrunk"
    assert backup(engine).state == "failed"
    engine.state.update_sources(lambda state: state.accept_shrink.append("local"))
    assert backup(engine).state == "succeeded"
    sources = engine.state.sources()
    assert sources is not None and sources.accept_shrink == []
    assert backup(engine).state == "succeeded"


def test_a_busy_source_list_after_the_backup_fails_the_run(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    engine.state.update_sources(lambda state: state.accept_shrink.append("local"))

    def busy(*_: object) -> Any:
        raise ArkError("state_busy", "The source list is locked by another process.", 503)

    monkeypatch.setattr(engine.state, "update_sources", busy)
    run = backup(engine)
    assert run.state == "failed" and run.finished is not None
    assert run.error is not None and run.error.code == "state_busy"
    (stored,) = engine.state.runs()
    assert stored.state == "failed"
    assert (engine.layout.runs / run.id / "index.json").is_file()
    lock = engine.state.lock
    assert lock.acquire()
    lock.release()


def test_unreachable_source_fails_the_run_but_keeps_the_dump(
    tmp_path: Path, database: Database
) -> None:
    engine = make_engine(tmp_path, database)
    put_sources(engine, 1, local_source())
    run = backup(engine)
    assert run.state == "failed"
    assert run.error is not None and run.error.code == "source_unreachable"
    stored = engine.layout.find(run.id)
    assert stored is not None and not stored.index.ok


def test_changed_immutable_file(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    root = seed_files(engine)
    put_sources(engine, 1, local_source())
    backup(engine)
    write(root / "dup", b"tampered")
    run = backup(engine)
    assert [issue.code for issue in run.issues] == ["changed_file"]
    assert run.state == "succeeded"


def test_postgres_unsupported_is_reported(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ark.postgres.client as client

    monkeypatch.setattr(client, "SUPPORTED_MAJOR", 17)
    engine = make_engine(tmp_path, database)
    run = backup(engine)
    assert run.error is not None and run.error.code == "postgres_unsupported"
    assert list(engine.layout.backup_dirs()) == []


def test_pre_migration_dumps_keep_the_newest_per_revision(
    tmp_path: Path, database: Database
) -> None:
    engine = make_engine(tmp_path, database)
    engine.state.set_config(BackupConfig(retention=Retention(pre_migration_revisions=2)))
    runner = Runner(engine)
    for revision in ["0001", "0002", "0002", "0003", "0003", "0003"]:
        run = runner.pre_migration(revision)
        assert run.state == "succeeded", run.error
    dumps = [b for b in engine.layout.backups() if b.index.kind == "pre-migration"]
    assert sorted(b.index.revision or "" for b in dumps) == ["0002", "0003"]
    assert all(b.directory.name.endswith(f"_{b.index.revision}") for b in dumps)


def test_pre_migration_waits_for_the_lock(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    runner = Runner(engine)
    lock = engine.state.lock
    assert lock.acquire()
    with pytest.raises(ArkError) as raised:
        runner.pre_migration("0001", wait=0.5)
    assert raised.value.code == "run_in_progress"
    timer = threading.Timer(0.5, lock.release)
    timer.start()
    assert runner.pre_migration("0001", wait=10).state == "succeeded"


def test_restore_round_trip(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    root = seed_files(engine)
    put_sources(engine, 1, {"id": "db", "kind": "database"}, local_source())
    before = database.counts()
    run = backup(engine)
    assert run.state == "succeeded"
    database.execute("DELETE FROM customers WHERE id % 2 = 0; DROP TABLE audit.events;")
    output: list[str] = []
    restore = Restore(engine.settings, engine.layout, [], out=output.append)
    restore.run(
        run.id, tmp_path / "restored", {}, yes=True, lock_path=engine.state.root / "run.lock"
    )
    assert database.counts() == before
    with database.server.connect() as conn:
        kept = conn.execute(
            "SELECT count(*) FROM pg_database WHERE datname LIKE %s",
            (f"{database.name}_before_restore_%",),
        ).fetchone()
    assert kept is not None and kept[0] == 1
    for path in root.rglob("*"):
        if path.is_file():
            restored = tmp_path / "restored" / "local" / path.relative_to(root)
            assert restored.read_bytes() == path.read_bytes()


def test_runs_sign_their_indexes_and_verify_catches_a_rewrite(
    tmp_path: Path, database: Database
) -> None:
    engine = make_engine(tmp_path, database)
    mine = signing.public_text(signing.load_or_create(engine.settings.state_dir).public_key())
    seed_files(engine)
    put_sources(engine, 1, local_source())
    run = backup(engine)
    assert run.state == "succeeded", run.error
    pre = Runner(engine).pre_migration("abc123")
    assert pre.state == "succeeded", pre.error
    assert len(engine.layout.backups()) == 2
    for item in engine.layout.backups():
        assert signed.check_backup(item, (mine,)).valid
    assert verify(engine.layout, [], utcnow(), trusted=(mine,)).ok

    # Someone with write access to the backup folder rewrites the manifest and the index
    # consistently, so every hash matches, but cannot sign the result.
    def keep_one(manifest: Manifest) -> None:
        manifest.files = manifest.files[:1]

    rewritten = rewrite_manifest(engine, run.id, keep_one)
    stored = engine.layout.find(run.id)
    assert stored is not None
    assert verify(engine.layout, [], utcnow()).errors == [
        f"{run.id}: index.json does not match its signature"
    ]
    report = verify(engine.layout, [], utcnow(), trusted=(mine,))
    assert not report.ok and run.id in report.errors[0] and run.id not in report.passed

    # A forger who also replaces the signature with one of their own key is refused too.
    forger = signing.load_or_create(tmp_path / "forger")
    signed.write_index(stored.directory, rewritten, forger)
    assert verify(engine.layout, [], utcnow()).ok
    report = verify(engine.layout, [], utcnow(), trusted=(mine,))
    assert not report.ok and "not a trusted key" in report.errors[0]


def test_restore_refuses_an_unsigned_or_forged_index(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    mine = signing.public_text(signing.load_or_create(engine.settings.state_dir).public_key())
    run = backup(engine)
    assert run.state == "succeeded", run.error
    trusting = dataclasses.replace(engine.settings, trusted_signing_keys=(mine,))
    database.execute("DELETE FROM customers")
    stored = engine.layout.find(run.id)
    assert stored is not None
    forger = signing.load_or_create(tmp_path / "forger")
    signed.write_index(stored.directory, stored.index, forger)
    restore = Restore(trusting, engine.layout, [], out=lambda _: None)
    with pytest.raises(ArkError) as raised:
        restore.run(run.id, None, {}, yes=True)
    assert raised.value.code == "index_unsigned"
    (stored.directory / "index.json.sig").unlink()
    with pytest.raises(ArkError) as raised:
        restore.run(run.id, None, {}, yes=True)
    assert raised.value.code == "index_unsigned"
    assert database.counts()["public.customers"] == 0
    # Without trusted keys the unsigned backup restores as before.
    Restore(engine.settings, engine.layout, [], out=lambda _: None).run(run.id, None, {}, yes=True)
    assert database.counts()["public.customers"] == 250


@pytest.mark.parametrize(
    ("path", "sha256", "refusal"),
    [
        ("../x", None, "unsafe path"),
        ("/x", None, "unsafe path"),
        ("..", None, "unsafe path"),
        ("a/\x00b", None, "unsafe path"),
        (None, "0" * 64, "index lacks the content"),
    ],
)
def test_restore_refuses_a_broken_manifest_before_the_database_step(
    tmp_path: Path, database: Database, path: str | None, sha256: str | None, refusal: str
) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    run = backup(engine)
    assert run.state == "succeeded", run.error
    before = database.counts()

    def damage(manifest: Manifest) -> None:
        if path is not None:
            manifest.files[0].path = path
        if sha256 is not None:
            manifest.files[0].sha256 = sha256

    rewrite_manifest(engine, run.id, damage)
    database.execute("DELETE FROM customers")
    restore = Restore(engine.settings, engine.layout, [], out=lambda _: None)
    with pytest.raises(ArkError) as raised:
        restore.run(run.id, tmp_path / "restored", {}, yes=True)
    assert raised.value.code == "restore_failed"
    assert refusal in raised.value.message and "Nothing was changed" in raised.value.message
    assert database.counts()["public.customers"] == 0
    with database.server.connect() as conn:
        kept = conn.execute(
            "SELECT count(*) FROM pg_database WHERE datname LIKE %s",
            (f"{database.name}_before_restore_%",),
        ).fetchone()
    assert kept is not None and kept[0] == 0
    # Without a place for the files the database of the same backup restores.
    restore.run(run.id, None, {}, yes=True)
    assert database.counts() == before


def test_restore_refuses_while_the_database_is_in_use(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    run = backup(engine)
    restore = Restore(engine.settings, engine.layout, [], out=lambda _: None)
    with database.connect() as conn:
        conn.execute("SELECT 1")
        with pytest.raises(ArkError) as raised:
            restore.run(run.id, None, {}, yes=True)
    assert raised.value.code == "database_in_use"
    lock = engine.state.lock
    assert lock.acquire()
    with pytest.raises(ArkError) as raised:
        restore.run(run.id, None, {}, yes=True, lock_path=engine.state.root / "run.lock")
    assert raised.value.code == "run_in_progress"
    lock.release()


def test_encrypted_backups(
    tmp_path: Path, database: Database, age_identity: tuple[Path, str]
) -> None:
    identity, recipient = age_identity
    engine = make_engine(tmp_path, database, ARK_AGE_RECIPIENT=recipient)
    root = seed_files(engine)
    put_sources(engine, 1, local_source())
    run = backup(engine, restore_test=True)
    assert run.state == "succeeded", run.error
    assert run.restore_test == "passed"
    directory = engine.layout.runs / run.id
    assert {p.name for p in directory.iterdir()} == {
        "dump.pgdump.age",
        "manifest.json.age",
        "index.json",
    }
    for ref in engine.layout.backups()[-1].index.contents.values():
        assert ref.name.endswith(".age")
    assert verify(engine.layout, [], utcnow()).ok
    assert verify(engine.layout, [identity], utcnow()).ok
    with pytest.raises(ArkError):
        Restore(engine.settings, engine.layout, []).run(run.id, None, {}, yes=True)
    database.execute("TRUNCATE customers")
    restore = Restore(engine.settings, engine.layout, [identity], out=lambda _: None)
    restore.run(run.id, tmp_path / "out", {}, yes=True)
    assert database.counts()["public.customers"] == 250
    assert (tmp_path / "out" / "local" / "dup").read_bytes() == (root / "dup").read_bytes()


def test_verify_moves_damage_aside_and_the_next_run_copies_it_again(
    tmp_path: Path, database: Database
) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    run = backup(engine)
    stored = engine.layout.find(run.id)
    assert stored is not None
    victim = next(iter(stored.index.contents.values()))
    engine.layout.content_path(victim.name).write_bytes(b"bit rot")
    runner = Runner(engine)
    lock = engine.state.lock
    assert lock.acquire()
    try:
        checked, report = runner.verify_now(engine.new_run("verify"))
    finally:
        lock.release()
    assert checked.state == "failed"
    assert checked.error is not None and checked.error.code == "corrupt_content"
    assert [issue.code for issue in checked.issues] == ["corrupt_content"]
    problems = {
        problem.code for problem in compute_problems(engine.settings, engine.state, utcnow())
    }
    assert "corrupt_content" in problems and "verify_failed" not in problems
    assert report is not None and victim.name in report.damaged
    again = backup(engine)
    assert again.files_new == 1
    assert verify(engine.layout, [], utcnow()).ok


def test_a_run_reports_its_progress(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, {"id": "db", "kind": "database"}, local_source())
    seen: list[tuple[str | None, str | None, int, int | None, int]] = []

    def record(run: Any) -> None:
        if run.progress is not None:
            progress = run.progress
            seen.append(
                (
                    run.phase,
                    progress.source,
                    progress.files_done,
                    progress.files_total,
                    progress.bytes_done,
                )
            )

    engine.on_change = record
    first = backup(engine)
    assert first.state == "succeeded" and first.progress is None
    copying = [item for item in seen if item[0] == "copying"]
    assert copying and all(item[1] == "local" and item[3] == 7 for item in copying)
    assert any(item[0] == "dumping" for item in seen)
    seen.clear()
    backup(engine)
    dumping = [item for item in seen if item[0] == "dumping"]
    assert dumping and dumping[0][4] == 0


def test_a_file_deleted_during_the_run_is_skipped(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ark.sources import readers

    engine = make_engine(tmp_path, database)
    root = seed_files(engine)
    put_sources(engine, 1, local_source())
    original = readers.DirReader.list

    def listing_then_delete(self: Any) -> Any:
        entries = original(self)
        victim = root / "0" / "file-0"
        if victim.exists():
            victim.unlink()
        return entries

    monkeypatch.setattr(readers.DirReader, "list", listing_then_delete)
    run = backup(engine)
    assert run.state == "succeeded", run.error
    assert run.files_total == 6


def test_a_failed_dump_keeps_what_the_first_pass_copied(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())

    @contextlib.contextmanager
    def failing(pg_bin: Path, **_: Any) -> Iterator[Any]:
        raise ArkError("dump_failed", "The dump failed.")
        yield

    # The engine imports snapshot_dump without re-exporting it, which strict mypy flags.
    original = engine_module.snapshot_dump  # type: ignore[attr-defined]
    monkeypatch.setattr(engine_module, "snapshot_dump", failing)
    failed = backup(engine)
    assert failed.state == "failed" and failed.error is not None
    assert failed.error.code == "dump_failed"
    assert list(engine.layout.backup_dirs()) == []
    held = [path for path in engine.layout.files.rglob("*") if path.is_file()]
    assert len(held) == 6
    monkeypatch.setattr(engine_module, "snapshot_dump", original)
    again = backup(engine)
    assert again.state == "succeeded", again.error
    assert again.files_new == 0 and again.files_total == 7


class RecordingCloud:
    """A cloud tier that records whether each push was allowed to hide objects."""

    def __init__(self) -> None:
        self.hides: list[bool] = []

    def sync(self, layout: Any, record: CloudRecord | None = None, hide: bool = True) -> SyncResult:
        self.hides.append(hide)
        return SyncResult()


def test_an_unreadable_index_stops_pruning_and_cloud_hiding(
    tmp_path: Path, database: Database
) -> None:
    from ark.run.status import compute_problems

    cloud = RecordingCloud()
    engine = make_engine(tmp_path, database, cloud)
    root = seed_files(engine)
    put_sources(engine, 1, local_source())
    first = backup(engine)
    assert first.state == "succeeded", first.error
    stored = engine.layout.find(first.id)
    assert stored is not None
    (root / "1" / "file-1").unlink()
    only_first = stored.index.contents[hashlib.sha256(b"content 1" * 100).hexdigest()]
    (stored.directory / "index.json").write_bytes(b"\x00 damaged on disk")

    second = backup(engine)
    assert second.state == "succeeded", second.error
    assert "index_unreadable" in {issue.code for issue in second.issues}
    assert cloud.hides == [True, False]
    assert stored.directory.is_dir() and (stored.directory / "dump.pgdump").is_file()
    assert engine.layout.content_path(only_first.name).is_file()
    problems = compute_problems(engine.settings, engine.state, utcnow())
    assert any(p.code == "index_unreadable" and p.severity == "error" for p in problems)


def _fake_pg_bin(tmp_path: Path, script: str) -> Path:
    """A Postgres binary folder whose pg_dump is the given shell script."""
    folder = tmp_path / "fake-pg"
    pg_dump = write(folder / "pg_dump", f"#!/bin/sh\n{script}\n".encode())
    pg_dump.chmod(pg_dump.stat().st_mode | stat.S_IXUSR)
    return folder


def test_pg_dump_gets_the_libpq_env_and_no_secret(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(tmp_path, database)
    monkeypatch.setenv("ARK_TOKEN", "t" * 40)
    monkeypatch.setenv("RESTORE_PGPASSWORD", "owner-secret")
    monkeypatch.setenv("ARK_CLOUD_SECRET_ACCESS_KEY", "cloud-secret")
    seen = tmp_path / "pg-dump-env"
    pg_bin = _fake_pg_bin(tmp_path, f'env > "{seen}"\nprintf PGDMP')
    engine.settings = dataclasses.replace(engine.settings, pg_bin=pg_bin)
    run = backup(engine)
    assert run.state == "succeeded", run.error
    keys = {line.split("=", 1)[0] for line in seen.read_text().splitlines() if "=" in line}
    assert {"PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD"} <= keys
    assert not [key for key in keys if key.startswith(("ARK_", "RESTORE_"))]


def test_a_stalled_dump_fails_the_run(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    pg_bin = _fake_pg_bin(tmp_path, "printf PGDMP\nexec sleep 60")
    engine.settings = dataclasses.replace(engine.settings, pg_bin=pg_bin)
    engine.limits = Limits(dump_stall=1)
    run = backup(engine)
    assert run.state == "failed" and run.error is not None
    assert run.error.code == "dump_failed"
    assert "no data for 1 seconds" in run.error.message
    assert list(engine.layout.backup_dirs()) == []


def test_a_dump_waiting_for_a_lock_fails_the_run(tmp_path: Path, database: Database) -> None:
    engine = make_engine(tmp_path, database)
    engine.limits = Limits(lock_wait=1)
    with database.server.connect(database.name) as blocker:
        blocker.execute("LOCK TABLE public.customers IN ACCESS EXCLUSIVE MODE")
        run = backup(engine)
    assert run.state == "failed" and run.error is not None
    assert run.error.code == "dump_failed"
    assert "timeout" in run.error.message


def test_an_interrupted_run_is_recovered_and_its_leftovers_removed(
    tmp_path: Path, database: Database
) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    assert backup(engine).state == "succeeded"

    # A run that a killed process left running, with the lock held by that process until it
    # dies, and what such a run leaves on disk.
    stale = engine.new_run("manual")
    stale.state = "running"
    stale.phase = "copying"
    engine.state.save_run(stale)
    stale.progress = Progress(files_done=2, updated=stale.started)
    engine.state.save_progress(stale)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
            str(engine.state.root / "run.lock"),
        ],
        stdout=subprocess.PIPE,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == b"locked"
    partial = write(engine.layout.incoming / "content.partial", b"half a content")
    incomplete = write(engine.layout.runs / stale.id / "dump.pgdump.partial", b"half a dump")
    tmp_dir = engine.settings.tmp_dir
    plain = write(tmp_dir / "restore-test-0123.pgdump", b"plaintext rows")
    cluster = write(tmp_dir / "cluster-0123" / "data" / "PG_VERSION", b"18").parent.parent

    runner = Runner(engine)
    try:
        runner.recover()
        assert {run.id: run.state for run in engine.state.runs()}[stale.id] == "running"
    finally:
        holder.kill()
        holder.wait()
    runner.recover()
    recovered = {run.id: run for run in engine.state.runs()}[stale.id]
    assert recovered.state == "failed" and recovered.error is not None
    assert recovered.error.code == "interrupted"
    assert recovered.progress is not None and recovered.progress.files_done == 2
    assert not (engine.state.root / "run-live.json").exists()

    again = backup(engine)
    assert again.state == "succeeded", again.error
    assert again.files_new == 0
    assert not partial.exists() and not incomplete.parent.exists()
    assert not plain.exists() and not cluster.exists()
    assert stat.S_IMODE(tmp_dir.stat().st_mode) == 0o700


def test_the_restore_test_keeps_no_plaintext_and_runs_in_a_private_folder(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(tmp_path, database)
    modes: list[int] = []
    original = engine_module._private_file

    def recording(path: Path) -> Any:
        handle = original(path)
        modes.append(stat.S_IMODE(os.fstat(handle.fileno()).st_mode))
        return handle

    monkeypatch.setattr(engine_module, "_private_file", recording)
    run = backup(engine, restore_test=True)
    assert run.state == "succeeded", run.error
    assert modes == [0o600]
    assert list(engine.settings.tmp_dir.iterdir()) == []


def test_a_full_state_fails_only_the_restore_test(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(tmp_path, database)
    original = engine_module._private_file

    class Full:
        def __init__(self, path: Path) -> None:
            self.handle = original(path)

        def write(self, chunk: bytes) -> int:
            raise OSError(28, "No space left on device")

        def close(self) -> None:
            self.handle.close()

    monkeypatch.setattr(engine_module, "_private_file", Full)
    run = backup(engine, restore_test=True)
    assert run.state == "failed"
    assert run.restore_test == "failed"
    assert run.error is not None and run.error.code == "restore_test_failed"
    assert "No space left on device" in run.error.message
    assert (engine.layout.runs / run.id / "index.json").exists()
    assert verify(engine.layout, [], utcnow()).ok
    assert list(engine.settings.tmp_dir.iterdir()) == []


def test_an_unexpected_restore_test_error_keeps_the_backup(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())

    def broken(*_: object, **__: object) -> None:
        raise psycopg.OperationalError("the throwaway cluster is not accepting connections")

    monkeypatch.setattr(engine_module, "restore_into_cluster", broken)
    run = backup(engine, restore_test=True)
    assert run.state == "failed" and run.restore_test == "failed"
    assert run.error is not None and run.error.code == "restore_test_failed"
    assert (engine.layout.runs / run.id / "index.json").is_file()
    assert verify(engine.layout, [], utcnow()).ok


def test_a_source_list_the_key_cannot_decrypt_fails_the_run_and_keeps_the_counts(
    tmp_path: Path, database: Database
) -> None:
    engine = make_engine(tmp_path, database)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    assert backup(engine).state == "succeeded"
    counts = engine.state.load("shrink")
    assert counts
    bucket: dict[str, object] = {
        "id": "bucket",
        "kind": "s3",
        "endpoint": "http://seaweedfs:8333",
        "bucket": "objects",
        "access_key_id": "ark-read",
        "secret_access_key": "very-secret-value",
    }
    put_sources(engine, 2, local_source(), bucket)
    # ARK_SECRET_KEY rotated without ARK_SECRET_KEY_PREVIOUS.
    engine.state.box = SecretBox("n" * 40)
    run = backup(engine)
    assert run.state == "failed"
    assert run.error is not None and run.error.code == "state_key"
    assert engine.state.load("shrink") == counts
    assert not (engine.layout.runs / run.id).exists()
