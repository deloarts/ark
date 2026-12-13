"""The content store, retention and verify on plaintext backups, without Postgres or age."""

import hashlib
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from ark.models.config import Retention
from ark.run.retention import prune
from ark.run.retention import runs_to_prune
from ark.state.atomic import write_json
from ark.store.contents import ContentStore
from ark.store.layout import Backup
from ark.store.layout import BackupIndex
from ark.store.layout import ContentRef
from ark.store.layout import Layout
from ark.store.layout import StoredFile
from ark.timeutil import iso
from ark.verify.verify import verify
from tests.helpers import write


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_backup(layout: Layout, store: ContentStore, created: datetime, *blobs: bytes) -> Backup:
    run_id = created.strftime("%Y-%m-%dT%H-%M-%SZ")
    directory = layout.runs / run_id
    dump = write(directory / "dump.pgdump", b"dump " + run_id.encode())
    contents = {}
    for blob in blobs:
        digest, ref, _ = store.ingest([blob])
        contents[digest] = ref
    index = BackupIndex(
        id=run_id,
        kind="run",
        trigger="scheduled",
        created=iso(created) or "",
        database="app",
        postgres_version="18.1",
        row_counts={},
        dump=StoredFile(
            name="dump.pgdump",
            sha256=sha(dump.read_bytes()),
            size=dump.stat().st_size,
            stored_sha256=sha(dump.read_bytes()),
            stored_size=dump.stat().st_size,
        ),
        contents=contents,
        files=len(blobs),
    )
    write_json(directory / "index.json", index.model_dump())
    return Backup(directory, index)


def test_ingest_stores_each_content_once(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    digest, ref, new = store.ingest([b"hello ", b"world"])
    assert new and digest == sha(b"hello world")
    assert ref.name == f"{digest[:2]}/{digest}"
    assert layout.content_path(ref.name).read_bytes() == b"hello world"
    _, _, again = store.ingest([b"hello world"])
    assert not again
    assert list(layout.incoming.iterdir()) == []


def test_retention_keeps_the_floor(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    backups = [make_backup(layout, store, start + timedelta(days=day)) for day in range(30)]
    retention = Retention(keep_days=7, keep_min=3)
    ok = {backup.id for backup in backups}
    doomed = runs_to_prune(backups, ok, retention)
    assert len(doomed) == 30 - 8
    # Only three succeeded long ago: the floor keeps them whatever their age.
    old_ok = {backup.id for backup in backups[:3]}
    doomed = runs_to_prune(backups, old_ok, retention)
    assert {backup.id for backup in backups[:3]}.isdisjoint({d.id for d in doomed})
    # Nothing succeeded: nothing is pruned.
    assert runs_to_prune(backups, set(), retention) == []


def test_prune_removes_unreferenced_contents(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    old = make_backup(layout, store, start, b"only old", b"shared")
    newer = [
        make_backup(layout, store, start + timedelta(days=20 + day), b"shared") for day in range(3)
    ]
    ok = {old.id, *(backup.id for backup in newer)}
    result = prune(layout, Retention(keep_days=3, keep_min=3), ok, store)
    assert result.removed == [old.id] and result.unreadable == []
    assert not old.directory.exists()
    assert not layout.content_path(old.index.contents[sha(b"only old")].name).exists()
    assert layout.content_path(old.index.contents[sha(b"shared")].name).exists()
    assert sha(b"only old") not in store.catalog


def test_verify_finds_and_quarantines_damage(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    now = datetime(2026, 1, 10, tzinfo=UTC)
    backup = make_backup(layout, store, now - timedelta(hours=10), b"good", b"bad")
    assert verify(layout, [], now, max_age=86400).ok
    bad = backup.index.contents[sha(b"bad")].name
    layout.content_path(bad).write_bytes(b"rotten")
    report = verify(layout, [], now, quarantine=store.quarantine)
    assert list(report.damaged) == [bad]
    assert not layout.content_path(bad).exists()
    assert list(layout.corrupt.iterdir())
    assert sha(b"bad") not in store.catalog


def test_verify_max_age_and_transit(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    store = ContentStore(layout, {}, None)
    now = datetime(2026, 1, 10, tzinfo=UTC)
    make_backup(layout, store, now - timedelta(hours=30), b"a")
    assert verify(layout, [], now, max_age=26 * 3600).too_old
    young = make_backup(layout, store, now - timedelta(hours=1), b"b")
    layout.content_path(young.index.contents[sha(b"b")].name).unlink()
    synced = verify(layout, [], now, max_age=26 * 3600, transit_grace=True)
    assert synced.in_transit == [young.id]
    assert synced.too_old and not synced.missing
    server = verify(layout, [], now)
    assert server.missing and not server.ok


def _encrypted_ref(layout: Layout, data: bytes, recipient: str | None) -> tuple[str, ContentRef]:
    digest = sha(data)
    name = f"{digest[:2]}/{digest}.age"
    write(layout.content_path(name), b"ciphertext of " + data)
    return digest, ContentRef(
        name=name, size=len(data), stored_sha256="0" * 64, stored_size=1, recipient=recipient
    )


def test_a_content_is_reused_only_in_the_form_the_run_writes(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    digest, ref = _encrypted_ref(layout, b"data", "age1old")
    catalog = {digest: ref.model_dump()}
    assert ContentStore(layout, catalog, "age1old").usable(digest) == ref
    assert ContentStore(layout, catalog, "age1new").usable(digest) is None
    assert ContentStore(layout, catalog, None).usable(digest) is None
    plain_digest, plain_ref, _ = ContentStore(layout, {}, None).ingest([b"plain"])
    plain = {plain_digest: plain_ref.model_dump()}
    assert plain_ref.recipient is None
    assert ContentStore(layout, plain, None).usable(plain_digest) == plain_ref
    assert ContentStore(layout, plain, "age1new").usable(plain_digest) is None


def test_an_unknown_recipient_stands_for_the_recipient_of_its_index(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    digest, ref = _encrypted_ref(layout, b"data", None)
    index = BackupIndex(
        id="2026-12-01T00-00-00Z",
        kind="run",
        trigger="scheduled",
        created="2026-12-01T00:00:00Z",
        database="app",
        postgres_version="18.1",
        row_counts={},
        dump=StoredFile(
            name="dump.pgdump.age", sha256="0" * 64, size=1, stored_sha256="0" * 64, stored_size=1
        ),
        contents={digest: ref},
        recipient="age1old",
    )
    kept = [Backup(layout.runs / index.id, index)]
    assert ContentStore(layout, {}, "age1old", kept=kept).usable(digest) == ref
    assert ContentStore(layout, {}, "age1new", kept=kept).usable(digest) is None
    assert ContentStore(layout, {}, None, kept=kept).usable(digest) is None
    # Without an index naming it, an entry of unknown recipient is taken as it is.
    assert ContentStore(layout, {digest: ref.model_dump()}, "age1new").usable(digest) == ref
