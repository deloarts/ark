"""Helpers for child processes and streams: the environment a child may see, the chunk size,
hashing a stream, the time limits of the long-running children, the rclone launcher and the
locked temporary folders a sweep can tell apart from those of a running process.

Every child gets an environment built from an allowlist, so the API token, the state key, the
cloud key and the restore credentials never reach a tool that does not need them. Postgres
clients additionally see the libpq `PG*` variables; rclone sees only the `RCLONE_*` variables
its caller sets.
"""

import contextlib
import fcntl
import hashlib
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from typing import Any
from typing import Protocol

from ark.errors import ArkError

CHUNK = 1024 * 1024
RCLONE = "rclone"
# rclone gives up on a connection that does not open within 30 seconds and on a transfer that
# moves no data for 5 minutes, so a stalled bucket cannot hold a run forever.
RCLONE_TIMEOUTS = ("--contimeout", "30s", "--timeout", "5m")

_KEEP = frozenset(
    {"PATH", "HOME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "USER", "LOGNAME"}
    | {"SSL_CERT_FILE", "SSL_CERT_DIR"}
)
_PROXIES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"}
    | {"http_proxy", "https_proxy", "no_proxy", "all_proxy"}
)


@dataclass(frozen=True)
class Limits:
    """How long the long-running children may take. A run uses the defaults; tests pass
    short ones.

    `dump_stall` is how long pg_dump may send no data before it is killed, `lock_wait` how
    long pg_dump waits for a table lock, and a pg_restore may run for `restore_base` plus
    `restore_per_gib` for every GiB of the database.
    """

    dump_stall: float = 30 * 60
    lock_wait: float = 10 * 60
    restore_base: float = 60 * 60
    restore_per_gib: float = 30 * 60

    def restore_timeout(self, database_bytes: int) -> float:
        return self.restore_base + self.restore_per_gib * max(database_bytes, 0) / 2**30


LIMITS = Limits()


def child_env(
    extra: Mapping[str, str] | None = None,
    postgres: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The environment for a child: the locale, the time zone, the search path, the temporary
    folder, the CA bundle and the proxy settings of Ark's own environment, with the libpq
    variables for a Postgres client, and then `extra`."""
    source = os.environ if environ is None else environ
    env = {
        key: value
        for key, value in source.items()
        if key in _KEEP
        or key in _PROXIES
        or key.startswith("LC_")
        or (postgres and key.startswith("PG"))
    }
    if extra:
        env.update(extra)
    return env


def private_dir(path: Path) -> Path:
    """Creates a folder only its owner can enter, or narrows an existing one to that, for
    temporary files such as the plaintext dump of a restore test."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


@contextlib.contextmanager
def locked_tmp_dir(base: Path, prefix: str) -> Iterator[Path]:
    """A new folder below base, named prefix plus a random part, that only its owner can
    enter. This process holds a lock on it while it exists and removes it afterwards, so
    sweep_tmp_dirs can remove the folders a killed process left behind."""
    directory = base / f"{prefix}{uuid.uuid4().hex[:12]}"
    directory.mkdir(mode=0o700)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        os.close(fd)


def sweep_tmp_dirs(base: Path, prefix: str) -> list[str]:
    """Removes the folders below base named with prefix whose lock no process holds, and
    returns their names. A folder still in use is left alone."""
    try:
        candidates = [path for path in base.iterdir() if path.name.startswith(prefix)]
    except FileNotFoundError:
        return []
    removed = []
    for directory in candidates:
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        try:
            shutil.rmtree(directory, ignore_errors=True)
            removed.append(directory.name)
        finally:
            os.close(fd)
    return removed


class Readable(Protocol):
    def read(self, size: int, /) -> bytes: ...


def file_chunks(handle: Readable) -> Iterator[bytes]:
    while chunk := handle.read(CHUNK):
        yield chunk


def written(chunks: Iterable[bytes], out: IO[bytes]) -> Iterator[bytes]:
    """Writes every chunk to out as it passes, so a stream can be stored and hashed at once."""
    for chunk in chunks:
        out.write(chunk)
        yield chunk


def sha256_stream(chunks: Iterable[bytes]) -> tuple[str, int]:
    """The SHA-256 and the length of a stream of chunks."""
    digest = hashlib.sha256()
    size = 0
    for chunk in chunks:
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def sha256_file(path: Path) -> tuple[str, int]:
    with path.open("rb") as handle:
        return sha256_stream(file_chunks(handle))


def rclone_command(args: list[str]) -> list[str]:
    return [RCLONE, "-q", *RCLONE_TIMEOUTS, *args]


def run_rclone(
    args: list[str], env: dict[str, str], timeout: float, stdin: bytes | None = None
) -> "subprocess.CompletedProcess[bytes]":
    """Runs rclone to the end. A missing binary is `rclone_missing`; a timeout is raised as
    `subprocess.TimeoutExpired` for the caller to describe."""
    try:
        return subprocess.run(
            rclone_command(args),
            input=stdin,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ArkError("rclone_missing", "The rclone tool is not installed.") from exc


def start_rclone(args: list[str], env: dict[str, str], **kwargs: Any) -> "subprocess.Popen[bytes]":
    try:
        return subprocess.Popen(rclone_command(args), env=env, **kwargs)
    except FileNotFoundError as exc:
        raise ArkError("rclone_missing", "The rclone tool is not installed.") from exc


def stop(proc: "subprocess.Popen[bytes]") -> int:
    """Kills a child and reaps it; returns its exit code, never 0."""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        if proc.stdin is not None:
            proc.stdin.close()
    proc.wait()
    return proc.returncode or 1


def finish_reading(proc: "subprocess.Popen[bytes]", stream: IO[bytes]) -> bool:
    """Called after a consumer returned from a child's output: True when the output was at its
    end. Otherwise the consumer stopped early, and the child is killed instead of buffering the
    rest of its output in memory."""
    if stream.read(1):
        stop(proc)
        return False
    return True


def last_line(stderr: bytes, fallback: str, length: int = 200) -> str:
    lines = stderr.decode(errors="replace").strip().splitlines()
    return lines[-1][:length] if lines else fallback
