import logging
import os
import socket
import subprocess
from pathlib import Path

import pytest
from pydantic import TypeAdapter
from pydantic import ValidationError

from ark.errors import ArkError
from ark.models.sources import DirSource
from ark.models.sources import S3Source
from ark.models.sources import Source
from ark.models.sources import public_view
from ark.sources import readers
from ark.sources.readers import DirReader
from ark.sources.readers import check_endpoint
from ark.sources.readers import error_class
from tests.helpers import write

SOURCES = TypeAdapter(list[Source])


@pytest.mark.parametrize("path", ["/data", "/sources", "/sources/../etc", "relative"])
def test_dir_path_must_be_below_sources(path: str) -> None:
    with pytest.raises(ValidationError):
        SOURCES.validate_python([{"id": "x", "kind": "dir", "path": path}])


def test_azure_refuses_account_keys() -> None:
    base = {"id": "az", "kind": "azure", "account": "a", "container": "c"}
    with pytest.raises(ValidationError):
        SOURCES.validate_python(
            [{**base, "sas_url": "DefaultEndpointsProtocol=https;AccountKey=x"}]
        )
    with pytest.raises(ValidationError):
        SOURCES.validate_python([{**base, "account_key": "x", "sas_url": "https://a/c?sig=1"}])
    SOURCES.validate_python(
        [{**base, "sas_url": "https://a.blob.core.windows.net/c?sv=1&sp=rl&sig=x"}]
    )


@pytest.mark.parametrize("permissions", ["", "rwl", "racwdl", "w"])
def test_azure_sas_must_be_read_and_list_only(permissions: str) -> None:
    query = f"sv=1&sp={permissions}&sig=x" if permissions else "sv=1&sig=x"
    with pytest.raises(ValidationError):
        SOURCES.validate_python(
            [
                {
                    "id": "az",
                    "kind": "azure",
                    "account": "a",
                    "container": "c",
                    "sas_url": f"https://a.blob.core.windows.net/c?{query}",
                }
            ]
        )


def test_public_view_hides_secrets() -> None:
    (source,) = SOURCES.validate_python(
        [
            {
                "id": "s3",
                "kind": "s3",
                "endpoint": "http://x",
                "bucket": "b",
                "access_key_id": "id",
                "secret_access_key": "hidden-secret",
            }
        ]
    )
    view = public_view(source)
    assert "secret_access_key" not in view
    assert view["secret_access_key_configured"] is True
    assert "hidden-secret" not in repr(source)


def test_dir_reader_skips_links_partials_and_excludes(tmp_path: Path) -> None:
    root = tmp_path / "local"
    write(root / "a" / "one", b"1")
    write(root / "two", b"22")
    write(root / "upload.partial", b"x")
    write(root / "skip" / "old", b"x")
    write(tmp_path / "outside", b"secret")
    (root / "link").symlink_to(tmp_path / "outside")
    (root / "dirlink").symlink_to(tmp_path)
    os.mkfifo(root / "fifo")
    source = DirSource(id="local", kind="dir", path="/sources/local", exclude=["skip/"])
    reader = DirReader(source, tmp_path)
    entries = reader.list()
    assert [entry.path for entry in entries] == ["a/one", "two"]
    with reader.open(entries[0]) as handle:
        assert handle.read() == b"1"
    assert reader.read_key(entries[0], 1) == entries[0].key
    write(root / "a" / "one", b"changed")
    with reader.open(entries[0]) as handle:
        handle.read()
    # A file changed after the listing is taken as it was read.
    key = reader.read_key(entries[0], 7)
    assert key is not None and key != entries[0].key and key[0] == 7


def test_dir_reader_refuses_a_file_that_changed_while_it_was_read(tmp_path: Path) -> None:
    root = tmp_path / "sources" / "app" / "files"
    write(root / "file", b"data")
    reader = _dir_reader(tmp_path)
    (entry,) = reader.list()
    with reader.open(entry) as handle:
        assert handle.read() == b"data"
        with (root / "file").open("ab") as appended:
            appended.write(b" more")
    assert reader.read_key(entry, 4) is None
    with reader.open(entry) as handle:
        assert handle.read() == b"data more"
    assert reader.read_key(entry, 4) is None


def _dir_reader(tmp_path: Path, path: str = "/sources/app/files") -> DirReader:
    return DirReader(DirSource(id="files", kind="dir", path=path), tmp_path / "sources")


def _secret(tmp_path: Path) -> Path:
    outside = tmp_path / "state"
    write(outside / "key", b"secret")
    return outside


@pytest.mark.parametrize("method", ["check", "list"])
def test_dir_reader_refuses_a_linked_source_folder(tmp_path: Path, method: str) -> None:
    outside = _secret(tmp_path)
    (tmp_path / "sources" / "app").mkdir(parents=True)
    (tmp_path / "sources" / "app" / "files").symlink_to(outside)
    with pytest.raises(ArkError) as raised:
        getattr(_dir_reader(tmp_path), method)()
    assert raised.value.code == "source_unreachable"


@pytest.mark.parametrize("method", ["check", "list"])
def test_dir_reader_refuses_a_linked_intermediate_folder(tmp_path: Path, method: str) -> None:
    outside = _secret(tmp_path)
    (outside / "files").mkdir()
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "app").symlink_to(outside)
    with pytest.raises(ArkError) as raised:
        getattr(_dir_reader(tmp_path), method)()
    assert raised.value.code == "source_unreachable"


def test_dir_reader_refuses_a_folder_swapped_for_a_link_after_listing(tmp_path: Path) -> None:
    outside = _secret(tmp_path)
    root = tmp_path / "sources" / "app" / "files"
    write(root / "sub" / "key", b"public")
    reader = _dir_reader(tmp_path)
    (entry,) = reader.list()
    assert entry.path == "sub/key"
    (root / "sub" / "key").unlink()
    (root / "sub").rmdir()
    (root / "sub").symlink_to(outside)
    with pytest.raises(ArkError) as raised, reader.open(entry):
        pass
    assert raised.value.code == "source_unreachable"


def test_dir_reader_refuses_a_file_swapped_for_a_fifo(tmp_path: Path) -> None:
    root = tmp_path / "sources" / "app" / "files"
    write(root / "file", b"data")
    reader = _dir_reader(tmp_path)
    (entry,) = reader.list()
    (root / "file").unlink()
    os.mkfifo(root / "file")
    with pytest.raises(ArkError) as raised, reader.open(entry):
        pass
    assert raised.value.code == "source_unreachable"


def test_dir_reader_takes_the_key_of_the_opened_file(tmp_path: Path) -> None:
    root = tmp_path / "sources" / "app" / "files"
    write(root / "file", b"data")
    reader = _dir_reader(tmp_path)
    (entry,) = reader.list()
    assert reader.read_key(entry, 4) is None
    write(root / "other", b"else")
    (root / "other").replace(root / "file")
    with reader.open(entry) as handle:
        assert handle.read() == b"else"
    key = reader.read_key(entry, 4)
    assert key is not None and key != entry.key
    assert key[3] == (root / "file").stat().st_ino


def _s3(endpoint: str, **extra: object) -> S3Source:
    source = {
        "id": "bucket",
        "kind": "s3",
        "endpoint": endpoint,
        "bucket": "b",
        "access_key_id": "id",
        "secret_access_key": "secret-value",
        **extra,
    }
    (parsed,) = SOURCES.validate_python([source])
    assert isinstance(parsed, S3Source)
    return parsed


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:9000",
        "http://localhost:9000",
        "http://169.254.169.254",
        "http://[::1]:9000",
        "http://[::ffff:127.0.0.1]",
        "http://0.0.0.0:8333",
    ],
)
def test_loopback_and_link_local_endpoints_are_refused(endpoint: str) -> None:
    with pytest.raises(ArkError) as refused:
        check_endpoint(_s3(endpoint))
    assert refused.value.code == "source_unreachable"
    assert "loopback or link-local" in refused.value.message


def test_tls_verify_off_needs_a_private_address(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = {
        "s3.example.com": "93.184.215.14",
        "seaweedfs": "172.18.0.5",
    }

    def resolve(host: str, port: int, **_: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers[host], port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    check_endpoint(_s3("https://s3.example.com"))
    check_endpoint(_s3("https://seaweedfs:8333", tls_verify=False))
    with pytest.raises(ArkError) as refused:
        check_endpoint(_s3("https://s3.example.com", tls_verify=False))
    assert "tls_verify" in refused.value.message


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("ERROR : : error listing: AccessDenied: Access Denied status code: 403", "access denied"),
        ("Failed to lsjson: directory not found", "does not exist"),
        ("x509: certificate signed by unknown authority", "TLS"),
        ("dial tcp 10.0.0.5:8333: i/o timeout", "no answer in time"),
        ("dial tcp: lookup nowhere: no such host", "cannot be reached"),
        ("<html>internal admin page: user=root</html>", "see Ark's log"),
    ],
)
def test_rclone_errors_map_to_fixed_classes(line: str, expected: str) -> None:
    assert expected in error_class(line)


def test_rclone_stderr_reaches_only_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: public)
    leaked = b"Failed: <title>Internal metadata: token-abc</title>\n"

    def fake_run(*_: object, **__: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 1, b"", leaked)

    monkeypatch.setattr(readers, "run_rclone", fake_run)
    reader = readers.RcloneReader(_s3("https://s3.example.com"))
    with caplog.at_level(logging.WARNING), pytest.raises(ArkError) as failed:
        reader.check()
    assert failed.value.message == "Source bucket: the read failed; see Ark's log."
    assert "Internal metadata" in caplog.text


@pytest.mark.parametrize(
    "source",
    [
        {"id": "x", "kind": "dir", "path": "/sources/a\x00b"},
        {"id": "x", "kind": "dir", "path": "/sources/a\nb"},
        {"id": "x", "kind": "dir", "path": "/sources/a", "exclude": ["tmp\x01"]},
        {"id": "x", "kind": "dir", "path": "/sources/a", "exclude": ["e"] * 257},
        {
            "id": "x",
            "kind": "s3",
            "endpoint": "https://s3.example.com",
            "bucket": "b",
            "prefix": "p\x00",
            "access_key_id": "k",
            "secret_access_key": "s",
        },
        {
            "id": "x",
            "kind": "azure",
            "account": "a",
            "container": "c",
            "prefix": "p\x7f",
            "sas_url": "https://a.blob.core.windows.net/c?sv=1&sp=rl&sig=x",
        },
        {
            "id": "x",
            "kind": "azure",
            "account": "a",
            "container": "c",
            "sas_url": "https://a.blob.core.windows.net/c?sv=1&sp=rwdl&sp=rl&sig=x",
        },
    ],
)
def test_source_fields_refuse_control_characters_and_ambiguity(source: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SOURCES.validate_python([source])


def test_an_exclude_list_of_256_entries_is_accepted() -> None:
    SOURCES.validate_python(
        [{"id": "x", "kind": "dir", "path": "/sources/a", "exclude": ["e"] * 256}]
    )


def test_the_endpoint_is_checked_before_every_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(readers, "check_endpoint", lambda source: calls.append(source.id))
    monkeypatch.setattr(
        readers,
        "run_rclone",
        lambda args, env, timeout: subprocess.CompletedProcess(args, 0, b"[]", b""),
    )
    reader = readers.RcloneReader(_s3("https://s3.example.com"))
    reader.check()
    reader.list()
    assert calls == ["bucket", "bucket"]
