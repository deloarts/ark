"""The one-shot restore against Postgres 18: swap, exactly once, recovery and the gate."""

import hashlib
import io
import os
import secrets
import subprocess
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

from ark.crypto import signing
from ark.errors import ArkError
from ark.models.run import RunRecord
from ark.recovery.gate import database_open
from ark.recovery.journal import Journal
from ark.recovery.journal import RestoreEntry
from ark.restore import database as dbsteps
from ark.restore.request import OneShotRestore
from ark.restore.request import parse_request
from ark.restore.targets import RcloneTarget
from ark.run.engine import Engine
from ark.run.runner import Runner
from ark.store import signed
from ark.store.contents import ContentStore
from ark.store.layout import Manifest
from ark.timeutil import utcnow
from tests.integration.conftest import Database
from tests.integration.conftest import S3Server
from tests.integration.support import backup
from tests.integration.support import local_source
from tests.integration.support import make_engine
from tests.integration.support import put_sources
from tests.integration.support import rewrite_manifest
from tests.integration.support import seed_files

pytestmark = pytest.mark.integration


def nonce(seconds_ago: int = 0) -> str:
    return (utcnow() - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def one_shot(
    engine: Engine, backup_id: str, request: str, out: list[str] | None = None, **extra: str
) -> OneShotRestore:
    env = {
        "ARK_RESTORE_BACKUP": backup_id,
        "ARK_RESTORE_CONFIRM": backup_id,
        "ARK_RESTORE_REQUEST": request,
        **extra,
    }
    parsed = parse_request(env)
    assert parsed is not None

    def safety() -> RunRecord:
        run = engine.new_run("pre-restore")
        return engine.execute(run, housekeeping=False)

    lines = out if out is not None else []
    return OneShotRestore(engine.settings, parsed, [], safety, out=lines.append, lock_wait=5)


def allows(database: Database, name: str | None = None) -> bool | None:
    with database.server.connect(autocommit=True) as conn:
        return dbsteps.allows_connections(conn, name or database.name)


def open_like_the_app(database: Database) -> None:
    with database.server.connect(autocommit=True) as conn:
        dbsteps.set_connections(conn, database.name, True)


def prepared(tmp_path: Path, database: Database) -> tuple[Engine, Path, RunRecord]:
    engine = make_engine(tmp_path, database)
    root = seed_files(engine)
    put_sources(engine, 1, {"id": "db", "kind": "database"}, local_source())
    run = backup(engine)
    assert run.state == "succeeded", run.error
    return engine, root, run


def test_restore_with_the_app_connected_then_the_gate(tmp_path: Path, database: Database) -> None:
    engine, root, run = prepared(tmp_path, database)
    before = database.counts()
    original = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    database.execute("DELETE FROM customers WHERE id % 2 = 0; DROP TABLE audit.events;")
    (root / "0" / "file-0").unlink()
    (root / "1" / "file-1").write_bytes(b"changed")
    (root / "extra").write_bytes(b"made after the backup")

    app = database.connect(autocommit=True)
    app.execute("SELECT 1")
    request = nonce()
    lines: list[str] = []
    assert one_shot(engine, run.id, request, lines).execute() == 0
    with pytest.raises(psycopg.OperationalError):
        app.execute("SELECT 1")
    app.close()

    entry = Journal(engine.settings.state_dir).find(request)
    assert entry is not None and entry.state == "awaiting_app_start"
    assert entry.pre_restore_backup is not None
    assert any(item.trigger == "pre-restore" for item in engine.state.runs())
    assert entry.kept_database is not None and allows(database, entry.kept_database)
    assert allows(database) is False
    for relative, data in original.items():
        assert (root / relative).read_bytes() == data
    assert (root / "extra").read_bytes() == b"made after the backup"

    runner = Runner(engine)
    with pytest.raises(ArkError) as raised:
        runner.start("manual")
    assert raised.value.code == "restore_pending"

    # The same request again does nothing, however often the service starts.
    assert one_shot(engine, run.id, request).execute() == 0
    assert allows(database) is False

    open_like_the_app(database)
    assert database.counts() == before
    runner.settle_restore()
    latest = Journal(engine.settings.state_dir).latest()
    assert latest is not None and latest.state == "completed"
    started = runner.start("manual")
    runner.join(60)
    finished = next(item for item in engine.state.runs() if item.id == started.id)
    assert finished.state == "succeeded", finished.error


def test_an_expired_request_changes_nothing(tmp_path: Path, database: Database) -> None:
    engine, _, run = prepared(tmp_path, database)
    with pytest.raises(ArkError) as raised:
        one_shot(engine, run.id, nonce(seconds_ago=2 * 3600)).execute()
    assert raised.value.code == "request_expired"
    assert Journal(engine.settings.state_dir).entries() == []
    assert allows(database) is True


def test_a_failed_preflight_leaves_the_database_alone(tmp_path: Path, database: Database) -> None:
    engine, _, run = prepared(tmp_path, database)
    database.execute("DELETE FROM customers")
    request = nonce()
    with pytest.raises(ArkError) as raised:
        one_shot(engine, run.id, request, ARK_RESTORE_TARGET_LOCAL=str(tmp_path / "none")).execute()
    assert raised.value.code == "target_unusable"
    assert Journal(engine.settings.state_dir).entries() == []
    assert allows(database) is True
    assert database.counts()["public.customers"] == 0
    with database.server.connect() as conn:
        assert not dbsteps.exists(conn, dbsteps.restore_name(database.name))


UNSAFE_PATHS = ["../x", "/x", "..", "a/\x00b", "a/../../state/evil.bin"]


def _unsafe_path(path: str) -> Callable[[Manifest], None]:
    def change(manifest: Manifest) -> None:
        manifest.files[0].path = path

    return change


@pytest.mark.parametrize("path", UNSAFE_PATHS)
def test_an_unsafe_manifest_path_is_refused_before_anything_changes(
    tmp_path: Path, database: Database, path: str
) -> None:
    engine, _, run = prepared(tmp_path, database)
    rewrite_manifest(engine, run.id, _unsafe_path(path))
    database.execute("DELETE FROM customers WHERE id % 2 = 0")
    changed = database.counts()
    request = nonce()
    with pytest.raises(ArkError) as raised:
        one_shot(engine, run.id, request).execute()
    assert raised.value.code == "restore_failed"
    assert "unsafe path" in raised.value.message and "Nothing was changed" in raised.value.message
    assert Journal(engine.settings.state_dir).entries() == []
    assert not any(item.trigger == "pre-restore" for item in engine.state.runs())
    assert database.counts() == changed
    assert allows(database) is True
    with database.server.connect() as conn:
        assert not dbsteps.exists(conn, dbsteps.restore_name(database.name))


def test_a_database_restore_ignores_an_unsafe_manifest_path(
    tmp_path: Path, database: Database
) -> None:
    engine, _, run = prepared(tmp_path, database)
    before = database.counts()
    rewrite_manifest(engine, run.id, _unsafe_path("../../state/evil.bin"))
    database.execute("DELETE FROM customers")
    assert one_shot(engine, run.id, nonce(), ARK_RESTORE_FILES="none").execute() == 0
    open_like_the_app(database)
    assert database.counts() == before


def test_a_trusting_restore_refuses_an_index_signed_by_another_key(
    tmp_path: Path, database: Database
) -> None:
    key = signing.load_or_create(tmp_path / "state")
    mine = signing.public_text(key.public_key())
    engine = make_engine(tmp_path, database, ARK_TRUSTED_SIGNING_KEYS=mine)
    put_sources(engine, 1, {"id": "db", "kind": "database"})
    run = backup(engine)
    assert run.state == "succeeded", run.error
    stored = engine.layout.find(run.id)
    assert stored is not None and signed.check_backup(stored, (mine,)).valid
    database.execute("DELETE FROM customers")
    forged = stored.index.model_copy(update={"row_counts": {}})
    signed.write_index(stored.directory, forged, signing.load_or_create(tmp_path / "x"))
    with pytest.raises(ArkError) as raised:
        one_shot(engine, run.id, nonce()).execute()
    assert raised.value.code == "index_unsigned"
    assert Journal(engine.settings.state_dir).entries() == []
    assert allows(database) is True
    assert database.counts()["public.customers"] == 0

    signed.write_index(stored.directory, stored.index, key)
    assert one_shot(engine, run.id, nonce()).execute() == 0
    open_like_the_app(database)
    assert database.counts()["public.customers"] == 250


def test_recovery_after_an_interruption_before_the_swap(tmp_path: Path, database: Database) -> None:
    engine, _, run = prepared(tmp_path, database)
    side = dbsteps.restore_name(database.name)
    journal = Journal(engine.settings.state_dir)
    old = nonce(seconds_ago=120)
    with database.server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(side)))
        conn.execute(
            sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                sql.Identifier(side), sql.Literal(f"{dbsteps.SIDE_MARK} {old}")
            )
        )
        dbsteps.set_connections(conn, database.name, False)
    journal.save(
        RestoreEntry(
            request=old, backup=run.id, files="all", state="loaded", started=old, updated=old
        )
    )
    lines: list[str] = []
    assert one_shot(engine, run.id, nonce(), lines, ARK_RESTORE_FILES="none").execute() == 0
    previous = journal.find(old)
    assert previous is not None and previous.state == "failed"
    assert any("Reopened" in line for line in lines)
    assert any("Dropped the database the interrupted request had loaded" in line for line in lines)
    with database.server.connect() as conn:
        assert not dbsteps.exists(conn, side)

    # A request that ended as failed needs a new nonce.
    assert one_shot(engine, run.id, old).execute() == 1


def test_failed_files_keep_the_database_closed_and_resume(
    tmp_path: Path, database: Database
) -> None:
    engine, root, run = prepared(tmp_path, database)
    blocker = root / "0"
    for child in blocker.iterdir():
        child.unlink()
    blocker.rmdir()
    blocker.write_bytes(b"a file where a folder belongs")
    first = nonce(seconds_ago=5)
    assert one_shot(engine, run.id, first).execute() == 1
    journal = Journal(engine.settings.state_dir)
    failed = journal.find(first)
    assert failed is not None and failed.state == "files_failed"
    assert allows(database) is False
    with pytest.raises(ArkError) as raised:
        Runner(engine).start("manual")
    assert raised.value.code == "restore_pending"

    blocker.unlink()
    lines: list[str] = []
    second = nonce()
    assert one_shot(engine, run.id, second, lines).execute() == 0
    assert any("writes the files again" in line for line in lines)
    resumed = journal.find(second)
    assert resumed is not None and resumed.state == "awaiting_app_start"
    assert resumed.kept_database == failed.kept_database
    assert (root / "0" / "file-0").is_file()
    assert allows(database) is False


def test_a_repaired_immutable_file_raises_no_changed_file_afterwards(
    tmp_path: Path, database: Database
) -> None:
    engine, root, run = prepared(tmp_path, database)
    damaged = root / "1" / "file-1"
    original = damaged.read_bytes()
    damaged.write_bytes(b"damaged")
    request = nonce()
    assert one_shot(engine, run.id, request).execute() == 0
    assert damaged.read_bytes() == original
    entry = Journal(engine.settings.state_dir).find(request)
    assert entry is not None and entry.pre_restore_backup is not None
    safety = next(item for item in engine.state.runs() if item.id == entry.pre_restore_backup)
    assert [issue.code for issue in safety.issues] == ["changed_file"]
    assert "1/file-1" not in engine.state.load("file-index")["local"]

    open_like_the_app(database)
    Runner(engine).settle_restore()
    after = backup(engine)
    assert after.state == "succeeded", after.error
    assert after.issues == []


def test_a_restore_to_another_folder_keeps_the_file_index(
    tmp_path: Path, database: Database
) -> None:
    engine, root, run = prepared(tmp_path, database)
    (root / "1" / "file-1").write_bytes(b"changed")
    before = engine.state.load("file-index")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert (
        one_shot(
            engine,
            run.id,
            nonce(),
            ARK_RESTORE_TARGET_LOCAL=str(elsewhere),
            ARK_RESTORE_SAFETY_BACKUP="skip",
        ).execute()
        == 0
    )
    assert (elsewhere / "1" / "file-1").is_file()
    assert engine.state.load("file-index") == before


def test_a_second_restore_drops_the_database_an_earlier_one_kept(
    tmp_path: Path, database: Database
) -> None:
    engine, _, run = prepared(tmp_path, database)
    assert one_shot(engine, run.id, nonce(seconds_ago=5), ARK_RESTORE_FILES="none").execute() == 0
    first = Journal(engine.settings.state_dir).latest()
    assert first is not None and first.kept_database
    open_like_the_app(database)
    assert one_shot(engine, run.id, nonce(), ARK_RESTORE_FILES="none").execute() == 0
    second = Journal(engine.settings.state_dir).latest()
    assert second is not None and second.kept_database != first.kept_database
    with database.server.connect() as conn:
        assert not dbsteps.exists(conn, first.kept_database)
        assert dbsteps.exists(conn, second.kept_database or "")


def test_a_failing_swap_reopens_the_database(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, run = prepared(tmp_path, database)
    real = dbsteps.terminate

    def refusing(conn: Any, name: str) -> int:
        if name == database.name:
            raise ArkError("database_in_use", "refused for the test")
        return real(conn, name)

    monkeypatch.setattr(dbsteps, "terminate", refusing)
    request = nonce()
    with pytest.raises(ArkError):
        one_shot(engine, run.id, request, ARK_RESTORE_FILES="none").execute()
    assert allows(database) is True
    entry = Journal(engine.settings.state_dir).find(request)
    assert entry is not None and entry.state == "failed"
    with database.server.connect() as conn:
        assert not dbsteps.exists(conn, dbsteps.restore_name(database.name))


def test_the_gate_reads_the_database_state(tmp_path: Path, database: Database) -> None:
    assert database_open(database.name) is True
    with database.server.connect(autocommit=True) as conn:
        dbsteps.set_connections(conn, database.name, False)
    assert database_open(database.name) is False
    open_like_the_app(database)
    assert database_open(database.name, {"PGHOST": "127.0.0.1", "PGPORT": "1"}) is None


def test_a_failed_later_request_keeps_the_earlier_restore_in_charge(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, run = prepared(tmp_path, database)
    first = nonce(seconds_ago=5)
    assert one_shot(engine, run.id, first, ARK_RESTORE_FILES="none").execute() == 0

    def broken(*_: object, **__: object) -> str:
        raise ArkError("restore_failed", "broken for the test")

    monkeypatch.setattr(dbsteps, "load", broken)
    with pytest.raises(ArkError):
        one_shot(engine, run.id, nonce(), ARK_RESTORE_FILES="none").execute()
    current = Journal(engine.settings.state_dir).current()
    assert current is not None and current.request == first
    assert current.state == "awaiting_app_start"
    assert allows(database) is False
    with pytest.raises(ArkError) as raised:
        Runner(engine).start("manual")
    assert raised.value.code == "restore_pending"


def test_chained_restores_keep_the_database_from_before_the_first(
    tmp_path: Path, database: Database
) -> None:
    engine, _, run = prepared(tmp_path, database)
    database.execute("INSERT INTO customers (name) VALUES ('written after the backup')")
    assert one_shot(engine, run.id, nonce(seconds_ago=5), ARK_RESTORE_FILES="none").execute() == 0
    first = Journal(engine.settings.state_dir).latest()
    assert first is not None and first.kept_database
    assert one_shot(engine, run.id, nonce(), ARK_RESTORE_FILES="none").execute() == 0
    second = Journal(engine.settings.state_dir).latest()
    assert second is not None and second.kept_database == first.kept_database
    with database.server.connect() as conn:
        kept = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s",
            (f"{database.name}_before_restore_%",),
        ).fetchall()
    assert [row[0] for row in kept] == [first.kept_database]
    with database.server.connect(first.kept_database) as conn:
        row = conn.execute("SELECT count(*) FROM customers").fetchone()
    assert row is not None and row[0] == 251


def test_a_reopened_database_gets_a_full_restore_not_a_resume(
    tmp_path: Path, database: Database
) -> None:
    engine, root, run = prepared(tmp_path, database)
    blocker = root / "0"
    for child in blocker.iterdir():
        child.unlink()
    blocker.rmdir()
    blocker.write_bytes(b"in the way")
    assert one_shot(engine, run.id, nonce(seconds_ago=5)).execute() == 1
    open_like_the_app(database)
    blocker.unlink()
    lines: list[str] = []
    second = nonce()
    assert one_shot(engine, run.id, second, lines).execute() == 0
    assert not any("writes the files again" in line for line in lines)
    entry = Journal(engine.settings.state_dir).find(second)
    assert entry is not None and entry.pre_restore_backup is not None


def test_an_owner_without_superuser_rights(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = database.server
    owner, password = f"own_{uuid.uuid4().hex[:8]}", secrets.token_hex(16)
    name = f"{database.name}x"
    with server.connect(autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN CREATEDB PASSWORD {}").format(
                sql.Identifier(owner), sql.Literal(password)
            )
        )
        conn.execute(
            sql.SQL(
                "CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING 'LATIN1'"
                " LC_COLLATE 'C' LC_CTYPE 'C'"
            ).format(sql.Identifier(name), sql.Identifier(owner))
        )
        conn.execute(sql.SQL("ALTER DATABASE {} SET work_mem = '8MB'").format(sql.Identifier(name)))
        conn.execute(
            sql.SQL('ALTER DATABASE {} SET search_path = "$user", public').format(
                sql.Identifier(name)
            )
        )
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(name), sql.Identifier(database.role)
            )
        )
    try:
        with psycopg.connect(
            host=server.host, port=server.port, user=owner, password=password, dbname=name,
            autocommit=True,
        ) as conn:  # fmt: skip
            conn.execute(
                "CREATE TABLE items (id serial PRIMARY KEY, label text);"
                "INSERT INTO items (label) SELECT 'i' || n FROM generate_series(1, 30) n;"
            )
        monkeypatch.setenv("PGDATABASE", name)
        monkeypatch.setenv("RESTORE_PGUSER", owner)
        monkeypatch.setenv("RESTORE_PGPASSWORD", password)
        app_db = Database(server, name, database.role, database.role_password)
        engine = make_engine(tmp_path, app_db)
        run = backup(engine)
        assert run.state == "succeeded", run.error

        # A superuser session cannot be ended by the owner: the swap fails, the database stays open.
        with server.connect(name):
            with pytest.raises(ArkError) as raised:
                one_shot(engine, run.id, nonce(seconds_ago=5), ARK_RESTORE_FILES="none").execute()
            assert raised.value.code == "database_in_use"
            assert allows(app_db) is True

        app = psycopg.connect(
            host=server.host, port=server.port, user=owner, password=password, dbname=name,
            autocommit=True,
        )  # fmt: skip
        app.execute("SELECT 1")
        assert one_shot(engine, run.id, nonce(), ARK_RESTORE_FILES="none").execute() == 0
        with pytest.raises(psycopg.OperationalError):
            app.execute("SELECT 1")
        app.close()
        with server.connect(autocommit=True) as conn:
            row = conn.execute(
                "SELECT pg_get_userbyid(datdba), pg_encoding_to_char(encoding), datcollate,"
                " datacl::text FROM pg_database WHERE datname = %s",
                (name,),
            ).fetchone()
            settings = conn.execute(
                "SELECT s.setconfig FROM pg_db_role_setting s JOIN pg_database d"
                " ON d.oid = s.setdatabase WHERE d.datname = %s AND s.setrole = 0",
                (name,),
            ).fetchone()
        assert row is not None and row[0] == owner and row[1] == "LATIN1" and row[2] == "C"
        assert database.role in row[3] and "=c/" not in row[3].split(",")[0]
        assert settings is not None and "work_mem=8MB" in settings[0]
        assert any(item.startswith("search_path=") for item in settings[0])
        with psycopg.connect(
            host=server.host, port=server.port, user=owner, password=password, dbname="postgres",
            autocommit=True,
        ) as conn:  # fmt: skip
            dbsteps.set_connections(conn, name, True)
        assert app_db.counts() == {"public.items": 30}
    finally:
        with server.connect(autocommit=True) as conn:
            for (datname,) in conn.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE %s", (f"{name}%",)
            ).fetchall():
                dbsteps.drop(conn, datname)
            conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))


def test_rclone_target_on_a_folder(tmp_path: Path) -> None:
    env = {"PATH": os.environ.get("PATH", ""), "RCLONE_CONFIG": "/nonexistent/rclone.conf"}
    target = RcloneTarget(f":local:{tmp_path / 'missing' / 'prefix'}", env, "folder")
    target.preflight()
    data = b"x" * (3 * 1024 * 1024 + 7)
    sha = hashlib.sha256(data).hexdigest()
    assert target.write("a/file", io.BytesIO(data), sha, len(data), "all") == "written"
    assert (tmp_path / "missing" / "prefix" / "a" / "file").read_bytes() == data
    assert target.write("a/file", io.BytesIO(b"other"), sha, 5, "missing") == "present"
    broken = RcloneTarget("nope:bucket", {"PATH": os.environ.get("PATH", "")}, "nope")
    with pytest.raises(ArkError):
        broken.write("file", io.BytesIO(data), sha, len(data), "all")


def test_rclone_target_never_completes_a_damaged_object(s3_server: S3Server) -> None:
    bucket = s3_server.bucket()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "RCLONE_CONFIG": "/nonexistent/rclone.conf",
        "RCLONE_CONFIG_DST_TYPE": "s3",
        "RCLONE_CONFIG_DST_PROVIDER": "Other",
        "RCLONE_CONFIG_DST_ENV_AUTH": "false",
        "RCLONE_CONFIG_DST_ACCESS_KEY_ID": s3_server.access_key,
        "RCLONE_CONFIG_DST_SECRET_ACCESS_KEY": s3_server.secret_key,
        "RCLONE_CONFIG_DST_ENDPOINT": s3_server.endpoint,
        "RCLONE_CONFIG_DST_FORCE_PATH_STYLE": "true",
    }
    target = RcloneTarget(f"dst:{bucket}/media", env, "bucket")
    target.preflight()
    data = b"x" * (3 * 1024 * 1024 + 7)
    sha = hashlib.sha256(data).hexdigest()
    assert target.write("good", io.BytesIO(data), sha, len(data), "all") == "written"
    damaged = b"y" * len(data)
    with pytest.raises(ArkError):
        target.write("bad", io.BytesIO(damaged), sha, len(damaged), "all")
    keys = {
        item["Key"]
        for item in s3_server.client().list_objects_v2(Bucket=bucket).get("Contents", [])
    }
    assert keys == {"media/good"}


def test_a_cloud_restore_takes_the_recorded_or_pinned_index(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    from ark.cloud.s3 import S3Cloud
    from ark.restore.request import copy_from_cloud

    bucket = s3_server.bucket(lock=True)
    cloud_env = {
        "ARK_CLOUD_ENDPOINT": s3_server.endpoint,
        "ARK_CLOUD_REGION": "us-east-1",
        "ARK_CLOUD_BUCKET": bucket,
        "ARK_CLOUD_ACCESS_KEY_ID": s3_server.access_key,
        "ARK_CLOUD_SECRET_ACCESS_KEY": s3_server.secret_key,
    }
    engine = make_engine(tmp_path, database, None, ARK_AGE_RECIPIENT=age_identity[1], **cloud_env)
    assert engine.settings.cloud is not None
    engine.cloud = S3Cloud(engine.settings.cloud)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    run = backup(engine)
    assert run.cloud == "pushed", run.issues
    local = (engine.layout.runs / run.id / "index.json").read_bytes()
    key = f"{engine.settings.cloud.prefix}runs/{run.id}/index.json"
    s3_server.client().put_object(Bucket=bucket, Key=key, Body=b'{"id": "forged"}')

    def copied(folder: str, **extra: str) -> bytes:
        request = parse_request(
            {
                "ARK_RESTORE_BACKUP": run.id,
                "ARK_RESTORE_CONFIRM": run.id,
                "ARK_RESTORE_REQUEST": nonce(),
                "ARK_RESTORE_FROM": "cloud",
                **extra,
            }
        )
        assert request is not None
        root = copy_from_cloud(settings, request, tmp_path / folder)
        return (root / "runs" / run.id / "index.json").read_bytes()

    # The same server: /state records the version Ark uploaded.
    settings = engine.settings
    assert copied("same-server") == local
    # A fresh machine without that record takes the oldest version, Ark's own, or the pin.
    from tests.helpers import make_settings

    settings = make_settings(tmp_path / "fresh", **cloud_env, ARK_AGE_RECIPIENT=age_identity[1])
    assert copied("unpinned") == local
    pin = hashlib.sha256(local).hexdigest()
    assert copied("pinned", ARK_RESTORE_CLOUD_INDEX_SHA256=pin) == local
    forged_pin = hashlib.sha256(b'{"id": "forged"}').hexdigest()
    with pytest.raises(ArkError) as raised:
        copied("forged", ARK_RESTORE_CLOUD_INDEX_SHA256=forged_pin)
    assert raised.value.code == "cloud_failed"


def _second_identity(tmp_path: Path) -> tuple[Path, str]:
    identity = tmp_path / "second-identity.txt"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.run(
        ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
    ).stdout.strip()
    return identity, recipient


def _mixed_backup(
    tmp_path: Path,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    second: str | None,
) -> tuple[Engine, RunRecord]:
    """A backup whose contents are encrypted to `first` while its dump is written for
    `second`, as an index from before Ark recorded each content's recipient may be."""
    engine = make_engine(tmp_path, database, ARK_AGE_RECIPIENT=first)
    seed_files(engine)
    put_sources(engine, 1, local_source())
    assert backup(engine).state == "succeeded"
    extra = {"ARK_AGE_RECIPIENT": second} if second else {}
    later = make_engine(tmp_path, database, None, **extra)
    with monkeypatch.context() as patch:
        patch.setattr(ContentStore, "suits", lambda self, ref: True)
        run = backup(later)
    assert run.state == "succeeded", run.error
    index = later.layout.find(run.id)
    assert index is not None
    assert all(ref.name.endswith(".age") for ref in index.index.contents.values())
    return later, run


def _refused_before_anything(
    engine: Engine, run: RunRecord, identities: list[Path], database: Database
) -> str:
    database.execute("DELETE FROM customers WHERE id % 2 = 0")
    changed = database.counts()
    request = parse_request(
        {
            "ARK_RESTORE_BACKUP": run.id,
            "ARK_RESTORE_CONFIRM": run.id,
            "ARK_RESTORE_REQUEST": nonce(),
        }
    )
    assert request is not None
    restore = OneShotRestore(engine.settings, request, identities, None, out=print, lock_wait=5)
    with pytest.raises(ArkError) as raised:
        restore.execute()
    assert "Nothing was changed" in raised.value.message
    assert Journal(engine.settings.state_dir).find(request.nonce) is None
    assert database.counts() == changed
    assert allows(database)
    return raised.value.code


def test_encrypted_contents_of_a_plaintext_backup_need_the_identity_before_the_swap(
    tmp_path: Path,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    age_identity: tuple[Path, str],
) -> None:
    engine, run = _mixed_backup(tmp_path, database, monkeypatch, age_identity[1], None)
    assert _refused_before_anything(engine, run, [], database) == "identity_required"


def test_contents_of_an_earlier_recipient_are_refused_before_the_swap(
    tmp_path: Path,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    age_identity: tuple[Path, str],
) -> None:
    new_identity, new_recipient = _second_identity(tmp_path)
    engine, run = _mixed_backup(tmp_path, database, monkeypatch, age_identity[1], new_recipient)
    code = _refused_before_anything(engine, run, [new_identity], database)
    assert code == "decryption_failed"


def test_a_changed_or_removed_recipient_copies_every_content_again(
    tmp_path: Path, database: Database, age_identity: tuple[Path, str]
) -> None:
    engine = make_engine(tmp_path, database, ARK_AGE_RECIPIENT=age_identity[1])
    seed_files(engine)
    put_sources(engine, 1, local_source())
    first = backup(engine)
    assert first.state == "succeeded"
    _, new_recipient = _second_identity(tmp_path)
    rotated = backup(make_engine(tmp_path, database, ARK_AGE_RECIPIENT=new_recipient))
    assert rotated.state == "succeeded" and rotated.files_new == 6
    found = engine.layout.find(rotated.id)
    assert found is not None
    refs = found.index.contents.values()
    assert all(ref.name.endswith(".1.age") and ref.recipient == new_recipient for ref in refs)
    plain = backup(make_engine(tmp_path, database))
    assert plain.state == "succeeded" and plain.files_new == 6
    found = engine.layout.find(plain.id)
    assert found is not None
    assert not any(ref.name.endswith(".age") for ref in found.index.contents.values())


def test_a_pause_refuses_the_restore_before_anything_changes(
    tmp_path: Path, database: Database
) -> None:
    from ark.run.pause import PauseStore

    engine, _, run = prepared(tmp_path, database)
    PauseStore(engine.settings.state_dir).start(utcnow(), 30, "moving the files")
    database.execute("DELETE FROM customers WHERE id % 2 = 0")
    changed = database.counts()
    request = nonce()
    with pytest.raises(ArkError) as raised:
        one_shot(engine, run.id, request).execute()
    assert raised.value.code == "paused"
    assert "ARK_RESTORE_SAFETY_BACKUP=skip" in raised.value.message
    assert Journal(engine.settings.state_dir).find(request) is None
    assert database.counts() == changed and allows(database)
    assert not any(item.trigger == "pre-restore" for item in engine.state.runs())
    skipped = one_shot(engine, run.id, nonce(), ARK_RESTORE_SAFETY_BACKUP="skip")
    assert skipped.execute() == 0
