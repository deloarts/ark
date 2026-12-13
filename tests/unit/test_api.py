import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ark.api.app import build_services
from ark.api.app import create_app
from tests.helpers import TOKEN
from tests.helpers import make_settings

AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "do-not-leak-this-secret-value"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    (tmp_path / "sources" / "local").mkdir(parents=True)
    settings = make_settings(tmp_path)
    app = create_app(build_services(settings), scheduler=False)
    with TestClient(app) as test_client:
        yield test_client


def test_every_route_but_health_needs_the_token(client: TestClient) -> None:
    document = client.get("/v1/openapi.json", headers=AUTH).json()
    operations = [
        (method.upper(), path) for path, item in document["paths"].items() for method in item
    ]
    operations.append(("GET", "/v1/openapi.json"))
    assert len(operations) >= 12
    for method, template in operations:
        path = template.replace("{run_id}", "x").replace("{source_id}", "x")
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic x"}):
            answer = client.request(method, path, headers=headers, json={})
            if template == "/v1/health":
                assert answer.status_code in (200, 503)
            else:
                assert answer.status_code == 401, (method, template)
                assert answer.json()["code"] == "unauthorized"


def test_unconfigured_status(client: TestClient) -> None:
    health = client.get("/v1/health")
    assert health.status_code == 503
    assert {"not_configured", "no_sources", "backup_too_old"} <= set(health.json()["problems"])
    status = client.get("/v1/status", headers=AUTH).json()
    assert status["configured"] is False
    assert status["api_version"] == 1
    assert status["encryption"] == {"enabled": False, "recipient": None}
    assert status["cloud"]["enabled"] is False


def test_config_floors(client: TestClient) -> None:
    assert client.get("/v1/config", headers=AUTH).json()["retention"]["keep_days"] == 14
    bad = client.put("/v1/config", headers=AUTH, json={"retention": {"keep_days": 2}})
    assert bad.status_code == 422
    assert bad.json()["code"] == "invalid_request"
    bad = client.put("/v1/config", headers=AUTH, json={"retention": {"keep_min": 1}})
    assert bad.status_code == 422
    good = client.put("/v1/config", headers=AUTH, json={"schedule": {"hour_utc": 4}})
    assert good.status_code == 200
    status = client.get("/v1/status", headers=AUTH).json()
    assert status["configured"] is True


def test_sources_never_return_or_log_secrets(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    body: dict[str, Any] = {
        "generation": 1,
        "sources": [
            {"id": "local", "kind": "dir", "path": "/sources/local", "immutable": True},
            {
                "id": "bucket",
                "kind": "s3",
                "endpoint": "http://127.0.0.1:9",
                "bucket": "b",
                "access_key_id": "id",
                "secret_access_key": SECRET,
            },
        ],
    }
    answer = client.put("/v1/sources", headers=AUTH, json=body)
    assert answer.status_code == 200
    data = answer.json()
    assert SECRET not in answer.text
    local = next(item for item in data["sources"] if item["id"] == "local")
    bucket = next(item for item in data["sources"] if item["id"] == "bucket")
    assert local["reachable"] is True
    assert bucket["reachable"] is False and bucket["secret_access_key_configured"] is True
    assert SECRET not in client.get("/v1/sources", headers=AUTH).text
    stale = client.put("/v1/sources", headers=AUTH, json={**body, "sources": body["sources"][:1]})
    assert stale.status_code == 409 and stale.json()["code"] == "stale_generation"
    assert client.put("/v1/sources", headers=AUTH, json=body).status_code == 200
    invalid = dict(body["sources"][1], endpoint="not a url")
    bad = client.put("/v1/sources", headers=AUTH, json={"generation": 2, "sources": [invalid]})
    assert bad.status_code == 422
    assert SECRET not in bad.text
    assert SECRET not in caplog.text


def test_accept_shrink(client: TestClient) -> None:
    assert client.post("/v1/sources/x/accept-shrink", headers=AUTH).status_code == 404
    client.put(
        "/v1/sources",
        headers=AUTH,
        json={
            "generation": 1,
            "sources": [{"id": "local", "kind": "dir", "path": "/sources/local"}],
        },
    )
    answer = client.post("/v1/sources/local/accept-shrink", headers=AUTH)
    assert answer.json()["accept_shrink"] == ["local"]


def test_runs_validation_and_lookup(client: TestClient) -> None:
    bad = client.post("/v1/runs", headers=AUTH, json={"trigger": "pre-migration"})
    assert bad.status_code == 422
    bad = client.post(
        "/v1/runs", headers=AUTH, json={"trigger": "pre-migration", "revision": "bad rev!"}
    )
    assert bad.status_code == 422
    assert client.get("/v1/runs/nope", headers=AUTH).json()["code"] == "not_found"
    assert client.get("/v1/runs", headers=AUTH).json() == []
    assert client.get("/v1/backups", headers=AUTH).json() == []


def test_cloud_test_without_a_cloud(client: TestClient) -> None:
    assert client.post("/v1/cloud/test", headers=AUTH).json()["code"] == "cloud_off"


def test_openapi_needs_the_token(client: TestClient) -> None:
    assert client.get("/v1/openapi.json").status_code == 401
    document = client.get("/v1/openapi.json", headers=AUTH).json()
    assert "/v1/sources" in document["paths"]


def test_openapi_names_409_only_where_a_route_returns_it(client: TestClient) -> None:
    document = client.get("/v1/openapi.json", headers=AUTH).json()
    with_conflict = {
        (method.upper(), path)
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if "409" in operation["responses"]
    }
    assert with_conflict == {("PUT", "/v1/sources"), ("POST", "/v1/runs")}
    for path, item in document["paths"].items():
        for operation in item.values():
            if path != "/v1/health":
                assert "500" in operation["responses"], path


def test_a_large_body_is_refused(client: TestClient) -> None:
    padding = "x" * (1024 * 1024)
    answer = client.put(
        "/v1/sources", headers=AUTH, json={"generation": 1, "sources": [], "pad": padding}
    )
    assert answer.status_code == 413 and answer.json()["code"] == "body_too_large"

    def chunks() -> Iterator[bytes]:
        for _ in range(17):
            yield b" " * 65536

    streamed = client.put(
        "/v1/sources", headers={**AUTH, "Content-Type": "application/json"}, content=chunks()
    )
    assert streamed.status_code == 413


def test_a_source_list_holds_at_most_64_sources(client: TestClient) -> None:
    items = [
        {"id": f"dir-{number}", "kind": "dir", "path": f"/sources/{number}"} for number in range(65)
    ]
    answer = client.put("/v1/sources", headers=AUTH, json={"generation": 1, "sources": items})
    assert answer.status_code == 422


def test_a_source_list_holds_at_most_one_database(client: TestClient) -> None:
    items = [{"id": "db-1", "kind": "database"}, {"id": "db-2", "kind": "database"}]
    answer = client.put("/v1/sources", headers=AUTH, json={"generation": 1, "sources": items})
    assert answer.status_code == 422


def test_a_second_source_list_while_one_is_checked_is_busy(client: TestClient) -> None:
    services = client.app.state.services  # type: ignore[attr-defined]
    services.checker.reserve()
    try:
        answer = client.put("/v1/sources", headers=AUTH, json={"generation": 1, "sources": []})
    finally:
        services.checker.release()
    assert answer.status_code == 503 and answer.json()["code"] == "state_busy"
    assert services.state.sources() is None
    assert client.put("/v1/sources", headers=AUTH, json={"generation": 1, "sources": []}).is_success


def _problems(client: TestClient) -> dict[str, str]:
    status = client.get("/v1/status", headers=AUTH).json()
    return {problem["code"]: problem["severity"] for problem in status["problems"]}


def test_accept_shrink_needs_a_listed_source(client: TestClient) -> None:
    client.put("/v1/sources", headers=AUTH, json={"generation": 1, "sources": []})
    answer = client.post("/v1/sources/old/accept-shrink", headers=AUTH)
    assert answer.status_code == 404


def test_only_scheduled_runs_keep_the_backups_fresh(client: TestClient) -> None:
    from datetime import timedelta

    from ark.models.run import RunRecord
    from ark.timeutil import iso
    from ark.timeutil import utcnow

    state = client.app.state.services.state  # type: ignore[attr-defined]
    recent = iso(utcnow() - timedelta(hours=1)) or ""
    state.save_run(
        RunRecord(id="m", trigger="manual", started=recent, finished=recent, state="succeeded")
    )
    assert "backup_too_old" in _problems(client)
    state.save_run(
        RunRecord(id="s", trigger="scheduled", started=recent, finished=recent, state="succeeded")
    )
    assert "backup_too_old" not in _problems(client)


def test_an_overdue_restore_test_is_an_error(client: TestClient) -> None:
    from datetime import timedelta

    from ark.models.run import RunRecord
    from ark.timeutil import iso
    from ark.timeutil import utcnow

    state = client.app.state.services.state  # type: ignore[attr-defined]
    old = iso(utcnow() - timedelta(days=9)) or ""
    recent = iso(utcnow() - timedelta(hours=1)) or ""
    state.save_run(
        RunRecord(id="a", trigger="scheduled", started=old, finished=old, state="succeeded")
    )
    assert _problems(client)["restore_test_overdue"] == "error"
    state.save_run(
        RunRecord(
            id="b",
            trigger="scheduled",
            started=old,
            finished=old,
            state="succeeded",
            restore_test="passed",
        )
    )
    assert "restore_test_overdue" in _problems(client)
    state.save_run(
        RunRecord(
            id="c",
            trigger="restore-test",
            started=recent,
            finished=recent,
            state="succeeded",
            restore_test="passed",
        )
    )
    assert "restore_test_overdue" not in _problems(client)


def test_a_failed_verify_stays_an_error_until_a_verify_passes(client: TestClient) -> None:
    from datetime import timedelta

    from ark.models.run import RunRecord
    from ark.timeutil import iso
    from ark.timeutil import utcnow

    state = client.app.state.services.state  # type: ignore[attr-defined]

    def record(run_id: str, trigger: str, minutes_ago: int, code: str | None = None) -> None:
        moment = iso(utcnow() - timedelta(minutes=minutes_ago)) or ""
        run = RunRecord(id=run_id, trigger=trigger, started=moment, finished=moment)
        if code is not None:
            run.fail(code, f"Found {code}.")
        run.state = "failed" if run.failed else "succeeded"
        state.save_run(run)

    record("v1", "verify", 50, "verify_failed")
    problems = _problems(client)
    assert problems["verify_failed"] == "error"
    record("b1", "scheduled", 40)
    assert "verify_failed" in _problems(client)
    record("v2", "verify", 30, "backup_too_old")
    assert "verify_failed" not in _problems(client)
    record("v3", "verify", 20, "corrupt_content")
    assert "verify_failed" not in _problems(client)
    record("v4", "verify", 10, "verify_failed")
    assert "verify_failed" in _problems(client)
    record("v5", "verify", 5)
    assert "verify_failed" not in _problems(client)


def test_source_checks_share_a_pool_and_a_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    from ark.models.sources import DatabaseSource
    from ark.sources import check as api
    from ark.state.store import Reachability

    running: list[int] = []
    peak = [0]
    guard = threading.Lock()

    def slow(source: DatabaseSource, settings: object, timeout: float) -> Reachability:
        with guard:
            running.append(1)
            peak[0] = max(peak[0], len(running))
        time.sleep(0.6 if source.id.startswith("slow") else 0.05)
        with guard:
            running.pop()
        return Reachability(reachable=True, checked="now")

    monkeypatch.setattr(api, "check_source", slow)
    sources = [DatabaseSource(id=f"fast-{n}", kind="database") for n in range(6)]
    sources.append(DatabaseSource(id="slow", kind="database"))
    started = time.monotonic()
    checker = api.SourceChecker(deadline=0.4)
    results = checker.check(sources, make_settings(tmp_path))
    assert time.monotonic() - started < 0.55
    assert peak[0] <= api.CHECK_WORKERS
    assert all(results[f"fast-{n}"].reachable for n in range(6))
    assert results["slow"].reachable is None and results["slow"].error == api.NOT_CHECKED


def test_error_messages_are_redacted(client: TestClient) -> None:
    from ark.errors import ArkError
    from ark.logs import register_secret
    from ark.models.run import Issue

    register_secret("pw-short-one")
    error = ArkError("source_unreachable", "rclone said pw-short-one")
    assert "pw-short-one" not in error.message and "pw-short-one" not in str(error)
    issue = Issue(code="x", message="sas_url=https://a/c?sig=abc")
    assert "abc" not in issue.message


def test_backups_show_a_pre_migration_dump_in_the_cloud_by_its_folder_name(
    client: TestClient,
) -> None:
    from ark.state.atomic import write_json
    from ark.store.layout import BackupIndex
    from ark.store.layout import StoredFile

    services = client.app.state.services  # type: ignore[attr-defined]
    run_id = "2026-12-13T02-00-00Z"
    directory = services.engine.layout.pre_migration / f"{run_id}_0042"
    directory.mkdir(parents=True)
    dump = StoredFile(
        name="dump.pgdump", sha256="0" * 64, size=1, stored_sha256="0" * 64, stored_size=1
    )
    index = BackupIndex(
        id=run_id,
        kind="pre-migration",
        trigger="pre-migration",
        revision="0042",
        created="2026-12-13T02:00:00Z",
        database="app",
        postgres_version="18.1",
        row_counts={},
        dump=dump,
    )
    write_json(directory / "index.json", index.model_dump())
    (backup,) = client.get("/v1/backups", headers=AUTH).json()
    assert backup["in_cloud"] is False
    services.state.save("cloud", {"backups": [f"{run_id}_0042"]})
    (backup,) = client.get("/v1/backups", headers=AUTH).json()
    assert backup["revision"] == "0042"
    assert backup["in_cloud"] is True


def test_foreign_backups_in_the_cloud_are_a_warning(client: TestClient) -> None:
    from ark.models.run import Issue
    from ark.models.run import RunRecord
    from ark.timeutil import iso
    from ark.timeutil import utcnow

    state = client.app.state.services.state  # type: ignore[attr-defined]
    now = iso(utcnow()) or ""
    run = RunRecord(id="r", trigger="scheduled", started=now, finished=now, state="succeeded")
    run.issues.append(Issue(code="cloud_foreign", message="The cloud tier holds foreign backups."))
    state.save_run(run)
    assert _problems(client)["cloud_foreign"] == "warning"


def test_the_scheduler_recovers_a_run_a_killed_command_left_running(client: TestClient) -> None:
    from ark.api.app import _tick
    from ark.models.run import RunRecord
    from ark.timeutil import iso
    from ark.timeutil import utcnow

    services = client.app.state.services  # type: ignore[attr-defined]
    started: list[str] = []
    services.runner.start = lambda trigger, restore_test=False: started.append(trigger)
    now = iso(utcnow()) or ""
    services.state.save_run(RunRecord(id="cli", trigger="manual", started=now, state="running"))
    lock = services.state.lock
    assert lock.acquire()
    try:
        _tick(services)
        assert services.state.runs()[-1].state == "running"
        assert started == []
    finally:
        lock.release()
    _tick(services)
    (run,) = services.state.runs()
    assert run.state == "failed"
    assert run.error is not None and run.error.code == "interrupted"
    assert started == ["scheduled"]


def test_the_cloud_check_keeps_its_result_apart_from_the_push_record(tmp_path: Path) -> None:
    from datetime import UTC
    from datetime import datetime

    from ark.api.app import _check_cloud
    from ark.api.app import _cloud_test
    from ark.errors import ArkError
    from ark.run.status import compute_problems

    settings = make_settings(
        tmp_path,
        ARK_CLOUD_ENDPOINT="https://s3.example.com",
        ARK_CLOUD_REGION="us-east-1",
        ARK_CLOUD_BUCKET="bucket",
        ARK_CLOUD_ACCESS_KEY_ID="access-key-id",
        ARK_CLOUD_SECRET_ACCESS_KEY="secret-access-key-value",
        ARK_AGE_RECIPIENT="age1examplerecipient",
    )
    services = build_services(settings)
    state = services.state
    record = {"indexes": {"2026-12-13T03-00-00Z": {"version_id": "v1", "sha256": "0" * 64}}}

    class PushDuringCheck:
        """A cloud whose check takes long enough for a run to save its push record."""

        error: str | None = None

        def check(self) -> None:
            state.save("cloud", record)
            if self.error is not None:
                raise ArkError("cloud_failed", self.error)

    cloud = PushDuringCheck()
    services.cloud = cloud  # type: ignore[assignment]
    state.save("cloud", {"check_error": "An old result in the push record."})
    cloud.error = "The bucket has no object lock."
    _check_cloud(services)
    assert state.load("cloud") == record
    problems = {p.code: p.message for p in compute_problems(settings, state, datetime.now(UTC))}
    assert problems["cloud_failed"] == "The bucket has no object lock."
    cloud.error = None
    assert _cloud_test(services).ok
    assert state.load("cloud") == record
    problems = {p.code: p.message for p in compute_problems(settings, state, datetime.now(UTC))}
    assert "cloud_failed" not in problems
