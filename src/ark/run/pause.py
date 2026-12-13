"""A pause the app requests while it moves its files to another provider.

While paused, Ark starts no backup, so no run sees the move half done. A pause always ends:
it expires after the minutes the app asked for, at most six hours, and the app renews it while
a long copy runs, so a crashed app cannot stop the backups for good. A pause that keeps the
nightly backup from running still turns the health unhealthy through backup_too_old.
Pre-migration dumps read only the database and are not paused.
"""

from datetime import datetime
from datetime import timedelta
from pathlib import Path

from pydantic import BaseModel
from pydantic import ValidationError

from ark.errors import ArkError
from ark.state.atomic import read_json
from ark.state.atomic import write_json
from ark.timeutil import iso
from ark.timeutil import parse_iso

PAUSE = "pause.json"
MAX_MINUTES = 360


class Pause(BaseModel):
    since: str
    until: str
    reason: str


class PauseStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / PAUSE

    def _stored(self) -> Pause | None:
        data = read_json(self.path)
        if data is None:
            return None
        try:
            return Pause.model_validate(data)
        except ValidationError:
            return None

    def active(self, now: datetime) -> Pause | None:
        """The pause in force, or None. An expired or unreadable pause counts as none, so a
        damaged file can never stop the backups."""
        pause = self._stored()
        if pause is None:
            return None
        until = parse_iso(pause.until)
        if until is None or until <= now:
            return None
        return pause

    def start(self, now: datetime, minutes: int, reason: str) -> Pause:
        """Starts a pause, or renews the one in force with a new end and keeps its start."""
        if not 1 <= minutes <= MAX_MINUTES:
            raise ArkError("invalid_request", f"A pause lasts 1 to {MAX_MINUTES} minutes.", 422)
        current = self.active(now)
        pause = Pause(
            since=current.since if current else iso(now) or "",
            until=iso(now + timedelta(minutes=minutes)) or "",
            reason=reason,
        )
        write_json(self.path, pause.model_dump())
        return pause

    def end(self) -> None:
        """Ends the pause in force."""
        self.path.unlink(missing_ok=True)


def paused_error(pause: Pause) -> ArkError:
    return ArkError(
        "paused",
        f"Backups are paused until {pause.until}: {pause.reason}",
        409,
    )
