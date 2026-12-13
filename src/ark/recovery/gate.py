"""What the server does about a restore that left the database closed.

A one-shot restore leaves the restored database closed until the app's entrypoint opens it,
so that the app cannot keep running on what it cached from the old data. Backups cannot read a
closed database, so the server holds them back until then. Once the database accepts
connections again, a restore that was waiting for the app counts as completed.
"""

import os
from collections.abc import Callable
from collections.abc import Mapping
from typing import Any

import psycopg

from ark.recovery.journal import DATABASE_CLOSED
from ark.recovery.journal import Journal
from ark.recovery.journal import RestoreEntry
from ark.timeutil import iso
from ark.timeutil import utcnow


def _params(dbname: str, env: Mapping[str, str]) -> dict[str, Any]:
    params: dict[str, Any] = {"dbname": dbname, "application_name": "ark", "connect_timeout": 10}
    for key, name in (
        ("host", "PGHOST"),
        ("port", "PGPORT"),
        ("user", "PGUSER"),
        ("password", "PGPASSWORD"),
    ):
        if env.get(name):
            params[key] = env[name]
    return params


def database_open(dbname: str, env: Mapping[str, str] | None = None) -> bool | None:
    """Whether the database accepts connections, read from pg_database through the postgres
    database with Ark's own role. None when that cannot be told, for example while Postgres
    restarts; only a definite answer changes anything."""
    source = os.environ if env is None else env
    try:
        with psycopg.connect(**_params("postgres", source)) as conn:
            row = conn.execute(
                "SELECT datallowconn FROM pg_database WHERE datname = %s", (dbname,)
            ).fetchone()
        return None if row is None else bool(row[0])
    except psycopg.Error:
        pass
    try:
        with psycopg.connect(**_params(dbname, source)):
            return True
    except psycopg.Error:
        return None


def settle(journal: Journal, is_open: Callable[[], bool | None]) -> RestoreEntry | None:
    """Returns the restore that keeps the database closed, or None. Once the database is open,
    a restore waiting for the app is marked completed, and one whose files failed is marked
    failed, since the database is in use again without them. The caller holds the run lock.
    A damaged journal or an unknown database state blocks nothing; the status reports them."""
    entry = journal.current_safe()
    if entry is None or entry.state not in DATABASE_CLOSED:
        return None
    state = is_open()
    if state is None:
        return None
    if not state:
        return entry
    now = iso(utcnow()) or ""
    if entry.state == "awaiting_app_start":
        entry.state = "completed"
        entry.finished = now
    elif entry.state == "files_failed":
        entry.state = "failed"
        entry.finished = now
        entry.error = f"{entry.error or 'The files were not restored.'} The database was opened."
    else:
        return None
    entry.updated = now
    journal.save(entry)
    return None


def blocked_message(entry: RestoreEntry) -> str:
    if entry.state == "awaiting_app_start":
        return (
            f"The restore of backup {entry.backup} waits for the app: restart the app so it opens"
            " the database; backups resume then."
        )
    return (
        f"The restore of backup {entry.backup} did not finish and left the database closed;"
        " start the restore again with a new ARK_RESTORE_REQUEST."
    )
