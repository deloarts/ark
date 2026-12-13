import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from ark.errors import ArkError
from ark.models.config import BackupConfig
from ark.models.run import Progress
from ark.models.run import RunRecord
from ark.models.sources import S3Source
from ark.models.sources import Source
from ark.state.lock import RunLock
from ark.state.secrets import SecretBox
from ark.state.store import SourcesState
from ark.state.store import StateStore

SOURCES = TypeAdapter(list[Source])
KEY = "k" * 40
S3: dict[str, object] = {
    "id": "seaweed",
    "kind": "s3",
    "endpoint": "http://seaweedfs:8333",
    "bucket": "objects",
    "access_key_id": "ark-read",
    "secret_access_key": "very-secret-value",
}


def sources(*items: Mapping[str, object]) -> list[Source]:
    return SOURCES.validate_python(list(items))


def test_secrets_are_encrypted_at_rest(tmp_path: Path) -> None:
    state = StateStore(tmp_path, SecretBox(KEY))
    assert state.put_sources(1, sources(S3)) == "stored"
    raw = (tmp_path / "sources.json").read_text()
    assert "very-secret-value" not in raw
    loaded = state.sources()
    assert loaded is not None
    source = loaded.sources[0]
    assert isinstance(source, S3Source)
    assert source.secret_access_key == "very-secret-value"


def test_generation_rules(tmp_path: Path) -> None:
    state = StateStore(tmp_path, SecretBox(KEY))
    first = sources({"id": "db", "kind": "database"})
    other = sources({"id": "local", "kind": "dir", "path": "/sources/local"})
    assert state.put_sources(5, first) == "stored"
    assert state.put_sources(5, first) == "confirmed"
    assert state.put_sources(5, other) == "stale"
    assert state.put_sources(4, first) == "stale"
    assert state.put_sources(6, other) == "stored"
    current = state.sources()
    assert current is not None and current.generation == 6


def test_key_rotation(tmp_path: Path) -> None:
    StateStore(tmp_path, SecretBox(KEY)).put_sources(1, sources(S3))
    rotated = SecretBox("n" * 40, KEY)
    state = StateStore(tmp_path, rotated)
    assert state.sources() is not None
    assert rotated.used_previous
    state.rewrite_secrets()
    fresh = SecretBox("n" * 40)
    assert StateStore(tmp_path, fresh).sources() is not None
    assert not fresh.used_previous


def test_wrong_key_reads_as_no_sources(tmp_path: Path) -> None:
    StateStore(tmp_path, SecretBox(KEY)).put_sources(1, sources(S3))
    assert StateStore(tmp_path, SecretBox("w" * 40)).sources() is None
    with pytest.raises(ArkError):
        SecretBox("w" * 40).decrypt(SecretBox(KEY).encrypt("x"))


def test_damaged_files_read_as_empty(tmp_path: Path) -> None:
    state = StateStore(tmp_path, SecretBox(KEY))
    (tmp_path / "config.json").write_text("{not json")
    (tmp_path / "sources.json").write_text("[]")
    (tmp_path / "runs.json").write_text('[{"id": 1}]')
    assert state.config() == (BackupConfig(), None)
    assert state.sources() is None
    assert state.runs() == []


def test_runs_are_upserted(tmp_path: Path) -> None:
    state = StateStore(tmp_path, None)
    run = RunRecord(id="a", trigger="manual", started="2026-01-01T00:00:00Z")
    state.save_run(run)
    run.state = "succeeded"
    state.save_run(run)
    assert [item.state for item in state.runs()] == ["succeeded"]
    assert json.loads((tmp_path / "runs.json").read_text())[0]["id"] == "a"


def test_progress_goes_to_the_live_file_and_folds_into_the_history(tmp_path: Path) -> None:
    state = StateStore(tmp_path, None)
    run = RunRecord(id="a", trigger="manual", started="2026-01-01T00:00:00Z")
    state.save_run(run)
    run.state, run.phase = "running", "copying"
    state.save_run(run)
    history = (tmp_path / "runs.json").read_bytes()
    run.progress = Progress(files_done=3, updated="2026-01-01T00:00:02Z")
    state.save_progress(run)
    assert (tmp_path / "runs.json").read_bytes() == history
    progress = state.runs()[0].progress
    assert progress is not None and progress.files_done == 3
    run.phase, run.progress = "pruning", None
    state.save_run(run)
    assert not (tmp_path / "run-live.json").exists()
    assert state.runs()[0].progress is None


def test_a_live_record_from_an_earlier_phase_is_ignored(tmp_path: Path) -> None:
    state = StateStore(tmp_path, None)
    run = RunRecord(id="a", trigger="manual", state="running", phase="copying", started="x")
    stale = run.model_copy(update={"phase": "dumping"})
    state.save_run(run)
    state.save_progress(stale)
    assert state.runs()[0].phase == "copying"
    state.save_run(run.model_copy(update={"state": "succeeded", "phase": None}))
    state.save_progress(run)
    assert state.runs()[0].state == "succeeded"


def test_lock_excludes_a_second_holder(tmp_path: Path) -> None:
    first = RunLock(tmp_path / "run.lock")
    second = RunLock(tmp_path / "run.lock")
    assert first.acquire()
    assert not second.acquire(timeout=0.2)
    assert not first.is_free()
    first.release()
    assert second.acquire()
    second.release()


def _append_ids(root: Path, name: str, count: int) -> None:
    state = StateStore(root, SecretBox(KEY))
    for number in range(count):
        item = f"{name}-{number}"

        def append(current: SourcesState, item: str = item) -> None:
            current.accept_shrink.append(item)

        state.update_sources(append)


def test_two_processes_never_lose_a_source_update(tmp_path: Path) -> None:
    import multiprocessing
    import time

    state = StateStore(tmp_path, SecretBox(KEY))
    state.put_sources(1, sources({"id": "db", "kind": "database"}))
    context = multiprocessing.get_context("fork")

    held = RunLock(tmp_path / "sources.lock")
    assert held.acquire()
    waiting = context.Process(target=_append_ids, args=(tmp_path, "waiting", 1))
    waiting.start()
    time.sleep(0.3)
    assert waiting.is_alive()
    loaded = state.sources()
    assert loaded is not None and loaded.accept_shrink == []
    held.release()
    waiting.join(10)
    assert waiting.exitcode == 0

    workers = [
        context.Process(target=_append_ids, args=(tmp_path, name, 25)) for name in ("a", "b")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
        assert worker.exitcode == 0
    loaded = state.sources()
    assert loaded is not None
    expected = {"waiting-0"} | {f"{name}-{n}" for name in ("a", "b") for n in range(25)}
    assert set(loaded.accept_shrink) == expected
    assert len(loaded.accept_shrink) == len(expected)


def test_a_probe_does_not_make_an_acquisition_fail(tmp_path: Path) -> None:
    import fcntl
    import os
    import threading

    lock = RunLock(tmp_path / "run.lock")
    assert lock.is_free()
    # Hold a probe's shared lock for a moment while the real lock is taken.
    fd = os.open(lock.path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    threading.Timer(0.05, os.close, (fd,)).start()
    assert lock.acquire()
    assert not RunLock(lock.path).is_free()
    lock.release()
    assert lock.is_free()


def test_a_source_list_the_key_cannot_decrypt_fails_a_strict_read(tmp_path: Path) -> None:
    assert StateStore(tmp_path, SecretBox(KEY)).put_sources(1, sources(S3)) == "stored"
    rotated = StateStore(tmp_path, SecretBox("n" * 40))
    assert rotated.sources() is None
    with pytest.raises(ArkError) as caught:
        rotated.sources(strict=True)
    assert caught.value.code == "state_key"
    assert "very-secret-value" not in caught.value.message


def test_a_strict_read_of_a_missing_source_list_is_none(tmp_path: Path) -> None:
    assert StateStore(tmp_path, SecretBox(KEY)).sources(strict=True) is None
