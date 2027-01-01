from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from slb.db import connect, migrate, schema_version


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        assert schema_version(connection) == 0
        assert migrate(connection) == 7
        assert migrate(connection) == 7

        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        connection.close()

    assert {"meta", "listens", "deliveries", "track_index", "crawl_state"} <= tables


def test_wal_mode_is_enabled(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        connection.close()

    assert str(mode).lower() == "wal"


def test_foreign_keys_are_enforced(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO deliveries(listen_id, server_id, updated_at) VALUES (999, 'lms', 0)"
            )
    finally:
        connection.close()


def test_listen_identity_is_unique(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        row = (
            "identity-1",
            1_700_000_000,
            "raw-json",
            1_700_000_000,
        )
        connection.execute(
            "INSERT INTO listens(identity, listened_at, raw, created_at) VALUES (?, ?, ?, ?)",
            row,
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO listens(identity, listened_at, raw, created_at) VALUES (?, ?, ?, ?)",
                row,
            )
    finally:
        connection.close()
