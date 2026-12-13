"""The error type every layer raises when a failure has a code an app may branch on."""

from ark.logs import redact


class ArkError(Exception):
    """A failure with a stable code and a message that is safe to show and to log.

    Callers build the message from names and counts only. It still passes the log redaction
    here, so a registered secret that slips into it, for example through a child's error
    line, never reaches a response, a run record or a log.
    """

    def __init__(self, code: str, message: str, status: int = 500) -> None:
        message = redact(message)
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def brief(exc: BaseException) -> str:
    """The first line of an exception's text, cut to 200 characters, for an error message."""
    text = str(exc).strip().splitlines()
    return text[0][:200] if text else type(exc).__name__
