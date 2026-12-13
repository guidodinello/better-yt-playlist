"""db: connecting upgrades a database made before the ListenBrainz columns existed."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from better_yt_playlist import db

OLD_TRACK_METADATA = """
CREATE TABLE track_metadata (
    video_id   TEXT PRIMARY KEY,
    artist     TEXT,
    track      TEXT,
    status     TEXT NOT NULL,
    source     TEXT NOT NULL,
    lastfm_url TEXT,
    mbid       TEXT,
    matched_at TEXT NOT NULL
)
"""
NEW_COLUMNS = {"recording_mbid", "artist_mbid", "listens", "resolved_at"}


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in conn.execute("PRAGMA table_info(track_metadata)")}


def test_migrate_adds_columns_to_pre_listenbrainz_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(OLD_TRACK_METADATA)
    old.execute(
        "INSERT INTO track_metadata VALUES "
        "('v1', 'Aria Vega', 'Night Drive', 'matched', 'lastfm_search', 'http://x', 'old-mbid', "
        "'2026-10-01T00:00:00Z')"
    )
    old.commit()
    old.close()
    monkeypatch.setenv("BYP_DB", str(path))

    conn = db.connect()

    assert _columns(conn) >= NEW_COLUMNS
    row = conn.execute("SELECT * FROM track_metadata WHERE video_id = 'v1'").fetchone()
    assert (row["artist"], row["track"], row["source"], row["mbid"]) == (
        "Aria Vega",
        "Night Drive",
        "lastfm_search",
        "old-mbid",
    )
    assert row["recording_mbid"] is None and row["resolved_at"] is None


def test_a_new_database_has_the_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "new.db"))
    assert _columns(db.connect()) >= NEW_COLUMNS
