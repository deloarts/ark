"""A throwaway Postgres 18 cluster in /state/tmp for restore tests.

It listens on a Unix socket only, trusts its single local user and is removed in every outcome.
While it exists, its process holds a lock on its folder, so a run that sweeps /state/tmp after
a crash removes only clusters whose process is gone.
"""

import contextlib
import fcntl
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg

from ark.errors import ArkError
from ark.proc import child_env

log = logging.getLogger(__name__)
USER = "ark"
PORT = "5432"
PREFIX = "cluster-"
# The file in a cluster's folder that names a socket folder outside it, for the sweep.
SOCKET_NOTE = "socket-folder"
# How long initdb or pg_ctl may take before the cluster counts as failed.
COMMAND_TIMEOUT = 600


class Cluster:
    def __init__(self, pg_bin: Path, base: Path) -> None:
        self.pg_bin = pg_bin
        self.directory = base / f"{PREFIX}{uuid.uuid4().hex[:12]}"
        self.data = self.directory / "data"
        self.socket = self.directory / "s"
        # A Unix socket path may not exceed about 100 bytes; a deep state folder falls back to
        # a short private folder in the system's temp directory.
        if len(str(self.socket)) > 80:
            self.socket = Path(tempfile.mkdtemp(prefix="ark-s-")) / "s"
        self._lock: int | None = None

    def _run(self, args: list[str]) -> None:
        name = Path(args[0]).name
        try:
            result = subprocess.run(
                args, capture_output=True, env=child_env(), timeout=COMMAND_TIMEOUT, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise ArkError(
                "restore_test_failed", f"{name} did not finish within {COMMAND_TIMEOUT} seconds."
            ) from exc
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip().splitlines()
            raise ArkError(
                "restore_test_failed",
                f"{name} failed: {detail[-1][:200] if detail else 'error'}",
            )

    def start(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True)
        self._lock = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        self.socket.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.socket.is_relative_to(self.directory):
            (self.directory / SOCKET_NOTE).write_text(str(self.socket.parent))
        self._run(
            [
                str(self.pg_bin / "initdb"),
                "-D",
                str(self.data),
                "-U",
                USER,
                "-A",
                "trust",
                "-E",
                "UTF8",
                "--locale=C.UTF-8",
                "--no-sync",
            ]
        )
        options = (
            f"-k {self.socket} -p {PORT} -c listen_addresses='' -c fsync=off"
            " -c synchronous_commit=off -c full_page_writes=off"
        )
        self._run(
            [
                str(self.pg_bin / "pg_ctl"),
                "-D",
                str(self.data),
                "-o",
                options,
                "-l",
                str(self.directory / "log"),
                "-w",
                "start",
            ]
        )

    def stop(self) -> None:
        if (self.data / "postmaster.pid").exists():
            with contextlib.suppress(ArkError):
                self._run(
                    [str(self.pg_bin / "pg_ctl"), "-D", str(self.data), "-m", "immediate", "stop"]
                )
        shutil.rmtree(self.directory, ignore_errors=True)
        if not self.socket.is_relative_to(self.directory):
            shutil.rmtree(self.socket.parent, ignore_errors=True)
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    def conninfo(self, dbname: str = "postgres") -> dict[str, str]:
        return {"host": str(self.socket), "port": PORT, "user": USER, "dbname": dbname}

    def connect(self, dbname: str = "postgres", **kwargs: Any) -> psycopg.Connection[Any]:
        info = self.conninfo(dbname)
        return psycopg.connect(
            host=info["host"], port=info["port"], user=info["user"], dbname=dbname, **kwargs
        )

    def env(self) -> dict[str, str]:
        """The environment for a client of this cluster: no libpq variable of Ark's own
        database and no secret, so the client reaches only the cluster's socket."""
        return child_env()


def sweep_clusters(base: Path) -> list[str]:
    """Removes the folders of clusters whose process is gone, with the socket folder each
    one names, and returns their names. A cluster still in use holds its folder's lock and
    is left alone. A crashed cluster's postgres stopped with its process group, or exits on
    its own once its data folder is gone."""
    removed: list[str] = []
    try:
        candidates = [path for path in base.iterdir() if path.name.startswith(PREFIX)]
    except FileNotFoundError:
        return removed
    for directory in candidates:
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            with contextlib.suppress(OSError):
                socket_folder = Path((directory / SOCKET_NOTE).read_text().strip())
                if socket_folder.name.startswith("ark-s-"):
                    shutil.rmtree(socket_folder, ignore_errors=True)
            shutil.rmtree(directory, ignore_errors=True)
            removed.append(directory.name)
        finally:
            os.close(fd)
    return removed


@contextlib.contextmanager
def throwaway_cluster(pg_bin: Path, base: Path) -> Iterator[Cluster]:
    cluster = Cluster(pg_bin, base)
    try:
        cluster.start()
        yield cluster
    finally:
        cluster.stop()
