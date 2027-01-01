"""Continuous serve mode: accept scrobbles over HTTP and deliver them to Subsonic."""

from __future__ import annotations

import logging
import signal
import sqlite3
import threading
from collections.abc import Callable
from typing import Any

from .config import Config, parse_listen_address
from .crawl import CrawlError
from .db import connect, migrate
from .ingress import IngressApp, IngressHTTPServer
from .match import ServerIndex
from .subsonic import SubsonicClient, SubsonicError
from .sync import has_delivery_work, run_delivery

logger = logging.getLogger(__name__)

DEFAULT_RETRY_INTERVAL = 30.0


def _server_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{name} {count}" for name, count in sorted(counts.items()))


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def run_serve(
    config: Config,
    *,
    out: Callable[[str], None] = print,
    stop_event: threading.Event | None = None,
    retry_interval: float = DEFAULT_RETRY_INTERVAL,
    server_clients: dict[str, SubsonicClient] | None = None,
) -> int:
    """Run the ingress HTTP server and delivery loop until stopped."""
    stop = stop_event or threading.Event()
    wakeup = threading.Event()

    worker_conn = connect(config.db_path)
    ingress_conn = connect(config.db_path, check_same_thread=False)
    clients = (
        dict(server_clients)
        if server_clients is not None
        else {server.name: SubsonicClient(server) for server in config.enabled_servers}
    )
    delay = 1.0 / config.adapter.rate_limit if config.adapter.rate_limit > 0 else 0.0
    httpd: IngressHTTPServer | None = None
    thread: threading.Thread | None = None
    installed_signals: dict[signal.Signals, Any] = {}
    index_cache: dict[str, ServerIndex] = {}

    try:
        migrate(worker_conn)
        app = IngressApp(
            config,
            ingress_conn,
            lock=threading.Lock(),
            notify=wakeup.set,
        )
        host, port = parse_listen_address(config.ingress.listen)
        httpd = IngressHTTPServer((host, port), app)
        bound_host, bound_port = httpd.server_address[:2]
        if isinstance(bound_host, bytes):
            bound_host = bound_host.decode("utf-8")
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="slb-ingress",
            daemon=True,
        )
        thread.start()
        out(
            f"serving {config.ingress.protocol} ingress on "
            f"http://{bound_host}:{bound_port} (Ctrl-C to stop)"
        )

        if threading.current_thread() is threading.main_thread():

            def _request_stop(signum: int, frame: object) -> None:
                stop.set()

            for sig in (signal.SIGINT, signal.SIGTERM):
                installed_signals[sig] = signal.getsignal(sig)
                signal.signal(sig, _request_stop)

        while not stop.is_set():
            wakeup.clear()
            if not has_delivery_work(
                worker_conn,
                config.enabled_servers,
                search_only=config.adapter.search_only,
            ):
                if stop.is_set():
                    break
                wakeup.wait(timeout=retry_interval)
                continue
            try:
                report = run_delivery(
                    config,
                    worker_conn,
                    clients,
                    delay=delay,
                    log_deliveries=True,
                    announce_fresh=False,
                    index_cache=index_cache,
                    out=out,
                )
                if (
                    report.scrobbled
                    or report.failed
                    or report.logged
                    or report.echoes
                    or report.incremental_albums
                    or report.incremental_songs
                ):
                    summary: list[str] = []
                    if report.logged:
                        summary.append(
                            f"logged {report.logged} (log-only, not delivered)"
                            + (
                                f": {_server_counts(report.server_logged)}"
                                if report.server_logged
                                else ""
                            )
                        )
                    if report.echoes:
                        summary.append(f"skipped {_plural(report.echoes, 'ledger echo')}")
                    if report.incremental_albums or report.incremental_songs:
                        summary.append(
                            f"incremental: {report.incremental_albums} album(s), "
                            f"{report.incremental_songs} new song(s)"
                        )
                    if report.scrobbled:
                        summary.append(
                            f"delivered {_plural(report.scrobbled, 'scrobble')} to Subsonic"
                            + (
                                f" ({_server_counts(report.server_scrobbled)})"
                                if report.server_scrobbled
                                else ""
                            )
                        )
                    if report.failed:
                        summary.append(
                            f"failed {_plural(report.failed, 'scrobble')}"
                            + (
                                f" ({_server_counts(report.server_failed)})"
                                if report.server_failed
                                else ""
                            )
                        )
                    out("; ".join(summary))
            except (SubsonicError, CrawlError, sqlite3.Error, OSError) as exc:
                logger.warning("delivery pass failed: %s", exc)
                out(f"delivery error: {exc}")
            if stop.is_set():
                break
            wakeup.wait(timeout=retry_interval)
        return 0
    finally:
        for sig, previous in installed_signals.items():
            signal.signal(sig, previous)
        if httpd is not None:
            if thread is not None:
                httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5)
        for client in clients.values():
            close = getattr(client, "close", None)
            if callable(close):
                close()
        ingress_conn.close()
        worker_conn.close()
