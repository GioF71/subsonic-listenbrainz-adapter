"""Continuous poll mode: fetch ListenBrainz listens, index, match and scrobble."""

from __future__ import annotations

import logging
import signal
import sqlite3
import threading
from collections.abc import Callable
from typing import Any

from .config import Config
from .crawl import CrawlError
from .listenbrainz import ListenBrainzError
from .subsonic import SubsonicClient, SubsonicError
from .sync import SyncReport, run_sync

logger = logging.getLogger(__name__)

DEFAULT_RETRY_INITIAL = 5.0


def _format_duration(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds / 60:g}m"
    return f"{seconds:g}s"


def _retry_delay(failures: int, initial: float, interval: float) -> float:
    cap = max(interval, initial)
    exponent = min(max(failures - 1, 0), 20)
    return min(cap, initial * (2**exponent))


def _has_activity(report: SyncReport) -> bool:
    return any(
        (
            report.stored,
            report.backfilled,
            report.scrobbled,
            report.failed,
            report.logged,
            report.echoes,
            report.skipped,
            report.incremental_albums,
            report.incremental_songs,
        )
    )


def run_poll(
    config: Config,
    connection: sqlite3.Connection,
    lb_client: object,
    server_clients: dict[str, SubsonicClient],
    *,
    delay: float = 0.0,
    out: Callable[[str], None] = print,
    stop_event: threading.Event | None = None,
    poll_interval: float | None = None,
    retry_initial: float = DEFAULT_RETRY_INITIAL,
) -> int:
    """Poll ListenBrainz and deliver on an interval until stopped."""
    stop = stop_event or threading.Event()
    interval = float(
        poll_interval if poll_interval is not None else config.listenbrainz.poll_interval
    )
    installed_signals: dict[signal.Signals, Any] = {}

    try:
        if threading.current_thread() is threading.main_thread():

            def _request_stop(signum: int, frame: object) -> None:
                stop.set()

            for sig in (signal.SIGINT, signal.SIGTERM):
                installed_signals[sig] = signal.getsignal(sig)
                signal.signal(sig, _request_stop)

        out(f"polling ListenBrainz every {_format_duration(interval)} (Ctrl-C to stop)")
        failures = 0
        while not stop.is_set():
            wait = interval
            try:
                report = run_sync(
                    config,
                    connection,
                    lb_client,
                    server_clients,
                    delay=delay,
                    announce_fresh=False,
                    out=out,
                )
                if _has_activity(report):
                    for line in report.lines():
                        out(line)
                if report.failed:
                    failures += 1
                    wait = _retry_delay(failures, retry_initial, interval)
                    out(f"delivery failed; retrying in {_format_duration(wait)}")
                else:
                    failures = 0
            except (ListenBrainzError, SubsonicError, CrawlError, sqlite3.Error, OSError) as exc:
                failures += 1
                wait = _retry_delay(failures, retry_initial, interval)
                logger.warning("poll pass failed: %s", exc)
                out(f"poll error: {exc}; retrying in {_format_duration(wait)}")
            if stop.is_set():
                break
            stop.wait(timeout=wait)
        return 0
    finally:
        for sig, previous in installed_signals.items():
            signal.signal(sig, previous)
