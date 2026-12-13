"""The journal of restore requests in /state, read by the one-shot restore and by the server.

Every request is recorded under its nonce, so a request runs at most once however often the
`ark-restore` service starts. Unlike the rest of the state, a damaged journal is fatal for a
restore: reading it as empty would let an old request run again.
"""

import json
import re
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from pydantic import ValidationError

from ark.errors import ArkError
from ark.state.atomic import write_json

JOURNAL = "restores.json"
# A request nonce is the UTC time the request was made, to the minute or the second.
NONCE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?Z$")

RestoreState = Literal[
    "started",
    "loaded",
    "swapped",
    "files_failed",
    "awaiting_app_start",
    "completed",
    "failed",
]
# A request in one of these states needs nothing more from Ark.
TERMINAL: tuple[RestoreState, ...] = ("completed", "failed")
# The database is closed in these states until the app's entrypoint opens it.
DATABASE_CLOSED: tuple[RestoreState, ...] = ("swapped", "files_failed", "awaiting_app_start")


def parse_nonce(text: str) -> datetime:
    match = NONCE.match(text)
    if match is None:
        raise ArkError(
            "invalid_request",
            f"ARK_RESTORE_REQUEST must be the current UTC time such as 2026-12-12T09:30Z,"
            f" not {text!r}.",
        )
    year, month, day, hour, minute, second = match.groups()
    try:
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second or 0), tzinfo=UTC
        )
    except ValueError as exc:
        raise ArkError(
            "invalid_request", f"ARK_RESTORE_REQUEST {text!r} is no valid time."
        ) from exc


def canonical(moment: datetime) -> str:
    """The form a nonce is recorded in, so 09:30Z and 09:30:00Z name the same request."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class RestoreEntry(BaseModel):
    request: str
    backup: str
    files: str
    state: RestoreState
    started: str
    updated: str
    finished: str | None = None
    error: str | None = None
    pre_restore_backup: str | None = None
    kept_database: str | None = None
    files_written: int = 0


class Journal:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / JOURNAL

    def entries(self) -> list[RestoreEntry]:
        """Every recorded request, oldest first. A journal that exists but cannot be read
        raises, because treating it as empty could run an old request again."""
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
            return [RestoreEntry.model_validate(item) for item in data]
        except (OSError, ValueError, TypeError, ValidationError) as exc:
            raise ArkError(
                "state_damaged",
                f"The restore journal {self.path} cannot be read; no restore runs until it is"
                " repaired or removed by hand.",
            ) from exc

    def find(self, request: str) -> RestoreEntry | None:
        return next((entry for entry in self.entries() if entry.request == request), None)

    def latest(self) -> RestoreEntry | None:
        entries = self.entries()
        return entries[-1] if entries else None

    def save(self, entry: RestoreEntry) -> None:
        entries = [item for item in self.entries() if item.request != entry.request]
        entries.append(entry)
        entries.sort(key=lambda item: item.started)
        write_json(self.path, [item.model_dump() for item in entries[-100:]])

    def current(self) -> RestoreEntry | None:
        """The restore that matters now: the newest one still in progress or keeping the
        database closed, else the newest. A request that failed before its swap changed
        nothing, so an earlier restore that keeps the database closed stays the current one."""
        return current_of(self.entries())

    def current_safe(self) -> RestoreEntry | None:
        """The current entry for the status page, or None when the journal is damaged."""
        try:
            return self.current()
        except ArkError:
            return None


def current_of(entries: list[RestoreEntry]) -> RestoreEntry | None:
    pending = [entry for entry in entries if entry.state not in TERMINAL]
    if pending:
        return pending[-1]
    return entries[-1] if entries else None
