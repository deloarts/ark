"""The outcome of a cloud push and what /state remembers of the bucket, kept apart from the S3
client so the run imports no boto3.

A backup is named by its folder name everywhere: `<run id>` for a run and
`<run id>_<revision>` for a pre-migration dump, which is unique per backup.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field
from typing import Any

# The prefix of the folders in /state/tmp that hold a backup copied from the cloud tier. Each
# is locked by its process, so the run's sweep removes only those a killed command left.
CLOUD_COPY = "cloud-"
# The state document with the result of the last cloud check, written only by the check at
# the server's start and the cloud test route, so a push never overwrites it.
CLOUD_CHECK = "cloud-check"


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


@dataclass
class CloudRecord:
    """What /state remembers of the bucket between pushes.

    known names every backup this installation pushed. indexes holds per backup the version id
    and hash of the index Ark uploaded. objects maps every object key below the prefix to the
    version Ark uploaded or checked, the retention it set and the stored SHA-256, so a push can
    answer presence from the version listing without reading every object again.
    """

    known: set[str] = field(default_factory=set)
    indexes: dict[str, dict[str, str]] = field(default_factory=dict)
    objects: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_state(cls, cloud: dict[str, Any], objects: dict[str, Any]) -> "CloudRecord":
        """The record from the `cloud` and `cloud-objects` state documents; malformed entries
        are left out, so a damaged document costs a few extra requests and nothing else."""
        known = {str(name) for key in ("backups", "ever") for name in cloud.get(key) or []}
        indexes = _mapping(cloud.get("indexes"))
        entries = _mapping(objects.get("objects"))
        return cls(
            known=known,
            indexes={
                str(key): {str(k): str(v) for k, v in value.items()}
                for key, value in indexes.items()
                if isinstance(value, dict)
            },
            objects={
                str(key): [str(part) for part in value]
                for key, value in entries.items()
                if isinstance(value, list) and len(value) == 3
            },
        )


@dataclass
class SyncResult:
    """The outcome of a push.

    pushed names the backups whose every object is in the bucket. skipped maps a backup that
    was not pushed to the reason. indexes is the record of index versions to keep in /state and
    objects the record of object versions. unknown names the backups whose index key holds a
    version Ark did not upload. foreign names the backups in the bucket that this installation
    neither keeps nor ever pushed; they are never hidden. pending names the backups the push did
    not reach because it stopped on an error, which failed then holds; failed is also set when
    the push went through but hiding stopped. renamed maps a backup id of an older record to
    the folder name that now names it.
    """

    pushed: set[str] = field(default_factory=set)
    skipped: dict[str, str] = field(default_factory=dict)
    indexes: dict[str, dict[str, str]] = field(default_factory=dict)
    objects: dict[str, list[str]] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)
    pending: set[str] = field(default_factory=set)
    failed: str | None = None
    renamed: dict[str, str] = field(default_factory=dict)

    def rename(self, ids: Iterable[str]) -> set[str]:
        """The given backup ids with the ids of an older record replaced by folder names."""
        return {self.renamed.get(backup_id, backup_id) for backup_id in ids}
