import os
from pathlib import Path

import pytest

from ark.cli import _identities
from ark.cli import _restore_request
from ark.cli import main
from tests.helpers import make_settings


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.startswith("ark ")


def test_identity_from_the_env_lives_only_during_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RESTORE_AGE_IDENTITY", "AGE-SECRET-KEY-1TEST")
    settings = make_settings(tmp_path)
    with _identities(settings, []) as identities:
        (path,) = identities
        assert path.read_text().strip() == "AGE-SECRET-KEY-1TEST"
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert not path.exists()
    monkeypatch.delenv("RESTORE_AGE_IDENTITY")
    with _identities(settings, [Path("/x")]) as identities:
        assert identities == [Path("/x")]


def test_verify_root_needs_no_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(("ARK_", "PG")):
            monkeypatch.delenv(key)
    (tmp_path / "runs").mkdir()
    assert main(["verify", "--root", str(tmp_path)]) == 0
    assert main(["verify", "--root", str(tmp_path), "--max-age", "26h"]) == 1


def test_the_index_pin_needs_a_sha256_and_the_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in list(os.environ):
        if key.startswith(("ARK_", "PG")):
            monkeypatch.delenv(key)
    with pytest.raises(SystemExit):
        main(["restore", "b1", "--from-cloud", "--index-sha256", "abc"])
    assert "64 hex digits" in capsys.readouterr().err
    (tmp_path / "runs").mkdir()
    code = main(["restore", "b1", "--root", str(tmp_path), "--index-sha256", "a" * 64])
    assert code != 0
    assert "--index-sha256 needs --from-cloud" in capsys.readouterr().err


def test_the_one_shot_exits_1_on_an_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ark.restore import request

    def broken(_: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(request, "parse_request", broken)
    monkeypatch.setattr("ark.cli.signal.signal", lambda *_: None)
    assert _restore_request(make_settings(tmp_path)) == 1
    assert "the restore failed unexpectedly" in capsys.readouterr().err
