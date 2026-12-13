"""The shrink guard: a source's count against the most it listed in any kept run."""

from pathlib import Path

import pytest

from ark.models.run import RunRecord
from ark.run.engine import Engine
from ark.state.secrets import SecretBox
from ark.state.store import StateStore
from tests.helpers import SECRET_KEY
from tests.helpers import make_settings


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    settings = make_settings(tmp_path)
    engine = Engine(settings, StateStore(settings.state_dir, SecretBox(SECRET_KEY)))
    kept: set[str] = set()
    monkeypatch.setattr(engine, "_kept_run_ids", lambda: kept)
    return engine


def flagged(engine: Engine, counts: dict[str, int], accepted: frozenset[str] = frozenset()) -> bool:
    run = RunRecord(id="now", trigger="manual", started="2026-12-13T02:00:00Z")
    engine._shrink_guard(run, counts, set(accepted))
    return any(issue.code == "source_shrunk" for issue in run.issues)


def record(engine: Engine, run_id: str, count: int, accepted: frozenset[str] = frozenset()) -> None:
    engine._kept_run_ids().add(run_id)
    engine._save_counts(run_id, {"local": count}, {"local"}, set(accepted))


def test_a_slow_decline_is_caught_against_the_kept_maximum(engine: Engine) -> None:
    record(engine, "r1", 100)
    assert not flagged(engine, {"local": 60})
    record(engine, "r2", 60)
    # Against the last run alone, 40 of 60 would pass; against the kept maximum it does not.
    assert flagged(engine, {"local": 40})


def test_a_pruned_run_no_longer_counts(engine: Engine) -> None:
    record(engine, "r1", 100)
    record(engine, "r2", 60)
    assert flagged(engine, {"local": 40})
    engine._kept_run_ids().discard("r1")
    assert not flagged(engine, {"local": 40})


def test_accept_shrink_starts_the_history_again(engine: Engine) -> None:
    record(engine, "r1", 100)
    assert flagged(engine, {"local": 10})
    assert not flagged(engine, {"local": 10}, frozenset({"local"}))
    record(engine, "r2", 10, frozenset({"local"}))
    assert engine.state.load("shrink") == {"local": {"r2": 10}}
    assert not flagged(engine, {"local": 8})


def test_an_unlisted_source_loses_its_history(engine: Engine) -> None:
    record(engine, "r1", 100)
    engine._kept_run_ids().add("r2")
    engine._save_counts("r2", {}, {"local"}, set())
    # Listed but unreadable in r2, the source keeps r1 to compare with.
    assert flagged(engine, {"local": 10})
    engine._save_counts("r3", {}, set(), set())
    assert engine.state.load("shrink") == {}
    assert not flagged(engine, {"local": 10})
