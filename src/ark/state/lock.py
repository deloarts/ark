"""The run lock: one file lock in /state shared by the server, one-off commands and restore."""

import fcntl
import os
import time
from pathlib import Path
from types import TracebackType

# A probe of is_free holds a shared lock for an instant; every acquisition retries for this long
# at least, so a probe running at the same moment never makes it fail.
PROBE_GRACE = 0.25


class RunLock:
    """An exclusive lock on a file. It works across processes and across threads of one
    process, because every acquisition opens its own file description."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self, timeout: float = 0.0) -> bool:
        deadline = time.monotonic() + max(timeout, PROBE_GRACE)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                if time.monotonic() >= deadline:
                    return False
                time.sleep(min(1.0, max(0.02, deadline - time.monotonic())))
                continue
            self._fd = fd
            return True

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def is_free(self) -> bool:
        """Whether nobody holds the lock. The probe takes a shared lock, which never keeps
        another probe out, and an acquisition at the same moment retries past it."""
        if not self.path.exists():
            return True
        fd = os.open(self.path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        finally:
            os.close(fd)
        return True

    def __enter__(self) -> "RunLock":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
