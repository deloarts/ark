"""Signed indexes: the key in /state, signing, checking and verify with trusted keys."""

import os
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

from ark.cli import main
from ark.crypto import signing
from ark.errors import ArkError
from ark.state.atomic import write_json
from ark.store import signed
from ark.store.contents import ContentStore
from ark.store.layout import SIGNATURE
from ark.store.layout import Backup
from ark.store.layout import Layout
from ark.verify.verify import describe
from ark.verify.verify import verify
from tests.unit.test_store import make_backup

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)


def public(state: Path) -> str:
    return signing.public_text(signing.load_or_create(state).public_key())


def signed_backup(tmp_path: Path, state: Path) -> tuple[Layout, Backup]:
    layout = Layout(tmp_path / "backups")
    store = ContentStore(layout, {}, None)
    backup = make_backup(layout, store, datetime(2026, 12, 13, 2, tzinfo=UTC), b"a", b"b")
    signed.write_index(backup.directory, backup.index, signing.load_or_create(state))
    return layout, layout.backups()[0]


def test_the_key_is_created_once_private_and_stable(tmp_path: Path) -> None:
    first = public(tmp_path)
    path = signing.key_path(tmp_path)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert public(tmp_path) == first
    assert first.startswith("ark-ed25519:") and len(first) == len("ark-ed25519:") + 43
    assert [p.name for p in tmp_path.iterdir()] == [signing.KEY_FILE]


def test_without_a_key_nothing_is_signed(tmp_path: Path) -> None:
    assert signing.load(tmp_path) is None
    assert not tmp_path.exists() or not list(tmp_path.iterdir())
    layout = Layout(tmp_path / "backups")
    store = ContentStore(layout, {}, None)
    backup = make_backup(layout, store, datetime(2026, 12, 13, 2, tzinfo=UTC), b"a", b"b")
    signed.write_index(backup.directory, backup.index, None)
    assert not (backup.directory / SIGNATURE).exists()
    assert verify(layout, [], NOW).ok


def test_a_damaged_key_fails_visibly(tmp_path: Path) -> None:
    signing.key_path(tmp_path).write_bytes(b"not a key")
    with pytest.raises(ArkError) as error:
        signing.load(tmp_path)
    assert error.value.code == "signing_failed"


def test_good_tampered_wrong_key_and_missing(tmp_path: Path) -> None:
    key = signing.load_or_create(tmp_path / "a")
    other = public(tmp_path / "b")
    mine = signing.public_text(key.public_key())
    data = b'{"id": "x"}\n'
    signature = signing.sign(key, data)
    assert signing.check(data, signature, None) == signing.SignatureCheck("valid", mine)
    assert signing.check(data, signature, (mine,)).valid
    assert signing.check(data + b" ", signature, (mine,)).status == "invalid"
    assert signing.check(data, signature, (other,)) == signing.SignatureCheck("untrusted", mine)
    assert signing.check(data, None, (mine,)).status == "unsigned"
    assert signing.check(data, b"garbage", None).status == "invalid"
    # A signature naming another key than the one that signed does not verify.
    forged = signature.replace(mine.encode(), other.encode())
    assert signing.check(data, forged, None).status == "invalid"


def test_rotation_keeps_old_signatures_valid_for_the_trusted_list(tmp_path: Path) -> None:
    old_key = signing.load_or_create(tmp_path)
    old_signature = signing.sign(old_key, b"old")
    old, new = signing.rotate(tmp_path)
    assert old == signing.public_text(old_key.public_key())
    assert new == public(tmp_path) != old
    new_signature = signing.sign(signing.load_or_create(tmp_path), b"new")
    trusted = signing.parse_trusted(f" {new} ,{old},{new}")
    assert trusted == (new, old)
    assert signing.check(b"old", old_signature, trusted).valid
    assert signing.check(b"new", new_signature, trusted).valid
    assert signing.check(b"old", old_signature, (new,)).status == "untrusted"


def test_trusted_keys_are_validated() -> None:
    assert signing.parse_trusted(None) is None
    assert signing.parse_trusted(" , ") is None
    for bad in ("ark-ed25519:abc", "ssh-ed25519 AAAA", "age1xyz"):
        with pytest.raises(ArkError) as error:
            signing.parse_trusted(bad)
        assert error.value.code == "invalid_settings"


def test_signature_is_written_before_the_index(tmp_path: Path) -> None:
    _, backup = signed_backup(tmp_path, tmp_path / "state")
    sig = backup.directory / SIGNATURE
    index = backup.directory / "index.json"
    assert sig.stat().st_mtime_ns <= index.stat().st_mtime_ns
    assert signed.check_backup(backup, (public(tmp_path / "state"),)).valid
    assert not list(backup.directory.glob("*.partial"))


def test_verify_with_trusted_keys(tmp_path: Path) -> None:
    state = tmp_path / "state"
    layout, backup = signed_backup(tmp_path, state)
    mine = public(state)
    assert verify(layout, [], NOW, trusted=(mine,)).ok
    report = verify(layout, [], NOW, trusted=(public(tmp_path / "other"),))
    assert not report.ok and "not a trusted key" in report.errors[0]

    # An index rewritten consistently but not re-signed: refused, contents left alone.
    forged = backup.index.model_copy(update={"row_counts": {"t": 1}})
    write_json(backup.directory / "index.json", forged.model_dump())
    report = verify(layout, [], NOW, trusted=(mine,))
    assert not report.ok and "does not match its signature" in report.errors[0]
    assert report.contents == 0
    # Without trusted keys a signature that does not match its index is damage too.
    assert not verify(layout, [], NOW).ok

    # An unsigned index: silent without trusted keys, refused with them.
    (backup.directory / SIGNATURE).unlink()
    report = verify(layout, [], NOW)
    assert report.ok and backup.id not in "\n".join(describe(report))
    report = verify(layout, [], NOW, trusted=(mine,))
    assert not report.ok and "index.json.sig is missing" in report.errors[0]


def test_verify_leaves_the_contents_of_an_index_with_a_bad_signature_alone(
    tmp_path: Path,
) -> None:
    """Without trusted keys an index whose signature does not match it is an error, and its
    contents are neither checked nor moved aside."""
    state = tmp_path / "state"
    layout, backup = signed_backup(tmp_path, state)
    forged = backup.index.model_copy(update={"row_counts": {"t": 1}})
    write_json(backup.directory / "index.json", forged.model_dump())
    name = next(iter(backup.index.contents.values())).name
    layout.content_path(name).write_bytes(b"rotten")
    moved: list[str] = []
    report = verify(layout, [], NOW, quarantine=moved.append)
    assert report.errors == [f"{backup.id}: index.json does not match its signature"]
    assert report.contents == 0 and report.damaged == {} and moved == []


def test_require_trusted(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _, backup = signed_backup(tmp_path, state)
    signed.require_trusted(backup, None)
    signed.require_trusted(backup, (public(state),))
    with pytest.raises(ArkError) as error:
        signed.require_trusted(backup, (public(tmp_path / "other"),))
    assert error.value.code == "index_unsigned"


def test_signing_key_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in list(os.environ):
        if key.startswith("ARK_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("ARK_STATE_DIR", str(tmp_path))
    assert main(["signing-key"]) == 0
    first = capsys.readouterr().out.strip()
    assert first == public(tmp_path)
    assert main(["signing-key", "--rotate"]) == 0
    out = capsys.readouterr().out
    assert first in out and public(tmp_path) in out
    assert "PRIVATE" not in out
