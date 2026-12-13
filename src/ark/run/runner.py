"""Starts runs under the run lock, in a background thread for the server."""

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from ark.errors import ArkError
from ark.models.run import Issue
from ark.models.run import RunRecord
from ark.models.run import Trigger
from ark.recovery.gate import blocked_message
from ark.recovery.gate import database_open
from ark.recovery.gate import settle
from ark.recovery.journal import Journal
from ark.run.engine import Engine
from ark.run.pause import PauseStore
from ark.run.pause import paused_error
from ark.state.lock import RunLock
from ark.store.contents import ContentStore
from ark.timeutil import iso
from ark.timeutil import utcnow
from ark.verify.verify import VerifyReport
from ark.verify.verify import verify

log = logging.getLogger(__name__)
PRE_MIGRATION_WAIT = 600.0


def busy() -> ArkError:
    return ArkError("run_in_progress", "Another run is in progress.", 409)


def require_not_paused(engine: Engine) -> None:
    pause = PauseStore(engine.settings.state_dir).active(utcnow())
    if pause is not None:
        raise paused_error(pause)


def require_database_open(engine: Engine, is_open: Callable[[], bool | None] | None = None) -> None:
    """Refuses a backup while a restore keeps the database closed. The caller holds the lock."""
    settings = engine.settings
    check = is_open or (lambda: database_open(settings.pg_database))
    entry = settle(Journal(settings.state_dir), check)
    if entry is not None:
        raise ArkError("restore_pending", blocked_message(entry), 409)


class Runner:
    def __init__(self, engine: Engine, is_open: Callable[[], bool | None] | None = None) -> None:
        self.engine = engine
        self.is_open = is_open
        self.state = engine.state
        self._current: RunRecord | None = None
        self._guard = threading.Lock()
        self._threads: list[threading.Thread] = []
        engine.on_change = self._changed

    def _changed(self, run: RunRecord) -> None:
        with self._guard:
            self._current = run if run.state in ("queued", "running") else None

    @property
    def current(self) -> RunRecord | None:
        with self._guard:
            return self._current

    def recover(self) -> None:
        """Marks runs a crash or a killed command left in progress as failed, when no process
        holds the lock. The server calls it at start and from the scheduler."""
        lock = self.state.lock
        if not lock.acquire():
            return
        try:
            for run in self.state.runs():
                if run.state in ("queued", "running"):
                    run.fail("interrupted", "The run was interrupted before it finished.")
                    run.state = "failed"
                    run.phase = None
                    run.finished = iso(utcnow())
                    self.state.save_run(run)
        finally:
            lock.release()

    def _launch(self, lock: RunLock, run: RunRecord, work: Callable[[RunRecord], object]) -> None:
        self._changed(run)

        def target() -> None:
            try:
                work(run)
            except Exception:
                log.exception("Run %s failed unexpectedly.", run.id)
                self.engine.abandon(run)
            finally:
                lock.release()
                self._changed(run)
                with self._guard:
                    if self._current is run:
                        self._current = None

        thread = threading.Thread(target=target, name=f"run-{run.id}", daemon=True)
        self._threads = [item for item in self._threads if item.is_alive()]
        self._threads.append(thread)
        thread.start()

    def start(self, trigger: Trigger, restore_test: bool = False) -> RunRecord:
        """Starts a backup run in the background, or raises run_in_progress."""
        lock = self.state.lock
        if not lock.acquire():
            raise busy()
        try:
            require_not_paused(self.engine)
            require_database_open(self.engine, self.is_open)
            run = self.engine.new_run(trigger)
        except BaseException:
            lock.release()
            raise
        self._launch(lock, run, lambda item: execute_backup(self.engine, item, restore_test))
        return run

    def settle_restore(self) -> None:
        """Marks a restore that waited for the app completed once the database is open."""
        lock = self.state.lock
        if not lock.acquire():
            return
        try:
            settings = self.engine.settings
            check = self.is_open or (lambda: database_open(settings.pg_database))
            settle(Journal(settings.state_dir), check)
        finally:
            lock.release()

    def start_verify(self) -> RunRecord:
        lock = self.state.lock
        if not lock.acquire():
            raise busy()
        try:
            run = self.engine.new_run("verify")
        except BaseException:
            lock.release()
            raise
        self._launch(lock, run, self._verify)
        return run

    def _verify(self, run: RunRecord) -> RunRecord:
        return self.verify_now(run)[0]

    def verify_now(
        self, run: RunRecord, identities: list[Path] | None = None, max_age: float | None = None
    ) -> tuple[RunRecord, VerifyReport | None]:
        """Verifies the backup folder, moves damaged contents aside and drops them from the
        caches, so the next run copies them again. The caller holds the lock."""
        engine = self.engine
        engine._phase(run, "verifying")
        store = engine._content_store()
        damaged_shas: set[str] = set()
        report: VerifyReport | None = None
        try:
            report = verify(
                engine.layout,
                identities or [],
                utcnow(),
                max_age=max_age,
                quarantine=store.quarantine,
                trusted=engine.settings.trusted_signing_keys,
            )
            damaged_shas = set(report.damaged.values())
            for name in report.missing:
                for sha, ref in list(store.catalog.items()):
                    if ref.name == name:
                        damaged_shas.add(sha)
                        del store.catalog[sha]
            if damaged_shas:
                run.issues.append(
                    Issue(
                        code="corrupt_content",
                        message=f"{len(damaged_shas)} contents were missing or damaged; the next"
                        " run copies them again.",
                    )
                )
            _fail_verify(run, report)
            verified = self.state.load("verified")
            now = iso(utcnow())
            for backup_id in report.passed:
                verified[backup_id] = now
            self.state.save("verified", verified)
            self._forget(store, damaged_shas)
        except ArkError as exc:
            run.fail(exc.code, exc.message)
        return engine._finish(run), report

    def _forget(self, store: ContentStore, shas: set[str]) -> None:
        """Drops damaged contents from the caches, so the next run reads them again."""
        self.state.save("contents", store.dump_catalog())
        if not shas:
            return
        index = self.state.load("file-index")
        for paths in index.values():
            for path in [path for path, value in paths.items() if value[-1] in shas]:
                del paths[path]
        self.state.save("file-index", index)

    def pre_migration(self, revision: str, wait: float = PRE_MIGRATION_WAIT) -> RunRecord:
        """Waits for the lock, dumps, and returns the finished run."""
        lock = self.state.lock
        if not lock.acquire(timeout=wait):
            raise busy()
        try:
            require_database_open(self.engine, self.is_open)
            run = self.engine.new_run("pre-migration", revision)
            self._changed(run)
            return self.engine.pre_migration(run)
        finally:
            lock.release()
            with self._guard:
                self._current = None

    def join(self, timeout: float | None = None) -> None:
        for thread in list(self._threads):
            thread.join(timeout)


def _fail_verify(run: RunRecord, report: VerifyReport) -> None:
    """Fails a verify run with the code that names what it found: corrupt_content when only
    contents were missing or damaged, which the next run copies again, backup_too_old when
    only the newest backup was too old for --max-age, and verify_failed for any other error,
    such as an unreadable or unsigned index or a damaged dump."""
    if report.ok:
        return
    if report.errors:
        run.fail("verify_failed", f"Error: {report.errors[0]}")
    elif report.damaged or report.missing:
        damaged = len(report.damaged) + len(report.missing)
        run.fail(
            "corrupt_content",
            f"{damaged} contents were missing or damaged; the next run copies them again.",
        )
    else:
        run.fail("backup_too_old", "The newest complete backup is too old, or there is none.")


def execute_backup(
    engine: Engine, run: RunRecord, restore_test: bool = False, housekeeping: bool = True
) -> RunRecord:
    """Runs a backup whose record is already created, and finishes the record failed should
    anything escape the engine. The caller holds the lock."""
    try:
        return engine.execute(run, restore_test, housekeeping)
    except Exception:
        log.exception("Run %s failed unexpectedly.", run.id)
        return engine.abandon(run)


def run_once(engine: Engine, trigger: Trigger, restore_test: bool, lock_path: Path) -> RunRecord:
    """Runs a backup in the foreground for the command line."""
    lock = RunLock(lock_path)
    if not lock.acquire():
        raise busy()
    try:
        require_not_paused(engine)
        require_database_open(engine)
        run = engine.new_run(trigger)
        return execute_backup(engine, run, restore_test)
    finally:
        lock.release()
