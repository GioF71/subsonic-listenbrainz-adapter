"""Logging setup with secret redaction.

Subsonic carries credentials in the query string (``apiKey``, ``t``/``s``, ``p``), so no
log line may ever contain a raw URL. ``redact_url`` is the single choke point for that.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

_SENSITIVE_PARAM_RE = re.compile(r"(?i)\b(apikey|password|token|p|t|s)=([^&\s'\"]+)")


def redact_url(text: str) -> str:
    """Replace the value of every credential-bearing parameter with ``***``."""
    return _SENSITIVE_PARAM_RE.sub(lambda match: f"{match.group(1)}=***", text)


class RedactSecretsFilter(logging.Filter):
    """Defence in depth: scrub known secret values out of formatted messages."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets = tuple(secret for secret in secrets if secret)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        message = record.getMessage()
        for secret in self._secrets:
            if secret in message:
                message = message.replace(secret, "***")
        record.msg = message
        record.args = ()
        return True


def setup_logging(level: str = "INFO", *, secrets: Iterable[str] = ()) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler.addFilter(RedactSecretsFilter(secrets))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # httpx logs every request URL at INFO, and Subsonic URLs carry credentials.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(max(root.level, logging.WARNING))
