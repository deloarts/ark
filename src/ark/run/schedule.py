"""The nightly schedule: one run per day at the configured hour, a missed slot runs once.

A slot is satisfied by a successful scheduled run that started after it. A run the app starts
itself does not satisfy it, so the nightly backup and the weekly restore test keep running
however many runs the app starts; while such a run is going, the slot waits for it. On the
restore test day only a run that included the restore test satisfies the slot. A failed or
interrupted scheduled run is tried again after RETRY_AFTER, up to MAX_ATTEMPTS times a slot, so
a restart or a short database outage at the hour does not leave the day without a backup.
"""

from datetime import datetime
from datetime import timedelta

from ark.models.run import RunRecord
from ark.timeutil import parse_iso

# The runs that read the sources; while one of them is going, the slot waits.
ACTIVE = ("scheduled", "manual", "restore-test")
MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(minutes=30)


def current_slot(now: datetime, hour: int) -> datetime:
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def is_restore_test_day(slot: datetime, weekday: int) -> bool:
    return slot.isoweekday() == weekday


def due_slot(
    now: datetime, hour: int, runs: list[RunRecord], restore_weekday: int = 0
) -> datetime | None:
    """The slot that still needs its run, or None when the newest slot already had one."""
    slot = current_slot(now, hour)
    test_day = is_restore_test_day(slot, restore_weekday)
    attempts = 0
    last_failure: datetime | None = None
    for run in runs:
        started = parse_iso(run.started)
        if started is None or started < slot or run.trigger not in ACTIVE:
            continue
        if run.state in ("queued", "running"):
            return None
        if run.trigger != "scheduled":
            continue
        if run.state == "succeeded" and (not test_day or run.restore_test == "passed"):
            return None
        attempts += 1
        finished = parse_iso(run.finished) or started
        if last_failure is None or finished > last_failure:
            last_failure = finished
    if attempts >= MAX_ATTEMPTS:
        return None
    if last_failure is not None and now - last_failure < RETRY_AFTER:
        return None
    return slot


def next_run(now: datetime, hour: int, runs: list[RunRecord], restore_weekday: int = 0) -> datetime:
    if due_slot(now, hour, runs, restore_weekday) is not None:
        return now
    return current_slot(now, hour) + timedelta(days=1)
