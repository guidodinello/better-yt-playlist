"""import_remaining: permanently-failing videos are recorded and not retried."""

import sqlite3
from http.client import IncompleteRead
from typing import Any

import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from httplib2 import ServerNotFoundError

from better_yt_playlist import db
from better_yt_playlist.import_wl_to_yt import import_remaining

Json = dict[str, Any]

WL = "WL"
TARGET = "PLtarget"


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = "error"


class _Req:
    def __init__(self, payload: Json) -> None:
        self.payload = payload

    def execute(self, num_retries: int = 0) -> Json:
        return self.payload


class _Raiser:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def execute(self, num_retries: int = 0) -> Json:
        raise self.exc


class InsertFake:
    """Fake client whose ``playlistItems().insert`` fails permanently for ``dead`` ids."""

    def __init__(self, dead: set[str] | None = None) -> None:
        self.dead = dead or set()
        self.insert_calls: list[str] = []

    def playlistItems(self) -> InsertFake:
        return self

    def insert(self, *, part: str, body: Json) -> _Req | _Raiser:
        vid = str(body["snippet"]["resourceId"]["videoId"])
        self.insert_calls.append(vid)
        if vid in self.dead:
            return _Raiser(HttpError(_Resp(404), b"video not found"))  # type: ignore[arg-type]
        return _Req({"id": f"{TARGET}-{vid}"})


def _seed_wl(conn: sqlite3.Connection, video_ids: list[str]) -> None:
    conn.executemany(
        "INSERT INTO playlist_items "
        "(playlist_item_id, playlist_id, video_id, position, synced_at) "
        "VALUES (?, ?, ?, ?, 'now')",
        [(f"{WL}-{vid}", WL, vid, i) for i, vid in enumerate(video_ids)],
    )
    conn.commit()


def test_permanently_failed_video_is_recorded_and_not_retried(
    tmp_path: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    _seed_wl(conn, ["good1", "dead1", "good2"])

    fake = InsertFake(dead={"dead1"})
    monkeypatch.setattr(
        "better_yt_playlist.import_wl_to_yt.get_client", lambda project="default": fake
    )

    result = import_remaining(TARGET, conn=conn)
    assert result["imported"] == 2
    assert result["skipped"] == 1
    assert fake.insert_calls == ["good1", "dead1", "good2"]

    failed = {
        r[0]
        for r in conn.execute(
            "SELECT video_id FROM import_failures WHERE target_playlist_id = ?", (TARGET,)
        ).fetchall()
    }
    assert failed == {"dead1"}

    # Re-run: the dead video must not be retried again.
    fake.insert_calls.clear()
    result2 = import_remaining(TARGET, conn=conn)
    assert result2["imported"] == 0
    assert fake.insert_calls == []


def test_full_playlist_stops_run_without_marking_videos_failed(
    tmp_path: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    _seed_wl(conn, ["v1", "v2", "v3"])

    full = HttpError(
        _Resp(403),  # type: ignore[arg-type]
        b'{"error": {"errors": [{"reason": "playlistContainsMaximumNumberOfVideos"}]}}',
    )

    class FullFake(InsertFake):
        def insert(self, *, part: str, body: Json) -> _Req | _Raiser:
            self.insert_calls.append(str(body["snippet"]["resourceId"]["videoId"]))
            return _Raiser(full)

    fake = FullFake()
    monkeypatch.setattr(
        "better_yt_playlist.import_wl_to_yt.get_client", lambda project="default": fake
    )

    result = import_remaining(TARGET, conn=conn)
    assert result["imported"] == 0
    assert fake.insert_calls == ["v1"]  # one rejection is enough to stop, on every project
    assert conn.execute("SELECT count(*) FROM import_failures").fetchone()[0] == 0


def test_missing_playlist_stops_run_without_marking_videos_failed(
    tmp_path: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    _seed_wl(conn, ["v1", "v2", "v3"])

    missing = HttpError(
        _Resp(404),  # type: ignore[arg-type]
        b'{"error": {"errors": [{"reason": "playlistNotFound"}]}}',
    )

    class MissingFake(InsertFake):
        def insert(self, *, part: str, body: Json) -> _Req | _Raiser:
            self.insert_calls.append(str(body["snippet"]["resourceId"]["videoId"]))
            return _Raiser(missing)

    fake = MissingFake()
    monkeypatch.setattr(
        "better_yt_playlist.import_wl_to_yt.get_client", lambda project="default": fake
    )

    result = import_remaining(TARGET, conn=conn)
    assert result["imported"] == 0
    assert fake.insert_calls == ["v1"]
    assert conn.execute("SELECT count(*) FROM import_failures").fetchone()[0] == 0


def test_summary_counts_only_watch_later_videos(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    _seed_wl(conn, ["in1", "dead1", "new1"])
    # Already in the target: one Watch Later video, plus one added from elsewhere.
    conn.executemany(
        "INSERT INTO playlist_items "
        "(playlist_item_id, playlist_id, video_id, position, synced_at) "
        "VALUES (?, ?, ?, 0, 'now')",
        [(f"{TARGET}-in1", TARGET, "in1"), (f"{TARGET}-other", TARGET, "other")],
    )
    conn.commit()

    fake = InsertFake(dead={"dead1"})
    monkeypatch.setattr(
        "better_yt_playlist.import_wl_to_yt.get_client", lambda project="default": fake
    )

    result = import_remaining(TARGET, conn=conn)
    assert result == {"total": 3, "already": 1, "imported": 1, "skipped": 1, "failed": 1}

    assert import_remaining(TARGET, conn=conn) == {
        "total": 3,
        "already": 2,
        "imported": 0,
        "skipped": 0,
        "failed": 1,
    }


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("timed out"),
        ServerNotFoundError("unable to find the server"),
        IncompleteRead(b""),
        RefreshError("invalid_grant"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_network_failure_skips_the_video_and_a_later_run_retries_it(
    tmp_path: Any, monkeypatch: Any, error: Exception
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    _seed_wl(conn, ["v1", "v2"])

    pending = [error]  # only the first insert fails

    class FlakyFake(InsertFake):
        def insert(self, *, part: str, body: Json) -> _Req | _Raiser:
            request = super().insert(part=part, body=body)
            return _Raiser(pending.pop()) if pending else request

    fake = FlakyFake()
    monkeypatch.setattr(
        "better_yt_playlist.import_wl_to_yt.get_client", lambda project="default": fake
    )

    result = import_remaining(TARGET, conn=conn)
    assert (result["imported"], result["skipped"]) == (1, 1)
    assert fake.insert_calls == ["v1", "v2"]
    assert conn.execute("SELECT count(*) FROM import_failures").fetchone()[0] == 0

    fake.insert_calls.clear()
    assert import_remaining(TARGET, conn=conn)["imported"] == 1
    assert fake.insert_calls == ["v1"]


def test_database_error_after_an_insert_stops_the_run(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    _seed_wl(conn, ["v1", "v2"])
    fake = InsertFake()
    monkeypatch.setattr(
        "better_yt_playlist.import_wl_to_yt.get_client", lambda project="default": fake
    )

    def locked(*_: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db.Quota, "charge", locked)

    with pytest.raises(sqlite3.OperationalError):
        import_remaining(TARGET, conn=conn)
    assert fake.insert_calls == ["v1"]  # nothing else is inserted that can't be recorded
