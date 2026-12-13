import logging

import pytest

from ark.logs import RedactingFilter
from ark.logs import redact
from ark.logs import register_secret


def test_registered_values_and_fields_are_redacted() -> None:
    register_secret("swordfish-1234")
    assert "swordfish" not in redact("connect failed with swordfish-1234")
    assert "abc" not in redact("https://a/c?sv=1&sig=abc&x=1")
    assert "p4ss" not in redact("password=p4ss host=x")


def test_filter_applies_to_messages_and_tracebacks(caplog: pytest.LogCaptureFixture) -> None:
    register_secret("hunter2-hunter2")
    logger = logging.getLogger("ark.test")
    record = logger.makeRecord(
        "ark.test", logging.ERROR, "f", 1, "key %s", ("hunter2-hunter2",), None
    )
    RedactingFilter().filter(record)
    assert "hunter2" not in record.getMessage()
    try:
        raise ValueError("hunter2-hunter2")
    except ValueError:
        import sys

        record = logger.makeRecord("ark.test", logging.ERROR, "f", 1, "boom", (), sys.exc_info())
    RedactingFilter().filter(record)
    assert "hunter2" not in record.getMessage()


def test_secrets_of_four_characters_are_redacted() -> None:
    register_secret("abc")
    register_secret("q7Zk")
    assert redact("key q7Zk and abc") == "key *** and abc"


def test_sig_is_redacted_only_as_a_whole_name() -> None:
    assert redact("design=round") == "design=round"
    assert "abc" not in redact("sig=abc")
