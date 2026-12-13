"""Database steps of a restore: load beside the live database, then swap atomically.

The dump goes into `<db>_restore` while the app keeps running on `<db>`. Only after the row
counts match is the new database closed to connections, `<db>` closed and its sessions
terminated, and both renames run in one transaction together with a marker comment, so there
is never a moment without a database under the app's name. `ALLOW_CONNECTIONS false` is used
because it is the only switch that also keeps out a superuser, which is how some apps connect.
"""

import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any
from typing import Protocol

import psycopg
from psycopg import sql

from ark.crypto.age import open_plain
from ark.errors import ArkError
from ark.postgres.client import compare_counts
from ark.postgres.client import count_rows
from ark.postgres.client import restore_dump
from ark.proc import LIMITS
from ark.store.layout import Backup

log = logging.getLogger(__name__)

SWAP_ATTEMPTS = 5
TERMINATE_TIMEOUT_MS = 5000
KEPT_MARK = "ark-kept"
RESTORED_MARK = "ark-restore"
SIDE_MARK = "ark-side"
TAG_LENGTH = 14
# Settings whose value is a list, stored with each element quoted on its own.
LIST_SETTINGS = {
    "search_path",
    "temp_tablespaces",
    "session_preload_libraries",
    "local_preload_libraries",
}
MAX_IDENTIFIER = 63


class OwnerLike(Protocol):
    """What the database steps need from the owner's credentials."""

    user: str

    def connect(self, dbname: str, **kwargs: Any) -> psycopg.Connection[Any]: ...

    def conninfo(self, dbname: str) -> dict[str, str]: ...

    def child_env(self) -> dict[str, str]: ...


def restore_name(db: str) -> str:
    return _fit(db, "_restore")


def kept_name(db: str, tag: str) -> str:
    return _fit(db, f"_before_restore_{tag}")


def _fit(db: str, suffix: str) -> str:
    """Shortens the database name so name and suffix fit Postgres's 63-byte identifiers."""
    room = MAX_IDENTIFIER - len(suffix.encode())
    base = db.encode()[:room].decode(errors="ignore")
    return f"{base}{suffix}"


def _ident(name: str) -> sql.Identifier:
    return sql.Identifier(name)


def exists(conn: psycopg.Connection[Any], name: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None
    )


def allows_connections(conn: psycopg.Connection[Any], name: str) -> bool | None:
    row = conn.execute(
        "SELECT datallowconn FROM pg_database WHERE datname = %s", (name,)
    ).fetchone()
    return None if row is None else bool(row[0])


def comment_of(conn: psycopg.Connection[Any], name: str) -> str | None:
    row = conn.execute(
        "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s",
        (name,),
    ).fetchone()
    return None if row is None else row[0]


def set_connections(conn: psycopg.Connection[Any], name: str, allow: bool) -> None:
    conn.execute(
        sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS {}").format(
            _ident(name), sql.SQL("true" if allow else "false")
        )
    )


def terminate(conn: psycopg.Connection[Any], name: str) -> int:
    """Ends every client session on the database and returns how many ended. Background
    workers such as autovacuum are left alone; a rename or drop ends them by itself."""
    rows = conn.execute(
        "SELECT pid, usename FROM pg_stat_activity WHERE datname = %s"
        " AND pid <> pg_backend_pid() AND backend_type = 'client backend'",
        (name,),
    ).fetchall()
    ended = 0
    refused: set[str] = set()
    for pid, user in rows:
        try:
            row = conn.execute(
                "SELECT pg_terminate_backend(%s, %s)", (pid, TERMINATE_TIMEOUT_MS)
            ).fetchone()
        except psycopg.errors.InsufficientPrivilege:
            refused.add(str(user or "an unknown role"))
            continue
        ended += 1 if row and row[0] else 0
    if refused:
        raise ArkError(
            "database_in_use",
            f"Sessions of {', '.join(sorted(refused))} on {name} cannot be ended by the restore's"
            " role; stop those clients, or give a superuser as RESTORE_PGUSER.",
        )
    return ended


def drop(conn: psycopg.Connection[Any], name: str) -> None:
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(_ident(name)))


def database_size(conn: psycopg.Connection[Any], name: str) -> int | None:
    row = conn.execute(
        "SELECT pg_database_size(datname) FROM pg_database WHERE datname = %s", (name,)
    ).fetchone()
    return None if row is None else int(row[0])


def drop_side(conn: psycopg.Connection[Any], side: str) -> bool:
    """Drops a side database Ark created, recognised by its marker. Refuses to touch a
    database of that name that Ark did not create."""
    if not exists(conn, side):
        return False
    comment = comment_of(conn, side) or ""
    if not comment.startswith(f"{SIDE_MARK} "):
        raise ArkError(
            "restore_failed",
            f"A database {side} exists that Ark did not create; rename or drop it first.",
        )
    drop(conn, side)
    return True


@dataclass
class LiveSettings:
    """What the restored database takes over from the database it replaces."""

    owner: str
    encoding: str
    collate: str
    ctype: str
    provider: str
    locale: str | None
    icu_rules: str | None
    acl: list[tuple[str | None, str, bool]] | None
    config: list[str] = field(default_factory=list)
    role_configs: int = 0


def live_settings(conn: psycopg.Connection[Any], db: str) -> LiveSettings | None:
    row = conn.execute(
        "SELECT pg_get_userbyid(datdba), pg_encoding_to_char(encoding), datcollate, datctype,"
        " datlocprovider::text, datlocale, daticurules, datacl IS NULL"
        " FROM pg_database WHERE datname = %s",
        (db,),
    ).fetchone()
    if row is None:
        return None
    acl = None
    if not row[7]:
        acl = [
            (grantee, str(privilege), bool(grantable))
            for grantee, privilege, grantable in conn.execute(
                "SELECT CASE WHEN a.grantee = 0 THEN NULL ELSE pg_get_userbyid(a.grantee) END,"
                " a.privilege_type, a.is_grantable"
                " FROM pg_database d, aclexplode(d.datacl) a WHERE d.datname = %s",
                (db,),
            ).fetchall()
        ]
    settings = conn.execute(
        "SELECT s.setrole, s.setconfig FROM pg_db_role_setting s"
        " JOIN pg_database d ON d.oid = s.setdatabase WHERE d.datname = %s",
        (db,),
    ).fetchall()
    config = [item for role, items in settings if role == 0 for item in (items or [])]
    role_configs = sum(1 for role, _ in settings if role != 0)
    return LiveSettings(
        owner=str(row[0]),
        encoding=str(row[1]),
        collate=str(row[2]),
        ctype=str(row[3]),
        provider=str(row[4]),
        locale=row[5],
        icu_rules=row[6],
        acl=acl,
        config=config,
        role_configs=role_configs,
    )


def _list_elements(value: str) -> list[str]:
    """Splits a stored list setting such as `"$user", public` into its elements."""
    elements: list[str] = []
    current, quoted, i = "", False, 0
    while i < len(value):
        char = value[i]
        if quoted:
            if char == '"' and value[i + 1 : i + 2] == '"':
                current += '"'
                i += 1
            elif char == '"':
                quoted = False
            else:
                current += char
        elif char == '"':
            quoted = True
        elif char == ",":
            elements.append(current.strip())
            current = ""
        else:
            current += char
        i += 1
    elements.append(current.strip())
    return [element for element in elements if element]


def _create_options(live: LiveSettings, user: str) -> list[sql.Composable]:
    """The clauses of CREATE DATABASE that give the side database the encoding, locale and
    owner of the live one."""
    provider = {"b": "builtin", "i": "icu"}.get(live.provider, "libc")
    parts: list[sql.Composable] = [
        sql.SQL("ENCODING {} LOCALE_PROVIDER {} LC_COLLATE {} LC_CTYPE {}").format(
            sql.Literal(live.encoding),
            sql.SQL(provider),
            sql.Literal(live.collate),
            sql.Literal(live.ctype),
        )
    ]
    if provider == "builtin" and live.locale:
        parts.append(sql.SQL("BUILTIN_LOCALE {}").format(sql.Literal(live.locale)))
    if provider == "icu" and live.locale:
        parts.append(sql.SQL("ICU_LOCALE {}").format(sql.Literal(live.locale)))
    if provider == "icu" and live.icu_rules:
        parts.append(sql.SQL("ICU_RULES {}").format(sql.Literal(live.icu_rules)))
    if live.owner != user:
        parts.append(sql.SQL("OWNER {}").format(_ident(live.owner)))
    return parts


def _copy_config(
    conn: psycopg.Connection[Any], side: str, live: LiveSettings, out: Callable[[str], None]
) -> None:
    """Carries the live database's own settings over to the side database. A setting the
    server refuses is noted and skipped."""
    for item in live.config:
        name, _, value = item.partition("=")
        values: sql.Composable
        if name in LIST_SETTINGS:
            values = sql.SQL(", ").join(sql.Literal(v) for v in _list_elements(value))
        else:
            values = sql.Literal(value)
        try:
            conn.execute(
                sql.SQL("ALTER DATABASE {} SET {} = {}").format(_ident(side), _ident(name), values)
            )
        except psycopg.Error:
            out(f"Note: the database setting {name} could not be carried over.")
    if live.role_configs:
        out(f"Note: {live.role_configs} per-role settings of the database are not carried over.")


def _copy_acl(conn: psycopg.Connection[Any], side: str, live: LiveSettings) -> None:
    """Gives the side database the privileges of the live one, when those were read."""
    if live.acl is None:
        return
    conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(_ident(side)))
    for grantee, privilege, grantable in live.acl:
        conn.execute(
            sql.SQL("GRANT {} ON DATABASE {} TO {}{}").format(
                sql.SQL(privilege),
                _ident(side),
                sql.SQL("PUBLIC") if grantee is None else _ident(grantee),
                sql.SQL(" WITH GRANT OPTION" if grantable else ""),
            )
        )


def _create_side(
    conn: psycopg.Connection[Any],
    side: str,
    marker: str,
    live: LiveSettings | None,
    user: str,
    out: Callable[[str], None],
) -> None:
    parts: list[sql.Composable] = [
        sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(_ident(side))
    ]
    if live is not None:
        parts.extend(_create_options(live, user))
    conn.execute(sql.SQL(" ").join(parts))
    conn.execute(
        sql.SQL("COMMENT ON DATABASE {} IS {}").format(
            _ident(side), sql.Literal(f"{SIDE_MARK} {marker}")
        )
    )
    if live is None:
        return
    _copy_config(conn, side, live, out)
    _copy_acl(conn, side, live)


def load(
    pg_bin: Path,
    owner: OwnerLike,
    backup: Backup,
    identities: list[Path],
    db: str,
    marker: str,
    out: Callable[[str], None],
) -> str:
    """Restores the backup's dump into the side database, created with the owner, encoding,
    locale, settings and privileges of db, checks the row counts, analyzes it and closes it to
    connections. Returns the side database's name; it is dropped on any failure."""
    index = backup.index
    side = restore_name(db)
    with owner.connect("postgres", autocommit=True) as conn:
        drop_side(conn, side)
        live = live_settings(conn, db)
        _create_side(conn, side, marker, live, owner.user, out)
    role = live.owner if live is not None and live.owner != owner.user else None
    try:
        out(f"Restoring the dump into {side}.")
        with open_plain(backup.directory / index.dump.name, identities) as source:
            restore_dump(
                pg_bin,
                source,
                owner.conninfo(side),
                owner.child_env(),
                role,
                timeout=LIMITS.restore_timeout(index.database_bytes),
            )
        with owner.connect(side, autocommit=True) as conn:
            differences = compare_counts(index.row_counts, count_rows(conn))
            if differences:
                raise ArkError("restore_failed", f"Row counts differ: {'; '.join(differences[:5])}")
            conn.execute("ANALYZE")
        with owner.connect("postgres", autocommit=True) as conn:
            set_connections(conn, side, False)
            terminate(conn, side)
    except BaseException:
        with contextlib.suppress(Exception), owner.connect("postgres", autocommit=True) as conn:
            drop(conn, side)
        raise
    return side


def _reopen(owner: OwnerLike, conn: psycopg.Connection[Any], db: str) -> None:
    """Opens db again after a failed swap, on a new connection when the old one broke."""
    try:
        set_connections(conn, db, True)
        return
    except Exception:
        log.warning("Reopening %s on the swap's connection failed; trying a new one.", db)
    try:
        with owner.connect("postgres", autocommit=True) as fresh:
            set_connections(fresh, db, True)
    except Exception:
        log.exception("%s could not be reopened after a failed swap.", db)


def swap(
    owner: OwnerLike,
    db: str,
    side: str,
    kept: str,
    marker: str,
    out: Callable[[str], None],
) -> bool:
    """Puts the closed side database in place of db in one transaction and returns whether a
    previous database was kept. Both databases stay closed; the caller opens them. On any
    failure before the transaction commits, db gets back the connection setting it had, and
    the side database is left for the caller to drop."""
    with owner.connect("postgres", autocommit=True) as conn:
        if exists(conn, kept):
            raise ArkError("restore_failed", f"A database {kept} exists already.")
        was_open = allows_connections(conn, db)
        had_db = was_open is not None
        committed = False
        try:
            if had_db:
                set_connections(conn, db, False)
            last: Exception | None = None
            for attempt in range(SWAP_ATTEMPTS):
                if had_db:
                    ended = terminate(conn, db)
                    if ended:
                        out(f"Ended {ended} sessions on {db}.")
                try:
                    with conn.transaction():
                        if had_db:
                            conn.execute(
                                sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                                    _ident(db), _ident(kept)
                                )
                            )
                            conn.execute(
                                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                                    _ident(kept), sql.Literal(f"{KEPT_MARK} {marker}")
                                )
                            )
                        conn.execute(
                            sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                                _ident(side), _ident(db)
                            )
                        )
                        conn.execute(
                            sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                                _ident(db), sql.Literal(f"{RESTORED_MARK} {marker}")
                            )
                        )
                    committed = True
                    return had_db
                except psycopg.errors.ObjectInUse as exc:
                    last = exc
                    time.sleep(1 + attempt)
            prepared = conn.execute(
                "SELECT gid FROM pg_prepared_xacts WHERE database = %s", (db,)
            ).fetchall()
            detail = (
                f" Prepared transactions hold it: {', '.join(row[0] for row in prepared)}."
                if prepared
                else ""
            )
            raise ArkError(
                "database_in_use",
                f"{db} could not be swapped because sessions kept returning.{detail}",
            ) from last
        finally:
            if not committed and was_open:
                _reopen(owner, conn, db)


def kept_prefix(db: str) -> str:
    return kept_name(db, "0" * TAG_LENGTH)[:-TAG_LENGTH]


def drop_older_kept(owner: OwnerLike, db: str, keep: str, out: Callable[[str], None]) -> None:
    """Drops the databases earlier restores of db kept, recognised by their name and Ark's
    marker, except keep. Databases of other apps in the same cluster are never touched."""
    prefix = kept_prefix(db)
    with owner.connect("postgres", autocommit=True) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE left(datname, %s) = %s"
            " AND length(datname) = %s AND datname <> %s"
            " AND shobj_description(oid, 'pg_database') LIKE %s",
            (len(prefix), prefix, len(prefix) + TAG_LENGTH, keep, f"{KEPT_MARK} %"),
        ).fetchall()
        for (name,) in rows:
            out(f"Dropping {name}, kept by an earlier restore.")
            drop(conn, name)
