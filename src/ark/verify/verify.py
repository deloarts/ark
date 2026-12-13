"""Verify: checks every complete backup against its index.

It needs neither /state nor the age identity, so it runs on the NAS against the synced copy.
With an identity it also decrypts every dump, manifest and content and checks the plaintext.
With trusted signing keys an index no trusted key signed is an error, and its contents are not
checked, since a forged index could name good contents with wrong hashes to get them moved
aside. Without trusted keys an unsigned index is the normal state and passes silently, while a
signature that does not match its own index is an error and its contents are not checked either.
"""

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from pathlib import Path

from ark.crypto.age import open_plain
from ark.errors import ArkError
from ark.proc import file_chunks
from ark.proc import sha256_file
from ark.proc import sha256_stream
from ark.store.layout import Backup
from ark.store.layout import Layout
from ark.store.layout import StoredFile
from ark.store.signed import check_backup

IN_TRANSIT_SECONDS = 6 * 3600


@dataclass
class VerifyReport:
    backups: int = 0
    contents: int = 0
    passed: list[str] = field(default_factory=list)
    damaged: dict[str, str] = field(default_factory=dict)
    missing: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    in_transit: list[str] = field(default_factory=list)
    newest_complete: str | None = None
    too_old: bool = False

    @property
    def ok(self) -> bool:
        return not (self.damaged or self.missing or self.errors or self.too_old)


def _plain_sha(path: Path, identities: list[Path]) -> str:
    with open_plain(path, identities) as handle:
        return sha256_stream(file_chunks(handle))[0]


def _stored_sha(path: Path) -> str | None:
    """The hash of a stored file, or None when it cannot be read: a read error, such as a
    bad sector, counts as damage."""
    try:
        return sha256_file(path)[0]
    except OSError:
        return None


class Verifier:
    def __init__(self, layout: Layout, identities: list[Path]) -> None:
        self.layout = layout
        self.identities = identities
        # Each content's result by name and the stored hash an index recorded for it, since
        # two indexes may record different stored hashes under one name.
        self._contents: dict[tuple[str, str], str | None] = {}

    def _stored(self, directory: Path, item: StoredFile) -> str | None:
        path = directory / item.name
        if not path.is_file():
            return "missing"
        if _stored_sha(path) != item.stored_sha256:
            return "damaged"
        if self.identities:
            try:
                if _plain_sha(path, self.identities) != item.sha256:
                    return "does not decrypt to its plaintext hash"
            except ArkError as exc:
                return exc.message
        return None

    def _content(self, sha: str, name: str, stored_sha: str) -> str | None:
        key = (name, stored_sha)
        if key in self._contents:
            return self._contents[key]
        path = self.layout.content_path(name)
        result: str | None = None
        if not path.is_file():
            result = "missing"
        elif _stored_sha(path) != stored_sha:
            result = "damaged"
        elif self.identities:
            try:
                if _plain_sha(path, self.identities) != sha:
                    result = "damaged"
            except ArkError as exc:
                result = exc.message
        self._contents[key] = result
        return result

    def matched(self) -> set[str]:
        """The content names whose file matched the stored hash some checked index recorded."""
        return {name for (name, _), result in self._contents.items() if result is None}

    def check(self, backup: Backup) -> tuple[list[str], dict[str, str], set[str]]:
        """Returns the problems of the backup's own files, its damaged and its missing
        contents."""
        own = []
        for item in (backup.index.dump, backup.index.manifest):
            if item is None:
                continue
            problem = self._stored(backup.directory, item)
            if problem:
                own.append(f"{backup.id}: {item.name} is {problem}")
        damaged: dict[str, str] = {}
        missing: set[str] = set()
        for sha, ref in backup.index.contents.items():
            problem = self._content(sha, ref.name, ref.stored_sha256)
            if problem == "missing":
                missing.add(ref.name)
            elif problem:
                damaged[ref.name] = sha
        return own, damaged, missing


@dataclass
class _Run:
    """One verify pass: what it checks with and what it found so far."""

    verifier: Verifier
    report: VerifyReport
    now: datetime
    transit_grace: bool
    trusted: Sequence[str] | None
    newest_ok: Backup | None = None

    def young(self, backup: Backup) -> bool:
        return self.transit_grace and self.now.timestamp() - backup.created < IN_TRANSIT_SECONDS

    def signature_allows(self, backup: Backup) -> bool:
        """Records what the backup's signature says and whether its contents may be checked.
        An index no trusted key signed, or whose signature does not match it, is an error and
        neither its files nor its contents are checked or moved: a forged index could name good
        contents with wrong hashes to get them moved aside."""
        signature = check_backup(backup, self.trusted)
        if signature.status == "unsigned" and self.trusted is None:
            return True
        if signature.valid or (self.trusted is None and signature.status == "untrusted"):
            return True
        if self.young(backup) and signature.status == "unsigned":
            self.report.in_transit.append(backup.id)
        else:
            self.report.errors.append(f"{backup.id}: {signature.describe()}")
        return False

    def check(self, backup: Backup) -> None:
        self.report.backups += 1
        if not self.signature_allows(backup):
            return
        own, damaged, missing = self.verifier.check(backup)
        self.report.contents += len(backup.index.contents)
        only_missing = all(problem.endswith(" is missing") for problem in own)
        if self.young(backup) and not damaged and (missing or own) and only_missing:
            self.report.in_transit.append(backup.id)
            return
        self.report.errors.extend(own)
        self.report.damaged.update(damaged)
        self.report.missing |= missing
        if not own and not damaged and not missing:
            self.report.passed.append(backup.id)
            if backup.index.kind == "run" and backup.index.ok:
                self.newest_ok = backup


def verify(
    layout: Layout,
    identities: list[Path],
    now: datetime,
    max_age: float | None = None,
    quarantine: Callable[[str], None] | None = None,
    transit_grace: bool = False,
    trusted: Sequence[str] | None = None,
) -> VerifyReport:
    """Checks every complete backup and reports every index that cannot be read. With
    transit_grace (a synced copy), a backup younger than six hours whose files are still
    arriving counts as in transit instead of failing. trusted lists the public keys an index
    must be signed by; None accepts unsigned indexes. A damaged content is
    handed to quarantine only when no checked index recorded the stored hash its file has."""
    report = VerifyReport()
    run = _Run(Verifier(layout, identities), report, now, transit_grace, trusted)
    backups, unreadable = layout.scan()
    report.errors.extend(f"{path.name}: index.json cannot be read" for path in unreadable)
    for backup in backups:
        run.check(backup)
    if quarantine is not None:
        matched = run.verifier.matched()
        for name in report.damaged:
            if name not in matched:
                quarantine(name)
    newest_ok = run.newest_ok
    if newest_ok is not None:
        report.newest_complete = newest_ok.index.created
    if max_age is not None and (newest_ok is None or now.timestamp() - newest_ok.created > max_age):
        report.too_old = True
    return report


def describe(report: VerifyReport) -> list[str]:
    lines = [f"Checked {report.backups} backups and {report.contents} content references."]
    lines += [f"Error: {line}" for line in report.errors]
    lines += [f"Damaged content: {name}" for name in sorted(report.damaged)]
    lines += [f"Missing content: {name}" for name in sorted(report.missing)]
    lines += [f"In transit: {backup_id}" for backup_id in report.in_transit]
    if report.newest_complete:
        lines.append(f"Newest complete backup: {report.newest_complete}")
    if report.too_old:
        lines.append("Error: the newest complete backup is too old, or there is none.")
    lines.append("OK" if report.ok else "FAILED")
    return lines
