"""The one-shot restore: a backup back into the database and the app's sources, requested
through environment variables, so that it can be started from a stack editor without a shell.

The request names the backup twice and carries a nonce, the UTC time it was made. Every
request is recorded in the journal under its nonce and runs at most once, however often the
service starts. A nonce older than an hour is refused, so variables left in a stack cannot
start a restore weeks later.

The restore takes the run lock, so no backup runs at the same time, and goes through these
steps: recover what an interrupted restore left, check everything that can be checked without
changing anything, take a backup of the current state, load the backup beside the live
database, swap the two in one transaction, write the files with the database closed, and
leave the restored database closed until the app's entrypoint opens it.
"""

import contextlib
import logging
import os
import re
import stat
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from typing import Literal
from urllib.parse import urlsplit

import psycopg
from psycopg import sql

from ark.crypto.age import open_plain
from ark.errors import ArkError
from ark.logs import redact
from ark.logs import register_secret
from ark.models.run import RunRecord
from ark.models.sources import AzureSource
from ark.models.sources import S3Source
from ark.postgres.client import server_info
from ark.proc import child_env
from ark.proc import sha256_file
from ark.recovery.journal import TERMINAL
from ark.recovery.journal import Journal
from ark.recovery.journal import RestoreEntry
from ark.recovery.journal import RestoreState
from ark.recovery.journal import canonical
from ark.recovery.journal import parse_nonce
from ark.restore import database
from ark.restore.restore import Owner
from ark.restore.restore import read_manifest
from ark.restore.restore import require_decryptable
from ark.restore.targets import DirTarget
from ark.restore.targets import FileMode
from ark.restore.targets import RcloneTarget
from ark.restore.targets import Target
from ark.restore.targets import checked_source
from ark.restore.targets import require_safe_paths
from ark.restore.targets import source_folder
from ark.run.pause import PauseStore
from ark.settings import Settings
from ark.sources.readers import check_endpoint
from ark.state.lock import RunLock
from ark.state.store import StateStore
from ark.store.layout import Backup
from ark.store.layout import Layout
from ark.store.layout import Manifest
from ark.store.layout import ManifestFile
from ark.store.signed import require_trusted
from ark.timeutil import iso
from ark.timeutil import utcnow

log = logging.getLogger(__name__)

FilesChoice = Literal["all", "missing", "none"]
FILES_CHOICES: dict[str, FilesChoice] = {"all": "all", "missing": "missing", "none": "none"}
LOCK_WAIT = 15 * 60.0
MAX_AGE = timedelta(minutes=60)
MAX_AHEAD = timedelta(minutes=5)
TRIGGER_KEYS = ("ARK_RESTORE_BACKUP", "ARK_RESTORE_CONFIRM", "ARK_RESTORE_REQUEST")
TARGET_PREFIX = "ARK_RESTORE_TARGET_"
RESTORE_LOCK = "restore.lock"
SOURCE_PREFIX = "ARK_RESTORE_SOURCE_"
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def env_name(source_id: str) -> str:
    """The part of a restore key that names a source. Source ids are lower-case letters,
    digits and dashes, so upper-casing and turning dashes into underscores is reversible."""
    return source_id.upper().replace("-", "_")


@dataclass(frozen=True)
class Request:
    nonce: str
    moment: datetime
    backup: str
    files: FilesChoice
    targets: dict[str, str] = field(default_factory=dict)
    safety_backup: bool = True
    allow_incomplete: bool = False
    from_cloud: bool = False
    cloud_index_sha256: str | None = None

    @property
    def tag(self) -> str:
        return self.moment.strftime("%Y%m%d%H%M%S")


def _value(env: Mapping[str, str], name: str) -> str:
    return env.get(name, "").strip()


def _tag(nonce: str) -> str:
    return parse_nonce(nonce).strftime("%Y%m%d%H%M%S")


def parse_request(env: Mapping[str, str]) -> Request | None:
    """Reads the request from the environment. Returns None when none of the three keys that
    start a restore is set, and raises for a request that is partial or inconsistent."""
    given = {name: _value(env, name) for name in TRIGGER_KEYS}
    if not any(given.values()):
        return None
    missing = [name for name, value in given.items() if not value]
    if missing:
        raise ArkError(
            "invalid_request",
            f"A restore needs {', '.join(missing)} as well; nothing was changed.",
        )
    backup, confirm, nonce = given.values()
    if backup != confirm:
        raise ArkError(
            "invalid_request",
            "ARK_RESTORE_BACKUP and ARK_RESTORE_CONFIRM differ; type the backup id twice.",
        )
    files = FILES_CHOICES.get(_value(env, "ARK_RESTORE_FILES") or "all")
    if files is None:
        raise ArkError("invalid_request", "ARK_RESTORE_FILES must be all, missing or none.")
    safety = _value(env, "ARK_RESTORE_SAFETY_BACKUP") or "run"
    if safety not in ("run", "skip"):
        raise ArkError("invalid_request", "ARK_RESTORE_SAFETY_BACKUP must be run or skip.")
    incomplete = _value(env, "ARK_RESTORE_ALLOW_INCOMPLETE")
    if incomplete not in ("", "yes"):
        raise ArkError("invalid_request", "ARK_RESTORE_ALLOW_INCOMPLETE must be yes or unset.")
    source = _value(env, "ARK_RESTORE_FROM") or "local"
    if source not in ("local", "cloud"):
        raise ArkError("invalid_request", "ARK_RESTORE_FROM must be local or cloud.")
    index_pin = _value(env, "ARK_RESTORE_CLOUD_INDEX_SHA256").lower() or None
    if index_pin is not None and not SHA256.match(index_pin):
        raise ArkError(
            "invalid_request", "ARK_RESTORE_CLOUD_INDEX_SHA256 must be a SHA-256 in hex."
        )
    if index_pin is not None and source != "cloud":
        raise ArkError(
            "invalid_request", "ARK_RESTORE_CLOUD_INDEX_SHA256 needs ARK_RESTORE_FROM=cloud."
        )
    targets = {
        key[len(TARGET_PREFIX) :]: value.strip()
        for key, value in env.items()
        if key.startswith(TARGET_PREFIX) and value.strip()
    }
    moment = parse_nonce(nonce)
    return Request(
        nonce=canonical(moment),
        moment=moment,
        backup=backup,
        files=files,
        targets=targets,
        safety_backup=safety == "run",
        allow_incomplete=incomplete == "yes",
        from_cloud=source == "cloud",
        cloud_index_sha256=index_pin,
    )


def copy_from_cloud(settings: Settings, request: Request, folder: Path) -> Path:
    """Copies the requested backup from the cloud tier into folder and returns the backup
    root there. The index version comes from the operator's pin, else from the record of
    uploaded indexes in /state, else, with trusted keys, the newest one a trusted key signed,
    else the oldest one."""
    from ark.cloud.s3 import S3Cloud
    from ark.cloud.s3 import recorded_indexes

    if settings.cloud is None:
        raise ArkError(
            "cloud_off", "ARK_RESTORE_FROM=cloud needs the ARK_CLOUD_ keys in ark-restore."
        )
    cloud = S3Cloud(settings.cloud)
    recorded = recorded_indexes(settings.state_dir)
    return cloud.download_backup(
        request.backup,
        folder,
        recorded,
        request.cloud_index_sha256,
        settings.trusted_signing_keys,
    ).root


def check_fresh(request: Request, now: datetime) -> None:
    if request.moment < now - MAX_AGE:
        raise ArkError(
            "request_expired",
            f"ARK_RESTORE_REQUEST {request.nonce} is older than an hour; set it to the current"
            " UTC time to restore.",
        )
    if request.moment > now + MAX_AHEAD:
        raise ArkError(
            "invalid_request",
            f"ARK_RESTORE_REQUEST {request.nonce} lies in the future; give the current UTC time.",
        )


def _clean_env() -> dict[str, str]:
    """The environment for an rclone child, without any secret Ark itself holds."""
    return child_env({"RCLONE_CONFIG": "/nonexistent/rclone.conf"})


@dataclass
class Destination:
    """Where the files of one source go. in_place says the target is the place the backup
    read them from, so what it writes replaces what Ark's file index recorded there."""

    source_id: str
    target: Target
    files: list[ManifestFile]
    in_place: bool = True


def plan_destinations(
    manifest: Manifest, request: Request, settings: Settings, env: Mapping[str, str]
) -> tuple[list[Destination], list[str]]:
    """Where the files of every source go, and the notes to log about it. A source goes back
    where the backup read it, unless ARK_RESTORE_TARGET_<SOURCE> names a folder or skip."""
    for source in manifest.sources:
        checked_source(source)
    known = {env_name(str(source["id"])) for source in manifest.sources}
    unknown = sorted(set(request.targets) - known)
    if unknown:
        raise ArkError(
            "invalid_request",
            f"The backup has no source for {', '.join(TARGET_PREFIX + name for name in unknown)}.",
        )
    destinations: list[Destination] = []
    notes: list[str] = []
    for source in manifest.sources:
        source_id = str(source["id"])
        kind = source.get("kind")
        if kind == "database":
            continue
        files = [item for item in manifest.files if item.source == source_id]
        name = env_name(source_id)
        override = request.targets.get(name)
        if override == "skip":
            notes.append(f"Source {source_id}: skipped, {len(files)} files not restored.")
            continue
        target: Target
        if override:
            if not override.startswith("/"):
                raise ArkError(
                    "invalid_request",
                    f"{TARGET_PREFIX}{name} must be an absolute folder or skip.",
                )
            target = DirTarget(Path(override))
        elif kind == "dir":
            target = DirTarget(settings.sources_root, source_folder(source))
        elif kind in ("s3", "azure"):
            target = _bucket_target(source, name, env)
        else:
            raise ArkError("restore_failed", f"Source {source_id} has an unknown kind {kind!r}.")
        notes.append(f"Source {source_id}: {len(files)} files to {target.description}.")
        destinations.append(Destination(source_id, target, files, in_place=not override))
    return destinations, notes


def _required(
    env: Mapping[str, str], source_id: str, name: str, keys: tuple[str, ...]
) -> list[str]:
    """The values of the operator's restore keys for a bucket source, all of them required."""
    values = [_value(env, f"{SOURCE_PREFIX}{name}_{key}") for key in keys]
    if not all(values):
        wanted = " and ".join(f"{SOURCE_PREFIX}{name}_{key}" for key in keys)
        raise ArkError(
            "target_unusable",
            f"Source {source_id} needs {wanted} to be written back, or {TARGET_PREFIX}{name}=skip.",
        )
    return values


def _checked(source: S3Source | AzureSource) -> None:
    """Applies the endpoint check of a backup to the destination of a restore, so the write
    keys never go to a local address."""
    try:
        check_endpoint(source)
    except ArkError as exc:
        raise ArkError("target_unusable", exc.message) from exc


def _s3_target(
    source: dict[str, Any], name: str, env: Mapping[str, str]
) -> tuple[dict[str, str], str, str]:
    source_id = str(source["id"])
    endpoint, bucket, key_id, secret = _required(
        env, source_id, name, ("ENDPOINT", "BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")
    )
    register_secret(secret)
    endpoint = endpoint.rstrip("/")
    if urlsplit(endpoint).scheme not in ("http", "https"):
        raise ArkError(
            "target_unusable", f"{SOURCE_PREFIX}{name}_ENDPOINT must be an http or https URL."
        )
    tls_verify = source.get("tls_verify") is not False
    destination = S3Source.model_construct(
        id=source_id,
        kind="s3",
        endpoint=endpoint,
        bucket=bucket,
        tls_verify=tls_verify,
        access_key_id=key_id,
        secret_access_key=secret,
    )
    _checked(destination)
    child = {
        "RCLONE_CONFIG_DST_TYPE": "s3",
        "RCLONE_CONFIG_DST_PROVIDER": "Other",
        "RCLONE_CONFIG_DST_ENV_AUTH": "false",
        "RCLONE_CONFIG_DST_ACCESS_KEY_ID": key_id,
        "RCLONE_CONFIG_DST_SECRET_ACCESS_KEY": secret,
        "RCLONE_CONFIG_DST_ENDPOINT": endpoint,
        "RCLONE_CONFIG_DST_REGION": _value(env, f"{SOURCE_PREFIX}{name}_REGION") or "us-east-1",
        "RCLONE_CONFIG_DST_FORCE_PATH_STYLE": "true" if source.get("path_style") else "false",
    }
    if not tls_verify:
        child["RCLONE_NO_CHECK_CERTIFICATE"] = "true"
    read = f"{source.get('endpoint')} bucket {source.get('bucket')}"
    return child, bucket, f"{endpoint} bucket {bucket} (the backup read {read})"


def _azure_target(
    source: dict[str, Any], name: str, env: Mapping[str, str]
) -> tuple[dict[str, str], str, str]:
    source_id = str(source["id"])
    container, sas = _required(env, source_id, name, ("CONTAINER", "SAS_URL"))
    register_secret(sas)
    if urlsplit(sas).scheme != "https":
        raise ArkError("target_unusable", f"{SOURCE_PREFIX}{name}_SAS_URL must be an https URL.")
    # Built without validation, since the model admits read-only SAS URLs and this one writes.
    destination = AzureSource.model_construct(
        id=source_id, kind="azure", account="", container=container, sas_url=sas
    )
    _checked(destination)
    child = {"RCLONE_CONFIG_DST_TYPE": "azureblob", "RCLONE_CONFIG_DST_SAS_URL": sas}
    host = urlsplit(sas).hostname
    read = f"Azure account {source.get('account')} container {source.get('container')}"
    return child, container, f"{host} container {container} (the backup read {read})"


def _bucket_target(source: dict[str, Any], name: str, env: Mapping[str, str]) -> RcloneTarget:
    """The bucket or container a source is written back to. Endpoint, bucket, region and keys
    come from the operator's ARK_RESTORE_SOURCE_ keys only; the manifest's values come from
    the app and are only shown beside them, so an app cannot send the operator's write keys
    to a host of its choice or pick the bucket they write."""
    build = _s3_target if source["kind"] == "s3" else _azure_target
    variables, root, where = build(source, name, env)
    child = _clean_env()
    child.update(variables)
    prefix = str(source.get("prefix", "")).strip("/")
    base = f"dst:{root}/{prefix}" if prefix else f"dst:{root}"
    described = f"{where}{f' prefix {prefix}' if prefix else ''}"
    return RcloneTarget(base, child, described)


def _major(version: str) -> int:
    try:
        return int(version.split(".", 1)[0])
    except ValueError:
        return 0


class OneShotRestore:
    """Carries out one request. Every method expects the caller to hold the run lock, except
    execute, which takes it."""

    def __init__(
        self,
        settings: Settings,
        request: Request,
        identities: list[Path],
        backup_runner: Callable[[], RunRecord] | None,
        env: Mapping[str, str] | None = None,
        out: Callable[[str], None] = print,
        now: Callable[[], datetime] = utcnow,
        lock_wait: float = LOCK_WAIT,
        backup_root: Path | None = None,
    ) -> None:
        self.settings = settings
        self.request = request
        self.identities = identities
        self.backup_runner = backup_runner
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.out = out
        self.now = now
        self.lock_wait = lock_wait
        self.db = settings.pg_database
        self.layout = Layout(backup_root or settings.backup_dir)
        self.journal = Journal(settings.state_dir)
        self._owner: Owner | None = None

    @property
    def owner(self) -> Owner:
        if self._owner is None:
            self._owner = Owner.from_env(dict(self.env))
        return self._owner

    def execute(self) -> int:
        state_dir = self.settings.state_dir
        marker = RunLock(state_dir / RESTORE_LOCK)
        if not marker.acquire(timeout=self.lock_wait):
            raise ArkError("run_in_progress", "Another restore is running; nothing was changed.")
        try:
            lock = RunLock(state_dir / "run.lock")
            self.out("Waiting for the run lock." if not lock.is_free() else "Taking the run lock.")
            if not lock.acquire(timeout=self.lock_wait):
                raise ArkError(
                    "run_in_progress",
                    "A backup held the run lock for 15 minutes; nothing was changed. Start the"
                    " restore again with a new ARK_RESTORE_REQUEST.",
                )
            try:
                return self._locked()
            finally:
                lock.release()
        finally:
            marker.release()

    # Steps

    def _locked(self) -> int:
        request = self.request
        # The trust check changes nothing, so it runs before the recovery, which may drop or
        # reopen a database: a backup that fails it stops the request before anything happens.
        found = self.layout.find(request.backup)
        if found is not None:
            require_trusted(found, self.settings.trusted_signing_keys)
        holder = self._recover()
        earlier = self.journal.find(request.nonce)
        if earlier is not None:
            if earlier.state in ("completed", "awaiting_app_start"):
                self.out(
                    f"Request {request.nonce} already restored backup {earlier.backup}; nothing to"
                    " do. Remove the ARK_RESTORE_ variables from the stack."
                )
                return 0
            self.out(
                f"Request {request.nonce} ended as {earlier.state}: {earlier.error or 'no detail'}."
                " Set ARK_RESTORE_REQUEST to the current UTC time to try again."
            )
            return 1
        check_fresh(request, self.now())
        backup = found
        if backup is None:
            raise ArkError("not_found", f"There is no complete backup {request.backup}.")
        if holder is not None and holder.state == "files_failed" and holder.backup == backup.id:
            return self._resume_files(backup, holder)
        return self._full(backup, holder)

    def _marker(self, request: str) -> str:
        return f"{database.RESTORED_MARK} {request}"

    def _recover(self) -> RestoreEntry | None:
        """Settles what an interrupted restore left behind and returns the restore that keeps
        the database closed, if any. The journal says what was planned, the database's
        connection setting and Ark's marker comment say what happened: a restore keeps the
        database closed only while the database carries that restore's marker. Any other closed
        state is repaired by opening the database again."""
        entries = self.journal.entries()
        with self.owner.connect("postgres", autocommit=True) as conn:
            allows = database.allows_connections(conn, self.db)
            comment = database.comment_of(conn, self.db)
            for entry in entries:
                if entry.state in ("started", "loaded", "swapped"):
                    self._settle_interrupted(conn, entry, comment)
            holder = self._settle_waiting(entries, comment, allows)
            for entry in entries:
                if entry is not holder and entry.state not in TERMINAL:
                    self._set(entry, "failed", error="Superseded.")
            if allows is False and holder is None:
                database.set_connections(conn, self.db, True)
                self.out(f"Reopened {self.db}, which an interrupted restore had left closed.")
        return holder

    def _settle_interrupted(
        self, conn: psycopg.Connection[Any], entry: RestoreEntry, comment: str | None
    ) -> None:
        """Ends a restore that stopped while loading or swapping. The marker says whether the
        swap committed: then only the files are missing, else the loaded copy is dropped."""
        if comment == self._marker(entry.request):
            self.out(f"The interrupted request {entry.request} had swapped the database.")
            if entry.kept_database is None:
                kept = database.kept_name(self.db, _tag(entry.request))
                entry.kept_database = kept if database.exists(conn, kept) else None
            self._set(entry, "files_failed", error="Interrupted after the swap.")
            return
        try:
            if database.drop_side(conn, database.restore_name(self.db)):
                self.out("Dropped the database the interrupted request had loaded.")
        except ArkError as exc:
            self.out(f"Note: {exc.message}")
        self._set(
            entry, "failed", error="Interrupted before the swap; the database was not changed."
        )

    def _settle_waiting(
        self, entries: list[RestoreEntry], comment: str | None, allows: bool | None
    ) -> RestoreEntry | None:
        """Settles the restores that wait for the app or for their files and returns the one
        that still keeps the database closed, if any."""
        holder: RestoreEntry | None = None
        for entry in entries:
            if entry.state not in ("awaiting_app_start", "files_failed"):
                continue
            marked = comment == self._marker(entry.request)
            if marked and allows is False:
                holder = entry
            elif marked and entry.state == "awaiting_app_start":
                self._set(entry, "completed")
            elif marked:
                self._set(entry, "failed", error="The database was opened before the files.")
            else:
                self._set(entry, "failed", error="The database was replaced since.")
        return holder

    def _new_entry(self, backup: Backup, state: RestoreState) -> RestoreEntry:
        now = iso(self.now()) or ""
        return RestoreEntry(
            request=self.request.nonce,
            backup=backup.id,
            files=self.request.files,
            state=state,
            started=now,
            updated=now,
        )

    def _set(
        self,
        entry: RestoreEntry,
        state: RestoreState,
        error: str | None = None,
        finished: bool = False,
    ) -> None:
        now = iso(self.now()) or ""
        entry.state = state
        entry.updated = now
        if error is not None:
            entry.error = redact(error)
        if finished or state in TERMINAL:
            entry.finished = now
        self.journal.save(entry)

    def _supersede(self, entry: RestoreEntry) -> None:
        for other in self.journal.entries():
            if other.request != entry.request and other.state not in TERMINAL:
                self._set(other, "failed", error=f"Superseded by request {entry.request}.")

    def _full(self, backup: Backup, holder: RestoreEntry | None) -> int:
        index = backup.index
        files: FilesChoice = self.request.files
        if index.kind == "pre-migration" and files != "none":
            self.out("A pre-migration backup holds the database only; no files are restored.")
            files = "none"
        manifest, destinations = self._preflight(backup, files, safety_backup=holder is None)
        entry = self._new_entry(backup, "started")
        entry.files = files
        self.journal.save(entry)
        kept = database.kept_name(self.db, self.request.tag)
        had_db = self._load_and_swap(entry, backup, kept, holder is not None)
        entry.kept_database = self._keep_after_swap(kept if had_db else None, holder)
        self._supersede(entry)
        self._set(entry, "swapped")
        return self._files_and_finish(entry, backup, manifest, destinations, files)

    def _load_and_swap(
        self, entry: RestoreEntry, backup: Backup, kept: str, closed_by_restore: bool
    ) -> bool:
        """Takes the safety backup, loads the backup beside the live database and swaps the
        two. Returns whether a previous database was put aside as kept. A failure before the
        swap committed drops the loaded copy and is raised; one after it is settled here, since
        the database is swapped already."""
        try:
            self._safety_backup(entry, closed_by_restore)
            side = database.load(
                self.settings.pg_bin,
                self.owner,
                backup,
                self.identities,
                self.db,
                self.request.nonce,
                self.out,
            )
            self._set(entry, "loaded")
            self.out(
                "Swapping the databases. Whatever the app wrote since the backup was taken is"
                f" no longer in {self.db}."
            )
            return database.swap(self.owner, self.db, side, kept, self.request.nonce, self.out)
        except BaseException as exc:
            if self._swap_committed(entry):
                return self._kept_exists(kept)
            with (
                contextlib.suppress(Exception),
                self.owner.connect("postgres", autocommit=True) as conn,
            ):
                database.drop_side(conn, database.restore_name(self.db))
            self._set(entry, "failed", error=_describe(exc))
            if isinstance(exc, ArkError):
                exc.message = f"{exc.message} The database was not changed."
            raise

    def _kept_exists(self, kept: str) -> bool:
        """Whether the swap put a previous database aside as kept. When the server cannot
        answer, it counts as kept, so the journal names it and nothing treats it as absent."""
        with contextlib.suppress(Exception), self.owner.connect("postgres") as conn:
            return database.exists(conn, kept)
        return True

    def _keep_after_swap(self, kept: str | None, holder: RestoreEntry | None) -> str | None:
        """Which database stays as the previous state. When an earlier restore still kept the
        database closed, what this swap put aside is that restore's copy of a backup, never
        used by the app; it is dropped, and the database the earlier restore kept stays."""
        if kept is None:
            return None
        if holder is None:
            self.out(f"The previous database is kept as {kept}.")
            return kept
        with self.owner.connect("postgres", autocommit=True) as conn:
            database.drop(conn, kept)
        self.out(
            f"Dropped the copy of backup {holder.backup} the earlier restore had loaded; the"
            f" database from before it stays as {holder.kept_database or 'nothing'}."
        )
        return holder.kept_database

    def _swap_committed(self, entry: RestoreEntry) -> bool:
        """Whether the swap of this request committed although the call did not return, as
        when the restore is stopped at that very moment."""
        marker = self._marker(entry.request)
        with contextlib.suppress(Exception), self.owner.connect("postgres", autocommit=True) as c:
            return database.comment_of(c, self.db) == marker
        return False

    def _resume_files(self, backup: Backup, previous: RestoreEntry) -> int:
        self.out(
            f"Request {previous.request} restored the database from {backup.id} but not every"
            " file; this request writes the files again."
        )
        files = self.request.files
        manifest, destinations = self._preflight(backup, files, database_step=False)
        entry = self._new_entry(backup, "swapped")
        entry.kept_database = previous.kept_database
        # The entry first, then the marker, then the previous entry: a crash in between leaves
        # exactly one open entry whose marker the database carries.
        self.journal.save(entry)
        with self.owner.connect("postgres", autocommit=True) as conn:
            conn.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(self.db), sql.Literal(self._marker(entry.request))
                )
            )
        self._set(previous, "failed", error=f"Files resumed by request {entry.request}.")
        return self._files_and_finish(entry, backup, manifest, destinations, files)

    def _files_and_finish(
        self,
        entry: RestoreEntry,
        backup: Backup,
        manifest: Manifest | None,
        destinations: list[Destination],
        files: FilesChoice,
    ) -> int:
        if manifest is not None and files != "none":
            try:
                entry.files_written = self._write_files(backup, destinations, files)
            except BaseException as exc:
                self._set(entry, "files_failed", error=_describe(exc))
                self.out(
                    f"Writing the files failed: {redact(_describe(exc))} The database stays"
                    " closed. Fix the cause and set ARK_RESTORE_REQUEST to the current UTC time;"
                    " the next request writes the files only."
                )
                if isinstance(exc, ArkError):
                    return 1
                raise
        with self.owner.connect("postgres", autocommit=True) as conn:
            if entry.kept_database and database.exists(conn, entry.kept_database):
                database.set_connections(conn, entry.kept_database, True)
        if entry.kept_database:
            database.drop_older_kept(self.owner, self.db, entry.kept_database, self.out)
        entry.error = None
        self._set(entry, "awaiting_app_start")
        self.out(
            f"Restore of backup {backup.id} finished. {self.db} stays closed until the app opens"
            " it: restart the app's backend now, then remove the ARK_RESTORE_ variables and the"
            " ark-restore profile from the stack."
        )
        return 0

    # Checks

    def _preflight(
        self,
        backup: Backup,
        files: FilesChoice,
        database_step: bool = True,
        safety_backup: bool = False,
    ) -> tuple[Manifest | None, list[Destination]]:
        """Checks everything that can be checked without changing anything. safety_backup
        says whether the restore takes a backup of the current state first, which it does
        unless the request skips it or the database holds what an earlier restore loaded."""
        if safety_backup and self.request.safety_backup:
            self._require_not_paused()
        index = backup.index
        self.out(
            f"Backup {index.id}: {index.trigger}, Postgres {index.postgres_version},"
            f" {index.files} files{', encrypted' if index.encrypted else ''}."
        )
        if not index.ok and files != "none" and not self.request.allow_incomplete:
            raise ArkError(
                "backup_incomplete",
                f"Backup {index.id} could not read every source. Restore it with"
                " ARK_RESTORE_FILES=none, or set ARK_RESTORE_ALLOW_INCOMPLETE=yes.",
            )
        if database_step:
            self._check_database(backup)
        manifest = read_manifest(backup, self.identities) if index.manifest else None
        destinations: list[Destination] = []
        if manifest is not None and files != "none":
            destinations, notes = plan_destinations(manifest, self.request, self.settings, self.env)
            for note in notes:
                self.out(note)
            require_safe_paths(
                item.path for destination in destinations for item in destination.files
            )
            self._check_contents(backup, destinations)
            require_decryptable(
                self.layout,
                (
                    backup.index.contents[item.sha256].name
                    for destination in destinations
                    for item in destination.files
                ),
                self.identities,
            )
            for destination in destinations:
                destination.target.preflight()
                if isinstance(destination.target, DirTarget):
                    warning = destination.target.owner_warning()
                    if warning:
                        self.out(f"Note: {warning}")
        return manifest, destinations

    def _require_not_paused(self) -> None:
        """Refuses while the app pauses the backups, since the backup of the current state
        would read sources the app is moving."""
        pause = PauseStore(self.settings.state_dir).active(self.now())
        if pause is not None:
            raise ArkError(
                "paused",
                f"The app paused the backups until {pause.until} ({pause.reason}), so the backup"
                " of the current state cannot run; nothing was changed. Wait until the pause"
                " ends, or set ARK_RESTORE_SAFETY_BACKUP=skip.",
            )

    def _check_database(self, backup: Backup) -> None:
        index = backup.index
        stored = backup.directory / index.dump.name
        if not stored.is_file() or sha256_file(stored)[0] != index.dump.stored_sha256:
            raise ArkError("restore_failed", f"The dump of {index.id} is missing or damaged.")
        if index.encrypted:
            if not self.identities:
                raise ArkError(
                    "identity_required",
                    f"Backup {index.id} is encrypted; give the age identity as"
                    " RESTORE_AGE_IDENTITY.",
                )
            with open_plain(stored, self.identities) as handle:
                handle.read(1)
        owner = self.owner
        with owner.connect("postgres", autocommit=True) as conn:
            info = server_info(conn)
            if info.major < _major(index.postgres_version):
                raise ArkError(
                    "postgres_unsupported",
                    f"The backup comes from Postgres {index.postgres_version}; the server runs"
                    f" {info.version} and cannot load it.",
                )
            row = conn.execute(
                "SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if row is None or not (row[0] or row[1]):
                raise ArkError(
                    "owner_required",
                    f"{owner.user} may not create databases; give the owner of {self.db}.",
                )
            if not row[0]:
                owned = conn.execute(
                    "SELECT pg_get_userbyid(datdba) = current_user FROM pg_database"
                    " WHERE datname = %s",
                    (self.db,),
                ).fetchone()
                if owned is not None and not owned[0]:
                    raise ArkError(
                        "owner_required", f"{owner.user} does not own {self.db}; give its owner."
                    )
            size = database.database_size(conn, self.db) or 0
        self.out(
            f"The live database uses {size // 2**20} MiB; the backup held"
            f" {index.database_bytes // 2**20} MiB. The restore needs room for both beside the"
            " backup taken first."
        )

    def _check_contents(self, backup: Backup, destinations: list[Destination]) -> None:
        refs = backup.index.contents
        needed = {item.sha256 for destination in destinations for item in destination.files}
        damaged = []
        for sha in sorted(needed):
            ref = refs.get(sha)
            path = self.layout.content_path(ref.name) if ref else None
            if ref is None or path is None or not path.is_file():
                damaged.append(sha[:12])
                continue
            if sha256_file(path)[0] != ref.stored_sha256:
                damaged.append(ref.name)
        if damaged:
            raise ArkError(
                "corrupt_content",
                f"{len(damaged)} contents of the backup are missing or damaged; nothing was"
                " changed. Run verify, or restore with ARK_RESTORE_FILES=none.",
            )

    # Work

    def _safety_backup(self, entry: RestoreEntry, closed_by_restore: bool) -> None:
        if not self.request.safety_backup:
            self.out("No backup of the current state is taken, as ARK_RESTORE_SAFETY_BACKUP asks.")
            return
        if closed_by_restore:
            self.out(
                "No backup of the current state is taken: the database holds what an earlier"
                " restore loaded, which is a backup already."
            )
            return
        if self.backup_runner is None:
            raise ArkError("invalid_settings", "The backup taken before a restore cannot run.")
        self.out("Taking a backup of the current state first.")
        run = self.backup_runner()
        if run.state != "succeeded":
            message = run.error.message if run.error else "see Ark's log"
            raise ArkError(
                "safety_backup_failed",
                f"The backup of the current state failed ({message}). Fix it, or set"
                " ARK_RESTORE_SAFETY_BACKUP=skip.",
            )
        entry.pre_restore_backup = run.id
        self.journal.save(entry)
        self.out(f"The current state is saved as backup {run.id}.")

    def _write_files(
        self, backup: Backup, destinations: list[Destination], files: FilesChoice
    ) -> int:
        mode: FileMode = "missing" if files == "missing" else "all"
        refs = backup.index.contents
        written = 0
        replaced: dict[str, list[str]] = {}
        try:
            for destination in destinations:
                counts = {"written": 0, "identical": 0, "present": 0}
                for item in destination.files:
                    ref = refs[item.sha256]
                    path = self.layout.content_path(ref.name)
                    try:
                        _require_regular(path)
                        with open_plain(path, self.identities) as handle:
                            outcome = destination.target.write(
                                item.path, handle, item.sha256, item.size, mode
                            )
                    except OSError as exc:
                        reason = exc.strerror or type(exc).__name__
                        raise ArkError("restore_failed", f"{item.path}: {reason}") from exc
                    counts[outcome] += 1
                    if outcome == "written" and destination.in_place:
                        replaced.setdefault(destination.source_id, []).append(item.path)
                written += counts["written"]
                self.out(
                    f"Source {destination.source_id}: {counts['written']} files written,"
                    f" {counts['identical']} unchanged, {counts['present']} kept as they were."
                )
        finally:
            # Also after a failed write, for the files written before it.
            if replaced:
                StateStore(self.settings.state_dir, None).forget_files(replaced)
        return written


def _require_regular(path: Path) -> None:
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ArkError("corrupt_content", f"{path.name} is not a regular file.")


def _describe(exc: BaseException) -> str:
    if isinstance(exc, ArkError):
        return redact(exc.message)
    if isinstance(exc, KeyboardInterrupt):
        return "The restore was stopped."
    log.exception("The restore failed unexpectedly.")
    return "The restore failed unexpectedly; see the log."
