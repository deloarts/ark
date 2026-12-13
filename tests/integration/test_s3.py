"""s3 sources through rclone and the cloud tier, against an S3 server with object lock."""

import argparse
import dataclasses
import hashlib
import json
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from ark import cli
from ark.cloud.result import CloudRecord
from ark.cloud.s3 import S3Cloud
from ark.cloud.s3 import recorded_indexes
from ark.crypto import signing
from ark.errors import ArkError
from ark.models.config import BackupConfig
from ark.models.config import Retention
from ark.restore.restore import Restore
from ark.run.engine import Engine
from ark.settings import CloudSettings
from ark.store import signed
from ark.store.layout import BackupIndex
from ark.verify.verify import verify
from tests.helpers import write
from tests.integration.conftest import Database
from tests.integration.conftest import S3Server
from tests.integration.support import backup
from tests.integration.support import local_source
from tests.integration.support import make_engine
from tests.integration.support import put_sources
from tests.integration.support import seed_files

pytestmark = pytest.mark.integration


def test_s3_source(tmp_path: Path, database: Database, s3_server: S3Server) -> None:
    bucket = s3_server.bucket()
    client = s3_server.client()
    for number in range(4):
        client.put_object(Bucket=bucket, Key=f"data/{number}.bin", Body=f"object {number}".encode())
    client.put_object(Bucket=bucket, Key="data/backups/old.zip", Body=b"excluded")
    client.put_object(Bucket=bucket, Key="other/x", Body=b"outside the prefix")
    engine = make_engine(tmp_path, database)
    put_sources(
        engine,
        1,
        {
            "id": "bucket",
            "kind": "s3",
            "endpoint": s3_server.endpoint,
            "bucket": bucket,
            "prefix": "data/",
            "exclude": ["backups/"],
            "path_style": True,
            "access_key_id": s3_server.access_key,
            "secret_access_key": s3_server.secret_key,
        },
    )
    run = backup(engine)
    assert run.state == "succeeded", run.error
    assert run.files_total == 4
    assert backup(engine).files_new == 0
    client.put_object(Bucket=bucket, Key="data/0.bin", Body=b"overwritten")
    assert backup(engine).files_new == 1


def make_cloud(s3_server: S3Server, bucket: str, lock_days: int = 2) -> S3Cloud:
    return S3Cloud(
        CloudSettings(
            endpoint=s3_server.endpoint,
            region="us-east-1",
            bucket=bucket,
            prefix="app/",
            access_key_id=s3_server.access_key,
            secret_access_key=s3_server.secret_key,
            lock_days=lock_days,
        )
    )


def test_cloud_check_refuses_a_bucket_without_lock(s3_server: S3Server) -> None:
    cloud = make_cloud(s3_server, s3_server.bucket(lock=False))
    with pytest.raises(ArkError) as raised:
        cloud.check()
    assert raised.value.code == "cloud_failed"


def test_cloud_tier(
    tmp_path: Path,
    database: Database,
    s3_server: S3Server,
    age_identity: tuple[Path, str],
) -> None:
    identity, recipient = age_identity
    bucket = s3_server.bucket(lock=True)
    cloud = make_cloud(s3_server, bucket)
    cloud.check()
    engine = make_engine(tmp_path, database, cloud, ARK_AGE_RECIPIENT=recipient)
    engine.state.set_config(BackupConfig(retention=Retention(keep_days=3, keep_min=3)))
    seed_files(engine)
    put_sources(engine, 1, local_source())
    first = backup(engine)
    assert first.state == "succeeded", first.error
    assert first.cloud == "pushed"
    client = s3_server.client()
    keys = {item["Key"] for item in client.list_objects_v2(Bucket=bucket)["Contents"]}
    assert f"app/runs/{first.id}/index.json" in keys
    assert f"app/runs/{first.id}/dump.pgdump.age" in keys
    assert all(not key.startswith("app/files/") or key.endswith(".age") for key in keys)
    head = client.head_object(Bucket=bucket, Key=f"app/runs/{first.id}/index.json")
    assert head["ObjectLockRetainUntilDate"] > datetime.now(UTC)

    # An attacker with the key overwrites the dump; the restore still finds the good version.
    dump_key = f"app/runs/{first.id}/dump.pgdump.age"
    client.put_object(Bucket=bucket, Key=dump_key, Body=b"garbage")
    restored_root = tmp_path / "from-cloud"
    layout = cloud.download_backup(
        first.id, restored_root, recorded_indexes(engine.settings.state_dir)
    )
    assert verify(layout, [identity], datetime.now(UTC)).ok
    database.execute("TRUNCATE customers")
    Restore(engine.settings, layout, [identity], out=lambda _: None).run(
        first.id, None, {}, yes=True
    )
    assert database.counts()["public.customers"] == 250

    # Pruned backups are hidden behind delete markers, never deleted.
    import shutil

    shutil.rmtree(engine.layout.runs / first.id)
    second = backup(engine)
    assert second.cloud == "pushed", second.issues
    current = {item["Key"] for item in client.list_objects_v2(Bucket=bucket)["Contents"]}
    assert f"app/runs/{first.id}/index.json" not in current
    versions = client.list_object_versions(Bucket=bucket, Prefix=f"app/runs/{first.id}/")
    assert versions.get("DeleteMarkers")
    assert versions.get("Versions")


def test_an_empty_backup_folder_never_hides_the_cloud_history(
    tmp_path: Path,
    database: Database,
    s3_server: S3Server,
    age_identity: tuple[Path, str],
) -> None:
    _, recipient = age_identity
    bucket = s3_server.bucket(lock=True)
    engine = make_engine(
        tmp_path / "old", database, make_cloud(s3_server, bucket), ARK_AGE_RECIPIENT=recipient
    )
    first = backup(engine)
    assert first.cloud == "pushed", first.issues

    # A new server: empty backup folder and state, the same bucket. Run ids are start times,
    # so the second run must start in a later second.
    time.sleep(1.1)
    fresh = make_engine(
        tmp_path / "new", database, make_cloud(s3_server, bucket), ARK_AGE_RECIPIENT=recipient
    )
    run = backup(fresh)
    assert run.cloud == "pushed", run.issues
    foreign = [issue.message for issue in run.issues if issue.code == "cloud_foreign"]
    assert len(foreign) == 1 and first.id in foreign[0]
    client = s3_server.client()
    current = {item["Key"] for item in client.list_objects_v2(Bucket=bucket)["Contents"]}
    assert f"app/runs/{first.id}/index.json" in current
    assert f"app/runs/{first.id}/dump.pgdump.age" in current
    old = BackupIndex.model_validate_json(
        (engine.layout.runs / first.id / "index.json").read_bytes()
    )
    assert {f"app/files/{ref.name}" for ref in old.contents.values()} <= current


def test_an_unreadable_index_hides_nothing_in_the_cloud(
    tmp_path: Path,
    database: Database,
    s3_server: S3Server,
    age_identity: tuple[Path, str],
) -> None:
    _, recipient = age_identity
    bucket = s3_server.bucket(lock=True)
    engine = make_engine(
        tmp_path, database, make_cloud(s3_server, bucket), ARK_AGE_RECIPIENT=recipient
    )
    seed_files(engine)
    put_sources(engine, 1, local_source())
    runs = []
    for _ in range(2):
        runs.append(backup(engine))
        assert runs[-1].cloud == "pushed", runs[-1].issues
        time.sleep(1.1)
    first = engine.layout.find(runs[0].id)
    assert first is not None
    (first.directory / "index.json").write_bytes(b"\x00 damaged on disk")

    third = backup(engine)
    assert third.cloud == "pushed", third.issues
    assert "index_unreadable" in {issue.code for issue in third.issues}
    client = s3_server.client()
    current = {item["Key"] for item in client.list_objects_v2(Bucket=bucket)["Contents"]}
    assert f"app/runs/{first.id}/index.json" in current
    assert f"app/runs/{first.id}/dump.pgdump.age" in current
    versions = client.list_object_versions(Bucket=bucket, Prefix=f"app/runs/{first.id}/")
    assert not versions.get("DeleteMarkers")


def cloud_engine(
    tmp_path: Path, database: Database, s3_server: S3Server, recipient: str
) -> tuple[Engine, S3Cloud, str]:
    """An engine with a cloud tier that keeps every backup, and its bucket. The cloud starts
    switched off so a test can make backups that were never pushed."""
    bucket = s3_server.bucket(lock=True)
    cloud = make_cloud(s3_server, bucket)
    engine = make_engine(tmp_path, database, None, ARK_AGE_RECIPIENT=recipient)
    engine.state.set_config(BackupConfig(retention=Retention(keep_days=30, keep_min=3)))
    seed_files(engine)
    put_sources(engine, 1, local_source())
    return engine, cloud, bucket


def keys_in(s3_server: S3Server, bucket: str) -> set[str]:
    listed = s3_server.client().list_objects_v2(Bucket=bucket)
    return {item["Key"] for item in listed.get("Contents", [])}


def assert_no_index_without_its_objects(engine: Engine, s3_server: S3Server, bucket: str) -> None:
    keys = keys_in(s3_server, bucket)
    for backup_item in engine.layout.backups():
        index = backup_item.index
        if f"app/runs/{index.id}/index.json" not in keys:
            continue
        assert f"app/runs/{index.id}/{index.dump.name}" in keys
        if index.manifest is not None:
            assert f"app/runs/{index.id}/{index.manifest.name}" in keys
        for ref in index.contents.values():
            assert f"app/files/{ref.name}" in keys


def content_of(engine: Engine, backup_id: str, plain: bytes) -> Path:
    stored = engine.layout.find(backup_id)
    assert stored is not None
    return engine.layout.content_path(stored.index.contents[hashlib.sha256(plain).hexdigest()].name)


def test_a_missing_content_skips_only_the_backup_that_needs_it(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    first = backup(engine)
    assert first.state == "succeeded", first.error
    # The second run no longer names file-1, and its content goes missing before any push.
    (engine.settings.sources_root / "local" / "1" / "file-1").unlink()
    content_of(engine, first.id, b"content 1" * 100).unlink()
    time.sleep(1.1)
    engine.cloud = cloud
    second = backup(engine)
    assert second.state == "succeeded", second.error
    assert second.cloud == "failed"
    issues = [issue.message for issue in second.issues if issue.code == "cloud_failed"]
    assert len(issues) == 1 and first.id in issues[0] and second.id not in issues[0]
    keys = keys_in(s3_server, bucket)
    assert f"app/runs/{second.id}/index.json" in keys
    assert f"app/runs/{first.id}/index.json" not in keys
    assert_no_index_without_its_objects(engine, s3_server, bucket)
    state = engine.state.load("cloud")
    assert state["backups"] == [second.id]
    assert set(state["indexes"]) == {second.id}


def test_a_damaged_local_content_is_never_uploaded(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    first = backup(engine)
    assert first.state == "succeeded", first.error
    damaged = content_of(engine, first.id, b"content 2" * 100)
    data = bytearray(damaged.read_bytes())
    data[-1] ^= 0xFF
    damaged.write_bytes(bytes(data))
    engine.cloud = cloud
    result = cloud.sync(engine.layout)
    assert result.skipped.keys() == {first.id}
    assert "does not match its hash" in result.skipped[first.id]
    assert not result.pushed
    keys = keys_in(s3_server, bucket)
    assert f"app/files/{damaged.name}" not in keys
    assert not any(key.endswith("index.json") for key in keys)


def test_a_push_that_stops_halfway_leaves_no_index_without_its_objects(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    first = backup(engine)
    write(engine.settings.sources_root / "local" / "new", b"a content only the second has")
    time.sleep(1.1)
    second = backup(engine)
    assert first.state == second.state == "succeeded"
    stored = engine.layout.find(first.id)
    assert stored is not None
    # Contents shared by both backups go up with the first, so the second fails on its own.
    first_uploads = len({ref.name for ref in stored.index.contents.values()}) + 3
    original = cloud.client.put_object
    calls = []

    def failing(**kwargs: Any) -> Any:
        calls.append(kwargs["Key"])
        # The first backup's objects and its index go up, then one more object.
        if len(calls) > first_uploads + 2:
            raise ClientError({"Error": {"Code": "SlowDown", "Message": "try later"}}, "PutObject")
        return original(**kwargs)

    # The test swaps the client's method for a failing one; mypy refuses assigning methods.
    cloud.client.put_object = failing  # type: ignore[method-assign]
    engine.cloud = cloud
    third = backup(engine)
    assert third.cloud == "failed"
    assert any(issue.code == "cloud_failed" for issue in third.issues)
    assert_no_index_without_its_objects(engine, s3_server, bucket)
    keys = keys_in(s3_server, bucket)
    assert f"app/runs/{first.id}/index.json" in keys
    assert f"app/runs/{second.id}/index.json" not in keys
    assert first.id in engine.state.load("cloud")["indexes"]

    cloud.client.put_object = original  # type: ignore[method-assign]  # as above
    time.sleep(1.1)
    fourth = backup(engine)
    assert fourth.cloud == "pushed", fourth.issues
    assert_no_index_without_its_objects(engine, s3_server, bucket)
    assert f"app/runs/{second.id}/index.json" in keys_in(s3_server, bucket)


def test_objects_are_locked_in_compliance_mode_whatever_the_bucket_default(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    s3_server.client().put_object_lock_configuration(
        Bucket=bucket,
        ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}},
        },
    )
    engine.cloud = cloud
    run = backup(engine)
    assert run.cloud == "pushed", run.issues
    client = s3_server.client()
    for key in keys_in(s3_server, bucket):
        assert client.head_object(Bucket=bucket, Key=key)["ObjectLockMode"] == "COMPLIANCE"


def forge_index(s3_server: S3Server, bucket: str, key: str, original: bytes) -> str:
    """Uploads a newer version of an index, as someone holding the cloud key could."""
    forged = json.loads(original)
    forged["row_counts"] = {"public.customers": 1}
    body = json.dumps(forged).encode()
    s3_server.client().put_object(Bucket=bucket, Key=key, Body=body)
    return hashlib.sha256(body).hexdigest()


def test_a_forged_newer_index_is_ignored_for_the_oldest_one(
    tmp_path: Path,
    database: Database,
    s3_server: S3Server,
    age_identity: tuple[Path, str],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    local = (engine.layout.runs / first.id / "index.json").read_bytes()
    local_sha = hashlib.sha256(local).hexdigest()
    recorded = recorded_indexes(engine.settings.state_dir)
    assert recorded[first.id]["sha256"] == local_sha
    key = f"app/runs/{first.id}/index.json"
    forged_sha = forge_index(s3_server, bucket, key, local)

    time.sleep(1.1)
    second = backup(engine)
    unknown = [issue.message for issue in second.issues if issue.code == "cloud_index_unknown"]
    assert len(unknown) == 1 and first.id in unknown[0]
    # The push puts Ark's index back on top and records that version.
    assert recorded_indexes(engine.settings.state_dir)[first.id]["sha256"] == local_sha
    current = s3_server.client().get_object(Bucket=bucket, Key=key)["Body"].read()
    assert current == local

    # Without a record the oldest version wins, with a warning that lists every version.
    caplog.clear()
    oldest = cloud.download_backup(first.id, tmp_path / "unpinned")
    assert (oldest.runs / first.id / "index.json").read_bytes() == local
    warned = [record.getMessage() for record in caplog.records if "oldest" in record.getMessage()]
    assert len(warned) == 1 and local_sha in warned[0] and forged_sha in warned[0]
    forged = cloud.download_backup(first.id, tmp_path / "forged-pin", None, forged_sha)
    assert (
        forged_sha
        == hashlib.sha256((forged.runs / first.id / "index.json").read_bytes()).hexdigest()
    )

    # The cloud listing marks the backup with more than one index version.
    settings = dataclasses.replace(engine.settings, cloud=cloud.settings)
    capsys.readouterr()
    args = argparse.Namespace(from_cloud=True, list=True, index_sha256=None, backup=None)
    assert cli._restore(settings, args) == 0
    assert f"{first.id}  (3 index versions)" in capsys.readouterr().out.splitlines()

    by_state = cloud.download_backup(first.id, tmp_path / "by-state", recorded)
    assert (by_state.runs / first.id / "index.json").read_bytes() == local
    by_pin = cloud.download_backup(first.id, tmp_path / "by-pin", None, local_sha)
    assert (by_pin.runs / first.id / "index.json").read_bytes() == local
    assert verify(by_pin, [age_identity[0]], datetime.now(UTC)).ok
    with pytest.raises(ArkError):
        cloud.download_backup(first.id, tmp_path / "wrong-pin", None, "0" * 64)


def test_trusted_keys_skip_a_forged_newer_index_for_the_signed_one(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    mine = signing.public_text(signing.load_or_create(engine.settings.state_dir).public_key())
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    directory = engine.layout.runs / first.id
    local = (directory / "index.json").read_bytes()
    sig_key = f"app/runs/{first.id}/index.json.sig"
    client = s3_server.client()
    assert (
        client.get_object(Bucket=bucket, Key=sig_key)["Body"].read()
        == (directory / "index.json.sig").read_bytes()
    )

    # Someone with the cloud key uploads a newer index and a newer signature by their own key.
    forged = BackupIndex.model_validate_json(local).model_copy(
        update={"row_counts": {"public.customers": 1}}
    )
    forged_bytes = signed.index_bytes(forged)
    forger = signing.load_or_create(tmp_path / "forger")
    time.sleep(1.1)
    client.put_object(Bucket=bucket, Key=sig_key, Body=signing.sign(forger, forged_bytes))
    client.put_object(Bucket=bucket, Key=f"app/runs/{first.id}/index.json", Body=forged_bytes)

    # A fresh server without the record: without trusted keys the oldest version wins,
    # trusted keys pick the newest version Ark signed.
    oldest = cloud.download_backup(first.id, tmp_path / "unpinned")
    assert (oldest.runs / first.id / "index.json").read_bytes() == local
    restored = cloud.download_backup(first.id, tmp_path / "trusted", trusted=(mine,))
    assert (restored.runs / first.id / "index.json").read_bytes() == local
    assert verify(restored, [age_identity[0]], datetime.now(UTC), trusted=(mine,)).ok
    # Trusting only the forger's key would take the forged one, never an unsigned guess.
    forger_public = signing.public_text(forger.public_key())
    taken = cloud.download_backup(first.id, tmp_path / "forger", trusted=(forger_public,))
    assert (taken.runs / first.id / "index.json").read_bytes() == forged_bytes
    # A pin to an index no trusted key signed is refused.
    with pytest.raises(ArkError) as raised:
        cloud.download_backup(
            first.id,
            tmp_path / "pinned",
            None,
            hashlib.sha256(forged_bytes).hexdigest(),
            (mine,),
        )
    assert raised.value.code == "index_unsigned"
    other = signing.public_text(signing.load_or_create(tmp_path / "other").public_key())
    with pytest.raises(ArkError) as raised:
        cloud.download_backup(first.id, tmp_path / "nobody", trusted=(other,))
    assert raised.value.code == "index_unsigned"


def test_an_index_planted_before_the_first_push_needs_the_record_or_a_pin(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    first = backup(engine)
    assert first.state == "succeeded", first.error
    local = (engine.layout.runs / first.id / "index.json").read_bytes()
    key = f"app/runs/{first.id}/index.json"
    forge_index(s3_server, bucket, key, local)

    engine.cloud = cloud
    time.sleep(1.1)
    second = backup(engine)
    assert second.cloud == "pushed", second.issues
    assert "cloud_index_unknown" in {issue.code for issue in second.issues}
    recorded = recorded_indexes(engine.settings.state_dir)
    assert recorded[first.id]["sha256"] == hashlib.sha256(local).hexdigest()
    # The planted version is the oldest, so only the record or a pin finds Ark's own.
    planted = cloud.download_backup(first.id, tmp_path / "unpinned")
    assert (planted.runs / first.id / "index.json").read_bytes() != local
    restored = cloud.download_backup(first.id, tmp_path / "by-state", recorded)
    assert (restored.runs / first.id / "index.json").read_bytes() == local
    pin = recorded[first.id]["sha256"]
    pinned = cloud.download_backup(first.id, tmp_path / "by-pin", None, pin)
    assert (pinned.runs / first.id / "index.json").read_bytes() == local


def test_a_lost_state_adopts_the_matching_index_versions(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, _ = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    recorded = recorded_indexes(engine.settings.state_dir)
    state = engine.state.load("cloud")
    state.pop("indexes")
    engine.state.save("cloud", state)
    time.sleep(1.1)
    second = backup(engine)
    assert second.cloud == "pushed", second.issues
    assert "cloud_index_unknown" not in {issue.code for issue in second.issues}
    adopted = recorded_indexes(engine.settings.state_dir)[first.id]
    assert adopted["version_id"] == recorded[first.id]["version_id"]


def count_calls(cloud: S3Cloud, name: str) -> list[dict[str, Any]]:
    """Records the keyword arguments of every call of one client method."""
    calls: list[dict[str, Any]] = []
    original = getattr(cloud.client, name)

    def recording(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return original(**kwargs)

    setattr(cloud.client, name, recording)
    return calls


def test_presence_comes_from_the_listing_and_the_s3_checksum(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    assert engine.state.load("cloud-objects")["objects"]

    # The second push answers presence from the record and the listing alone.
    heads = count_calls(cloud, "head_object")
    puts = count_calls(cloud, "put_object")
    time.sleep(1.1)
    second = backup(engine)
    assert second.cloud == "pushed", second.issues
    assert not heads
    assert {call["Key"] for call in puts} <= {
        f"app/runs/{second.id}/{name}"
        for name in ("index.json", "index.json.sig", "dump.pgdump.age", "manifest.json.age")
    }

    # Without the record, S3's checksum confirms the objects and nothing goes up again.
    engine.state.save("cloud-objects", {})
    heads.clear()
    puts.clear()
    result = cloud.sync(engine.layout, CloudRecord.from_state(engine.state.load("cloud"), {}))
    assert result.failed is None and not result.skipped
    assert heads and not puts

    # A body replaced with copied metadata is not Ark's object: it goes up again.
    path = content_of(engine, first.id, b"content 1" * 100)
    key = f"app/files/{path.relative_to(engine.layout.files).as_posix()}"
    client = s3_server.client()
    head = client.head_object(Bucket=bucket, Key=key)
    client.put_object(
        Bucket=bucket, Key=key, Body=b"x" * path.stat().st_size, Metadata=head["Metadata"]
    )
    puts.clear()
    result = cloud.sync(engine.layout, CloudRecord.from_state(engine.state.load("cloud"), {}))
    assert key in {call["Key"] for call in puts}
    assert client.get_object(Bucket=bucket, Key=key)["Body"].read() == path.read_bytes()


def test_a_failed_hiding_step_keeps_the_push_record(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, _ = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    time.sleep(1.1)
    second = backup(engine)
    time.sleep(1.1)
    third = backup(engine)
    assert third.cloud == "pushed", third.issues
    import shutil

    shutil.rmtree(engine.layout.runs / first.id)

    def refusing(**kwargs: Any) -> None:
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteObject")

    cloud.client.delete_object = refusing  # type: ignore[method-assign,assignment]  # a failing hide
    time.sleep(1.1)
    fourth = backup(engine)
    assert fourth.cloud == "failed"
    assert any("hiding" in issue.message for issue in fourth.issues)
    state = engine.state.load("cloud")
    assert fourth.id in state["indexes"] and fourth.id in state["backups"]
    assert {second.id, third.id, fourth.id} <= set(state["ever"])


def test_pre_migration_dumps_are_pushed_pruned_restored_and_verified_by_folder_name(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    from ark.run.runner import Runner

    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    pre = Runner(engine).pre_migration("rev1")
    assert pre.state == "succeeded", pre.error
    name = f"{pre.id}_rev1"
    time.sleep(1.1)
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    assert f"app/pre-migration/{name}/index.json" in keys_in(s3_server, bucket)
    state = engine.state.load("cloud")
    assert name in state["indexes"] and name in state["backups"]

    # Restore and verify take the folder name that the cloud listing shows.
    assert ("app/pre-migration/" + name + "/index.json", f"pre-migration/{name}", 1) in (
        cloud.cloud_indexes()
    )
    recorded = recorded_indexes(engine.settings.state_dir)
    layout = cloud.download_backup(name, tmp_path / "copy", recorded)
    assert verify(layout, [age_identity[0]], datetime.now(UTC)).ok
    assert layout.find(name) is not None

    # A record from before folder names named the dump by its run id; it still restores, and
    # the next push renames it.
    state["indexes"][pre.id] = state["indexes"].pop(name)
    state["backups"] = [pre.id if item == name else item for item in state["backups"]]
    state["ever"] = [pre.id if item == name else item for item in state["ever"]]
    engine.state.save("cloud", state)
    old_form = recorded_indexes(engine.settings.state_dir)
    assert cloud.download_backup(name, tmp_path / "old-form", old_form).find(name) is not None

    # Retention prunes the dump: the next push hides it instead of refusing.
    import shutil

    shutil.rmtree(engine.layout.pre_migration / name)
    time.sleep(1.1)
    second = backup(engine)
    assert second.cloud == "pushed", second.issues
    assert f"app/pre-migration/{name}/index.json" not in keys_in(s3_server, bucket)
    saved = engine.state.load("cloud")
    assert pre.id not in saved["ever"] and name in saved["ever"]
    assert name in saved["indexes"] and pre.id not in saved["indexes"]


def test_foreign_and_strange_keys_never_block_hiding(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    engine, cloud, bucket = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    runs = []
    for _ in range(3):
        runs.append(backup(engine))
        assert runs[-1].cloud == "pushed", runs[-1].issues
        time.sleep(1.1)
    client = s3_server.client()
    client.put_object(Bucket=bucket, Key="app/runs/2020-01-01T00-00-00Z/dump.pgdump", Body=b"x")
    client.put_object(Bucket=bucket, Key="app/runs/evil/index.json", Body=b"{}")
    import shutil

    shutil.rmtree(engine.layout.runs / runs[0].id)
    run = backup(engine)
    assert run.cloud == "pushed", run.issues
    assert "cloud_foreign" in {issue.code for issue in run.issues}
    keys = keys_in(s3_server, bucket)
    assert f"app/runs/{runs[0].id}/index.json" not in keys
    assert "app/runs/2020-01-01T00-00-00Z/dump.pgdump" in keys
    assert "app/runs/evil/index.json" in keys
    assert all(relative != "runs/evil" for _, relative, _ in cloud.cloud_indexes())
    with pytest.raises(ArkError) as raised:
        cloud.download_backup("../evil", tmp_path / "evil")
    assert raised.value.code == "not_found"


def test_a_sole_unrecorded_index_restores_and_large_versions_are_never_read(
    tmp_path: Path,
    database: Database,
    s3_server: S3Server,
    age_identity: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ark.cloud import s3

    engine, cloud, _ = cloud_engine(tmp_path, database, s3_server, age_identity[1])
    engine.cloud = cloud
    first = backup(engine)
    assert first.cloud == "pushed", first.issues
    local = (engine.layout.runs / first.id / "index.json").read_bytes()
    sole = cloud.download_backup(first.id, tmp_path / "unpinned")
    assert (sole.runs / first.id / "index.json").read_bytes() == local
    pin = hashlib.sha256(local).hexdigest()
    pinned = cloud.download_backup(first.id, tmp_path / "pinned", None, pin)
    assert (pinned.runs / first.id / "index.json").read_bytes() == local

    monkeypatch.setattr(s3, "MAX_INDEX_BYTES", 16)
    with pytest.raises(ArkError) as raised:
        cloud.download_backup(first.id, tmp_path / "large", None, pin)
    assert raised.value.code == "not_found"


def test_verify_cloud_fails_on_an_empty_tier_and_on_max_age(
    tmp_path: Path, database: Database, s3_server: S3Server, age_identity: tuple[Path, str]
) -> None:
    identity, recipient = age_identity
    engine, cloud, _ = cloud_engine(tmp_path, database, s3_server, recipient)
    settings = dataclasses.replace(engine.settings, cloud=cloud.settings)
    assert cli._verify_cloud(settings, [identity], None) == 1
    engine.cloud = cloud
    run = backup(engine)
    assert run.cloud == "pushed", run.issues
    assert cli._verify_cloud(settings, [identity], None) == 0
    assert cli._verify_cloud(settings, [identity], 3600) == 0
    time.sleep(2.1)
    assert cli._verify_cloud(settings, [identity], 1) == 1
