"""Offline matching report over the stored listens and library indexes.

Nothing here calls the network: matching is deterministic against what is already in SQLite,
so the report shows the tier distribution and the unmatched breakdown without side effects.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

from .config import Config, ServerConfig
from .crawl import load_index
from .match import ServerIndex, match_listen
from .models import ListenRecord


def _render(counts: dict[str, int]) -> str:
    return ", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "none"


@dataclass(slots=True)
class ServerReport:
    name: str
    indexed: int = 0
    listens: int = 0
    matched: dict[str, int] = field(default_factory=dict)
    unmatched: dict[str, int] = field(default_factory=dict)
    deliveries: dict[str, int] = field(default_factory=dict)
    skipped: int = 0
    echoes: int = 0
    search_only: bool = False

    def lines(self) -> list[str]:
        if self.search_only:
            lines = [
                f"server {self.name!r}: search-only matching, {self.listens} stored listens",
                "  offline matching skipped (existing index preserved untouched)",
            ]
        else:
            lines = [
                (
                    f"server {self.name!r}: {self.indexed} tracks indexed, "
                    f"{self.listens} stored listens"
                ),
                f"  matched: {_render(self.matched)}",
                f"  unmatched: {_render(self.unmatched)}",
            ]
        if self.skipped:
            lines.append(f"  skipped: {self.skipped} (excluded source)")
        if self.echoes:
            lines.append(f"  echoes: {self.echoes} (ledger echo)")
        lines.append(f"  deliveries: {_render(self.deliveries)}")
        return lines


@dataclass(slots=True)
class Report:
    stored: int = 0
    servers: list[ServerReport] = field(default_factory=list)

    def lines(self) -> list[str]:
        lines = [f"listens: {self.stored} stored"]
        for server in self.servers:
            lines.extend(server.lines())
        return lines


def _load_listens(conn: sqlite3.Connection) -> list[tuple[int, ListenRecord]]:
    rows = conn.execute(
        """
        SELECT id, identity, listened_at, recording_mbid, release_mbid,
               artist, title, release, duration_ms, raw, mbid_source, sources
        FROM listens
        ORDER BY listened_at
        """
    )
    return [
        (
            row["id"],
            ListenRecord(
                identity=row["identity"],
                listened_at=row["listened_at"],
                recording_mbid=row["recording_mbid"],
                release_mbid=row["release_mbid"],
                artist=row["artist"] or "",
                title=row["title"] or "",
                album=row["release"],
                duration_ms=row["duration_ms"],
                raw=row["raw"],
                mbid_source=row["mbid_source"],
                sources=tuple(json.loads(row["sources"])) if row["sources"] else (),
            ),
        )
        for row in rows
    ]


def _server_report(
    conn: sqlite3.Connection,
    server: ServerConfig,
    listens: list[tuple[int, ListenRecord]],
    *,
    search_only: bool = False,
) -> ServerReport:
    result = ServerReport(name=server.name, listens=len(listens), search_only=search_only)
    if not listens:
        return result

    index: ServerIndex | None = None
    if not search_only:
        index = load_index(conn, server.name)
        result.indexed = index.size

    # Explicit/configured exclusions plus rows a previous sync already classified as skipped.
    flavour = server.resolve_flavour()
    excluded = {source.casefold() for source in flavour.exclude_sources}
    skipped_rows = list(
        conn.execute(
            "SELECT listen_id, last_error FROM deliveries "
            "WHERE server_id = ? AND state = 'skipped'",
            (server.name,),
        )
    )
    echo_ids = {int(row["listen_id"]) for row in skipped_rows if row["last_error"] == "ledger echo"}
    skipped_ids = {
        int(row["listen_id"]) for row in skipped_rows if row["last_error"] != "ledger echo"
    }

    for listen_id, record in listens:
        if listen_id in echo_ids:
            result.echoes += 1
            continue
        if listen_id in skipped_ids or (excluded and excluded.intersection(record.sources)):
            result.skipped += 1
            continue
        if search_only:
            continue
        if index is None:
            raise RuntimeError("library index is required when search_only is disabled")
        outcome = match_listen(record, index)
        if outcome.match is not None:
            tier = outcome.match.tier
            result.matched[tier] = result.matched.get(tier, 0) + 1
        else:
            result.unmatched[outcome.reason] = result.unmatched.get(outcome.reason, 0) + 1

    result.deliveries = {
        row["state"]: int(row["n"])
        for row in conn.execute(
            "SELECT state, COUNT(*) AS n FROM deliveries WHERE server_id = ? GROUP BY state",
            (server.name,),
        )
    }
    return result


def build_report(conn: sqlite3.Connection, config: Config) -> Report:
    listens = _load_listens(conn)
    report = Report(stored=len(listens))
    report.servers = [
        _server_report(
            conn,
            server,
            listens,
            search_only=config.adapter.search_only,
        )
        for server in config.enabled_servers
    ]
    return report
