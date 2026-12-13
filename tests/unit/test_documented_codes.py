"""Codes that docs/interface.md promises to an app and no other test reaches: `disk_low` in the
status and `content_missing` as a run's error."""

from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any
from typing import NamedTuple
from typing import cast

import pytest

from ark.errors import ArkError
from ark.models.run import RunRecord
from ark.run.engine import Engine
from ark.run.status import compute_problems
from ark.settings import Settings
from ark.state.secrets import SecretBox
from ark.state.store import StateStore
from ark.store.contents import ContentStore
from ark.store.layout import Layout
from ark.store.layout import ManifestFile
from tests.helpers import SECRET_KEY
from tests.helpers import make_settings

GIB = 2**30


def codes(settings: Settings) -> list[str]:
    state = StateStore(settings.state_dir, SecretBox(SECRET_KEY))
    return [problem.code for problem in compute_problems(settings, state, datetime.now(UTC))]


class Usage(NamedTuple):
    total: int
    used: int
    free: int


def fake_usage(monkeypatch: pytest.MonkeyPatch, total: int, free: int) -> None:
    def usage(path: object) -> Usage:
        return Usage(total, total - free, free)

    monkeypatch.setattr("ark.run.status.shutil.disk_usage", usage)


def test_disk_low_when_little_space_is_free_in_the_backup_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path)
    settings.backup_dir.mkdir(parents=True)
    fake_usage(monkeypatch, total=100 * GIB, free=50 * GIB)
    assert "disk_low" not in codes(settings)
    fake_usage(monkeypatch, total=100 * GIB, free=5 * GIB)
    low = [code for code in codes(settings) if code == "disk_low"]
    assert low == ["disk_low"]


def test_disk_low_is_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(tmp_path)
    settings.backup_dir.mkdir(parents=True)
    fake_usage(monkeypatch, total=100 * GIB, free=GIB)
    state = StateStore(settings.state_dir, SecretBox(SECRET_KEY))
    problems = compute_problems(settings, state, datetime.now(UTC))
    assert {problem.severity for problem in problems if problem.code == "disk_low"} == {"warning"}


def test_content_missing_when_the_store_lost_a_content_before_the_index(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    engine = Engine(settings, StateStore(settings.state_dir, SecretBox(SECRET_KEY)))
    run = RunRecord(id="2026-12-13T03-00-00Z", trigger="manual", started="2026-12-13T03:00:00Z")
    (Layout(settings.backup_dir).runs / run.id).mkdir(parents=True)
    store = ContentStore(Layout(settings.backup_dir), {}, None)
    files = [ManifestFile(source="local", path="a.txt", size=1, sha256="0" * 64)]
    with pytest.raises(ArkError) as raised:
        engine._write_index(run, [], files, store, cast(Any, None), cast(Any, None))
    assert raised.value.code == "content_missing"
