"""Problems and health, computed from the state and the backup folder on every request."""

import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from typing import Literal

from ark.cloud.result import CLOUD_CHECK
from ark.errors import ArkError
from ark.models.run import RunRecord
from ark.recovery.journal import TERMINAL
from ark.recovery.journal import Journal
from ark.recovery.journal import RestoreEntry
from ark.recovery.journal import canonical
from ark.recovery.journal import current_of
from ark.recovery.journal import parse_nonce
from ark.run.pause import PauseStore
from ark.run.retention import quarantined
from ark.settings import Settings
from ark.state.lock import RunLock
from ark.state.store import StateStore
from ark.store.layout import Layout
from ark.timeutil import parse_iso

Severity = Literal["error", "warning"]
BACKUP_TRIGGERS = ("scheduled", "manual", "restore-test", "pre-restore")
MAX_BACKUP_AGE = timedelta(hours=26)
MAX_RESTORE_TEST_AGE = timedelta(days=8)
CONFIRM_AGE = timedelta(hours=2)
RESTORE_LOCK = "restore.lock"
SPECIFIC = ("postgres_unsupported", "source_unreachable", "source_shrunk", "restore_test_failed")
# Run issues that are reported but leave Ark healthy.
WARNING_ISSUES = ("cloud_foreign", "file_changing")


@dataclass(frozen=True)
class Problem:
    code: str
    severity: Severity
    message: str


def backup_runs(runs: list[RunRecord]) -> list[RunRecord]:
    return [
        run
        for run in runs
        if run.trigger in BACKUP_TRIGGERS and run.state in ("succeeded", "failed")
    ]


def last_success(runs: list[RunRecord]) -> RunRecord | None:
    done = [run for run in backup_runs(runs) if run.state == "succeeded"]
    return done[-1] if done else None


def last_scheduled_success(runs: list[RunRecord]) -> RunRecord | None:
    done = [run for run in runs if run.trigger == "scheduled" and run.state == "succeeded"]
    return done[-1] if done else None


def last_restore_test(runs: list[RunRecord]) -> RunRecord | None:
    tested = [run for run in runs if run.restore_test in ("passed", "failed") and run.finished]
    return tested[-1] if tested else None


def restore_test_error(run: RunRecord) -> str | None:
    """Why the run's restore test failed, from its own issue rather than the run's error,
    which names the first failure of the run and may be another one."""
    if run.restore_test != "failed":
        return None
    for issue in run.issues:
        if issue.code == "restore_test_failed":
            return issue.message
    return "The restore test failed."


def _canonical_request(text: str) -> str:
    if not text:
        return ""
    try:
        return canonical(parse_nonce(text))
    except ArkError:
        return text


def restore_problems(entries: list[RestoreEntry], request: str, lock_free: bool) -> list[Problem]:
    """Problems a one-shot restore leaves: a database still closed, and restore variables
    still set in the stack after their request was handled."""
    problems: list[Problem] = []
    latest = current_of(entries)
    if latest is not None:
        if latest.state == "awaiting_app_start":
            problems.append(
                Problem(
                    "restore_needs_app_restart",
                    "error",
                    f"Backup {latest.backup} was restored; restart the app so it opens the"
                    " database.",
                )
            )
        elif latest.state == "files_failed" or (
            latest.state in ("started", "loaded", "swapped") and lock_free
        ):
            problems.append(
                Problem(
                    "restore_incomplete",
                    "error",
                    f"The restore of backup {latest.backup} did not finish: "
                    f"{latest.error or 'it was interrupted'}",
                )
            )
    if request and any(
        entry.request == request
        and (entry.state in TERMINAL or entry.state == "awaiting_app_start")
        for entry in entries
    ):
        problems.append(
            Problem(
                "restore_request_left_set",
                "warning",
                "The restore variables are still set in the stack; remove them.",
            )
        )
    return problems


class _Problems:
    """The problems found so far, one per code: the first finding of a code wins."""

    def __init__(self) -> None:
        self.items: list[Problem] = []

    def add(self, code: str, severity: Severity, message: str) -> None:
        if not any(problem.code == code for problem in self.items):
            self.items.append(Problem(code, severity, message))

    def extend(self, problems: list[Problem]) -> None:
        for problem in problems:
            self.add(problem.code, problem.severity, problem.message)


def _restore_state(settings: Settings, found: _Problems) -> None:
    try:
        entries = Journal(settings.state_dir).entries()
    except ArkError as exc:
        entries = []
        found.add("state_damaged", "error", exc.message)
    request = _canonical_request(os.environ.get("ARK_RESTORE_REQUEST", "").strip())
    restore_free = RunLock(settings.state_dir / RESTORE_LOCK).is_free()
    found.extend(restore_problems(entries, request, restore_free))


def _received(state: StateStore, now: datetime, found: _Problems) -> None:
    _, received = state.config()
    if received is None:
        found.add("not_configured", "error", "No configuration received yet; using the defaults.")
    sources = state.sources()
    if sources is None:
        found.add("no_sources", "error", "No source list received yet; only the database is saved.")
    else:
        confirmed = parse_iso(sources.confirmed)
        if confirmed is not None and now - confirmed > CONFIRM_AGE:
            found.add(
                "sources_unconfirmed", "warning", "The app has not confirmed its sources lately."
            )


def _newest_run(finished: list[RunRecord], found: _Problems) -> None:
    newest = finished[-1] if finished else None
    if newest is None:
        return
    error = newest.error
    if newest.state == "failed" and error is not None:
        found.add(
            error.code if error.code in SPECIFIC else "last_run_failed", "error", error.message
        )
    for issue in newest.issues:
        found.add(issue.code, "warning" if issue.code in WARNING_ISSUES else "error", issue.message)


def _restore_tests(runs: list[RunRecord], now: datetime, found: _Problems) -> None:
    tested = last_restore_test(runs)
    if tested is not None and tested.restore_test == "failed":
        found.add("restore_test_failed", "error", restore_test_error(tested) or "")
    passed = [run for run in runs if run.restore_test == "passed" and run.finished]
    if passed:
        since = parse_iso(passed[-1].finished)
        message = "The last passed restore test is older than 8 days."
    else:
        # A new installation has until eight days after its first scheduled backup.
        first = next((run for run in runs if run.trigger == "scheduled"), None)
        since = parse_iso(first.started) if first else None
        message = "No restore test has passed in the 8 days since the first scheduled backup."
    if since is not None and now - since > MAX_RESTORE_TEST_AGE:
        found.add("restore_test_overdue", "error", message)


def _backup_age(runs: list[RunRecord], now: datetime, found: _Problems) -> None:
    """Only a scheduled run counts, so runs the app starts itself while it keeps the backups
    paused cannot hide that the nightly backup no longer runs."""
    success = last_scheduled_success(runs)
    success_time = parse_iso(success.started) if success else None
    if success_time is None:
        found.add("backup_too_old", "error", "There is no successful scheduled backup yet.")
    elif now - success_time > MAX_BACKUP_AGE:
        found.add(
            "backup_too_old",
            "error",
            "The last successful scheduled backup is older than 26 hours.",
        )


def _contents(settings: Settings, runs: list[RunRecord], found: _Problems) -> None:
    success = last_success(runs)
    verifies = [run for run in runs if run.trigger == "verify" and run.finished]
    if verifies:
        newest_verify = verifies[-1]
        corrupt = [issue for issue in newest_verify.issues if issue.code == "corrupt_content"]
        if corrupt and not (success and success.started > newest_verify.started):
            found.add("corrupt_content", "error", corrupt[0].message)
    if held := len(quarantined(Layout(settings.backup_dir))):
        found.add(
            "contents_quarantined", "warning", f"{held} damaged files are kept in files/.corrupt."
        )


def _verify(runs: list[RunRecord], found: _Problems) -> None:
    """An error while the newest verify failed for another reason than damaged contents,
    which corrupt_content reports, or a backup too old for --max-age. Only a newer verify
    clears it, since a backup does not repair what verify found."""
    verifies = [run for run in runs if run.trigger == "verify" and run.finished]
    newest = verifies[-1] if verifies else None
    if newest is None or newest.state != "failed" or newest.error is None:
        return
    if newest.error.code not in ("corrupt_content", "backup_too_old"):
        found.add("verify_failed", "error", newest.error.message)


def _settings_state(settings: Settings, state: StateStore, now: datetime, found: _Problems) -> None:
    pause = PauseStore(settings.state_dir).active(now)
    if pause is not None:
        found.add(
            "backup_paused",
            "warning",
            f"The app paused the backups until {pause.until}: {pause.reason}",
        )
    check = state.load(CLOUD_CHECK)
    if settings.cloud is not None and check.get("check_error"):
        found.add("cloud_failed", "error", str(check["check_error"]))


def _disk(settings: Settings, finished: list[RunRecord], found: _Problems) -> None:
    kept = Layout(settings.backup_dir).backups()
    if kept and settings.state_dir.exists():
        # The restore test writes a plain dump and a throwaway cluster into /state/tmp.
        needed = kept[-1].index.dump.size + 2 * kept[-1].index.database_bytes
        if shutil.disk_usage(settings.state_dir).free < needed:
            found.add(
                "disk_low",
                "warning",
                "Too little space is free in /state for the restore test; it needs about"
                f" {needed // 2**20} MiB.",
            )
    if settings.backup_dir.exists():
        usage = shutil.disk_usage(settings.backup_dir)
        newest_dump = next((run.dump_bytes for run in reversed(finished) if run.dump_bytes), 0)
        if usage.free < usage.total * 0.10 or usage.free < 2 * newest_dump:
            found.add("disk_low", "warning", "Little free space is left in the backup folder.")


def compute_problems(settings: Settings, state: StateStore, now: datetime) -> list[Problem]:
    found = _Problems()
    _restore_state(settings, found)
    _received(state, now, found)
    runs = state.runs()
    finished = backup_runs(runs)
    _newest_run(finished, found)
    _restore_tests(runs, now, found)
    _backup_age(runs, now, found)
    _contents(settings, runs, found)
    _verify(runs, found)
    _settings_state(settings, state, now, found)
    _disk(settings, finished, found)
    return found.items


def healthy(problems: list[Problem]) -> bool:
    return not any(problem.severity == "error" for problem in problems)
