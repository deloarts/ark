"""The restore command: a backup back into the database and its files back to a folder.

The dump goes into a new database <db>_restore first; only when its row counts match the
index are the current database renamed to <db>_before_restore_<time> and the new one into
its place, both in one transaction, so a failed restore leaves the current database
untouched. The owner's credentials come from RESTORE_PGUSER and RESTORE_PGPASSWORD; the
read-only role Ark backs up with cannot write, and stored credentials are never used for
writing.
"""

import contextlib
import json
import os
from collections.abc import Callable
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

import psycopg

from ark.crypto.age import open_plain
from ark.errors import ArkError
from ark.proc import child_env
from ark.proc import sha256_stream
from ark.restore import database
from ark.restore.targets import DirTarget
from ark.restore.targets import Target
from ark.restore.targets import checked_source
from ark.restore.targets import require_safe_paths
from ark.restore.targets import spec_target
from ark.settings import Settings
from ark.state.lock import RunLock
from ark.store.layout import Backup
from ark.store.layout import Layout
from ark.store.layout import Manifest
from ark.store.signed import require_trusted
from ark.timeutil import utcnow


@dataclass
class Owner:
    host: str
    port: str
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Owner":
        env = dict(os.environ) if env is None else env
        user = env.get("RESTORE_PGUSER", "")
        password = env.get("RESTORE_PGPASSWORD", "")
        if not user or not password:
            raise ArkError(
                "owner_required",
                "Give the database owner's credentials as RESTORE_PGUSER and RESTORE_PGPASSWORD"
                " in an env file.",
            )
        return cls(env.get("PGHOST", "localhost"), env.get("PGPORT", "5432"), user, password)

    def connect(self, dbname: str, **kwargs: Any) -> psycopg.Connection[Any]:
        try:
            return psycopg.connect(
                host=self.host,
                port=self.port,
                user=self.user,
                password=self.password,
                dbname=dbname,
                application_name="ark-restore",
                connect_timeout=15,
                **kwargs,
            )
        except psycopg.Error as exc:
            raise ArkError(
                "database_unreachable", f"Cannot connect as the owner: {str(exc).strip()[:200]}"
            ) from exc

    def child_env(self) -> dict[str, str]:
        """The environment for pg_restore: the owner's password and nothing else secret.
        Host, port and user go on its command line from conninfo."""
        return child_env({"PGPASSWORD": self.password})

    def conninfo(self, dbname: str) -> dict[str, str]:
        return {"host": self.host, "port": self.port, "user": self.user, "dbname": dbname}


def describe_backup(backup: Backup) -> str:
    index = backup.index
    kind = f"pre-migration {index.revision}" if index.kind == "pre-migration" else index.trigger
    state = "" if index.ok else ", incomplete sources"
    encrypted = ", encrypted" if index.encrypted else ""
    return (
        f"{index.id}  {kind}  Postgres {index.postgres_version}  "
        f"{index.dump.stored_size} bytes  {index.files} files{encrypted}{state}"
    )


# How many contents are test-decrypted at once before a restore changes anything.
PROBE_WORKERS = 8


def require_decryptable(layout: Layout, names: Iterable[str], identities: list[Path]) -> None:
    """Checks before anything is changed that every encrypted content among names decrypts
    with the identities. A backup can hold contents encrypted to an earlier recipient, or
    encrypted although its dump is not, and a restore must not find that out after the swap.
    Each content is opened and its first bytes decrypted, a few at a time."""
    encrypted = sorted({name for name in names if name.endswith(".age")})
    if not encrypted:
        return
    if not identities:
        raise ArkError(
            "identity_required",
            f"{len(encrypted)} contents of the backup are encrypted; give the age identity as"
            " RESTORE_AGE_IDENTITY or --identity. Nothing was changed.",
        )

    def probe(name: str) -> bool:
        try:
            with open_plain(layout.content_path(name), identities) as handle:
                handle.read(1)
        except ArkError as exc:
            if exc.code == "decryption_failed":
                return False
            raise
        except OSError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        results = list(pool.map(probe, encrypted))
    failed = [name for name, ok in zip(encrypted, results, strict=True) if not ok]
    if failed:
        raise ArkError(
            "decryption_failed",
            f"{len(failed)} contents of the backup cannot be decrypted with the given identities"
            f" (first: {failed[0]}); give the identity of the recipient they were encrypted to."
            " Nothing was changed.",
        )


def read_manifest(backup: Backup, identities: list[Path]) -> Manifest | None:
    item = backup.index.manifest
    if item is None:
        return None
    with open_plain(backup.directory / item.name, identities) as handle:
        data = handle.read()
    if sha256_stream([data])[0] != item.sha256:
        raise ArkError("restore_failed", "The manifest does not match its index.")
    return Manifest.model_validate(json.loads(data))


class Restore:
    def __init__(
        self,
        settings: Settings,
        layout: Layout,
        identities: list[Path],
        out: Callable[[str], None] = print,
        ask: Callable[[str], str] = input,
    ) -> None:
        self.settings = settings
        self.layout = layout
        self.identities = identities
        self.out = out
        self.ask = ask

    def list(self) -> None:
        backups = self.layout.backups()
        if not backups:
            self.out("No complete backups.")
        for backup in reversed(backups):
            self.out(describe_backup(backup))

    def run(
        self,
        backup_id: str,
        files_to: Path | None,
        targets: dict[str, str],
        yes: bool,
        database: bool = True,
        lock_path: Path | None = None,
    ) -> None:
        backup = self.layout.find(backup_id)
        if backup is None:
            raise ArkError("not_found", f"No complete backup {backup_id}.")
        require_trusted(backup, self.settings.trusted_signing_keys)
        owner = Owner.from_env() if database else None
        lock = RunLock(lock_path) if lock_path is not None else None
        if lock is not None and not lock.acquire():
            raise ArkError("run_in_progress", "A run holds the lock; stop Ark first.")
        try:
            self._run(backup, owner, files_to, targets, yes)
        finally:
            if lock is not None:
                lock.release()

    def _run(
        self,
        backup: Backup,
        owner: Owner | None,
        files_to: Path | None,
        targets: dict[str, str],
        yes: bool,
    ) -> None:
        index = backup.index
        db = self.settings.pg_database
        if owner is not None:
            self._refuse_sessions(owner, db)
        manifest = read_manifest(backup, self.identities)
        destinations = self._destinations(manifest, files_to, targets)
        if manifest is not None:
            self._check_files(backup, manifest, destinations)
        self.out(f"Backup {index.id} ({index.trigger}), Postgres {index.postgres_version}.")
        if owner is not None:
            self.out(
                f"Database: restore into {db}_restore, check the row counts, then rename {db} to"
                f" {db}_before_restore_<time> and {db}_restore to {db}."
            )
        if manifest is not None:
            for source in manifest.sources:
                count = sum(1 for item in manifest.files if item.source == source["id"])
                where = destinations.get(source["id"])
                described = json.dumps({k: v for k, v in source.items() if k != "id"})
                self.out(
                    f"Source {source['id']} {described}: {count} files"
                    f" -> {where.description if where else 'not restored'}"
                )
        if not yes and self.ask("Type yes to restore: ").strip().lower() != "yes":
            raise ArkError("aborted", "Nothing was changed.")
        if owner is not None:
            self._restore_database(backup, owner, db)
        if manifest is not None:
            self._restore_files(backup, manifest, destinations)
        self.out("Restore finished.")

    def _check_files(
        self, backup: Backup, manifest: Manifest, destinations: dict[str, Target]
    ) -> None:
        """Refuses, before the confirmation and the database step, a backup whose files to
        restore have an unsafe path, a content the index lacks or one that cannot be
        decrypted, since any of them would otherwise stop the restore after the swap."""
        restored = [item for item in manifest.files if item.source in destinations]
        require_safe_paths(item.path for item in restored)
        contents = backup.index.contents
        lacking = [item.path for item in restored if item.sha256 not in contents]
        if lacking:
            raise ArkError(
                "restore_failed",
                f"The index lacks the content of {len(lacking)} files, first {lacking[0]!r}."
                " Nothing was changed.",
            )
        require_decryptable(
            self.layout, (contents[item.sha256].name for item in restored), self.identities
        )

    def _refuse_sessions(self, owner: Owner, db: str) -> None:
        with owner.connect("postgres") as conn:
            row = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = %s"
                " AND pid <> pg_backend_pid()",
                (db,),
            ).fetchone()
        if row and int(row[0]) > 0:
            raise ArkError(
                "database_in_use",
                f"{int(row[0])} other sessions use {db}; stop the app and Ark first.",
            )

    def _destinations(
        self, manifest: Manifest | None, files_to: Path | None, targets: dict[str, str]
    ) -> dict[str, Target]:
        destinations: dict[str, Target] = {}
        if manifest is None:
            return destinations
        for source in manifest.sources:
            checked_source(source)
        known = {source["id"] for source in manifest.sources}
        for source_id in targets:
            if source_id not in known:
                raise ArkError("restore_failed", f"The backup has no source {source_id}.")
        for source in manifest.sources:
            if source.get("kind") == "database":
                continue
            source_id = str(source["id"])
            if source_id in targets:
                destinations[source_id] = spec_target(targets[source_id])
            elif files_to is not None:
                files_to.mkdir(parents=True, exist_ok=True)
                destinations[source_id] = DirTarget(files_to, source_id, create=True)
        return destinations

    def _restore_database(self, backup: Backup, owner: Owner, db: str) -> None:
        tag = utcnow().strftime("%Y%m%d%H%M%S")
        marker = f"interactive {tag}"
        side = database.load(
            self.settings.pg_bin, owner, backup, self.identities, db, marker, self.out
        )
        kept = database.kept_name(db, tag)
        try:
            had_db = database.swap(owner, db, side, kept, marker, self.out)
        except BaseException:
            with contextlib.suppress(Exception), owner.connect("postgres", autocommit=True) as conn:
                database.drop(conn, side)
            raise
        with owner.connect("postgres", autocommit=True) as conn:
            database.set_connections(conn, db, True)
            if had_db:
                database.set_connections(conn, kept, True)
        if had_db:
            self.out(f"The previous database is kept as {kept}.")

    def _restore_files(
        self, backup: Backup, manifest: Manifest, destinations: dict[str, Target]
    ) -> None:
        written = 0
        for item in manifest.files:
            target = destinations.get(item.source)
            if target is None:
                continue
            ref = backup.index.contents.get(item.sha256)
            if ref is None:
                raise ArkError("restore_failed", f"The index lacks the content of {item.path}.")
            with open_plain(self.layout.content_path(ref.name), self.identities) as handle:
                target.write(item.path, handle, item.sha256, item.size, "all")
            written += 1
        self.out(f"Restored {written} files.")
