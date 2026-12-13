"""The reachability check of the sources an app reports.

One checker serves the whole server: a few threads and one batch at a time under a total
deadline, so neither a long list of slow sources nor parallel requests can hold the server's
threads or start an unbounded number of rclone children. A check's child gets at most the time
left until the deadline and is killed when it runs out.
"""

import logging
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait

from ark.errors import ArkError
from ark.models.sources import DatabaseSource
from ark.models.sources import Source
from ark.postgres.client import connect
from ark.postgres.client import require_supported
from ark.postgres.client import server_info
from ark.settings import Settings
from ark.sources.readers import CHECK_TIMEOUT
from ark.sources.readers import reader_for
from ark.state.store import Reachability
from ark.timeutil import iso
from ark.timeutil import utcnow

log = logging.getLogger(__name__)
CHECK_WORKERS = 4
CHECK_DEADLINE = 45.0
NOT_CHECKED = "Not checked: the checks of this list took longer than 45 seconds."


def check_source(
    source: Source, settings: Settings, timeout: float = CHECK_TIMEOUT
) -> Reachability:
    """Checks that a source can be read now; the answer never contains a secret."""
    now = iso(utcnow())
    try:
        if isinstance(source, DatabaseSource):
            with connect() as conn:
                require_supported(server_info(conn))
        else:
            reader = reader_for(source, settings.sources_root)
            if reader is not None:
                reader.check(timeout)
    except ArkError as exc:
        return Reachability(reachable=False, error=exc.message, checked=now)
    except Exception:
        log.exception("Checking source %s failed unexpectedly.", source.id)
        return Reachability(reachable=False, error="The check failed; see Ark's log.", checked=now)
    return Reachability(reachable=True, error=None, checked=now)


class SourceChecker:
    """Checks one list of sources at a time in a shared pool. A second batch while one runs is
    refused with state_busy rather than queued, so requests cannot pile up behind it."""

    def __init__(self, workers: int = CHECK_WORKERS, deadline: float = CHECK_DEADLINE) -> None:
        self.workers = workers
        self.deadline = deadline
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="source-check")
        self._batch = threading.Lock()

    def reserve(self) -> None:
        """Claims the checker for one batch, or refuses with state_busy while another runs.
        The caller ends the claim with release()."""
        if not self._batch.acquire(blocking=False):
            raise ArkError(
                "state_busy", "The sources of an earlier request are still being checked.", 503
            )

    def release(self) -> None:
        self._batch.release()

    def check(self, sources: Iterable[Source], settings: Settings) -> dict[str, Reachability]:
        """Checks the sources under the deadline. A source whose check has not finished by
        then is reported as not checked."""
        end = time.monotonic() + self.deadline

        def bounded(source: Source) -> Reachability | None:
            left = end - time.monotonic()
            if left <= 0:
                return None
            return check_source(source, settings, min(CHECK_TIMEOUT, left))

        futures = {self._pool.submit(bounded, source): source.id for source in sources}
        done, pending = wait(futures, timeout=self.deadline)
        for future in pending:
            future.cancel()
        results = {}
        for future, source_id in futures.items():
            result = future.result() if future in done else None
            results[source_id] = result or Reachability(
                reachable=None, error=NOT_CHECKED, checked=None
            )
        return results
