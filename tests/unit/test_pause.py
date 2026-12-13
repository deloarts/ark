"""The pause an app requests while it moves its files."""

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ark.api.app import build_services
from ark.api.app import create_app
from ark.errors import ArkError
from ark.run.pause import PauseStore
from tests.helpers import TOKEN
from tests.helpers import make_settings

AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def test_a_pause_expires(tmp_path: Path) -> None:
    store = PauseStore(tmp_path)
    assert store.active(NOW) is None
    pause = store.start(NOW, 30, "moving to SeaweedFS")
    assert pause.until == "2026-12-12T09:30:00Z"
    assert store.active(NOW + timedelta(minutes=29)) is not None
    assert store.active(NOW + timedelta(minutes=30)) is None


def test_renewing_keeps_the_start(tmp_path: Path) -> None:
    store = PauseStore(tmp_path)
    store.start(NOW, 30, "moving")
    renewed = store.start(NOW + timedelta(minutes=20), 30, "still moving")
    assert renewed.since == "2026-12-12T09:00:00Z"
    assert renewed.until == "2026-12-12T09:50:00Z"
    store.end()
    assert store.active(NOW + timedelta(minutes=25)) is None


@pytest.mark.parametrize("minutes", [0, 361])
def test_a_pause_is_bounded(tmp_path: Path, minutes: int) -> None:
    with pytest.raises(ArkError):
        PauseStore(tmp_path).start(NOW, minutes, "moving")


def test_a_damaged_pause_pauses_nothing(tmp_path: Path) -> None:
    store = PauseStore(tmp_path)
    store.path.write_text("{broken")
    assert store.active(NOW) is None


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(build_services(make_settings(tmp_path)), scheduler=False)
    with TestClient(app) as test_client:
        yield test_client


def test_pause_through_the_api(client: TestClient) -> None:
    answer = client.get("/v1/pause", headers=AUTH).json()
    assert answer == {
        "paused": False,
        "since": None,
        "until": None,
        "reason": None,
        "run_in_progress": False,
    }
    paused = client.put("/v1/pause", headers=AUTH, json={"minutes": 60, "reason": "moving files"})
    assert paused.status_code == 200
    assert paused.json()["paused"] is True and paused.json()["run_in_progress"] is False

    status = client.get("/v1/status", headers=AUTH).json()
    assert status["paused"]["reason"] == "moving files"
    assert "backup_paused" in {problem["code"] for problem in status["problems"]}

    refused = client.post("/v1/runs", headers=AUTH, json={"trigger": "manual"})
    assert refused.status_code == 409
    assert refused.json()["code"] == "paused"

    resumed = client.delete("/v1/pause", headers=AUTH).json()
    assert resumed["paused"] is False
    status = client.get("/v1/status", headers=AUTH).json()
    assert "backup_paused" not in {problem["code"] for problem in status["problems"]}


@pytest.mark.parametrize(
    "body",
    [
        {"minutes": 0, "reason": "x"},
        {"minutes": 361, "reason": "x"},
        {"minutes": 5, "reason": ""},
        {"minutes": 5, "reason": "moving\n2026-12-12 ERROR forged line"},
        {"minutes": 5, "reason": "bell\x07"},
        {"minutes": 5, "reason": "bidi \u202e override"},
    ],
)
def test_pause_validation(client: TestClient, body: dict[str, object]) -> None:
    answer = client.put("/v1/pause", headers=AUTH, json=body)
    assert answer.status_code == 422


def test_a_new_pause_after_the_end_starts_afresh(tmp_path: Path) -> None:
    store = PauseStore(tmp_path)
    store.start(NOW, 60, "moving")
    store.end()
    again = store.start(NOW + timedelta(hours=1), 60, "moving again")
    assert again.since == "2026-12-12T10:00:00Z"
    assert again.until == "2026-12-12T11:00:00Z"


def test_the_tracker_reports_at_most_every_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from ark.models.run import RunRecord
    from ark.run.engine import Tracker

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    flushes: list[int] = []
    run = RunRecord(id="r", trigger="manual", started="2026-12-12T09:00:00Z")
    tracker = Tracker(lambda: flushes.append(1), run)
    tracker.begin("local", 3, 30)
    tracker.advance(files=1, size=10)
    tracker.advance(files=1, size=10)
    assert len(flushes) == 1
    clock[0] += 2.5
    tracker.advance(files=1, size=10)
    assert len(flushes) == 2
    assert run.progress is not None
    assert (run.progress.files_done, run.progress.bytes_done) == (3, 30)


def test_an_unexpected_error_finishes_the_run(tmp_path: Path) -> None:
    from ark.run.engine import Engine
    from ark.run.runner import Runner
    from ark.state.secrets import SecretBox
    from ark.state.store import StateStore
    from tests.helpers import SECRET_KEY

    settings = make_settings(tmp_path)
    state = StateStore(settings.state_dir, SecretBox(SECRET_KEY))
    runner = Runner(Engine(settings, state))
    lock = state.lock
    assert lock.acquire()
    run = runner.engine.new_run("manual")

    def broken(_: object) -> None:
        raise OSError(28, "No space left on device")

    runner._launch(lock, run, broken)
    runner.join(10)
    assert runner.current is None
    stored = next(item for item in state.runs() if item.id == run.id)
    assert stored.state == "failed" and stored.error is not None
    assert stored.error.code == "internal_error"
    assert state.lock.is_free()
