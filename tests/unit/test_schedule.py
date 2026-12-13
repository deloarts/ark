from datetime import UTC
from datetime import datetime

from ark.models.run import RunRecord
from ark.run.schedule import due_slot
from ark.run.schedule import next_run


def run(trigger: str, started: str, **extra: object) -> RunRecord:
    return RunRecord.model_validate(
        {"id": started, "trigger": trigger, "started": started, **extra}
    )


NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)  # a Tuesday


def test_missed_slot_is_due_once() -> None:
    assert due_slot(NOW, 3, []) == datetime(2026, 12, 15, 3, tzinfo=UTC)
    done = run("scheduled", "2026-12-15T03:00:00Z", state="succeeded")
    assert due_slot(NOW, 3, [done]) is None
    assert due_slot(NOW, 3, [run("scheduled", "2026-12-14T03:00:00Z")]) is not None


def test_a_failed_scheduled_run_is_retried_a_few_times() -> None:
    def failed(at: str) -> RunRecord:
        return run("scheduled", at, state="failed", finished=at)

    assert due_slot(NOW, 3, [failed("2026-12-15T09:45:00Z")]) is None
    assert due_slot(NOW, 3, [failed("2026-12-15T09:00:00Z")]) is not None
    three = [failed(f"2026-12-15T0{hour}:00:00Z") for hour in (3, 4, 5)]
    assert due_slot(NOW, 3, three) is None
    running = run("scheduled", "2026-12-15T09:50:00Z", state="running")
    assert due_slot(NOW, 3, [running]) is None


def test_slot_later_today_means_yesterday_is_current() -> None:
    assert due_slot(NOW, 22, []) == datetime(2026, 12, 14, 22, tzinfo=UTC)


def test_only_a_scheduled_run_satisfies_the_slot() -> None:
    done = run("manual", "2026-12-15T09:00:00Z", state="succeeded")
    assert due_slot(NOW, 3, [done]) is not None
    tested = run("restore-test", "2026-12-15T09:00:00Z", state="succeeded", restore_test="passed")
    assert due_slot(NOW, 3, [tested]) is not None
    running = run("manual", "2026-12-15T09:50:00Z", state="running")
    assert due_slot(NOW, 3, [running]) is None


def test_restore_test_day_needs_a_restore_test() -> None:
    done = run("scheduled", "2026-12-15T09:00:00Z", state="succeeded", restore_test="skipped")
    assert due_slot(NOW, 3, [done], restore_weekday=2) is not None
    tested = run("scheduled", "2026-12-15T09:00:00Z", state="succeeded", restore_test="passed")
    assert due_slot(NOW, 3, [tested], restore_weekday=2) is None


def test_next_run() -> None:
    assert next_run(NOW, 3, []) == NOW
    assert next_run(NOW, 3, [run("scheduled", "2026-12-15T03:00:01Z")]) == datetime(
        2026, 12, 16, 3, tzinfo=UTC
    )
