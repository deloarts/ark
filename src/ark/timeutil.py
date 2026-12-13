"""Time helpers: every time Ark stores or shows is UTC."""

from datetime import UTC
from datetime import datetime

RUN_ID_FORMAT = "%Y-%m-%dT%H-%M-%SZ"


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso(moment: datetime | None) -> str | None:
    """Formats a moment as ISO 8601 with a trailing Z, as the API promises."""
    if moment is None:
        return None
    return moment.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def run_id_for(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(RUN_ID_FORMAT)


def parse_duration(text: str) -> float:
    """Parses durations such as 26h, 90m, 2d or 3600s into seconds."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    text = text.strip().lower()
    if not text:
        raise ValueError("empty duration")
    if text[-1] in units:
        return float(text[:-1]) * units[text[-1]]
    return float(text)
