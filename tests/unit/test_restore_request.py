"""The one-shot restore's request parsing, journal, problems, gate and folder target."""

import hashlib
import io
import os
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from ark.errors import ArkError
from ark.recovery.gate import settle
from ark.recovery.journal import Journal
from ark.recovery.journal import RestoreEntry
from ark.restore.request import Request
from ark.restore.request import check_fresh
from ark.restore.request import env_name
from ark.restore.request import parse_request
from ark.restore.request import plan_destinations
from ark.restore.restore import Restore
from ark.restore.targets import DirTarget
from ark.restore.targets import FileMode
from ark.restore.targets import RcloneTarget
from ark.restore.targets import partial_name
from ark.run.status import restore_problems
from ark.store.layout import Layout
from ark.store.layout import Manifest
from ark.store.layout import ManifestFile
from tests.helpers import make_settings

NOW = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)


def request_env(**extra: str) -> dict[str, str]:
    env = {
        "ARK_RESTORE_BACKUP": "2026-12-11T02-00-00Z",
        "ARK_RESTORE_CONFIRM": "2026-12-11T02-00-00Z",
        "ARK_RESTORE_REQUEST": "2026-12-12T09:25Z",
    }
    env.update(extra)
    return env


def entry(request: str, state: str, backup: str = "b1") -> RestoreEntry:
    return RestoreEntry.model_validate(
        {
            "request": request,
            "backup": backup,
            "files": "all",
            "state": state,
            "started": request,
            "updated": request,
        }
    )


def test_nothing_requested() -> None:
    assert parse_request({}) is None
    assert parse_request({"ARK_RESTORE_BACKUP": " ", "ARK_RESTORE_FILES": "all"}) is None


def test_a_full_request() -> None:
    request = parse_request(
        request_env(ARK_RESTORE_FILES="missing", ARK_RESTORE_TARGET_MEDIA_ARCHIVE="skip")
    )
    assert request is not None
    assert request.moment == datetime(2026, 12, 12, 9, 25, tzinfo=UTC)
    assert request.files == "missing"
    assert request.targets == {"MEDIA_ARCHIVE": "skip"}
    assert request.safety_backup and not request.allow_incomplete
    assert request.tag == "20261212092500"


@pytest.mark.parametrize(
    "env",
    [
        {"ARK_RESTORE_BACKUP": "b1"},
        request_env(ARK_RESTORE_CONFIRM="b2"),
        request_env(ARK_RESTORE_REQUEST="yesterday"),
        request_env(ARK_RESTORE_REQUEST="2026-12-12T09:25"),
        request_env(ARK_RESTORE_REQUEST="2026-13-12T09:25Z"),
        request_env(ARK_RESTORE_FILES="some"),
        request_env(ARK_RESTORE_SAFETY_BACKUP="no"),
        request_env(ARK_RESTORE_ALLOW_INCOMPLETE="true"),
        request_env(ARK_RESTORE_FROM="cloud", ARK_RESTORE_CLOUD_INDEX_SHA256="abc"),
        request_env(ARK_RESTORE_CLOUD_INDEX_SHA256="a" * 64),
    ],
)
def test_partial_or_inconsistent_requests_are_refused(env: dict[str, str]) -> None:
    with pytest.raises(ArkError) as raised:
        parse_request(env)
    assert raised.value.code == "invalid_request"


def test_the_operator_pins_the_cloud_index() -> None:
    request = parse_request(
        request_env(ARK_RESTORE_FROM="cloud", ARK_RESTORE_CLOUD_INDEX_SHA256=" " + "AB" * 32)
    )
    assert request is not None
    assert request.from_cloud and request.cloud_index_sha256 == "ab" * 32
    unpinned = parse_request(request_env(ARK_RESTORE_FROM="cloud"))
    assert unpinned is not None and unpinned.cloud_index_sha256 is None


def test_nonces_are_recorded_in_one_form() -> None:
    short = parse_request(request_env(ARK_RESTORE_REQUEST="2026-12-12T09:25Z"))
    full = parse_request(request_env(ARK_RESTORE_REQUEST="2026-12-12T09:25:00Z"))
    assert short is not None and full is not None
    assert short.nonce == full.nonce == "2026-12-12T09:25:00Z"


def test_the_nonce_window() -> None:
    request = parse_request(request_env())
    assert request is not None
    check_fresh(request, NOW)
    check_fresh(request, request.moment + timedelta(minutes=60))
    with pytest.raises(ArkError) as raised:
        check_fresh(request, request.moment + timedelta(minutes=61))
    assert raised.value.code == "request_expired"
    check_fresh(request, request.moment - timedelta(minutes=5))
    with pytest.raises(ArkError):
        check_fresh(request, request.moment - timedelta(minutes=6))


def test_env_names_of_sources() -> None:
    assert env_name("media") == "MEDIA"
    assert env_name("pdm-files-2") == "PDM_FILES_2"


def test_a_damaged_journal_is_fatal_for_a_restore(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    assert journal.entries() == []
    journal.path.write_text("{not json")
    with pytest.raises(ArkError) as raised:
        journal.entries()
    assert raised.value.code == "state_damaged"
    assert journal.current_safe() is None


def test_the_journal_keeps_one_entry_per_request(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    first = entry("2026-12-12T09:00Z", "started")
    journal.save(first)
    first.state = "completed"
    journal.save(first)
    journal.save(entry("2026-12-12T09:10Z", "failed"))
    assert [item.state for item in journal.entries()] == ["completed", "failed"]
    assert journal.find("2026-12-12T09:00Z") is not None


def test_restore_problems() -> None:
    waiting = [entry("r1", "awaiting_app_start")]
    assert [p.code for p in restore_problems(waiting, "", True)] == ["restore_needs_app_restart"]
    assert [p.code for p in restore_problems(waiting, "r1", True)] == [
        "restore_needs_app_restart",
        "restore_request_left_set",
    ]
    assert [p.code for p in restore_problems([entry("r1", "files_failed")], "", False)] == [
        "restore_incomplete"
    ]
    running = [entry("r1", "loaded")]
    assert restore_problems(running, "", lock_free=False) == []
    assert [p.code for p in restore_problems(running, "", lock_free=True)] == ["restore_incomplete"]
    assert restore_problems([entry("r1", "completed")], "r2", True) == []


def test_the_gate_completes_a_restore_once_the_database_is_open(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.save(entry("r1", "awaiting_app_start"))
    assert settle(journal, lambda: False) is not None
    assert settle(journal, lambda: True) is None
    latest = journal.latest()
    assert latest is not None and latest.state == "completed" and latest.finished


def test_the_gate_blocks_after_failed_files_until_opened(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.save(entry("r1", "files_failed"))
    assert settle(journal, lambda: False) is not None
    assert settle(journal, lambda: True) is None
    latest = journal.latest()
    assert latest is not None and latest.state == "failed"


def test_the_gate_changes_nothing_when_the_state_is_unknown(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.save(entry("r1", "awaiting_app_start"))
    assert settle(journal, lambda: None) is None
    latest = journal.latest()
    assert latest is not None and latest.state == "awaiting_app_start"


def test_a_failed_later_request_leaves_the_earlier_one_current(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.save(entry("2026-12-12T09:00:00Z", "awaiting_app_start"))
    journal.save(entry("2026-12-12T09:10:00Z", "failed"))
    current = journal.current()
    assert current is not None and current.state == "awaiting_app_start"
    assert [p.code for p in restore_problems(journal.entries(), "", True)] == [
        "restore_needs_app_restart"
    ]
    assert settle(journal, lambda: False) is not None


def test_the_gate_ignores_a_damaged_journal(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.path.write_text("[")
    assert settle(journal, lambda: False) is None


def _write(target: DirTarget, path: str, data: bytes, mode: FileMode = "all") -> str:
    sha = hashlib.sha256(data).hexdigest()
    return target.write(path, io.BytesIO(data), sha, len(data), mode)


def test_folder_target_writes_skips_identical_and_keeps_present(tmp_path: Path) -> None:
    target = DirTarget(tmp_path)
    target.preflight()
    assert _write(target, "a/b/file", b"one") == "written"
    assert (tmp_path / "a" / "b" / "file").read_bytes() == b"one"
    assert _write(target, "a/b/file", b"one") == "identical"
    assert _write(target, "a/b/file", b"two", "missing") == "present"
    assert (tmp_path / "a" / "b" / "file").read_bytes() == b"one"
    assert _write(target, "a/b/file", b"two") == "written"
    assert (tmp_path / "a" / "b" / "file").read_bytes() == b"two"
    assert not list(tmp_path.rglob("*.partial"))


@pytest.mark.parametrize("mode", ["all", "missing"])
def test_a_folder_target_restores_a_name_of_255_bytes(tmp_path: Path, mode: FileMode) -> None:
    name = "n" * 251 + ".txt"
    assert len(name.encode()) == 255
    assert _write(DirTarget(tmp_path), f"a/{name}", b"long", mode) == "written"
    assert (tmp_path / "a" / name).read_bytes() == b"long"
    assert [path.name for path in (tmp_path / "a").iterdir()] == [name]


def test_a_folder_target_truncates_a_partial_left_by_an_interrupted_restore(
    tmp_path: Path,
) -> None:
    leftover = tmp_path / partial_name("file")
    leftover.write_bytes(b"a much longer leftover of an interrupted restore")
    assert partial_name("file") == partial_name("file")
    assert _write(DirTarget(tmp_path), "file", b"new") == "written"
    assert (tmp_path / "file").read_bytes() == b"new"
    assert [path.name for path in tmp_path.iterdir()] == ["file"]


def test_a_failing_folder_write_is_restore_failed(tmp_path: Path) -> None:
    (tmp_path / "file").mkdir()
    (tmp_path / "file" / "inside").write_bytes(b"x")
    with pytest.raises(ArkError) as caught:
        _write(DirTarget(tmp_path), "file", b"new")
    assert caught.value.code == "restore_failed"
    assert caught.value.message.startswith("file: ")


def test_missing_mode_reads_nothing_for_a_present_file(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"kept")

    class Unreadable(io.BytesIO):
        def read(self, *_: object) -> bytes:
            raise AssertionError("read although the file is present")

    sha = hashlib.sha256(b"new").hexdigest()
    assert DirTarget(tmp_path).write("file", Unreadable(), sha, 3, "missing") == "present"
    assert (tmp_path / "file").read_bytes() == b"kept"


def test_folder_target_refuses_a_damaged_content(tmp_path: Path) -> None:
    target = DirTarget(tmp_path)
    (tmp_path / "file").write_bytes(b"good")
    with pytest.raises(ArkError):
        target.write("file", io.BytesIO(b"bad"), hashlib.sha256(b"else").hexdigest(), 3, "all")
    assert (tmp_path / "file").read_bytes() == b"good"
    assert [path.name for path in tmp_path.iterdir()] == ["file"]


def test_folder_target_never_follows_links(tmp_path: Path) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "a").symlink_to(outside)
    target = DirTarget(root)
    with pytest.raises(ArkError):
        _write(target, "a/file", b"data")
    (root / "b").symlink_to(outside / "victim")
    assert _write(target, "b", b"data") == "written"
    assert not (outside / "victim").exists()
    assert not (root / "b").is_symlink()
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("path", ["../escape", "/etc/passwd", ".", "a/../../b"])
def test_folder_target_refuses_unsafe_paths(tmp_path: Path, path: str) -> None:
    with pytest.raises(ArkError):
        _write(DirTarget(tmp_path), path, b"x")


def test_folder_target_preflight(tmp_path: Path) -> None:
    with pytest.raises(ArkError) as raised:
        DirTarget(tmp_path / "missing").preflight()
    assert raised.value.code == "target_unusable"
    DirTarget(tmp_path).preflight()
    assert list(tmp_path.iterdir()) == []


def _manifest(source: dict[str, Any], file_source: str | None = None) -> Manifest:
    return Manifest(
        id="2026-12-11T02-00-00Z",
        created="2026-12-11T02:00:00Z",
        sources=[source],
        files=[
            ManifestFile(source=file_source or str(source["id"]), path="f", size=1, sha256="0" * 64)
        ],
    )


def _request() -> Request:
    request = parse_request(request_env())
    assert request is not None
    return request


@pytest.mark.parametrize(
    "source",
    [
        {"id": "files", "kind": "dir", "path": "/sources/../state", "exclude": []},
        {"id": "files", "kind": "dir", "path": "/state", "exclude": []},
        {"id": "../state", "kind": "dir", "path": "/sources/files", "exclude": []},
        {"id": "a/b", "kind": "s3", "bucket": "b", "endpoint": "http://x"},
    ],
)
def test_the_one_shot_refuses_crafted_manifest_sources(
    tmp_path: Path, source: dict[str, Any]
) -> None:
    settings = make_settings(tmp_path)
    with pytest.raises(ArkError) as raised:
        plan_destinations(_manifest(source), _request(), settings, {})
    assert raised.value.code == "restore_failed"


def test_the_one_shot_targets_a_dir_source_below_the_sources_root(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    source = {"id": "files", "kind": "dir", "path": "/sources/app/files", "exclude": []}
    (destination,), _ = plan_destinations(_manifest(source), _request(), settings, {})
    assert isinstance(destination.target, DirTarget)
    assert destination.target.base == tmp_path / "sources"
    assert destination.target.parts == ["app", "files"]


S3_SOURCE = {
    "id": "media",
    "kind": "s3",
    "endpoint": "http://app-chosen.invalid:9000",
    "bucket": "app-bucket",
    "region": "app-region",
}
S3_WRITE = {
    "ARK_RESTORE_SOURCE_MEDIA_ENDPOINT": "http://operator.example:9000/",
    "ARK_RESTORE_SOURCE_MEDIA_BUCKET": "operator-bucket",
    "ARK_RESTORE_SOURCE_MEDIA_REGION": "eu-central-1",
    "ARK_RESTORE_SOURCE_MEDIA_ACCESS_KEY_ID": "AKIDWRITE",
    "ARK_RESTORE_SOURCE_MEDIA_SECRET_ACCESS_KEY": "write-secret",
}


@pytest.fixture
def resolving(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolves every host name to a private address and an address to itself, so the
    endpoint check needs no DNS."""
    import ipaddress
    import socket

    def resolve(host: str, port: int, **_: object) -> list[object]:
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            address = "10.0.0.5"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


@pytest.mark.usefixtures("resolving")
def test_a_bucket_restore_writes_where_the_operator_says(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    (destination,), notes = plan_destinations(_manifest(S3_SOURCE), _request(), settings, S3_WRITE)
    target = destination.target
    assert isinstance(target, RcloneTarget)
    assert target.base == "dst:operator-bucket"
    assert target.env["RCLONE_CONFIG_DST_ENDPOINT"] == "http://operator.example:9000"
    assert target.env["RCLONE_CONFIG_DST_REGION"] == "eu-central-1"
    assert "app-chosen.invalid" not in "".join(target.env.values())
    assert "the backup read http://app-chosen.invalid:9000 bucket app-bucket" in notes[0]


@pytest.mark.usefixtures("resolving")
@pytest.mark.parametrize(
    "missing", ["ARK_RESTORE_SOURCE_MEDIA_ENDPOINT", "ARK_RESTORE_SOURCE_MEDIA_BUCKET"]
)
def test_a_bucket_restore_needs_the_operator_destination(tmp_path: Path, missing: str) -> None:
    settings = make_settings(tmp_path)
    env = {key: value for key, value in S3_WRITE.items() if key != missing}
    with pytest.raises(ArkError) as raised:
        plan_destinations(_manifest(S3_SOURCE), _request(), settings, env)
    assert raised.value.code == "target_unusable"


@pytest.mark.usefixtures("resolving")
def test_a_bucket_restore_refuses_a_local_endpoint(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    env = {**S3_WRITE, "ARK_RESTORE_SOURCE_MEDIA_ENDPOINT": "http://127.0.0.1:9000"}
    with pytest.raises(ArkError) as raised:
        plan_destinations(_manifest(S3_SOURCE), _request(), settings, env)
    assert raised.value.code == "target_unusable"


@pytest.mark.usefixtures("resolving")
def test_an_azure_restore_takes_container_and_sas_from_the_operator(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    source = {"id": "docs", "kind": "azure", "account": "appacct", "container": "appbox"}
    env = {
        "ARK_RESTORE_SOURCE_DOCS_CONTAINER": "opbox",
        "ARK_RESTORE_SOURCE_DOCS_SAS_URL": "https://operator.blob.core.windows.net/?sp=rwl&sig=x",
    }
    (destination,), notes = plan_destinations(_manifest(source), _request(), settings, env)
    assert isinstance(destination.target, RcloneTarget)
    assert destination.target.base == "dst:opbox"
    assert "Azure account appacct container appbox" in notes[0]


@pytest.mark.parametrize("source_id", ["../escape", "a/b", "UPPER"])
def test_the_cli_restore_refuses_crafted_source_ids(tmp_path: Path, source_id: str) -> None:
    settings = make_settings(tmp_path)
    restore = Restore(settings, Layout(settings.backup_dir), [], out=lambda _: None)
    source = {"id": source_id, "kind": "dir", "path": "/sources/files", "exclude": []}
    with pytest.raises(ArkError) as raised:
        restore._destinations(_manifest(source), tmp_path / "out", {})
    assert raised.value.code == "restore_failed"
    assert not (tmp_path / "escape").exists()


def test_a_folder_target_refuses_a_link_below_its_base(tmp_path: Path) -> None:
    base, outside = tmp_path / "sources", tmp_path / "state"
    (base / "app").mkdir(parents=True)
    outside.mkdir()
    (base / "app" / "files").symlink_to(outside)
    target = DirTarget(base, "app/files")
    with pytest.raises(ArkError) as raised:
        target.preflight()
    assert raised.value.code == "target_unusable"
    with pytest.raises(ArkError) as raised:
        _write(target, "file", b"data")
    assert raised.value.code == "restore_failed"
    assert list(outside.iterdir()) == []


def test_a_folder_target_refuses_a_climbing_relative_folder(tmp_path: Path) -> None:
    with pytest.raises(ArkError):
        DirTarget(tmp_path, "../state")


def test_a_folder_target_creates_its_folder_when_asked(tmp_path: Path) -> None:
    target = DirTarget(tmp_path, "files", create=True)
    assert _write(target, "a/file", b"data") == "written"
    assert (tmp_path / "files" / "a" / "file").read_bytes() == b"data"


def test_a_folder_target_treats_a_fifo_as_different(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "file")
    assert _write(DirTarget(tmp_path), "file", b"data") == "written"
    assert (tmp_path / "file").read_bytes() == b"data"


def _one_shot(tmp_path: Path) -> Any:
    from ark.restore.request import OneShotRestore

    return OneShotRestore(make_settings(tmp_path), _request(), [], None, env={}, out=lambda _: None)


def test_the_trust_check_runs_before_any_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ark.restore import request as module

    restore = _one_shot(tmp_path)
    recovered: list[bool] = []
    monkeypatch.setattr(restore.layout, "find", lambda _id: object())
    monkeypatch.setattr(restore, "_recover", lambda: recovered.append(True))

    def untrusted(*_: object) -> None:
        raise ArkError("untrusted_signature", "not trusted")

    monkeypatch.setattr(module, "require_trusted", untrusted)
    with pytest.raises(ArkError) as raised:
        restore._locked()
    assert raised.value.code == "untrusted_signature"
    assert recovered == []


def test_a_committed_swap_counts_the_kept_database_when_the_server_cannot_answer(
    tmp_path: Path,
) -> None:
    class Unreachable:
        def connect(self, *_: object, **__: object) -> Any:
            raise OSError("down")

    restore = _one_shot(tmp_path)
    restore._owner = Unreachable()
    assert restore._kept_exists("app_kept") is True
