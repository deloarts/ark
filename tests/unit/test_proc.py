"""Child processes with fake binaries: the allowlisted environment, age failing on either side,
consumers that stop early, the pg_restore time limit, the rclone timeouts and the sweep of
/state/tmp. Every test bounds its wait, so a hang fails instead of blocking the suite."""

import fcntl
import io
import os
import stat
import threading
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ark.crypto import age
from ark.errors import ArkError
from ark.models.sources import S3Source
from ark.postgres.client import restore_dump
from ark.postgres.cluster import SOCKET_NOTE
from ark.proc import RCLONE_TIMEOUTS
from ark.proc import Limits
from ark.proc import child_env
from ark.proc import sha256_file
from ark.proc import sha256_stream
from ark.run.engine import Engine
from ark.run.engine import _private_file
from ark.sources.readers import Entry
from ark.sources.readers import RcloneReader
from ark.state.secrets import SecretBox
from ark.state.store import StateStore
from tests.helpers import SECRET_KEY
from tests.helpers import make_settings
from tests.helpers import write

SECRETS = {
    "ARK_TOKEN": "t" * 40,
    "ARK_SECRET_KEY": "s" * 40,
    "ARK_CLOUD_SECRET_ACCESS_KEY": "cloud-secret",
    "RESTORE_PGPASSWORD": "owner-secret",
    "RESTORE_AGE_IDENTITY": "AGE-SECRET-KEY-1",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "RCLONE_CONFIG_X_TYPE": "s3",
}
MIB = 1024 * 1024


def fake(folder: Path, name: str, body: str) -> Path:
    path = folder / name
    write(path, f"#!/bin/sh\n{body}\n".encode())
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder of fake binaries first on PATH, with Ark's secrets in the environment."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PGHOST", "db")
    return folder


def within(seconds: float, work: Callable[[], Any]) -> Any:
    """Runs work in a thread and fails the test when it does not return in time."""
    outcome: dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["value"] = work()
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"did not return within {seconds} seconds"
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def big(count: int = 40) -> Iterator[bytes]:
    for _ in range(count):
        yield b"x" * MIB


def env_keys(path: Path) -> set[str]:
    return {line.split("=", 1)[0] for line in path.read_text().splitlines() if "=" in line}


def test_child_env_keeps_no_secret(bin_dir: Path) -> None:
    env = child_env()
    assert "PATH" in env
    assert not [key for key in env if key.startswith(("ARK_", "RESTORE_", "AWS_", "RCLONE_"))]
    assert "PGHOST" not in env
    assert child_env(postgres=True)["PGHOST"] == "db"
    assert "RESTORE_PGPASSWORD" not in child_env(postgres=True)
    assert child_env({"PGPASSWORD": "p"})["PGPASSWORD"] == "p"


def test_hash_helpers(tmp_path: Path) -> None:
    path = write(tmp_path / "f", b"abc" * 1000)
    assert sha256_file(path) == sha256_stream([b"abc" * 1000])
    assert sha256_stream([]) == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        0,
    )


def test_age_gets_a_clean_environment(bin_dir: Path, tmp_path: Path) -> None:
    seen = tmp_path / "age-env"
    fake(bin_dir, "age", f'env > "{seen}"\nexec cat')
    written = within(20, lambda: age.write_stream([b"data"], tmp_path / "out.age", "age1x"))
    assert written.stored_sha256 == written.sha256
    keys = env_keys(seen)
    assert "PATH" in keys
    assert not keys & set(SECRETS) and "PGHOST" not in keys


def test_age_exiting_early_is_an_encryption_error(bin_dir: Path, tmp_path: Path) -> None:
    fake(bin_dir, "age", 'echo "age: malformed recipient" >&2\nexit 1')
    target = tmp_path / "out.age"
    with pytest.raises(ArkError) as caught:
        within(20, lambda: age.write_stream(big(), target, "age1x"))
    assert caught.value.code == "encryption_failed"
    assert "malformed recipient" in caught.value.message
    assert list(tmp_path.glob("out.age*")) == []


def test_age_failing_at_the_end_is_an_encryption_error(bin_dir: Path, tmp_path: Path) -> None:
    fake(bin_dir, "age", 'cat\necho "age: broken" >&2\nexit 3')
    with pytest.raises(ArkError) as caught:
        within(20, lambda: age.write_stream(big(3), tmp_path / "out.age", "age1x"))
    assert caught.value.code == "encryption_failed"
    assert "broken" in caught.value.message


@pytest.mark.parametrize("recipient", [None, "age1x"])
def test_a_full_disk_is_a_write_error(bin_dir: Path, tmp_path: Path, recipient: str | None) -> None:
    if not Path("/dev/full").exists():
        pytest.skip("no /dev/full")
    fake(bin_dir, "age", "exec cat")
    target = tmp_path / "dump.pgdump"
    # The partial file is a link to /dev/full, so every write fails with ENOSPC.
    (tmp_path / "dump.pgdump.partial").symlink_to("/dev/full")
    with pytest.raises(ArkError) as caught:
        within(20, lambda: age.write_stream(big(), target, recipient))
    assert caught.value.code == "write_failed"
    assert "dump.pgdump" in caught.value.message
    assert not target.exists()


def test_an_error_of_the_input_stops_age(bin_dir: Path, tmp_path: Path) -> None:
    fake(bin_dir, "age", "exec cat")

    def failing() -> Iterator[bytes]:
        yield b"x" * MIB
        raise ArkError("dump_failed", "pg_dump stopped.")

    with pytest.raises(ArkError) as caught:
        within(20, lambda: age.write_stream(failing(), tmp_path / "out.age", "age1x"))
    assert caught.value.code == "dump_failed"
    assert list(tmp_path.glob("out.age*")) == []


def test_open_plain_kills_age_when_the_consumer_stops_early(bin_dir: Path, tmp_path: Path) -> None:
    fake(bin_dir, "age", "exec yes")
    stored = write(tmp_path / "x.age", b"cipher")

    def first_chunk() -> bytes:
        with age.open_plain(stored, [tmp_path / "id"]) as handle:
            return handle.read(1024)

    assert within(20, first_chunk).startswith(b"y\n")


def test_open_plain_reports_a_failing_age(bin_dir: Path, tmp_path: Path) -> None:
    fake(bin_dir, "age", 'echo "age: no identity matched" >&2\nexit 1')
    stored = write(tmp_path / "x.age", b"cipher")

    def read_all() -> bytes:
        with age.open_plain(stored, [tmp_path / "id"]) as handle:
            return handle.read()

    with pytest.raises(ArkError) as caught:
        within(20, read_all)
    assert caught.value.code == "decryption_failed"
    assert "no identity matched" in caught.value.message


def test_pg_restore_is_stopped_at_its_time_limit(bin_dir: Path, tmp_path: Path) -> None:
    pg_bin = tmp_path / "pg"
    fake(pg_bin, "pg_restore", "exec sleep 60")

    def restore() -> None:
        restore_dump(pg_bin, io.BytesIO(b"dump"), {"dbname": "x"}, child_env(), timeout=1)

    with pytest.raises(ArkError) as caught:
        within(20, restore)
    assert caught.value.code == "restore_failed"
    assert "did not finish within 1 seconds" in caught.value.message


def test_restore_time_limit_grows_with_the_database() -> None:
    limits = Limits(restore_base=10, restore_per_gib=5)
    assert limits.restore_timeout(0) == 10
    assert limits.restore_timeout(4 * 2**30) == 30


def s3_reader() -> RcloneReader:
    source = S3Source(
        id="bucket",
        kind="s3",
        endpoint="http://storage:8333",
        bucket="b",
        access_key_id="key-id",
        secret_access_key="source-secret",
    )
    return RcloneReader(source)


def test_rclone_cat_has_timeouts_and_a_clean_environment(
    bin_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ark.sources import readers

    monkeypatch.setattr(readers, "check_endpoint", lambda source: None)
    log = tmp_path / "rclone-args"
    seen = tmp_path / "rclone-env"
    fake(bin_dir, "rclone", f'echo "$@" >> "{log}"\nenv > "{seen}"\nprintf content')
    reader = s3_reader()

    def read() -> bytes:
        with reader.open(Entry("a.txt", 7, ())) as handle:
            return handle.read()

    assert within(20, read) == b"content"
    within(20, reader.check)
    calls = log.read_text().splitlines()
    assert len(calls) == 2
    assert all(" ".join(RCLONE_TIMEOUTS) in call for call in calls)
    assert "cat src:b/a.txt" in calls[0] and "lsjson" in calls[1]
    keys = env_keys(seen)
    assert not keys & set(SECRETS) and "PGHOST" not in keys
    assert "RCLONE_CONFIG_SRC_SECRET_ACCESS_KEY" in keys


def test_rclone_cat_is_killed_when_the_consumer_stops_early(bin_dir: Path) -> None:
    fake(bin_dir, "rclone", "exec yes")
    reader = s3_reader()

    def first_chunk() -> bytes:
        with reader.open(Entry("a.txt", 7, ())) as handle:
            return handle.read(16)

    assert within(20, first_chunk) == b"y\n" * 8


def test_the_plaintext_dump_is_private_and_new(tmp_path: Path) -> None:
    path = tmp_path / "restore-test-x.pgdump"
    with _private_file(path) as handle:
        handle.write(b"plain")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        _private_file(path)


def test_the_sweep_removes_what_a_killed_run_left(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    engine = Engine(settings, StateStore(settings.state_dir, SecretBox(SECRET_KEY)))
    tmp_dir = settings.tmp_dir
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.chmod(0o755)
    dump = write(tmp_dir / "restore-test-0123.pgdump", b"plain rows")
    dead = tmp_dir / "cluster-dead"
    write(dead / "data" / "PG_VERSION", b"18")
    socket_folder = tmp_path / "ark-s-dead"
    socket_folder.mkdir()
    write(dead / SOCKET_NOTE, str(socket_folder).encode())
    live = tmp_dir / "cluster-live"
    write(live / "data" / "PG_VERSION", b"18")
    other = write(tmp_dir / "identity-abc", b"kept")
    fd = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        engine._sweep_tmp()
    finally:
        os.close(fd)
    assert not dump.exists()
    assert not dead.exists() and not socket_folder.exists()
    assert live.is_dir()
    assert other.exists()
    assert stat.S_IMODE(tmp_dir.stat().st_mode) == 0o700


def test_the_sweep_removes_only_cloud_copies_whose_process_is_gone(tmp_path: Path) -> None:
    from ark.proc import locked_tmp_dir
    from ark.proc import sweep_tmp_dirs

    left = tmp_path / "cloud-left"
    left.mkdir()
    (left / "index.json").write_bytes(b"{}")
    with locked_tmp_dir(tmp_path, "cloud-") as busy:
        (busy / "index.json").write_bytes(b"{}")
        assert sweep_tmp_dirs(tmp_path, "cloud-") == ["cloud-left"]
        assert busy.is_dir() and not left.exists()
        assert stat.S_IMODE(busy.stat().st_mode) == 0o700
    assert not busy.exists()
