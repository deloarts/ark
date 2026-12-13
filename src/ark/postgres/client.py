"""Postgres access: the version check, the snapshot dump with row counts, and counting.

Connection settings come from the libpq environment (PGHOST, PGPORT, PGDATABASE, PGUSER,
PGPASSWORD), which the pg_dump child receives, so no password is ever on a command line.
"""

import contextlib
import os
import selectors
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from typing import Any

import psycopg
from psycopg import sql

from ark.errors import ArkError
from ark.errors import brief
from ark.proc import CHUNK
from ark.proc import LIMITS
from ark.proc import Limits
from ark.proc import child_env
from ark.proc import last_line
from ark.proc import stop

SUPPORTED_MAJOR = 18

TABLES = """
SELECT n.nspname, c.relname
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_toast%%'
  AND n.nspname NOT LIKE 'pg_temp%%'
ORDER BY 1, 2
"""


@dataclass(frozen=True)
class ServerInfo:
    version_num: int
    version: str

    @property
    def major(self) -> int:
        return self.version_num // 10000


def connect(conninfo: str = "", **kwargs: Any) -> psycopg.Connection[Any]:
    try:
        return psycopg.connect(conninfo, application_name="ark", connect_timeout=15, **kwargs)
    except psycopg.Error as exc:
        raise ArkError(
            "database_unreachable", f"The database cannot be reached: {brief(exc)}"
        ) from exc


def server_info(conn: psycopg.Connection[Any]) -> ServerInfo:
    row = conn.execute("SELECT current_setting('server_version_num')::int, version()").fetchone()
    assert row is not None
    number = int(row[0])
    return ServerInfo(number, f"{number // 10000}.{number % 10000}")


def require_supported(info: ServerInfo) -> None:
    if info.major != SUPPORTED_MAJOR:
        raise ArkError(
            "postgres_unsupported",
            f"The database runs Postgres {info.major}; Ark backs up Postgres {SUPPORTED_MAJOR}.",
        )


def count_rows(conn: psycopg.Connection[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for schema, table in conn.execute(TABLES).fetchall():
        query = sql.SQL("SELECT count(*) FROM {}.{}").format(
            sql.Identifier(schema), sql.Identifier(table)
        )
        row = conn.execute(query).fetchone()
        counts[f"{schema}.{table}"] = int(row[0]) if row else 0
    return counts


@dataclass
class SnapshotDump:
    info: ServerInfo
    database: str
    database_bytes: int
    row_counts: dict[str, int]


@contextlib.contextmanager
def snapshot_dump(
    pg_bin: Path, limits: Limits = LIMITS
) -> Iterator[tuple[SnapshotDump, Iterator[bytes]]]:
    """Exports a snapshot, streams pg_dump of it, and counts rows in the same snapshot.

    The caller consumes the chunk iterator (writing the dump) inside the context; the row
    counts are filled in once the stream ended, still inside the snapshot's transaction.
    pg_dump waits at most `limits.lock_wait` for a table lock and is killed when it sends no
    data for `limits.dump_stall`, so a blocked dump fails the run instead of holding it.
    """
    # The snapshot's transaction stays idle while pg_dump reads it, so a database or role
    # default for these timeouts must not end it halfway.
    conn = connect(options="-c idle_in_transaction_session_timeout=0 -c statement_timeout=0")
    try:
        info = server_info(conn)
        require_supported(info)
        conn.rollback()
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        row = conn.execute(
            "SELECT pg_export_snapshot(), current_database(), pg_database_size(current_database())"
        ).fetchone()
        assert row is not None
        snapshot, database, size = str(row[0]), str(row[1]), int(row[2])
        result = SnapshotDump(info, database, size, {})
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(
                [
                    str(pg_bin / "pg_dump"),
                    "-Fc",
                    "--no-owner",
                    "--no-acl",
                    f"--snapshot={snapshot}",
                    f"--lock-wait-timeout={int(limits.lock_wait * 1000)}",
                    "--dbname",
                    database,
                ],
                stdout=subprocess.PIPE,
                stderr=errors,
                env=child_env(postgres=True),
            )
            assert proc.stdout is not None
            stdout = proc.stdout

            def chunks() -> Iterator[bytes]:
                yield from _read_with_stall_limit(proc, stdout, limits.dump_stall)
                if proc.wait() != 0:
                    errors.seek(0)
                    detail = _error_line(errors.read(64 * 1024))
                    raise ArkError("dump_failed", f"pg_dump failed: {detail}")
                result.row_counts.update(count_rows(conn))

            try:
                yield result, chunks()
            finally:
                if proc.poll() is None:
                    stop(proc)
                stdout.close()
        conn.rollback()
    except psycopg.Error as exc:
        raise ArkError("dump_failed", f"The dump failed: {brief(exc)}") from exc
    finally:
        conn.close()


def _read_with_stall_limit(
    proc: "subprocess.Popen[bytes]", stdout: IO[bytes], stall: float
) -> Iterator[bytes]:
    """Yields pg_dump's output as it arrives, waiting at most `stall` seconds for each piece.
    The descriptor is read directly, never through the buffered reader, so the selector sees
    every byte that is still to come."""
    fd = stdout.fileno()
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            if not selector.select(stall):
                stop(proc)
                raise ArkError(
                    "dump_failed",
                    f"pg_dump sent no data for {_minutes(stall)}; it was stopped.",
                )
            chunk = os.read(fd, CHUNK)
            if not chunk:
                return
            yield chunk


def _error_line(stderr: bytes) -> str:
    """The last line of pg_dump's output that states an error, since the lines after it only
    repeat the query that failed."""
    lines = stderr.decode(errors="replace").strip().splitlines()
    errors = [line for line in lines if "error:" in line]
    chosen = errors[-1] if errors else (lines[-1] if lines else "error")
    return chosen[:200]


def _minutes(seconds: float) -> str:
    if seconds >= 60:
        return f"{seconds / 60:g} minutes"
    return f"{seconds:g} seconds"


def restore_dump(
    pg_bin: Path,
    source: IO[bytes],
    conninfo: dict[str, str],
    env: dict[str, str],
    role: str | None = None,
    timeout: float | None = None,
) -> None:
    """Feeds a custom-format dump to pg_restore, stopping at the first error. With a role,
    pg_restore creates every object as that role, so the objects belong to it. With a
    timeout, pg_restore is killed when it has not finished by then; its single transaction
    then leaves nothing behind."""
    args = [
        str(pg_bin / "pg_restore"),
        "--no-owner",
        "--no-acl",
        "--exit-on-error",
        "--single-transaction",
    ]
    if role:
        args.append(f"--role={role}")
    for flag, key in (("-h", "host"), ("-p", "port"), ("-U", "user"), ("-d", "dbname")):
        if conninfo.get(key):
            args += [flag, conninfo[key]]
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stderr=errors, env=env)
        assert proc.stdin is not None
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

        watchdog = threading.Timer(timeout, expire) if timeout is not None else None
        if watchdog is not None:
            watchdog.daemon = True
            watchdog.start()
        try:
            while chunk := source.read(CHUNK):
                proc.stdin.write(chunk)
        except BrokenPipeError:
            pass
        except BaseException:
            stop(proc)
            raise
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()
            code = proc.wait()
            if watchdog is not None:
                watchdog.cancel()
        if expired.is_set():
            assert timeout is not None
            raise ArkError(
                "restore_failed", f"pg_restore did not finish within {_minutes(timeout)}."
            )
        if code != 0:
            errors.seek(0)
            detail = last_line(errors.read(64 * 1024), "error", 300)
            raise ArkError("restore_failed", f"pg_restore failed: {detail}")


def compare_counts(expected: dict[str, int], actual: dict[str, int]) -> list[str]:
    """Lists every difference between two sets of row counts, empty when they match."""
    return [
        f"{table}: expected {expected.get(table)}, got {actual.get(table)}"
        for table in sorted(set(expected) | set(actual))
        if expected.get(table) != actual.get(table)
    ]
