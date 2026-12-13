"""Data safety of pruning, ingest and verify: unreadable indexes, interrupted deletes, orphan
contents and damage, on plaintext backups without Postgres or age."""

import errno
import json
import os
import shutil
from collections.abc import Callable
from collections.abc import Iterable
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

import ark.store.contents as contents_module
from ark.crypto.age import Written
from ark.errors import ArkError
from ark.models.config import Retention
from ark.run.engine import Engine
from ark.run.retention import prune
from ark.run.retention import quarantined
from ark.run.status import compute_problems
from ark.settings import Settings
from ark.state.atomic import write_json
from ark.state.secrets import SecretBox
from ark.state.store import StateStore
from ark.store.contents import ContentStore
from ark.store.layout import INDEX
from ark.store.layout import Backup
from ark.store.layout import Layout
from ark.store.layout import content_sha
from ark.store.layout import is_backup_dir_name
from ark.verify.verify import verify
from tests.helpers import SECRET_KEY
from tests.helpers import make_settings
from tests.helpers import write
from tests.unit.test_store import make_backup
from tests.unit.test_store import sha

START = datetime(2026, 1, 1, tzinfo=UTC)
RETENTION = Retention(keep_days=3, keep_min=3)


def old_and_newer(layout: Layout, store: ContentStore) -> tuple[Backup, list[Backup]]:
    """One backup old enough to be pruned with a content only it names, and three newer."""
    old = make_backup(layout, store, START, b"only old", b"shared")
    newer = [
        make_backup(layout, store, START + timedelta(days=20 + day), b"shared") for day in range(3)
    ]
    return old, newer


def ids(*groups: Iterable[Backup]) -> set[str]:
    return {backup.id for group in groups for backup in group}


def only_old_path(layout: Layout, old: Backup) -> Path:
    return layout.content_path(old.index.contents[sha(b"only old")].name)


def fail_reads_of(monkeypatch: pytest.MonkeyPatch, target: Path, error: OSError) -> None:
    original = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        if self == target:
            raise error
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


# Unreadable indexes


def test_a_garbage_index_stops_the_whole_prune(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    old, newer = old_and_newer(layout, store)
    damaged = newer[0]
    (damaged.directory / INDEX).write_bytes(b"{ not json")
    result = prune(layout, RETENTION, ids([old], newer), store)
    assert result.removed == [] and result.unreadable == [damaged.directory.name]
    assert old.directory.exists() and damaged.directory.exists()
    assert only_old_path(layout, old).exists()


def test_an_index_failing_with_a_read_error_stops_the_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    old, newer = old_and_newer(layout, store)
    fail_reads_of(monkeypatch, old.directory / INDEX, PermissionError(errno.EACCES, "denied"))
    backups, unreadable = layout.scan()
    assert unreadable == [old.directory]
    assert [backup.id for backup in backups] == [backup.id for backup in newer]
    result = prune(layout, RETENTION, ids([old], newer), store)
    assert result.unreadable == [old.directory.name]
    assert old.directory.exists() and only_old_path(layout, old).exists()


def test_an_invalid_index_document_counts_as_unreadable(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    backup = make_backup(layout, store, START, b"a")
    (backup.directory / INDEX).write_text('{"id": "x"}')
    assert layout.scan() == ([], [backup.directory])
    # The lenient reader still reads it as absent.
    assert layout.read_index(backup.directory) is None


def test_an_index_with_a_damaged_timestamp_counts_as_unreadable(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    old, newer = old_and_newer(layout, store)
    data = json.loads((old.directory / INDEX).read_text())
    data["created"] = "2026-13-01T00:00:00Z"
    (old.directory / INDEX).write_text(json.dumps(data))
    backups, unreadable = layout.scan()
    assert unreadable == [old.directory]
    assert ids(backups) == ids(newer)


def test_a_directory_without_an_index_is_incomplete_not_unreadable(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    write(layout.runs / "2026-01-01T00-00-00Z" / "dump.pgdump", b"half")
    assert layout.scan() == ([], [])


def test_verify_reports_an_unreadable_index(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    now = START + timedelta(hours=10)
    backup = make_backup(layout, store, START, b"a")
    (backup.directory / INDEX).write_bytes(b"\x00garbage")
    report = verify(layout, [], now)
    assert not report.ok
    assert report.errors == [f"{backup.directory.name}: index.json cannot be read"]


# Interrupted deletes


def test_a_backup_whose_index_cannot_be_deleted_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    old, newer = old_and_newer(layout, store)
    original = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == old.directory / INDEX:
            raise PermissionError(errno.EACCES, "denied")
        original(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = prune(layout, RETENTION, ids([old], newer), store)
    assert result.removed == []
    assert (old.directory / INDEX).exists() and only_old_path(layout, old).exists()


def test_a_delete_that_stops_part_way_leaves_no_index_and_the_next_run_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    old, newer = old_and_newer(layout, store)

    def stopping_rmtree(path: Path, onexc: Callable[..., object]) -> None:
        """Deletes nothing and reports the directory as failed, like a delete on a bad disk."""
        onexc(os.rmdir, str(path), OSError(errno.EIO, "I/O error"))

    monkeypatch.setattr(shutil, "rmtree", stopping_rmtree)
    result = prune(layout, RETENTION, ids([old], newer), store)
    monkeypatch.undo()
    assert result.removed == [old.id]
    assert old.directory.exists() and not (old.directory / INDEX).exists()
    assert not only_old_path(layout, old).exists()
    assert [backup.id for backup in layout.backups()] == [backup.id for backup in newer]

    settings = make_settings(tmp_path, ARK_BACKUP_DIR=str(tmp_path))
    engine = Engine(settings, StateStore(settings.state_dir, SecretBox(SECRET_KEY)))
    engine._clean(store, keep="")
    assert not old.directory.exists()
    assert all(backup.directory.exists() for backup in newer)


def test_clean_keeps_a_backup_whose_index_cannot_be_stat_ed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    backup = make_backup(layout, store, START, b"a")
    # A failing stat makes exists() and is_file() answer False although the index is listed.
    original_exists, original_is_file = Path.exists, Path.is_file

    def exists(self: Path, *, follow_symlinks: bool = True) -> bool:
        return self.name != INDEX and original_exists(self, follow_symlinks=follow_symlinks)

    def is_file(self: Path, *, follow_symlinks: bool = True) -> bool:
        return self.name != INDEX and original_is_file(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(Path, "is_file", is_file)
    settings = make_settings(tmp_path, ARK_BACKUP_DIR=str(tmp_path))
    engine = Engine(settings, StateStore(settings.state_dir, SecretBox(SECRET_KEY)))
    engine._clean(store, keep="")
    monkeypatch.undo()
    assert (backup.directory / INDEX).is_file()


# Retention edges


def test_prune_without_contents_keeps_every_content(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    old, newer = old_and_newer(layout, store)
    result = prune(layout, RETENTION, ids([old], newer), store, contents=False)
    assert result.removed == [old.id] and not old.directory.exists()
    assert only_old_path(layout, old).exists()
    assert sha(b"only old") in store.catalog


def test_keep_min_above_the_successful_runs_keeps_them_all(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    backups = [make_backup(layout, store, START + timedelta(days=day)) for day in range(10)]
    retention = Retention(keep_days=3, keep_min=5)
    # Only the oldest and the newest succeeded, fewer than keep_min: both stay, and so do the
    # failed runs within keep_days of the newest success.
    ok = ids([backups[0], backups[-1]])
    result = prune(layout, retention, ok, store)
    assert set(result.removed) == ids(backups[1:6])
    assert [backup.id for backup in layout.backups()] == [
        backup.id for backup in [backups[0], *backups[6:]]
    ]


# Ingest


def fake_age(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces age with a stand in whose output, like age's, differs on every call."""

    def write_stream(chunks: Iterable[bytes], target: Path, recipient: str | None) -> Written:
        plain = b"".join(chunks)
        stored = os.urandom(8) + plain
        target.write_bytes(stored)
        return Written(sha(plain), len(plain), sha(stored), len(stored))

    monkeypatch.setattr(contents_module, "write_stream", write_stream)


def test_a_plaintext_orphan_that_matches_is_adopted(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    digest = sha(b"orphan")
    write(layout.content_path(f"{digest[:2]}/{digest}"), b"orphan")
    store = ContentStore(layout, {}, None)
    _, ref, new = store.ingest([b"orphan"])
    assert not new and ref.stored_sha256 == digest
    assert not layout.corrupt.exists()


def test_a_content_in_the_store_that_cannot_be_read_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = Layout(tmp_path)
    digest = sha(b"orphan")
    write(layout.content_path(f"{digest[:2]}/{digest}"), b"orphan")

    def unreadable(path: Path) -> tuple[str, int]:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(contents_module, "sha256_file", unreadable)
    with pytest.raises(ArkError) as caught:
        ContentStore(layout, {}, None).ingest([b"orphan"])
    assert caught.value.code == "write_failed"
    assert "Input/output error" in caught.value.message


def test_a_damaged_plaintext_orphan_is_quarantined_and_replaced(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    digest = sha(b"good")
    name = f"{digest[:2]}/{digest}"
    for _ in range(2):
        write(layout.content_path(name), b"rotten")
        store = ContentStore(layout, {}, None)
        _, _, new = store.ingest([b"good"])
        assert new and layout.content_path(name).read_bytes() == b"good"
        layout.content_path(name).unlink()
    # The second quarantine of the same name does not overwrite the first.
    assert len(list(layout.corrupt.iterdir())) == 2


def test_an_encrypted_orphan_is_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_age(monkeypatch)
    layout = Layout(tmp_path)
    digest = sha(b"plain")
    name = f"{digest[:2]}/{digest}.age"
    write(layout.content_path(name), b"left by a failed run, maybe damaged")
    store = ContentStore(layout, {}, "age1recipient")
    _, ref, new = store.ingest([b"plain"])
    assert new and ref.name == name
    stored = layout.content_path(name).read_bytes()
    assert stored.endswith(b"plain") and ref.stored_sha256 == sha(stored)


def test_an_encrypted_orphan_is_kept_while_an_index_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_age(monkeypatch)
    layout = Layout(tmp_path)
    digest = sha(b"plain")
    name = f"{digest[:2]}/{digest}.age"
    write(layout.content_path(name), b"maybe named by the unreadable index")
    store = ContentStore(layout, {}, "age1recipient", replace_orphans=False)
    _, ref, new = store.ingest([b"plain"])
    assert not new
    assert layout.content_path(name).read_bytes() == b"maybe named by the unreadable index"
    assert ref.stored_sha256 == sha(b"maybe named by the unreadable index")


def test_a_file_a_kept_index_names_is_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_age(monkeypatch)
    layout = Layout(tmp_path)
    first = ContentStore(layout, {}, "age1recipient")
    backup = make_backup(layout, first, START, b"plain")
    ref = backup.index.contents[sha(b"plain")]
    stored = layout.content_path(ref.name).read_bytes()
    # A lost catalog: the kept index alone tells the store about the content.
    store = ContentStore(layout, {}, "age1recipient", kept=layout.backups())
    _, again, new = store.ingest([b"plain"])
    assert not new and again == ref
    assert layout.content_path(ref.name).read_bytes() == stored


def test_a_kept_file_that_no_longer_matches_its_index_is_quarantined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_age(monkeypatch)
    layout = Layout(tmp_path)
    first = ContentStore(layout, {}, "age1recipient")
    backup = make_backup(layout, first, START, b"plain")
    ref = backup.index.contents[sha(b"plain")]
    # The catalog points elsewhere, so ingest meets the file under its name.
    store = ContentStore(layout, {}, "age1recipient", kept=layout.backups())
    store.catalog.clear()
    layout.content_path(ref.name).write_bytes(b"rotten")
    _, fresh, new = store.ingest([b"plain"])
    assert new and fresh.stored_sha256 != ref.stored_sha256
    assert [path.read_bytes() for path in layout.corrupt.iterdir()] == [b"rotten"]


def test_the_saved_catalog_cannot_override_a_kept_index(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    first = ContentStore(layout, {}, None)
    backup = make_backup(layout, first, START, b"a")
    digest = sha(b"a")
    wrong = {digest: {"name": "zz/other", "size": 1, "stored_sha256": "0", "stored_size": 1}}
    store = ContentStore(layout, wrong, None, kept=layout.backups())
    assert store.catalog[digest] == backup.index.contents[digest]


# Verify


def test_a_damaged_content_shared_by_two_backups_fails_both(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    now = START + timedelta(days=1)
    first = make_backup(layout, store, START, b"shared", b"a")
    second = make_backup(layout, store, START + timedelta(hours=1), b"shared", b"b")
    name = first.index.contents[sha(b"shared")].name
    layout.content_path(name).write_bytes(b"rotten")
    moved: list[str] = []
    report = verify(layout, [], now, quarantine=moved.append)
    assert report.damaged == {name: sha(b"shared")}
    assert moved == [name]
    assert report.passed == [] and report.backups == 2
    assert first.id not in report.passed and second.id not in report.passed


@pytest.mark.parametrize("damage", ["dump", "manifest"])
def test_verify_finds_a_damaged_dump_or_manifest(tmp_path: Path, damage: str) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    backup = make_backup(layout, store, START, b"a")
    if damage == "manifest":
        manifest = write(backup.directory / "manifest.json", b"{}")
        index = backup.index.model_copy(
            update={
                "manifest": backup.index.dump.model_copy(
                    update={"name": "manifest.json", "stored_sha256": sha(b"{}")}
                )
            }
        )
        (backup.directory / INDEX).write_text(index.model_dump_json())
        manifest.write_bytes(b"{ changed }")
        expected = f"{backup.id}: manifest.json is damaged"
    else:
        (backup.directory / "dump.pgdump").write_bytes(b"rotten dump")
        expected = f"{backup.id}: dump.pgdump is damaged"
    report = verify(layout, [], START + timedelta(hours=1))
    assert report.errors == [expected] and not report.ok
    (backup.directory / ("manifest.json" if damage == "manifest" else "dump.pgdump")).unlink()
    report = verify(layout, [], START + timedelta(hours=1))
    assert report.errors == [expected.replace("damaged", "missing")]


# Encrypted copies that replace a damaged one


def test_an_encrypted_copy_replacing_a_quarantined_one_takes_a_new_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_age(monkeypatch)
    layout = Layout(tmp_path)
    first = ContentStore(layout, {}, "age1recipient")
    old = make_backup(layout, first, START, b"plain")
    old_ref = old.index.contents[sha(b"plain")]
    layout.content_path(old_ref.name).write_bytes(b"rotten")
    moved: list[str] = []
    store = ContentStore(layout, {}, "age1recipient", kept=layout.backups())
    verify(layout, [], START + timedelta(hours=1), quarantine=store.quarantine)
    assert not layout.content_path(old_ref.name).exists()

    # The next run copies the content again under a numbered name the old index does not use.
    store = ContentStore(layout, store.dump_catalog(), "age1recipient", kept=layout.backups())
    new = make_backup(layout, store, START + timedelta(days=1), b"plain")
    new_ref = new.index.contents[sha(b"plain")]
    assert new_ref.name == f"{old_ref.name[:-4]}.1.age"
    assert new_ref.stored_sha256 != old_ref.stored_sha256

    # Verify reports the old backup's content missing and leaves the fresh copy alone.
    report = verify(layout, [], START + timedelta(days=2), quarantine=moved.append)
    assert report.missing == {old_ref.name} and report.damaged == {}
    assert report.passed == [new.id] and moved == []
    assert layout.content_path(new_ref.name).is_file()

    # A third run reuses the numbered copy.
    store = ContentStore(layout, store.dump_catalog(), "age1recipient", kept=layout.backups())
    _, again, fresh = store.ingest([b"plain"])
    assert again == new_ref and not fresh


def test_verify_keeps_a_file_that_matches_another_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two indexes that record different stored hashes under one name, as backups written
    before numbered copies may: the file matches the newer one and stays."""
    fake_age(monkeypatch)
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, "age1recipient")
    old = make_backup(layout, store, START, b"plain")
    name = old.index.contents[sha(b"plain")].name
    layout.content_path(name).unlink()
    store = ContentStore(layout, {}, "age1recipient")
    new = make_backup(layout, store, START + timedelta(days=1), b"plain")
    assert new.index.contents[sha(b"plain")].name == name
    moved: list[str] = []
    report = verify(layout, [], START + timedelta(days=2), quarantine=moved.append)
    assert report.damaged == {name: sha(b"plain")} and moved == []
    assert report.passed == [new.id]


# Names in an index


def test_an_index_naming_a_path_outside_its_folder_is_unreadable(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    backup = make_backup(layout, store, START, b"a")
    digest = sha(b"a")
    data = backup.index.model_dump()
    for field_name, value in [
        ("contents", {digest: {**data["contents"][digest], "name": "../../state/signing-key.pem"}}),
        ("contents", {digest: {**data["contents"][digest], "name": f"00/{digest}"}}),
        ("contents", {"0" * 64: data["contents"][digest]}),
        ("dump", {**data["dump"], "name": "../../state/signing-key.pem"}),
        ("id", "../escape"),
    ]:
        write_json(backup.directory / INDEX, {**data, field_name: value})
        backups, unreadable = layout.scan()
        assert backups == [] and unreadable == [backup.directory]


def test_content_paths_stay_below_files(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "backups")
    digest = sha(b"a")
    with pytest.raises(ArkError):
        layout.content_path("../state/key")
    outside = tmp_path / "state"
    outside.mkdir()
    layout.files.mkdir(parents=True)
    (layout.files / digest[:2]).symlink_to(outside)
    with pytest.raises(ArkError):
        layout.content_path(f"{digest[:2]}/{digest}")
    store = ContentStore(layout, {}, None)
    with pytest.raises(ArkError):
        store.quarantine(f"{digest[:2]}/{digest}")


def test_content_names_follow_the_pattern() -> None:
    digest = sha(b"a")
    assert content_sha(f"{digest[:2]}/{digest}") == digest
    assert content_sha(f"{digest[:2]}/{digest}.age") == digest
    assert content_sha(f"{digest[:2]}/{digest}.12.age") == digest
    for name in [f"{digest[:2]}/{digest}.1", f"{digest[:2]}/{digest}.0.age", f"ff/{digest}"]:
        assert content_sha(name) is None
    assert is_backup_dir_name("2026-12-13T02-00-00Z") and is_backup_dir_name(
        "2026-12-13T02-00-00Z-2_0042_add.table"
    )
    assert not is_backup_dir_name("..") and not is_backup_dir_name("2026-12-13T02-00-00Z/x")


# Quarantine retention


def test_quarantined_files_go_after_keep_days(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    old, newer = old_and_newer(layout, ContentStore(layout, {}, None))
    store = ContentStore(layout, {}, None, kept=layout.backups())
    for blob in (b"stale", b"recent"):
        digest = sha(blob)
        write(layout.content_path(f"{digest[:2]}/{digest}"), b"rotten")
        store.quarantine(f"{digest[:2]}/{digest}")
    stale = layout.corrupt / f"{sha(b'stale')[:2]}_{sha(b'stale')}"
    week_ago = stale.stat().st_mtime - 7 * 86400
    os.utime(stale, (week_ago, week_ago))
    assert len(quarantined(layout)) == 2
    result = prune(layout, RETENTION, ids([old], newer), store)
    assert result.quarantine_removed == 1
    assert [path.name for path in quarantined(layout)] == [f"{sha(b'recent')[:2]}_{sha(b'recent')}"]


def test_status_reports_quarantined_files(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    state = StateStore(settings.state_dir, SecretBox(SECRET_KEY))
    layout = Layout(settings.backup_dir)
    assert "contents_quarantined" not in codes(settings, state)
    write(layout.corrupt / "ab_cd", b"rotten")
    assert "contents_quarantined" in codes(settings, state)


def codes(settings: Settings, state: StateStore) -> list[str]:
    return [problem.code for problem in compute_problems(settings, state, datetime.now(UTC))]
