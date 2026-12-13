"""ListenBrainz similarity caches: results by recording MBID, empties short-lived."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from support.fakes import FakeMusicApi

from better_yt_playlist import db
from better_yt_playlist.listenbrainz import SimilarRecording
from better_yt_playlist.similar import CACHE_TTL, EMPTY_TTL, similar_recordings_for

NOW = datetime(2026, 12, 1, tzinfo=UTC)
SEED = "m-seed"


@pytest.fixture
def conn(tmp_path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "c.db"))
    return db.connect()


def _api(*similar: SimilarRecording) -> FakeMusicApi:
    return FakeMusicApi(similar_recording_map={SEED: list(similar)})


def test_scores_are_scaled_so_the_top_one_is_1(conn: sqlite3.Connection) -> None:
    api = _api(SimilarRecording("m1", "A", "One", 400.0), SimilarRecording("m2", "B", "Two", 100.0))
    got = similar_recordings_for(conn, SEED, api=api, now=NOW)
    assert [(r.track, r.score) for r in got] == [("One", 1.0), ("Two", 0.25)]


def test_a_fresh_result_is_served_from_the_cache(conn: sqlite3.Connection) -> None:
    api = _api(SimilarRecording("m1", "A", "One", 10.0))
    similar_recordings_for(conn, SEED, api=api, now=NOW)
    again = similar_recordings_for(conn, SEED, api=api, now=NOW + CACHE_TTL - timedelta(hours=1))
    assert api.calls == [f"similar_recordings:{SEED}"]
    assert [r.recording_mbid for r in again] == ["m1"]


def test_a_result_older_than_the_ttl_is_fetched_again(conn: sqlite3.Connection) -> None:
    api = _api(SimilarRecording("m1", "A", "One", 10.0))
    similar_recordings_for(conn, SEED, api=api, now=NOW)
    similar_recordings_for(conn, SEED, api=api, now=NOW + CACHE_TTL + timedelta(hours=1))
    assert len(api.calls) == 2


def test_empty_result_expires_after_empty_ttl(conn: sqlite3.Connection) -> None:
    api = _api()
    assert similar_recordings_for(conn, SEED, api=api, now=NOW) == []
    similar_recordings_for(conn, SEED, api=api, now=NOW + EMPTY_TTL - timedelta(hours=1))
    assert len(api.calls) == 1  # still cached
    similar_recordings_for(conn, SEED, api=api, now=NOW + EMPTY_TTL + timedelta(hours=1))
    assert len(api.calls) == 2  # asked again long before CACHE_TTL


def test_error_is_not_cached(conn: sqlite3.Connection) -> None:
    from better_yt_playlist.listenbrainz import ListenBrainzUnavailable

    api = FakeMusicApi(unavailable=True)
    with pytest.raises(ListenBrainzUnavailable):
        similar_recordings_for(conn, SEED, api=api, now=NOW)
    assert conn.execute("SELECT COUNT(*) FROM similar_recording_fetches").fetchone()[0] == 0
    api.unavailable = False
    api.similar_recording_map = {SEED: [SimilarRecording("m1", "A", "One", 10.0)]}
    assert len(similar_recordings_for(conn, SEED, api=api, now=NOW)) == 1


def test_stale_cache_is_served_when_the_service_is_down(conn: sqlite3.Connection) -> None:
    api = _api(SimilarRecording("m1", "A", "One", 10.0))
    similar_recordings_for(conn, SEED, api=api, now=NOW)
    api.unavailable = True
    got = similar_recordings_for(conn, SEED, api=api, now=NOW + CACHE_TTL * 3)
    assert [r.recording_mbid for r in got] == ["m1"]


def test_duplicate_uploads_share_the_cache_by_mbid(conn: sqlite3.Connection) -> None:
    api = _api(SimilarRecording("m1", "A", "One", 10.0))
    similar_recordings_for(conn, SEED, api=api, now=NOW)
    similar_recordings_for(conn, SEED, api=api, now=NOW)  # a second upload, same recording MBID
    assert len(api.calls) == 1
