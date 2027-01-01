from __future__ import annotations

import logging

from slb.log import RedactSecretsFilter, redact_url, setup_logging


def test_redacts_apikey() -> None:
    url = "https://music.example.com/rest/ping.view?u=gio&apiKey=SECRET&c=slb&v=1.16.0"

    redacted = redact_url(url)

    assert "SECRET" not in redacted
    assert "apiKey=***" in redacted
    assert "c=slb" in redacted


def test_redacts_token_salt_and_password() -> None:
    redacted = redact_url("https://music.example.com/rest/ping.view?u=gio&t=aaa&s=bbb&p=ccc")

    for value in ("aaa", "bbb", "ccc"):
        assert value not in redacted


def test_log_filter_scrubs_known_secrets() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="using token %s",
        args=("super-secret",),
        exc_info=None,
    )

    RedactSecretsFilter(["super-secret"]).filter(record)

    assert "super-secret" not in record.getMessage()


def test_httpx_url_logging_is_suppressed() -> None:
    # httpx logs full request URLs at INFO, and Subsonic URLs carry credentials.
    setup_logging("INFO")

    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING
