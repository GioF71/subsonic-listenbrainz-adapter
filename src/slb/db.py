"""SQLite storage: connection handling and migrations.

The database is the only shared state between the three loops (ingest, crawl, delivery),
so it is opened in WAL mode with a single writer at a time and short transactions.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 7

MIGRATION_1: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS listens (
        id             INTEGER PRIMARY KEY,
        identity       TEXT NOT NULL UNIQUE,
        listened_at    INTEGER NOT NULL,
        recording_mbid TEXT,
        release_mbid   TEXT,
        artist         TEXT,
        title          TEXT,
        release        TEXT,
        duration_ms    INTEGER,
        raw            TEXT NOT NULL,
        state          TEXT NOT NULL DEFAULT 'pending',
        reason         TEXT,
        attempts       INTEGER NOT NULL DEFAULT 0,
        created_at     INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS listens_state ON listens(state, listened_at)",
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        listen_id  INTEGER NOT NULL REFERENCES listens(id) ON DELETE CASCADE,
        server_id  TEXT NOT NULL,
        state      TEXT NOT NULL DEFAULT 'pending',
        song_id    TEXT,
        confidence TEXT,
        attempts   INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (listen_id, server_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS track_index (
        server_id      TEXT NOT NULL,
        song_id        TEXT NOT NULL,
        recording_mbid TEXT,
        release_mbid   TEXT,
        title          TEXT NOT NULL,
        folded_title   TEXT NOT NULL,
        artist         TEXT,
        album          TEXT,
        duration_s     INTEGER,
        last_seen_at   INTEGER NOT NULL,
        PRIMARY KEY (server_id, song_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS track_index_mbid ON track_index(server_id, recording_mbid)",
    """
    CREATE TABLE IF NOT EXISTS crawl_state (
        server_id            TEXT PRIMARY KEY,
        cursor               TEXT,
        last_full_crawl_at   INTEGER,
        last_incremental_at  INTEGER,
        last_scan_seen       INTEGER NOT NULL DEFAULT 0
    )
    """,
)

MIGRATION_2: tuple[str, ...] = (
    # Album names are present on essentially every listen and are what separates a studio
    # recording from its live or remastered siblings.
    "ALTER TABLE track_index ADD COLUMN folded_album TEXT",
    "CREATE INDEX IF NOT EXISTS track_index_title ON track_index(server_id, folded_title)",
)

MIGRATION_3: tuple[str, ...] = (
    # One-shot history import bookkeeping: where the walk stopped and whether it finished.
    """
    CREATE TABLE IF NOT EXISTS ingest_state (
        source          TEXT PRIMARY KEY,
        backfill_cursor INTEGER,
        backfill_done   INTEGER NOT NULL DEFAULT 0,
        backfill_policy TEXT,
        updated_at      INTEGER NOT NULL DEFAULT 0
    )
    """,
)

MIGRATION_4: tuple[str, ...] = (
    # Whether an MBID came from the submitting client or from ListenBrainz's own mapper.
    # The latter can be wrong, so it is only trusted with textual agreement.
    "ALTER TABLE listens ADD COLUMN mbid_source TEXT",
)

MIGRATION_5: tuple[str, ...] = (
    # Identifiers stored before mbid_mapping support all came from the submitting client.
    (
        "UPDATE listens SET mbid_source = 'client' "
        "WHERE recording_mbid IS NOT NULL AND mbid_source IS NULL"
    ),
)

MIGRATION_6: tuple[str, ...] = (
    # Every source string a listen carries, JSON-encoded, for per-server exclusion.
    "ALTER TABLE listens ADD COLUMN sources TEXT",
)

MIGRATION_7: tuple[str, ...] = (
    # Previous getScanStatus boolean, used to detect the scanning true -> false edge.
    "ALTER TABLE crawl_state ADD COLUMN last_scan_scanning INTEGER",
)

MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: MIGRATION_1,
    2: MIGRATION_2,
    3: MIGRATION_3,
    4: MIGRATION_4,
    5: MIGRATION_5,
    6: MIGRATION_6,
    7: MIGRATION_7,
}


def connect(path: str | Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the database with the pragmas the design depends on.

    ``check_same_thread=False`` is used by the ingress HTTP server, where one connection is
    shared by request threads and every access is serialised behind a lock.
    """
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        db_path,
        timeout=10.0,
        isolation_level=None,
        check_same_thread=check_same_thread,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit write transaction.

    Connections are opened in autocommit mode, so a loop of bare ``execute`` calls fsyncs once
    per row. Batching a page of work into one transaction is the difference between seconds and
    minutes on a large crawl. Keep network calls *outside* the transaction.
    """
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    else:
        connection.execute("COMMIT")


def schema_version(connection: sqlite3.Connection) -> int:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    row = connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row["value"]) if row else 0


def migrate(connection: sqlite3.Connection) -> int:
    """Apply pending migrations sequentially; return the resulting schema version."""
    current = schema_version(connection)
    target = max(MIGRATIONS)
    if current >= target:
        return current

    for version in sorted(MIGRATIONS):
        if version <= current:
            continue
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in MIGRATIONS[version]:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(version),),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    return schema_version(connection)
