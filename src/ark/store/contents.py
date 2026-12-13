"""The content store: every file content once, under the SHA-256 of its plaintext.

A content is streamed into files/.incoming while it is hashed (and encrypted when a recipient
is set), then renamed to files/<2 hex>/<sha256>[.age]. An existing content is never
overwritten while a kept index names it; an encrypted copy that replaces a damaged one a kept
index still names is stored as files/<2 hex>/<sha256>.<n>.age instead. The catalog in /state
remembers each held content and the hash of its stored form; it is a cache, and every run lays
the kept indexes over it, so a content an index names is always known with the hash that index
recorded.
"""

import contextlib
import os
import uuid
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from pathlib import Path

from ark.crypto.age import Written
from ark.crypto.age import write_stream
from ark.errors import ArkError
from ark.proc import sha256_file
from ark.state.atomic import fsync_dir
from ark.store.layout import Backup
from ark.store.layout import ContentRef
from ark.store.layout import Layout

# The catalog as /state keeps it: each content's ContentRef fields under its SHA-256.
Catalog = dict[str, dict[str, str | int]]
# How many numbered copies of one encrypted content may exist side by side.
MAX_COPIES = 1000


class ContentStore:
    def __init__(
        self,
        layout: Layout,
        catalog: Mapping[str, object],
        recipient: str | None,
        kept: Iterable[Backup] = (),
        replace_orphans: bool = True,
    ) -> None:
        """Loads the catalog and lays the contents of the kept backups over it, so a content
        an index names is known with the hash that index recorded and only orphans are left
        for the adoption in ingest. replace_orphans says whether an encrypted orphan may be
        replaced by a fresh copy; a caller passes False while any index cannot be read, since
        that index might name it."""
        self.layout = layout
        self.recipient = recipient
        self.replace_orphans = replace_orphans
        self.catalog: dict[str, ContentRef] = {}
        for sha, value in catalog.items():
            with contextlib.suppress(Exception):
                self.catalog[sha] = ContentRef.model_validate(value)
        self._kept: dict[str, ContentRef] = {}
        # For encrypted contents whose recipient is unknown, the recipients of the indexes
        # that name them, which stand in for it.
        self._assumed: dict[str, set[str | None]] = {}
        for backup in kept:
            for sha, ref in backup.index.contents.items():
                self.catalog[sha] = ref
                self._kept[ref.name] = ref
                if ref.recipient is None:
                    self._assumed.setdefault(ref.name, set()).add(backup.index.recipient)
        self._dirty_dirs: set[str] = set()

    def dump_catalog(self) -> Catalog:
        return {sha: ref.model_dump() for sha, ref in self.catalog.items()}

    def usable(self, sha: str) -> ContentRef | None:
        """The held content for a hash, if it exists in the form this run needs: plaintext
        without a recipient, encrypted to the current recipient with one. A content encrypted
        to another recipient, or kept encrypted after the recipient was removed, is copied
        again, so a backup never needs an identity its dump does not."""
        ref = self.catalog.get(sha)
        if ref is None or not self.suits(ref):
            return None
        if not self.layout.content_path(ref.name).is_file():
            del self.catalog[sha]
            return None
        return ref

    def suits(self, ref: ContentRef) -> bool:
        """Whether a content has the form this run writes. An encrypted content of unknown
        recipient counts as encrypted to the recipient of every kept index that names it, and
        as suitable when no kept index names it."""
        if not ref.name.endswith(".age"):
            return self.recipient is None
        if self.recipient is None:
            return False
        if ref.recipient is not None:
            return ref.recipient == self.recipient
        return self._assumed.get(ref.name, {self.recipient}) == {self.recipient}

    def ingest(self, chunks: Iterable[bytes]) -> tuple[str, ContentRef, bool]:
        """Stores a stream and returns its hash, its content and whether it was new."""
        with _writing("files/.incoming"):
            self.layout.incoming.mkdir(parents=True, exist_ok=True)
        temp = self.layout.incoming / f"{uuid.uuid4().hex}.partial"
        try:
            written = write_stream(chunks, temp, self.recipient)
            existing = self.usable(written.sha256)
            if existing is not None:
                return written.sha256, existing, False
            for name in self._names(written.sha256):
                final = self.layout.content_path(name)
                if final.is_file():
                    adopted = self._adopt(name, final, written.sha256, written.size)
                    if adopted is not None:
                        return written.sha256, adopted, False
                if self.recipient is not None and name in self._kept:
                    # A kept index records another stored hash under this name, and age
                    # output differs on every run, so the copy takes the next free name.
                    continue
                return written.sha256, self._place(temp, final, name, written), True
            raise ArkError("content_names_exhausted", "No free name is left for a content.")
        finally:
            with contextlib.suppress(FileNotFoundError):
                temp.unlink()

    def _names(self, sha: str) -> Iterator[str]:
        """The names a content may take, in order. A plaintext content has one name, since its
        stored form is its plaintext. An encrypted content that replaces a damaged copy a kept
        index still names gets a numbered name, so no index ever names a file whose stored
        hash differs from the one it recorded."""
        base = f"{sha[:2]}/{sha}"
        if self.recipient is None:
            yield base
            return
        yield f"{base}.age"
        for number in range(1, MAX_COPIES):
            yield f"{base}.{number}.age"

    def _place(self, temp: Path, final: Path, name: str, written: Written) -> ContentRef:
        with _writing(name):
            final.parent.mkdir(parents=True, exist_ok=True)
            temp.replace(final)
        self._dirty_dirs.add(str(final.parent))
        ref = ContentRef(
            name=name,
            size=written.size,
            stored_sha256=written.stored_sha256,
            stored_size=written.stored_size,
            recipient=self.recipient,
        )
        self.catalog[written.sha256] = ref
        return ref

    def _adopt(self, name: str, final: Path, sha: str, size: int) -> ContentRef | None:
        """Decides about a file already under a content's name that the catalog does not offer.

        Returns the content to use, or None when the name is not usable as it is. A file a
        kept index names is used when it still has the stored hash that index recorded and is
        quarantined otherwise. A plaintext orphan is adopted when it hashes to its name and
        quarantined otherwise. An encrypted orphan cannot be checked without the identity, and
        age output differs on every run, so it is replaced; only while some index cannot be
        read, and might name it, is it adopted as it is.
        """
        recorded = self._kept.get(name)
        if recorded is not None:
            if not self.suits(recorded):
                # Encrypted to another recipient: it stays for the indexes that name it, and
                # the fresh copy takes the next free name.
                return None
            with _writing(name, "Reading"):
                stored_sha, _ = sha256_file(final)
            if stored_sha == recorded.stored_sha256:
                self.catalog[sha] = recorded
                return recorded
            self.quarantine(name)
            return None
        if not name.endswith(".age"):
            with _writing(name, "Reading"):
                stored_sha, stored_size = sha256_file(final)
            if stored_sha == sha:
                return self._remember(sha, name, size, stored_sha, stored_size)
            self.quarantine(name)
            return None
        if self.replace_orphans:
            return None
        with _writing(name, "Reading"):
            stored_sha, stored_size = sha256_file(final)
        return self._remember(sha, name, size, stored_sha, stored_size)

    def _remember(
        self, sha: str, name: str, size: int, stored_sha: str, stored_size: int
    ) -> ContentRef:
        ref = ContentRef(name=name, size=size, stored_sha256=stored_sha, stored_size=stored_size)
        self.catalog[sha] = ref
        return ref

    def sync(self) -> None:
        """Syncs every directory that received a content, so the renames are durable."""
        for directory in self._dirty_dirs:
            with contextlib.suppress(FileNotFoundError):
                fsync_dir(self.layout.files / directory)
        self._dirty_dirs.clear()

    def quarantine(self, name: str) -> None:
        """Moves a damaged content aside, where verify reports it and nothing reads it. Only a
        content name below files/ is moved, and its modification time is set to the moment of
        the move, from which retention measures how long it stays."""
        source = self.layout.content_path(name)
        target = self.layout.corrupt / name.replace("/", "_")
        with _writing(f"files/.corrupt for {name}"):
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}")
            with contextlib.suppress(FileNotFoundError):
                source.replace(target)
                os.utime(target)
        for sha, ref in list(self.catalog.items()):
            if ref.name == name:
                del self.catalog[sha]

    def clean_incoming(self) -> None:
        if self.layout.incoming.is_dir():
            for leftover in self.layout.incoming.iterdir():
                with contextlib.suppress(FileNotFoundError):
                    leftover.unlink()


@contextlib.contextmanager
def _writing(what: str, action: str = "Writing") -> Iterator[None]:
    """Turns a failing write to the backup folder, or a failing read of a content already
    in it, into write_failed, which ends the run: no other content could be stored either, so
    it is not a failure of the source being read."""
    try:
        yield
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ArkError("write_failed", f"{action} {what} failed: {reason}.") from exc
