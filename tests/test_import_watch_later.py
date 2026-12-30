"""import_watch_later (--api): which insert failures skip a video and which end the run."""

import sqlite3
from typing import Any

import pytest
from googleapiclient.errors import HttpError

from better_yt_playlist import db
from better_yt_playlist.import_watch_later import import_watch_later

Json = dict[str, Any]

NAME = "Imported"


class _Resp:
    status = 404
    reason = "error"


class _Insert:
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def execute(self, num_retries: int = 0) -> Json:
        if self.error is not None:
            raise self.error
        return {"id": "PLitem"}


class _Client:
    """``playlistItems().insert`` raises ``errors[video_id]``, else succeeds."""

    def __init__(self, errors: dict[str, Exception] | None = None) -> None:
        self.errors = errors or {}
        self.insert_calls: list[str] = []

    def playlistItems(self) -> _Client:
        return self

    def insert(self, *, part: str, body: Json) -> _Insert:
        vid = str(body["snippet"]["resourceId"]["videoId"])
        self.insert_calls.append(vid)
        return _Insert(self.errors.get(vid))


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    monkeypatch.setattr(
        "better_yt_playlist.import_watch_later.fetch_watch_later_ids",
        lambda browser="chrome": ["v1", "v2", "v3"],
    )
    conn = db.connect()
    db.set_state(conn, f"api_playlist_id::{NAME}", "PLtarget")  # reused, not created
    return conn


def test_rejected_and_unreachable_videos_are_skipped(conn: sqlite3.Connection) -> None:
    client = _Client(
        {
            "v1": HttpError(_Resp(), b"video not found"),  # type: ignore[arg-type]
            "v2": TimeoutError("timed out"),
        }
    )

    result = import_watch_later(name=NAME, client=client, conn=conn)

    assert (result["imported"], result["skipped"]) == (1, 2)
    assert client.insert_calls == ["v1", "v2", "v3"]


def test_database_error_after_an_insert_stops_the_run(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*_: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db.Quota, "charge", locked)
    client = _Client()

    with pytest.raises(sqlite3.OperationalError):
        import_watch_later(name=NAME, client=client, conn=conn)
    assert client.insert_calls == ["v1"]
