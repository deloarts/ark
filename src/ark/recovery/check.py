"""Checks shared by the restore test, restore and verify."""

import shutil
from pathlib import Path

from ark.crypto.age import open_plain
from ark.errors import ArkError
from ark.postgres.client import compare_counts
from ark.postgres.client import count_rows
from ark.postgres.client import restore_dump
from ark.postgres.cluster import throwaway_cluster
from ark.proc import LIMITS
from ark.proc import Limits
from ark.proc import private_dir
from ark.proc import sha256_file
from ark.store.layout import BackupIndex
from ark.store.layout import Layout

HEADROOM = 1.2
MIN_FREE = 64 * 1024 * 1024


def check_free_space(directory: Path, needed: int) -> None:
    private_dir(directory)
    free = shutil.disk_usage(directory).free
    if free < needed * HEADROOM + MIN_FREE:
        raise ArkError(
            "disk_low",
            f"The restore test needs about {needed // 2**20} MiB free in /state;"
            f" {free // 2**20} MiB are free.",
        )


def restore_into_cluster(
    pg_bin: Path,
    tmp_dir: Path,
    dump: Path,
    identities: list[Path],
    expected: dict[str, int],
    database_bytes: int,
    limits: Limits = LIMITS,
) -> None:
    """Restores a dump into a throwaway cluster and compares its row counts. pg_restore may
    take as long as `limits` allows for a database of this size."""
    check_free_space(tmp_dir, database_bytes)
    with throwaway_cluster(pg_bin, tmp_dir) as cluster:
        with cluster.connect(autocommit=True) as conn:
            conn.execute("CREATE DATABASE restore_test")
        with open_plain(dump, identities) as source:
            restore_dump(
                pg_bin,
                source,
                cluster.conninfo("restore_test"),
                cluster.env(),
                timeout=limits.restore_timeout(database_bytes),
            )
        with cluster.connect("restore_test") as conn:
            actual = count_rows(conn)
    differences = compare_counts(expected, actual)
    if differences:
        raise ArkError(
            "restore_test_failed",
            f"Row counts differ after the restore: {'; '.join(differences[:5])}",
        )


def damaged_contents(layout: Layout, index: BackupIndex) -> list[str]:
    """Names every content of an index that is missing or whose stored form changed."""
    damaged = []
    for ref in index.contents.values():
        path = layout.content_path(ref.name)
        if not path.is_file():
            damaged.append(ref.name)
            continue
        stored_sha, _ = sha256_file(path)
        if stored_sha != ref.stored_sha256:
            damaged.append(ref.name)
    return damaged
