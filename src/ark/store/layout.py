"""The backup folder layout and the documents a backup consists of.

A run directory holds the dump, the manifest, the index and the index's signature. The index
is plaintext, written last right after its signature, and holds everything pruning and verify
need, so neither needs the age identity nor /state. The manifest maps the app's paths to
contents and may be encrypted.
"""

import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import Literal

from pydantic import BaseModel
from pydantic import Field
from pydantic import field_validator
from pydantic import model_validator

from ark.errors import ArkError
from ark.state.atomic import read_json_strict
from ark.timeutil import parse_iso

log = logging.getLogger(__name__)

INDEX = "index.json"
SIGNATURE = "index.json.sig"
FORMAT = 1
IGNORED = {".sync"}

# The names an index may hold. They are checked when an index is parsed, so a name from an
# index can never climb out of the folder it is joined to, wherever the index came from.
RUN_ID_PATTERN = r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z(?:-[1-9]\d{0,5})?"
REVISION_PATTERN = r"[A-Za-z0-9_.-]{1,64}"
BACKUP_DIR_PATTERN = rf"{RUN_ID_PATTERN}(?:_{REVISION_PATTERN})?"
SHA256_PATTERN = r"[0-9a-f]{64}"
CONTENT_NAME_PATTERN = r"([0-9a-f]{2})/([0-9a-f]{64})(?:(?:\.[1-9]\d{0,5})?\.age)?"
RUN_FILE_NAMES = frozenset(
    {"dump.pgdump", "dump.pgdump.age", "manifest.json", "manifest.json.age", INDEX, SIGNATURE}
)
STORED_FILE_NAMES = RUN_FILE_NAMES - {INDEX, SIGNATURE}
_CONTENT_NAME = re.compile(CONTENT_NAME_PATTERN)
_BACKUP_DIR = re.compile(BACKUP_DIR_PATTERN)


def content_sha(name: str) -> str | None:
    """The plaintext hash a content name stands for, or None when the name is not one Ark
    writes: `<2 hex>/<sha256>`, or with encryption `<2 hex>/<sha256>.age` and, for a copy that
    replaced a damaged one, `<2 hex>/<sha256>.<n>.age`."""
    match = _CONTENT_NAME.fullmatch(name)
    if match is None or not match.group(2).startswith(match.group(1)):
        return None
    return match.group(2)


def is_backup_dir_name(name: str) -> bool:
    """Whether a name is one Ark gives a run (`<run id>`) or pre-migration directory
    (`<run id>_<revision>`)."""
    return _BACKUP_DIR.fullmatch(name) is not None


def below(root: Path, path: Path) -> Path:
    """Returns path when it lies below root once every link is resolved, and raises
    otherwise, so a link planted in the folder cannot redirect a write or a move."""
    if not path.resolve().is_relative_to(root.resolve()) or path.resolve() == root.resolve():
        raise ArkError("unsafe_path", f"{path.name} does not lie below {root.name}.")
    return path


class StoredFile(BaseModel):
    """A file of a run directory: its name and the hashes of its plaintext and stored form."""

    name: str

    @field_validator("name")
    @classmethod
    def _known_name(cls, value: str) -> str:
        if value not in STORED_FILE_NAMES:
            raise ValueError("not a file name of a run directory")
        return value

    sha256: str
    size: int
    stored_sha256: str
    stored_size: int


class ContentRef(BaseModel):
    """A content in files/: its name below files/, the hash of its stored form and, for an
    encrypted content, the age recipient it was encrypted to. An encrypted content without a
    recipient was written before Ark recorded it; its recipient is unknown."""

    name: str
    size: int
    stored_sha256: str
    stored_size: int
    recipient: str | None = None

    @field_validator("name")
    @classmethod
    def _content_name(cls, value: str) -> str:
        if content_sha(value) is None:
            raise ValueError("not a content name")
        return value


class BackupIndex(BaseModel):
    format: int = FORMAT
    id: str = Field(pattern=rf"^{RUN_ID_PATTERN}$")
    kind: Literal["run", "pre-migration"]
    trigger: str
    revision: str | None = Field(None, pattern=rf"^{REVISION_PATTERN}$")
    created: str
    ok: bool = True
    database: str
    postgres_version: str
    database_bytes: int = 0
    row_counts: dict[str, int]
    dump: StoredFile
    manifest: StoredFile | None = None
    files: int = 0
    contents: dict[str, ContentRef] = Field(default_factory=dict)
    recipient: str | None = None

    @field_validator("created")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        # Checked here so that a damaged timestamp makes the index unreadable instead of
        # failing every scan when the backups are sorted by it.
        if parse_iso(value) is None:
            raise ValueError("created is not a timestamp")
        return value

    @model_validator(mode="after")
    def _contents_match_their_names(self) -> "BackupIndex":
        for sha, ref in self.contents.items():
            if content_sha(ref.name) != sha:
                raise ValueError("a content's name does not match its hash")
        return self

    @property
    def encrypted(self) -> bool:
        return self.dump.name.endswith(".age")


class ManifestFile(BaseModel):
    source: str
    path: str
    size: int
    sha256: str


class Manifest(BaseModel):
    format: int = FORMAT
    id: str
    created: str
    sources: list[dict[str, Any]]
    files: list[ManifestFile]


@dataclass(frozen=True)
class Backup:
    directory: Path
    index: BackupIndex

    @property
    def id(self) -> str:
        return self.index.id

    @property
    def created(self) -> float:
        moment = parse_iso(self.index.created)
        return moment.timestamp() if moment else 0.0


class Layout:
    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    @property
    def pre_migration(self) -> Path:
        return self.root / "pre-migration"

    @property
    def files(self) -> Path:
        return self.root / "files"

    @property
    def corrupt(self) -> Path:
        return self.files / ".corrupt"

    @property
    def incoming(self) -> Path:
        return self.files / ".incoming"

    def content_path(self, name: str) -> Path:
        """The path of a content, refused unless the name is a content name and the path lies
        below files/."""
        if content_sha(name) is None:
            raise ArkError("unsafe_path", "A content name is not one Ark writes.")
        return below(self.files, self.files / name)

    def backup_dirs(self) -> Iterator[Path]:
        """Every run and pre-migration directory. A missing parent is skipped, but a parent
        that cannot be listed raises: reading it as empty would make every backup in it look
        gone to pruning."""
        for parent in (self.runs, self.pre_migration):
            try:
                entries = sorted(os.scandir(parent), key=lambda entry: entry.name)
            except FileNotFoundError:
                continue
            for entry in entries:
                if entry.name.startswith(".") or entry.name in IGNORED:
                    continue
                if entry.is_dir():
                    yield Path(entry.path)

    def read_index(self, directory: Path) -> BackupIndex | None:
        """The index of a directory, or None when it is missing or damaged."""
        try:
            return self._read_index_strict(directory)
        except (OSError, ValueError):
            log.warning("The index of %s is damaged.", directory.name)
            return None

    def _read_index_strict(self, directory: Path) -> BackupIndex | None:
        data = read_json_strict(directory / INDEX)
        if data is None:
            return None
        return BackupIndex.model_validate(data)

    def scan(self) -> tuple[list[Backup], list[Path]]:
        """Every complete backup, oldest first, and every directory whose index.json is listed
        but cannot be read or parsed.

        A directory without an index is incomplete and in neither list. An unreadable index
        is reported rather than skipped because a backup missing from the first list looks
        pruned: whoever deletes by that list must stop while the second one is not empty.
        """
        found: list[Backup] = []
        unreadable: list[Path] = []
        for directory in self.backup_dirs():
            try:
                names = {child.name for child in directory.iterdir()}
                if INDEX not in names:
                    continue
                index = self._read_index_strict(directory)
            except (OSError, ValueError) as exc:
                log.error("The index of %s cannot be read: %s", directory.name, exc)
                unreadable.append(directory)
                continue
            if index is None:
                # Listed a moment ago but gone now: treat it as unreadable to stay safe.
                unreadable.append(directory)
                continue
            found.append(Backup(directory, index))
        found.sort(key=lambda backup: (backup.created, backup.id))
        return found, unreadable

    def backups(self) -> list[Backup]:
        """Every complete backup, oldest first. Callers that delete use scan() instead."""
        return self.scan()[0]

    def find(self, backup_id: str) -> Backup | None:
        for backup in self.backups():
            if backup.id == backup_id or backup.directory.name == backup_id:
                return backup
        return None
