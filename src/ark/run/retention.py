"""Retention: which backups and contents a run keeps.

Age is measured from the newest successful backup, not from the clock, and the newest
keep_min successful backups always stay, so a stretch of failed runs never empties the folder.
Pre-migration dumps keep the newest dump of each of the newest revisions. Contents go when no
remaining index names them, and quarantined files keep_days after they were moved aside.
"""

import contextlib
import logging
import shutil
import time
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from ark.models.config import Retention
from ark.state.atomic import fsync_dir
from ark.store.contents import ContentStore
from ark.store.layout import INDEX
from ark.store.layout import Backup
from ark.store.layout import Layout

log = logging.getLogger(__name__)
DAY = 86400.0


def runs_to_prune(runs: list[Backup], ok_ids: set[str], retention: Retention) -> list[Backup]:
    successful = [backup for backup in runs if backup.id in ok_ids]
    if not successful:
        return []
    successful.sort(key=lambda backup: backup.created)
    cutoff = successful[-1].created - retention.keep_days * DAY
    floor = {backup.id for backup in successful[-retention.keep_min :]}
    return [backup for backup in runs if backup.created < cutoff and backup.id not in floor]


def pre_migrations_to_prune(dumps: list[Backup], revisions: int) -> list[Backup]:
    newest: dict[str, Backup] = {}
    for backup in sorted(dumps, key=lambda item: item.created):
        newest[backup.index.revision or ""] = backup
    kept_revisions = sorted(newest.values(), key=lambda item: item.created)[-revisions:]
    kept = {backup.id for backup in kept_revisions}
    return [backup for backup in dumps if backup.id not in kept]


@dataclass
class PruneResult:
    """What a prune did: the ids of the removed backups, and the directories whose index
    could not be read, which stop every deletion of that prune."""

    removed: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    quarantine_removed: int = 0


def prune(
    layout: Layout,
    retention: Retention,
    ok_ids: set[str],
    store: ContentStore | None,
    contents: bool = True,
) -> PruneResult:
    """Removes what retention no longer keeps.

    When any index cannot be read, nothing is removed: the contents only that backup names
    would look unreferenced, and a backup it is would be lost. With contents False the
    backups go but every content stays, which keeps the contents of a run that wrote no index
    until a later run names or prunes them. Quarantined files go with the contents once
    they were moved aside longer than keep_days ago.
    """
    backups, unreadable = layout.scan()
    if unreadable:
        names = [directory.name for directory in unreadable]
        log.error("Pruning nothing: the index of %s cannot be read.", ", ".join(names))
        return PruneResult(unreadable=names)
    runs = [backup for backup in backups if backup.index.kind == "run"]
    dumps = [backup for backup in backups if backup.index.kind == "pre-migration"]
    doomed = runs_to_prune(runs, ok_ids, retention) + pre_migrations_to_prune(
        dumps, retention.pre_migration_revisions
    )
    removed = [backup for backup in doomed if remove_backup(backup)]
    result = PruneResult(removed=[backup.id for backup in removed])
    if contents:
        remaining = [backup for backup in backups if backup not in removed]
        prune_contents(layout, remaining, store)
        result.quarantine_removed = prune_quarantine(layout, retention.keep_days, time.time())
    return result


def remove_backup(backup: Backup) -> bool:
    """Deletes a backup's index first, so a delete that stops part way leaves an incomplete
    directory that the next run removes, never a backup that names contents already pruned.
    Returns whether the index is gone; only then does the backup count as removed."""
    log.info("Pruning backup %s.", backup.id)
    try:
        with contextlib.suppress(FileNotFoundError):
            (backup.directory / INDEX).unlink()
        fsync_dir(backup.directory)
    except OSError as exc:
        log.error("Keeping backup %s: its index could not be deleted: %s", backup.id, exc)
        return False

    def failed(_function: object, path: str, exc: BaseException) -> None:
        log.warning("Could not delete %s while pruning: %s", path, exc)

    shutil.rmtree(backup.directory, onexc=failed)
    if backup.directory.exists():
        log.warning("Backup %s is left without its index; the next run removes it.", backup.id)
    return True


def referenced_names(backups: Iterable[Backup]) -> set[str]:
    return {ref.name for backup in backups for ref in backup.index.contents.values()}


def prune_contents(layout: Layout, remaining: list[Backup], store: ContentStore | None) -> int:
    keep = referenced_names(remaining)
    removed: set[str] = set()
    if not layout.files.is_dir():
        return 0
    for bucket in layout.files.iterdir():
        if not bucket.is_dir() or bucket.name.startswith("."):
            continue
        for item in bucket.iterdir():
            name = f"{bucket.name}/{item.name}"
            if name in keep or not item.is_file():
                continue
            with contextlib.suppress(FileNotFoundError):
                item.unlink()
            removed.add(name)
        with contextlib.suppress(OSError):
            bucket.rmdir()
    if store is not None and removed:
        for sha, ref in list(store.catalog.items()):
            if ref.name in removed:
                del store.catalog[sha]
    return len(removed)


def prune_quarantine(layout: Layout, keep_days: int, now: float) -> int:
    """Removes the files verify or a run moved to files/.corrupt longer than keep_days ago,
    measured from the moment of the move, and returns how many it removed."""
    cutoff = now - keep_days * DAY
    removed = 0
    for item in quarantined(layout):
        with contextlib.suppress(FileNotFoundError):
            if item.stat().st_mtime < cutoff:
                item.unlink()
                removed += 1
    return removed


def quarantined(layout: Layout) -> list[Path]:
    """The files in files/.corrupt; none when the folder is missing or cannot be listed."""
    try:
        return [item for item in layout.corrupt.iterdir() if item.is_file()]
    except OSError:
        return []
