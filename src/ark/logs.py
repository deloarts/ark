"""Logging with redaction.

Every record passes a filter that replaces registered secret values and secret-looking fields
before it is written. Secrets are registered as soon as they are known (the env at start,
source credentials when they arrive), so a secret that slips into an exception message is still
not written.
"""

import logging
import re
import sys
import threading

_SECRETS: set[str] = set()
_GUARD = threading.Lock()
_FIELD = re.compile(
    r"(?i)((?:secret_access_key|sas_url|password|token|secret_key|\bsig)\s*[=:]\s*)"
    r"(['\"]?)[^\s'\"&,}]+"
)
REDACTED = "***"


# Shorter values would replace ordinary words in every message; Ark's own keys are far longer.
MIN_SECRET_LENGTH = 4


def register_secret(value: str | None) -> None:
    """Adds a value that must never appear in a log line. Values below four characters are
    ignored."""
    if value and len(value) >= MIN_SECRET_LENGTH:
        with _GUARD:
            _SECRETS.add(value)


def redact(text: str) -> str:
    with _GUARD:
        secrets = sorted(_SECRETS, key=len, reverse=True)
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, REDACTED)
    return _FIELD.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            formatter = logging.Formatter()
            message = f"{message}\n{formatter.formatException(record.exc_info)}"
            record.exc_info = None
            record.exc_text = None
        record.msg = redact(message)
        record.args = None
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers[:] = []
        logger.propagate = True
