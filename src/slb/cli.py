"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .config import (
    BackfillPolicy,
    Config,
    ConfigError,
    load_config,
    parse_backfill,
    parse_duration,
)
from .config_init import STARTER_CONFIG, write_starter_config
from .db import connect, migrate
from .doctor import has_failures, print_checks, run_checks
from .listenbrainz import ListenBrainzClient, ListenBrainzError
from .log import setup_logging
from .report import build_report
from .run import run_poll
from .serve import run_serve
from .subsonic import SubsonicClient, SubsonicError
from .sync import run_sync


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="slb",
        description=(
            "Scrobble ListenBrainz listens to a Subsonic/OpenSubsonic server. "
            "With no command, runs `serve`."
        ),
    )
    parser.add_argument("--version", action="version", version=f"slb {__version__}")
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="config file (default: $SLB_CONFIG, /data/config.toml, ./config.toml)",
    )

    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser(
        "serve",
        help="serve an ingress API (ListenBrainz/Maloja) and scrobble continuously (default)",
    )

    run_parser = subparsers.add_parser(
        "run",
        help="continuous poll loop: fetch new listens, index the library, scrobble",
    )
    run_parser.add_argument(
        "--poll-interval",
        metavar="DURATION",
        help="override listenbrainz.poll_interval for this run (e.g. 30s, 5m)",
    )

    sync_parser = subparsers.add_parser(
        "sync", help="one pass: read new listens, index the library, scrobble"
    )
    sync_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="match and report only; no delivery rows, no scrobbles",
    )
    sync_parser.add_argument(
        "--refresh",
        action="store_true",
        help="crawl the library even if the index is still fresh (crawl_interval)",
    )
    sync_parser.add_argument(
        "--backfill",
        metavar="MODE",
        help="override the history policy for this run: none | all | latest[:N] | N | YYYY-MM-DD",
    )

    subparsers.add_parser("doctor", help="probe configuration, database, ListenBrainz and servers")

    config_parser = subparsers.add_parser("config", help="inspect the effective configuration")
    config_sub = config_parser.add_subparsers(dest="config_command")
    config_sub.add_parser("show", help="print the effective configuration (secrets redacted)")
    init_parser = config_sub.add_parser("init", help="write a starter config.toml")
    init_parser.add_argument(
        "--path",
        metavar="PATH",
        default="config.toml",
        help="destination path (default: ./config.toml)",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing file",
    )
    init_parser.add_argument(
        "--stdout",
        action="store_true",
        help="print the starter configuration to stdout instead of writing a file",
    )

    subparsers.add_parser(
        "report", help="show matching tiers and unmatched reasons from the stored data"
    )

    return parser


def _secrets(config: Config) -> list[str]:
    values: list[str] = []
    if config.listenbrainz.token:
        values.append(config.listenbrainz.token.reveal())
    if config.ingress.token:
        values.append(config.ingress.token.reveal())
    for server in config.servers:
        if server.api_key:
            values.append(server.api_key.reveal())
        if server.password:
            values.append(server.password.reveal())
    return values


def _sync(
    config: Config,
    *,
    dry_run: bool = False,
    force_refresh: bool = False,
    backfill: BackfillPolicy | None = None,
) -> int:
    problems = config.validate_poll()
    if problems:
        for problem in problems:
            print(f"config: {problem}", file=sys.stderr)
        return 2

    delay = 1.0 / config.adapter.rate_limit if config.adapter.rate_limit > 0 else 0.0
    connection = connect(config.db_path)
    clients = {server.name: SubsonicClient(server) for server in config.enabled_servers}
    try:
        migrate(connection)
        with ListenBrainzClient(config.listenbrainz) as lb_client:
            report = run_sync(
                config,
                connection,
                lb_client,
                clients,
                delay=delay,
                dry_run=dry_run,
                force_refresh=force_refresh,
                backfill=backfill,
            )
    except (ListenBrainzError, SubsonicError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        for client in clients.values():
            client.close()
        connection.close()

    for line in report.lines():
        print(line)
    return 0 if report.failed == 0 else 1


def _report(config: Config) -> int:
    connection = connect(config.db_path)
    try:
        migrate(connection)
        report = build_report(connection, config)
    except (sqlite3.Error, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        connection.close()

    for line in report.lines():
        print(line)
    return 0


def _serve(config: Config) -> int:
    problems = config.validate_serve()
    if problems:
        for problem in problems:
            print(f"config: {problem}", file=sys.stderr)
        return 2
    try:
        return run_serve(config)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _config_init(args: argparse.Namespace) -> int:
    if args.stdout:
        print(STARTER_CONFIG, end="")
        return 0
    path = Path(args.path).expanduser()
    try:
        write_starter_config(path, force=bool(args.force))
    except FileExistsError:
        print(
            f"error: {path} already exists (use --force to overwrite)",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"error: cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {path}")
    return 0


def _run(config: Config, *, poll_interval: float | None = None) -> int:
    problems = config.validate_poll()
    if problems:
        for problem in problems:
            print(f"config: {problem}", file=sys.stderr)
        return 2

    delay = 1.0 / config.adapter.rate_limit if config.adapter.rate_limit > 0 else 0.0
    connection = connect(config.db_path)
    clients = {server.name: SubsonicClient(server) for server in config.enabled_servers}
    try:
        migrate(connection)
        with ListenBrainzClient(config.listenbrainz) as lb_client:
            return run_poll(
                config,
                connection,
                lb_client,
                clients,
                delay=delay,
                poll_interval=poll_interval,
            )
    except (ListenBrainzError, SubsonicError, sqlite3.Error, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        for client in clients.values():
            client.close()
        connection.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        args.command = "serve"
    if args.command == "config" and getattr(args, "config_command", None) == "init":
        return _config_init(args)

    try:
        config = load_config(path=Path(args.config) if args.config else None)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    setup_logging(config.log_level, secrets=_secrets(config))

    if args.command == "config":
        print(json.dumps(config.describe(), indent=2))
        return 0

    if args.command == "doctor":
        checks = run_checks(config)
        print_checks(checks)
        return 1 if has_failures(checks) else 0

    if args.command == "report":
        return _report(config)

    if args.command == "sync":
        policy: BackfillPolicy | None = None
        raw_backfill = getattr(args, "backfill", None)
        if raw_backfill:
            try:
                policy = parse_backfill(raw_backfill)
            except ConfigError as exc:
                print(f"config error: {exc}", file=sys.stderr)
                return 2
        return _sync(
            config,
            dry_run=bool(getattr(args, "dry_run", False)),
            force_refresh=bool(getattr(args, "refresh", False)),
            backfill=policy,
        )

    if args.command == "run":
        poll_interval: float | None = None
        raw_poll_interval = getattr(args, "poll_interval", None)
        if raw_poll_interval:
            try:
                poll_interval = float(
                    parse_duration(raw_poll_interval, field_name="--poll-interval")
                )
            except ConfigError as exc:
                print(f"config error: {exc}", file=sys.stderr)
                return 2
            if poll_interval <= 0:
                print("config error: --poll-interval must be positive", file=sys.stderr)
                return 2
        return _run(config, poll_interval=poll_interval)

    if args.command == "serve":
        return _serve(config)

    parser.error(f"unknown command: {args.command}")
    return 2
