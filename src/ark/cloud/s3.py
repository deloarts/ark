"""The cloud tier: an S3 bucket with versioning and object lock.

Every run uploads what a kept backup needs and is not there yet, extends the retention of
every object a kept backup still needs, and hides what no kept backup needs behind a delete
marker. The key may create delete markers but not delete versions, and a lifecycle rule on the
bucket removes old versions once their lock expired.

A backup is pushed as a unit: its local objects are checked against the index first, and a
backup with a missing or damaged object uploads nothing, while the others still go up. Within a
backup the contents go first, then the dump, the manifest and the index's signature, and the
index last, so an index in the bucket never names an object that is not there.

An object counts as present when the current version in the listing is the version Ark
uploaded or checked before, as recorded in /state, or, without such a record, when S3's own
SHA-256 checksum of that version equals the stored hash. Only an object without a record or
whose recorded retention runs short is read with a HEAD request.

A backup is named by its folder name, `<run id>` or `<run id>_<revision>`, and its keys are
`runs/<run id>/...` or `pre-migration/<run id>_<revision>/...` below the prefix. A key of any
other shape is never trusted and never hidden.

Each index's signature goes up right before the index. The version id and hash of every index
Ark uploaded are recorded in /state. A restore takes the operator's pin, the recorded version
of an index, with trusted signing keys the newest version a trusted key signed, and otherwise
the oldest version: under object lock the first write of an existing backup's index is the
genuine one, while the key that writes the bucket can only add newer versions. Every other
object is then checked against that index, newest matching version first, so an object
overwritten with the key is still recoverable.
"""

import base64
import contextlib
import hashlib
import logging
import uuid
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError
from botocore.exceptions import ClientError

from ark.cloud.result import CloudRecord
from ark.cloud.result import SyncResult
from ark.crypto import signing
from ark.errors import ArkError
from ark.errors import brief
from ark.proc import file_chunks
from ark.proc import sha256_file
from ark.proc import sha256_stream
from ark.proc import written
from ark.settings import CloudSettings
from ark.state.atomic import read_json
from ark.state.atomic import write_bytes
from ark.store.layout import INDEX
from ark.store.layout import RUN_FILE_NAMES
from ark.store.layout import SIGNATURE
from ark.store.layout import Backup
from ark.store.layout import BackupIndex
from ark.store.layout import Layout
from ark.store.layout import below
from ark.store.layout import content_sha
from ark.store.layout import is_backup_dir_name
from ark.timeutil import iso
from ark.timeutil import parse_iso
from ark.timeutil import utcnow

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

log = logging.getLogger(__name__)
SLACK = timedelta(days=1)
MANAGED = ("runs/", "pre-migration/", "files/")
# Objects are always locked in compliance mode, whatever the bucket's default rule says: under
# governance mode a key with the bypass permission could delete locked versions.
LOCK_MODE: Literal["COMPLIANCE"] = "COMPLIANCE"
PIN_OPTIONS = "ARK_RESTORE_CLOUD_INDEX_SHA256 for ark-restore, --index-sha256 for ark restore"
# An index version larger than this is never read: a planted one could exhaust the memory.
MAX_INDEX_BYTES = 256 * 1024 * 1024
# The largest object a single PutObject takes; larger ones go up in parts.
SINGLE_PUT_LIMIT = 5 * 1024 * 1024 * 1024


@dataclass(frozen=True)
class Needed:
    path: Path
    stored_sha256: str
    stored_size: int
    backup_id: str


@dataclass
class BackupPlan:
    """What one kept backup needs in the bucket: its objects in upload order, then its index.
    The local index's bytes and hash are read once per run."""

    backup_id: str
    objects: list[tuple[str, Needed]]
    index_key: str
    index_path: Path
    index_data: bytes | None = None
    index_sha: str = ""


@dataclass
class Listing:
    """The bucket under the prefix: the size and version id of every current object, and every
    version and delete marker of the index keys."""

    current: dict[str, tuple[int, str]] = field(default_factory=dict)
    index_versions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    hidden: set[str] = field(default_factory=set)


def backup_relative(name: str) -> str:
    """The folder of a backup below the backup root and the prefix: a run directory is named
    by its run id, a pre-migration directory by the run id and the revision."""
    return f"pre-migration/{name}" if "_" in name else f"runs/{name}"


def names_backup(index: BackupIndex, name: str) -> bool:
    """Whether an index belongs to the backup with this folder name."""
    run_id, _, revision = name.partition("_")
    if index.id != run_id:
        return False
    if revision:
        return index.kind == "pre-migration" and index.revision == revision
    return index.kind == "run"


def _checksum(sha256_hex: str) -> str:
    """The SHA-256 in the base64 form S3 uses for its checksums."""
    return base64.b64encode(bytes.fromhex(sha256_hex)).decode()


def _local_problem(item: Needed) -> str | None:
    """Why a local object cannot be uploaded, or None when it matches its index."""
    try:
        if item.path.stat().st_size != item.stored_size:
            return f"{item.path.name} has another size than its index records"
        if sha256_file(item.path)[0] != item.stored_sha256:
            return f"{item.path.name} does not match its hash in the index"
    except OSError:
        return f"{item.path.name} is missing or cannot be read"
    return None


def _first_problem(upload: list[tuple[str, Needed]], bad: dict[str, str]) -> str | None:
    """The reason the first of these objects cannot be uploaded, remembered per key so an
    object shared by several backups is hashed once."""
    for key, item in upload:
        if key not in bad:
            problem = _local_problem(item)
            if problem is not None:
                bad[key] = problem
        if key in bad:
            return bad[key]
    return None


def _recorded_entry(
    recorded: dict[str, dict[str, str]] | None, backup_id: str
) -> dict[str, str] | None:
    """The recorded index of a backup. Records from before folder names were the identity
    name a pre-migration dump by its bare run id, which no other backup carries."""
    recorded = recorded or {}
    entry = recorded.get(backup_id)
    if entry is None and "_" in backup_id:
        entry = recorded.get(backup_id.partition("_")[0])
    return entry


class S3Cloud:
    def __init__(self, settings: CloudSettings) -> None:
        self.settings = settings
        self.client: S3Client = boto3.client(
            "s3",
            endpoint_url=settings.endpoint,
            region_name=settings.region,
            aws_access_key_id=settings.access_key_id,
            aws_secret_access_key=settings.secret_access_key,
            config=Config(retries={"max_attempts": 5, "mode": "standard"}),
        )
        # The hash of every index version read during one push, by key and version id.
        self._shas: dict[tuple[str, str], str] = {}

    def key(self, relative: str) -> str:
        return f"{self.settings.prefix}{relative}"

    def _relative(self, key: str) -> str:
        return key[len(self.settings.prefix) :]

    @contextlib.contextmanager
    def _errors(self, what: str) -> Iterator[None]:
        try:
            yield
        except (ClientError, BotoCoreError) as exc:
            raise ArkError("cloud_failed", f"Cloud tier: {what} failed ({brief(exc)}).") from exc

    def check(self) -> None:
        """Checks that the bucket keeps versions and locks objects."""
        bucket = self.settings.bucket
        with self._errors("reading the bucket's versioning"):
            versioning = self.client.get_bucket_versioning(Bucket=bucket)
        if versioning.get("Status") != "Enabled":
            raise ArkError("cloud_failed", "Cloud tier: the bucket does not keep versions.")
        with self._errors("reading the bucket's object lock"):
            lock = self.client.get_object_lock_configuration(Bucket=bucket)
        config = lock.get("ObjectLockConfiguration", {})
        if config.get("ObjectLockEnabled") != "Enabled":
            raise ArkError("cloud_failed", "Cloud tier: the bucket has no object lock.")

    # Planning

    def plan(self, layout: Layout) -> tuple[list[BackupPlan], dict[str, str]]:
        """What every kept, encrypted backup needs in the bucket, oldest backup first, and the
        backups that cannot go up because their folder is not named as Ark names it, with the
        reason."""
        plans = []
        rejected: dict[str, str] = {}
        for backup in layout.backups():
            if backup.index.recipient is None:
                continue
            name = backup.directory.name
            relative = backup.directory.relative_to(layout.root).as_posix()
            if (
                not is_backup_dir_name(name)
                or relative != backup_relative(name)
                or not names_backup(backup.index, name)
            ):
                rejected[relative] = "its folder name does not match its index"
                continue
            plans.append(self._backup_plan(layout, backup, name, relative))
        return plans, rejected

    def _backup_plan(self, layout: Layout, backup: Backup, name: str, relative: str) -> BackupPlan:
        index = backup.index
        objects = [
            (
                self.key(f"files/{ref.name}"),
                Needed(layout.content_path(ref.name), ref.stored_sha256, ref.stored_size, name),
            )
            for ref in index.contents.values()
        ]
        objects.extend(
            (
                self.key(f"{relative}/{item.name}"),
                Needed(backup.directory / item.name, item.stored_sha256, item.stored_size, name),
            )
            for item in (index.dump, index.manifest)
            if item is not None
        )
        signature = self._signature_needed(backup.directory, name)
        if signature is not None:
            objects.append((self.key(f"{relative}/{SIGNATURE}"), signature))
        return BackupPlan(name, objects, self.key(f"{relative}/{INDEX}"), backup.directory / INDEX)

    @staticmethod
    def _signature_needed(directory: Path, backup_id: str) -> Needed | None:
        """The index's signature as an object to upload before the index, or None for an
        unsigned index. Its hash is taken now, since the index does not name it."""
        path = directory / SIGNATURE
        try:
            sha, size = sha256_file(path)
        except FileNotFoundError:
            return None
        except OSError:
            # Uploading is refused by the local check, which skips the backup.
            return Needed(path, "", -1, backup_id)
        return Needed(path, sha, size, backup_id)

    def listing(self) -> Listing:
        listing = Listing()
        with self._errors("listing the bucket's versions"):
            paginator = self.client.get_paginator("list_object_versions")
            for page in paginator.paginate(
                Bucket=self.settings.bucket, Prefix=self.settings.prefix
            ):
                for item in page.get("Versions", []):
                    key = str(item["Key"])
                    if item.get("IsLatest"):
                        listing.current[key] = (int(item.get("Size", 0)), str(item["VersionId"]))
                    if key.endswith(f"/{INDEX}"):
                        listing.index_versions.setdefault(key, []).append(dict(item))
                for marker in page.get("DeleteMarkers", []):
                    key = str(marker["Key"])
                    if marker.get("IsLatest") and key.endswith(f"/{INDEX}"):
                        listing.hidden.add(key)
        return listing

    def backup_name(self, key: str) -> str | None:
        """The folder name of the backup a key belongs to, or None when the key is not one Ark
        writes for a backup: `runs/<run id>/<file>` or `pre-migration/<run id>_<revision>/<file>`
        below the prefix, with a file name of a run directory."""
        if not key.startswith(self.settings.prefix):
            return None
        parts = self._relative(key).split("/")
        if len(parts) != 3 or parts[2] not in RUN_FILE_NAMES or not is_backup_dir_name(parts[1]):
            return None
        if backup_relative(parts[1]) != f"{parts[0]}/{parts[1]}":
            return None
        return parts[1]

    def _backup_names(self, keys: Iterable[str]) -> set[str]:
        return {name for key in keys if (name := self.backup_name(key)) is not None}

    # Pushing

    def sync(
        self, layout: Layout, record: CloudRecord | None = None, hide: bool = True
    ) -> SyncResult:
        """Uploads what the kept backups need, extends the retention of what is there, and
        hides what no kept backup needs.

        record is what /state remembers of the bucket. With hide False nothing is hidden, which
        the run asks for while a local index cannot be read and its objects look unneeded.
        Nothing is hidden either when the push stopped on an error; a skipped backup still
        counts as needed, so its objects are never hidden. A failure after the uploads sets
        failed and still returns the result, so the caller records what went up.
        """
        record = record or CloudRecord()
        self.check()
        self._shas = {}
        retain = utcnow() + timedelta(days=self.settings.lock_days)
        plans, rejected = self.plan(layout)
        listing = self.listing()
        result = SyncResult(objects=self._live_objects(record.objects, listing))
        known = self._adopt_old_ids(record, plans, listing, result)
        for relative, reason in rejected.items():
            log.error("The cloud push skips %s: %s.", relative, reason)
            result.skipped[relative] = reason
        if not self._push_all(plans, listing, retain, result):
            return result
        try:
            self._find_unknown(listing, result)
            if hide:
                self._hide(plans, listing, known, result)
        except ArkError as exc:
            result.failed = exc.message
        return result

    def _live_objects(
        self, objects: dict[str, list[str]], listing: Listing
    ) -> dict[str, list[str]]:
        """The object record without the keys whose current version is no longer the recorded
        one, so the record stays as large as the bucket's current objects."""
        live = {}
        for relative, entry in objects.items():
            current = listing.current.get(self.key(relative))
            if current is not None and current[1] == entry[0]:
                live[relative] = list(entry)
        return live

    def _adopt_old_ids(
        self, record: CloudRecord, plans: list[BackupPlan], listing: Listing, result: SyncResult
    ) -> set[str]:
        """Copies the index record into the result and returns the known backups, both under
        folder names. An older record named a pre-migration dump by its bare run id; such an
        id is renamed to the folder name that carries it."""
        names = {plan.backup_id for plan in plans}
        names |= self._backup_names(listing.current) | self._backup_names(listing.index_versions)
        aliases = {name.partition("_")[0]: name for name in names if "_" in name}
        result.renamed = {
            old: aliases[old]
            for old in record.known | set(record.indexes)
            if old not in names and old in aliases
        }
        indexes = {
            result.renamed[old]: value
            for old, value in record.indexes.items()
            if old in result.renamed
        }
        indexes.update(
            (name, value) for name, value in record.indexes.items() if name not in result.renamed
        )
        result.indexes = {name: dict(value) for name, value in indexes.items()}
        return result.rename(record.known)

    def _push_all(
        self, plans: list[BackupPlan], listing: Listing, retain: datetime, result: SyncResult
    ) -> bool:
        """Pushes every backup in order and returns whether the push went through; an error
        stops it, and the backups not reached are pending."""
        done: set[str] = set()
        bad: dict[str, str] = {}
        for number, plan in enumerate(plans):
            try:
                reason = self._push_backup(plan, listing, retain, result, done, bad)
            except ArkError as exc:
                result.failed = exc.message
                result.skipped[plan.backup_id] = exc.message
                result.pending = {later.backup_id for later in plans[number + 1 :]}
                return False
            if reason is None:
                result.pushed.add(plan.backup_id)
            else:
                log.error("The cloud push skips backup %s: %s.", plan.backup_id, reason)
                result.skipped[plan.backup_id] = reason
        return True

    def _push_backup(
        self,
        plan: BackupPlan,
        listing: Listing,
        retain: datetime,
        result: SyncResult,
        done: set[str],
        bad: dict[str, str],
    ) -> str | None:
        """Pushes one backup and returns why it was skipped, or None. Objects already in the
        bucket get their retention extended even when the backup is skipped."""
        present: list[tuple[str, Needed, str]] = []
        upload: list[tuple[str, Needed]] = []
        for key, item in plan.objects:
            if key in done:
                continue
            version_id = self._present_version(key, item, listing, result.objects)
            if version_id is not None:
                present.append((key, item, version_id))
            else:
                upload.append((key, item))
        reason = _first_problem(upload, bad)
        for key, item, version_id in present:
            self._keep(key, version_id, item.stored_sha256, retain, result.objects)
            done.add(key)
        pinned = self._pinned_version(plan, listing, result)
        if reason is None:
            for key, item in upload:
                self._upload(key, item, retain, result.objects)
                done.add(key)
        if pinned is not None:
            self._keep(plan.index_key, pinned, plan.index_sha, retain, result.objects)
        elif reason is None:
            self._upload_index(plan, retain, result)
        return reason

    def _present_version(
        self, key: str, item: Needed, listing: Listing, objects: dict[str, list[str]]
    ) -> str | None:
        """The version id of the current object when it holds the local object's stored bytes,
        else None. A version recorded with this hash counts without a request; any other is
        checked by S3's SHA-256 checksum, never by metadata a writer can copy."""
        current = listing.current.get(key)
        if current is None or current[0] != item.stored_size or not item.stored_sha256:
            return None
        version_id = current[1]
        entry = objects.get(self._relative(key))
        if entry is not None and entry[0] == version_id and entry[2] == item.stored_sha256:
            return version_id
        with self._errors(f"reading {key}"):
            head = self.client.head_object(
                Bucket=self.settings.bucket, Key=key, VersionId=version_id, ChecksumMode="ENABLED"
            )
        if head.get("ChecksumSHA256") != _checksum(item.stored_sha256):
            return None
        until = head.get("ObjectLockRetainUntilDate")
        objects[self._relative(key)] = [version_id, iso(until) or "", item.stored_sha256]
        return version_id

    def _keep(
        self, key: str, version_id: str, sha: str, retain: datetime, objects: dict[str, list[str]]
    ) -> None:
        """Extends the retention of one version when it runs out before retain less a day.
        The recorded retention answers without a request; only an unrecorded version is read,
        with HeadObject, which more S3 servers answer than GetObjectRetention."""
        until = self._recorded_until(objects.get(self._relative(key)), version_id)
        if until is None:
            with self._errors(f"reading the retention of {key}"):
                head = self.client.head_object(
                    Bucket=self.settings.bucket, Key=key, VersionId=version_id
                )
            until = head.get("ObjectLockRetainUntilDate")
        if until is None or until < retain - SLACK:
            with self._errors(f"extending the retention of {key}"):
                self.client.put_object_retention(
                    Bucket=self.settings.bucket,
                    Key=key,
                    VersionId=version_id,
                    Retention={"Mode": LOCK_MODE, "RetainUntilDate": retain},
                )
            until = retain
        objects[self._relative(key)] = [version_id, iso(until) or "", sha]

    @staticmethod
    def _recorded_until(entry: list[str] | None, version_id: str) -> datetime | None:
        if entry is None or entry[0] != version_id:
            return None
        try:
            return parse_iso(entry[1])
        except ValueError:
            return None

    def _upload(
        self, key: str, item: Needed, retain: datetime, objects: dict[str, list[str]]
    ) -> None:
        """Uploads one object locked in compliance mode and records its version. A single
        PutObject sends the stored hash as its checksum, so S3 refuses bytes that changed
        since the local check."""
        if item.stored_size > SINGLE_PUT_LIMIT:
            version_id = self._upload_parts(key, item, retain)
        else:
            try:
                with self._errors(f"uploading {key}"), item.path.open("rb") as handle:
                    answer = self.client.put_object(
                        Bucket=self.settings.bucket,
                        Key=key,
                        Body=handle,
                        ContentLength=item.stored_size,
                        Metadata={"sha256": item.stored_sha256},
                        ObjectLockMode=LOCK_MODE,
                        ObjectLockRetainUntilDate=retain,
                        ChecksumAlgorithm="SHA256",
                        ChecksumSHA256=_checksum(item.stored_sha256),
                    )
            except OSError as exc:
                raise ArkError("cloud_failed", f"{item.path.name} cannot be read.") from exc
            version_id = str(answer.get("VersionId") or "")
        if version_id:
            objects[self._relative(key)] = [version_id, iso(retain) or "", item.stored_sha256]

    def _upload_parts(self, key: str, item: Needed, retain: datetime) -> str:
        """Uploads an object too large for one PutObject in parts and returns the version id
        the bucket now holds under the key, or an empty string when its size differs."""
        with self._errors(f"uploading {key}"):
            self.client.upload_file(
                str(item.path),
                self.settings.bucket,
                key,
                ExtraArgs={
                    "Metadata": {"sha256": item.stored_sha256},
                    "ObjectLockMode": LOCK_MODE,
                    "ObjectLockRetainUntilDate": retain,
                    "ChecksumAlgorithm": "SHA256",
                },
            )
            head = self.client.head_object(Bucket=self.settings.bucket, Key=key)
        if int(head.get("ContentLength", -1)) != item.stored_size:
            return ""
        return str(head.get("VersionId") or "")

    def _local_index(self, plan: BackupPlan) -> tuple[bytes, str]:
        if plan.index_data is None:
            try:
                plan.index_data = plan.index_path.read_bytes()
            except OSError as exc:
                message = f"The index of {plan.backup_id} cannot be read."
                raise ArkError("cloud_failed", message) from exc
            plan.index_sha = hashlib.sha256(plan.index_data).hexdigest()
        return plan.index_data, plan.index_sha

    def _pinned_version(self, plan: BackupPlan, listing: Listing, result: SyncResult) -> str | None:
        """The version of the index key that holds this installation's index and is current,
        or None when the index has to be uploaded. A version that matches the local index but
        was never recorded, as after a lost /state, is adopted into the record."""
        _, local_sha = self._local_index(plan)
        versions = listing.index_versions.get(plan.index_key, [])
        if not versions or plan.index_key in listing.hidden:
            return None
        latest = next((item for item in versions if item.get("IsLatest")), None)
        if latest is None:
            return None
        version_id = str(latest["VersionId"])
        recorded = result.indexes.get(plan.backup_id)
        if recorded is not None and recorded.get("version_id") == version_id:
            if recorded.get("sha256") == local_sha:
                return version_id
            return None
        if self._version_sha256(plan.index_key, version_id) == local_sha:
            result.indexes[plan.backup_id] = {"sha256": local_sha, "version_id": version_id}
            return version_id
        return None

    def _upload_index(self, plan: BackupPlan, retain: datetime, result: SyncResult) -> None:
        data, sha = self._local_index(plan)
        with self._errors(f"uploading {plan.index_key}"):
            answer = self.client.put_object(
                Bucket=self.settings.bucket,
                Key=plan.index_key,
                Body=data,
                Metadata={"sha256": sha},
                ObjectLockMode=LOCK_MODE,
                ObjectLockRetainUntilDate=retain,
                ChecksumAlgorithm="SHA256",
                ChecksumSHA256=_checksum(sha),
            )
        version_id = answer.get("VersionId")
        if not version_id:
            raise ArkError(
                "cloud_failed", "Cloud tier: the bucket returned no version id for an index."
            )
        result.indexes[plan.backup_id] = {
            "sha256": sha,
            "version_id": str(version_id),
            "uploaded": iso(utcnow()) or "",
        }
        result.objects[self._relative(plan.index_key)] = [str(version_id), iso(retain) or "", sha]

    def _find_unknown(self, listing: Listing, result: SyncResult) -> None:
        """Names every backup whose index key holds a version Ark did not upload and whose
        content differs from the index Ark keeps for it. Index keys of backups Ark neither
        keeps nor recorded are left to the hiding step, which never hides them."""
        for key, versions in sorted(listing.index_versions.items()):
            backup_id = self.backup_name(key)
            recorded = result.indexes.get(backup_id) if backup_id is not None else None
            if backup_id is None or recorded is None:
                continue
            for item in versions:
                version_id = str(item["VersionId"])
                if version_id == recorded.get("version_id"):
                    continue
                if self._version_sha256(key, version_id) != recorded.get("sha256"):
                    log.error("Index key %s holds version %s Ark did not upload.", key, version_id)
                    result.unknown.append(backup_id)
                    break

    # Hiding

    def _hide(
        self, plans: list[BackupPlan], listing: Listing, known: set[str], result: SyncResult
    ) -> None:
        """Hides every current object no kept backup needs, as far as it is Ark's to hide: the
        objects of backups this installation pushed, and contents no foreign backup's index
        names. Backups in the bucket this installation never pushed are foreign; they are
        reported and never hidden, nor is any key of a shape Ark does not write."""
        needed = {key for plan in plans for key, _ in plan.objects}
        needed |= {plan.index_key for plan in plans}
        kept = {plan.backup_id for plan in plans}
        in_bucket = self._backup_names(listing.current) | kept
        to_hide = (in_bucket - kept) & known
        foreign = in_bucket - kept - known
        if in_bucket and len(to_hide) * 2 > len(in_bucket):
            raise ArkError(
                "cloud_failed",
                f"Pruning would hide {len(to_hide)} of {len(in_bucket)} backups in the bucket at"
                " once; Ark hides nothing. Check the backup folder.",
            )
        if foreign:
            log.warning(
                "The bucket holds %d backups this installation never pushed; Ark never hides them.",
                len(foreign),
            )
            result.foreign = sorted(foreign)
        protected = self._foreign_contents(foreign, listing)
        for key in self._hideable(listing, needed, kept | to_hide, protected):
            with self._errors(f"hiding {key}"):
                self.client.delete_object(Bucket=self.settings.bucket, Key=key)

    def _hideable(
        self, listing: Listing, needed: set[str], ours: set[str], protected: set[str] | None
    ) -> list[str]:
        """The current keys to hide: unneeded keys of the backups in ours, and unneeded
        contents unless protected names them or protected is None. Keys of any other shape
        below the managed folders are logged and left."""
        hideable = []
        strange = 0
        for key in sorted(set(listing.current) - needed):
            relative = self._relative(key)
            if not key.startswith(self.settings.prefix) or not relative.startswith(MANAGED):
                continue
            name = self.backup_name(key)
            if name is not None:
                if name in ours:
                    hideable.append(key)
            elif relative.startswith("files/") and content_sha(relative[len("files/") :]):
                if protected is not None and key not in protected:
                    hideable.append(key)
            else:
                strange += 1
        if strange:
            log.warning("The bucket holds %d keys Ark does not write; Ark leaves them.", strange)
        return hideable

    def _foreign_contents(self, foreign: set[str], listing: Listing) -> set[str] | None:
        """The content keys the current index of any foreign backup names, or None when one
        of those indexes cannot be read, so no content is hidden then."""
        protected: set[str] = set()
        for name in sorted(foreign):
            key = self.key(f"{backup_relative(name)}/{INDEX}")
            current = listing.current.get(key)
            if current is None:
                continue
            try:
                index = BackupIndex.model_validate_json(self._version_bytes(key, current[1]))
            except (ArkError, ValueError):
                log.warning(
                    "The index of foreign backup %s cannot be read; Ark hides no contents.", name
                )
                return None
            protected |= {self.key(f"files/{ref.name}") for ref in index.contents.values()}
        return protected

    # Reading back

    def versions(self, key: str) -> list[dict[str, Any]]:
        """Every version of key, newest first, hidden ones included."""
        found: list[dict[str, Any]] = []
        with self._errors(f"listing the versions of {key}"):
            paginator = self.client.get_paginator("list_object_versions")
            for page in paginator.paginate(Bucket=self.settings.bucket, Prefix=key):
                found += [dict(item) for item in page.get("Versions", []) if item["Key"] == key]
        found.sort(
            key=lambda item: (bool(item.get("IsLatest")), item["LastModified"]), reverse=True
        )
        return found

    def _download(self, key: str, version_id: str, target: Path) -> str:
        """Writes one version to target and returns the hash of its bytes; the caller renames
        or removes the file."""
        with self._errors(f"reading {key}"):
            answer = self.client.get_object(
                Bucket=self.settings.bucket, Key=key, VersionId=version_id
            )
            with target.open("wb") as handle:
                return sha256_stream(written(file_chunks(answer["Body"]), handle))[0]

    def _version_sha256(self, key: str, version_id: str) -> str:
        """The hash of one index version, read once per push; an empty string for a version
        too large to be an index."""
        if (key, version_id) not in self._shas:
            try:
                data = self._version_bytes(key, version_id)
            except ArkError as exc:
                if exc.code != "index_too_large":
                    raise
                data = None
            self._shas[(key, version_id)] = hashlib.sha256(data).hexdigest() if data else ""
        return self._shas[(key, version_id)]

    def fetch(
        self,
        key: str,
        target: Path,
        expected_sha256: str | None,
        version_id: str | None = None,
    ) -> bool:
        """Downloads the newest version whose hash matches; without a hash, the newest one.
        With version_id only that version is tried.

        Returns whether a matching version was found. Hidden objects (behind a delete marker)
        are found too, since only versions are read.
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        if version_id is not None:
            candidates = [version_id]
        else:
            candidates = [str(version["VersionId"]) for version in self.versions(key)]
        for candidate in candidates:
            partial = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.partial")
            try:
                digest = self._download(key, candidate, partial)
                if expected_sha256 is None or digest == expected_sha256:
                    partial.replace(target)
                    return True
                log.warning("A version of %s does not match its index; trying an older one.", key)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    partial.unlink()
        return False

    def cloud_indexes(self) -> list[tuple[str, str, int]]:
        """Every backup index key in the bucket, hidden ones included, with its backup folder
        below the prefix and how many versions the key holds. Keys of a shape Ark does not
        write are left out."""
        counts: dict[str, int] = {}
        with self._errors("listing the bucket's versions"):
            paginator = self.client.get_paginator("list_object_versions")
            for page in paginator.paginate(
                Bucket=self.settings.bucket, Prefix=self.settings.prefix
            ):
                for item in page.get("Versions", []):
                    key = str(item["Key"])
                    if key.endswith(f"/{INDEX}") and self.backup_name(key) is not None:
                        counts[key] = counts.get(key, 0) + 1
        return [
            (key, self._relative(key)[: -len(INDEX) - 1], counts[key]) for key in sorted(counts)
        ]

    def choose_index(
        self,
        key: str,
        backup_id: str,
        recorded: dict[str, dict[str, str]] | None = None,
        pin: str | None = None,
        trusted: Sequence[str] | None = None,
    ) -> tuple[str, str, bytes | None]:
        """The version of a backup's index to restore from, with its hash and the signature
        that goes with it, if any.

        The operator's pin wins when given, then the version recorded in /state when its hash
        still matches, then, with trusted keys, the newest version a trusted key signed, and
        otherwise the oldest version. Under object lock the first write of an existing
        backup's index is Ark's own, and someone with the cloud key can only add newer ones;
        when the key holds versions with different contents, the choice is logged with every
        version so the operator can pin another. With trusted keys every choice must carry a
        trusted signature, and the refusal is `index_unsigned`. A version too large to be an
        index is never read.
        """
        versions = self.versions(key)
        small = [item for item in versions if int(item.get("Size", 0)) <= MAX_INDEX_BYTES]
        if len(small) < len(versions):
            log.warning("Index versions of %s larger than an index are left out.", backup_id)
        if not small:
            raise ArkError("not_found", f"The cloud tier holds no backup {backup_id}.", 404)
        chooser = _IndexChooser(self, key, backup_id, small, trusted)
        if pin is not None:
            return chooser.by_pin(pin)
        found = chooser.by_record(_recorded_entry(recorded, backup_id))
        if found is not None:
            return found
        if trusted is not None:
            return chooser.by_trust()
        return chooser.oldest()

    def _version_bytes(self, key: str, version_id: str) -> bytes:
        """One version of an index or signature, refused unread when it is larger than an
        index may be."""
        with self._errors(f"reading {key}"):
            answer = self.client.get_object(
                Bucket=self.settings.bucket, Key=key, VersionId=version_id
            )
            if int(answer.get("ContentLength", 0)) > MAX_INDEX_BYTES:
                answer["Body"].close()
                raise ArkError("index_too_large", f"A version of {key} is larger than an index.")
            return bytes(answer["Body"].read())

    def _signatures(self, key: str) -> list[bytes]:
        """Every version of a signature key, newest first; a version too large to be a
        signature is left out."""
        found = []
        for version in self.versions(key):
            if int(version.get("Size", 0)) > signing.MAX_SIGNATURE_BYTES:
                continue
            found.append(self._version_bytes(key, str(version["VersionId"])))
        return found

    def download_backup(
        self,
        backup_id: str,
        root: Path,
        recorded: dict[str, dict[str, str]] | None = None,
        pin: str | None = None,
        trusted: Sequence[str] | None = None,
    ) -> Layout:
        """Copies one backup, named by its folder name, from the bucket into a local layout
        under root, every object checked against the index, and the index's signature next to
        it when one verifies. recorded is the index record from the cloud state in /state, pin
        the SHA-256 of the index the operator chose, trusted the keys an index must be signed
        by. Raises when no index version is signed by a trusted key, or an object has no
        matching version. Every file is written below root."""
        if not is_backup_dir_name(backup_id):
            raise ArkError("not_found", f"{backup_id!r} is not a backup name.", 404)
        relative = backup_relative(backup_id)
        key = self.key(f"{relative}/{INDEX}")
        version_id, sha, signature = self.choose_index(key, backup_id, recorded, pin, trusted)
        root.mkdir(parents=True, exist_ok=True)
        layout = Layout(root)
        directory = below(root, root / relative)
        if signature is not None:
            write_bytes(below(root, directory / SIGNATURE), signature)
        if not self.fetch(key, below(root, directory / INDEX), sha, version_id=version_id):
            raise ArkError("cloud_failed", f"The index of {backup_id} changed while reading it.")
        index = layout.read_index(directory)
        if index is None or not names_backup(index, backup_id):
            raise ArkError(
                "cloud_failed", f"The index of {backup_id} in the cloud is not a valid index."
            )
        self._download_files(index, relative, directory, layout)
        return layout

    def _download_files(
        self, index: BackupIndex, relative: str, directory: Path, layout: Layout
    ) -> None:
        for item in (index.dump, index.manifest):
            if item is not None and not self.fetch(
                self.key(f"{relative}/{item.name}"),
                below(layout.root, directory / item.name),
                item.stored_sha256,
            ):
                raise ArkError(
                    "cloud_failed", f"No version of {item.name} in the cloud matches its index."
                )
        for ref in index.contents.values():
            target = layout.content_path(ref.name)
            if target.is_file():
                continue
            if not self.fetch(self.key(f"files/{ref.name}"), target, ref.stored_sha256):
                raise ArkError(
                    "cloud_failed", f"No version of content {ref.name} in the cloud matches."
                )


class _IndexChooser:
    """Chooses among the versions of one index key for a restore, reading each version and
    the signature key at most once."""

    def __init__(
        self,
        cloud: S3Cloud,
        key: str,
        backup_id: str,
        versions: list[dict[str, Any]],
        trusted: Sequence[str] | None,
    ) -> None:
        self.cloud = cloud
        self.key = key
        self.backup_id = backup_id
        self.versions = versions
        self.ids = [str(version["VersionId"]) for version in versions]
        self.trusted = trusted
        self._contents: dict[str, bytes] = {}
        self._signatures: list[bytes] | None = None

    def data(self, version_id: str) -> bytes:
        if version_id not in self._contents:
            self._contents[version_id] = self.cloud._version_bytes(self.key, version_id)
        return self._contents[version_id]

    def sha(self, version_id: str) -> str:
        return hashlib.sha256(self.data(version_id)).hexdigest()

    def signature(self, version_id: str) -> bytes | None:
        """A signature from any version of the signature key that verifies this index
        version, under a trusted key when trusted keys are set."""
        if self._signatures is None:
            self._signatures = self.cloud._signatures(self.key[: -len(INDEX)] + SIGNATURE)
        for signature in self._signatures:
            if signing.check(self.data(version_id), signature, self.trusted).valid:
                return signature
        return None

    def chosen(self, version_id: str) -> tuple[str, str, bytes | None]:
        signature = self.signature(version_id)
        if self.trusted is not None and signature is None:
            raise ArkError(
                "index_unsigned",
                f"The chosen index of backup {self.backup_id} in the cloud is not signed by a key"
                " in ARK_TRUSTED_SIGNING_KEYS.",
            )
        return version_id, self.sha(version_id), signature

    def by_pin(self, pin: str) -> tuple[str, str, bytes | None]:
        for version_id in self.ids:
            if self.sha(version_id) == pin:
                return self.chosen(version_id)
        raise ArkError(
            "cloud_failed",
            f"No version of the index of {self.backup_id} in the cloud has the pinned SHA-256.",
        )

    def by_record(self, entry: dict[str, str] | None) -> tuple[str, str, bytes | None] | None:
        """The recorded version when the key still holds it with the recorded hash and, with
        trusted keys, a trusted signature; else None."""
        if entry is None or entry.get("version_id") not in self.ids:
            return None
        version_id = str(entry["version_id"])
        if self.sha(version_id) != entry.get("sha256"):
            return None
        if self.trusted is not None and self.signature(version_id) is None:
            return None
        return self.chosen(version_id)

    def by_trust(self) -> tuple[str, str, bytes | None]:
        for version_id in self.ids:
            if self.signature(version_id) is not None:
                if version_id != self.ids[0]:
                    log.warning(
                        "The newest index version of %s is not signed by a trusted key;"
                        " restoring an older, signed one.",
                        self.backup_id,
                    )
                return self.chosen(version_id)
        raise ArkError(
            "index_unsigned",
            f"No version of the index of backup {self.backup_id} in the cloud is signed by a key"
            " in ARK_TRUSTED_SIGNING_KEYS. Versions, newest first:\n" + self.lines(),
        )

    def oldest(self) -> tuple[str, str, bytes | None]:
        """The oldest version, with a warning listing every version when the key holds more
        than one content. The versions are newest first, so the oldest is the last."""
        version_id = self.ids[-1]
        if len({self.sha(other) for other in self.ids}) > 1:
            log.warning(
                "The index of backup %s in the cloud holds versions with different contents;"
                " restoring the oldest, %s. Pin another by its SHA-256 (%s). Versions, newest"
                " first:\n%s",
                self.backup_id,
                version_id,
                PIN_OPTIONS,
                self.lines(),
            )
        return self.chosen(version_id)

    def lines(self) -> str:
        return "\n".join(
            f"  {version['VersionId']}  uploaded {iso(version['LastModified'])}"
            f"  sha256 {self.sha(str(version['VersionId']))}"
            for version in self.versions
        )


def recorded_indexes(state_dir: Path) -> dict[str, dict[str, str]]:
    """The index record from the cloud state in state_dir, empty when there is none. The
    one-shot restore and the command line read it so a restore on the same server takes the
    versions Ark uploaded."""
    data = read_json(state_dir / "cloud.json")
    return CloudRecord.from_state(data if isinstance(data, dict) else {}, {}).indexes
