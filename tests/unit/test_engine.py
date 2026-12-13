"""The copy passes, the plain copy for the restore test and the timeouts of child tools,
without Postgres, age or rclone."""

import contextlib
import io
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import IO
from typing import Any

import pytest

from ark.crypto import age
from ark.errors import ArkError
from ark.models.run import Issue
from ark.models.sources import DirSource
from ark.postgres.cluster import Cluster
from ark.run import engine as engine_module
from ark.run.engine import Copier
from ark.run.engine import FileIndex
from ark.run.engine import SourceResult
from ark.run.engine import _PlainCopy
from ark.run.runner import run_once
from ark.sources.readers import DirReader
from ark.sources.readers import Entry
from ark.state.lock import RunLock
from ark.state.secrets import SecretBox
from ark.state.store import StateStore
from ark.store.contents import ContentStore
from ark.store.layout import Layout
from tests.helpers import SECRET_KEY
from tests.helpers import make_settings
from tests.helpers import write

SOURCE = DirSource(id="files", kind="dir", path="/sources/files")


class FakeReader:
    """A source whose files are bytes in memory; the paths in `changing` change during every
    read."""

    def __init__(self, files: dict[str, bytes], changing: set[str] | None = None) -> None:
        self.files = files
        self.changing = changing or set()

    def check(self, timeout: float = 30) -> None:
        pass

    def list(self) -> list[Entry]:
        return [
            Entry(path, len(data), (len(data), path)) for path, data in sorted(self.files.items())
        ]

    @contextlib.contextmanager
    def open(self, entry: Entry) -> Iterator[IO[bytes]]:
        yield io.BytesIO(self.files[entry.path])

    def read_key(self, entry: Entry, size: int) -> tuple[str | int, ...] | None:
        return None if entry.path in self.changing else entry.key


def _copier(tmp_path: Path, file_index: FileIndex | None = None) -> Copier:
    store = ContentStore(Layout(tmp_path / "backups"), {}, None)
    return Copier(store, file_index if file_index is not None else {}, [])


def test_a_file_changed_after_the_listing_is_taken_as_it_was_read(tmp_path: Path) -> None:
    root = tmp_path / "sources" / "files"
    write(root / "a", b"first")
    write(root / "b", b"other")
    copier = _copier(tmp_path)
    reader = DirReader(SOURCE, tmp_path / "sources")
    listed = reader.list()
    write(root / "a", b"changed later")
    reader.list = lambda: listed  # type: ignore[method-assign]
    result = SourceResult()
    copier.copy(SOURCE, reader, result)
    assert result.error is None and result.changing == []
    assert result.files["a"][0] == len(b"changed later")
    cached = copier.file_index["files"]["a"]
    assert cached[0] == len(b"changed later")
    assert tuple(cached[:-1]) != listed[0].key


def test_a_file_that_keeps_changing_is_skipped_and_the_rest_is_copied(tmp_path: Path) -> None:
    copier = _copier(tmp_path)
    reader = FakeReader({"a": b"1", "busy": b"2", "c": b"3"}, changing={"busy"})
    result = SourceResult()
    copier.copy(SOURCE, reader, result)
    assert result.error is None
    assert result.changing == ["busy"]
    assert sorted(result.files) == ["a", "c"]
    assert "busy" not in copier.file_index["files"]
    issue = engine_module._changing_issue("files", result.changing)
    assert issue.code == "file_changing" and "busy" in issue.message


def test_a_new_pass_forgets_the_error_of_the_one_before(tmp_path: Path) -> None:
    copier = _copier(tmp_path)
    result = SourceResult(error="Source files: read error.", changing=["x"])
    result.files["deleted during the dump"] = (1, "0" * 64)
    copier.copy(SOURCE, FakeReader({"a": b"1"}), result)
    assert result.error is None and result.changing == []
    assert sorted(result.files) == ["a", "deleted during the dump"]


def test_the_file_index_holds_only_listed_paths_of_listed_sources(tmp_path: Path) -> None:
    file_index: FileIndex = {"files": {"deleted": [1, "deleted", "0" * 64]}, "old": {"x": [1]}}
    copier = _copier(tmp_path, file_index)
    copier.copy(SOURCE, FakeReader({"a": b"1"}), SourceResult())
    copier.keep_sources({"files"})
    assert list(file_index) == ["files"]
    assert list(file_index["files"]) == ["a"]


def test_an_immutable_source_reports_a_changed_file_once(tmp_path: Path) -> None:
    source = SOURCE.model_copy(update={"immutable": True})
    issues: list[Issue] = []
    store = ContentStore(Layout(tmp_path / "backups"), {}, None)
    file_index: FileIndex = {"files": {"a": [9, "a", "0" * 64], "b": [9, "b", "0" * 64]}}
    Copier(store, file_index, issues).copy(
        source, FakeReader({"a": b"1", "b": b"2"}), SourceResult()
    )
    assert [issue.code for issue in issues] == ["changed_file"]


class FailingFile(io.BytesIO):
    def write(self, data: Any, /) -> int:
        raise OSError(28, "No space left on device")


def test_a_failing_plain_copy_stops_only_itself(tmp_path: Path) -> None:
    plain = _PlainCopy(tmp_path / "tmp" / "plain.pgdump")
    plain.open(0)
    assert plain.error is None and plain.path.exists()
    plain.handle = FailingFile()
    plain.write(b"data")
    plain.write(b"more")
    assert plain.handle is None
    assert plain.error is not None and "No space left on device" in plain.error
    plain.remove()
    assert not plain.path.exists()


def test_the_plain_copy_needs_free_space_in_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(directory: Path, needed: int) -> None:
        raise ArkError("disk_low", "The restore test needs about 9 MiB free in /state.")

    monkeypatch.setattr(engine_module, "check_free_space", full)
    plain = _PlainCopy(tmp_path / "plain.pgdump")
    plain.open(10)
    assert plain.handle is None and not plain.path.exists()
    assert plain.error == "The restore test needs about 9 MiB free in /state."
    plain.write(b"ignored")


def _timeout(*args: Any, **kwargs: Any) -> Any:
    raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 0))


def test_a_cluster_command_that_times_out_fails_the_restore_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", _timeout)
    with pytest.raises(ArkError) as raised:
        Cluster(tmp_path, tmp_path)._run([str(tmp_path / "initdb")])
    assert raised.value.code == "restore_test_failed"
    assert "initdb did not finish" in raised.value.message


def test_a_recipient_check_that_times_out_is_invalid_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subprocess, "run", _timeout)
    with pytest.raises(ArkError) as raised:
        age.check_recipient("age1example")
    assert raised.value.code == "invalid_settings"


def _engine(tmp_path: Path) -> engine_module.Engine:
    settings = make_settings(tmp_path)
    return engine_module.Engine(settings, StateStore(settings.state_dir, SecretBox(SECRET_KEY)))


def _fail(*_: object, **__: object) -> Any:
    raise OSError(5, "Input/output error")


@pytest.mark.parametrize("target", ["scan", "clean"])
def test_a_failing_setup_finishes_the_run_failed_and_frees_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    engine = _engine(tmp_path)
    if target == "scan":
        monkeypatch.setattr(engine.layout, "scan", _fail)
    else:
        monkeypatch.setattr(engine, "_clean", _fail)
    lock_path = engine.state.root / "run.lock"
    run = run_once(engine, "manual", False, lock_path)
    assert run.state == "failed" and run.finished is not None
    assert run.error is not None and run.error.code == "internal_error"
    (stored,) = engine.state.runs()
    assert stored.state == "failed" and stored.finished is not None
    lock = RunLock(lock_path)
    assert lock.acquire()
    lock.release()


def test_an_ark_error_in_the_setup_keeps_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)

    def busy(*_: object, **__: object) -> Any:
        raise ArkError("state_busy", "The source list is locked by another process.", 503)

    monkeypatch.setattr(engine.state, "sources", busy)
    run = run_once(engine, "manual", False, engine.state.root / "run.lock")
    assert run.state == "failed" and run.error is not None and run.error.code == "state_busy"


def test_an_error_escaping_the_engine_is_finished_by_the_shared_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    monkeypatch.setattr(engine, "execute", _fail)
    run = run_once(engine, "manual", False, engine.state.root / "run.lock")
    assert run.state == "failed" and run.finished is not None
    (stored,) = engine.state.runs()
    assert stored.state == "failed"


def test_a_failing_pre_migration_setup_finishes_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    monkeypatch.setattr(engine.state, "config", _fail)
    run = engine.new_run("pre-migration", "0001")
    finished = engine.pre_migration(run)
    assert finished.state == "failed" and finished.finished is not None
    assert finished.error is not None and finished.error.code == "internal_error"


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to read-only folders")
def test_a_read_only_backup_folder_fails_the_run_with_write_failed(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    write(engine.settings.sources_root / "files" / "a", b"content")
    engine.state.put_sources(1, [SOURCE])
    files = engine.layout.files
    files.mkdir(parents=True)
    files.chmod(0o555)
    try:
        run = run_once(engine, "manual", False, engine.state.root / "run.lock")
    finally:
        files.chmod(0o755)
    assert run.state == "failed"
    assert run.error is not None and run.error.code == "write_failed"
    assert not any(issue.code == "source_unreachable" for issue in run.issues)


def test_a_failed_restore_test_reports_its_own_message() -> None:
    from ark.models.run import RunRecord
    from ark.run.status import restore_test_error

    run = RunRecord(id="r", trigger="scheduled", started="2026-12-13T02:00:00Z")
    run.fail("source_unreachable", "Source files: the folder is missing.")
    run.restore_test = "failed"
    run.issues.append(Issue(code="restore_test_failed", message="The row counts differ."))
    assert restore_test_error(run) == "The row counts differ."
    run.restore_test = "passed"
    assert restore_test_error(run) is None


def test_progress_that_cannot_be_saved_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    run = engine.new_run("manual")

    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(engine.state, "save_progress", full)
    engine._save_progress(run)
