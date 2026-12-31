"""import-watch-later: a failed read is an error; which insert failures skip a video."""

import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from googleapiclient.errors import HttpError

from better_yt_playlist import db
from better_yt_playlist.import_watch_later import import_watch_later, import_watch_later_local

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


@pytest.fixture
def empty_conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "wl.db"))
    conn = db.connect()
    yield conn
    conn.close()


def _fake_yt_dlp(
    monkeypatch: pytest.MonkeyPatch, *, returncode: int, stdout: str = "", stderr: str = ""
) -> None:
    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr("subprocess.run", run)


def _local(conn: sqlite3.Connection) -> Json:
    return import_watch_later_local(conn=conn)


def _local_dry_run(conn: sqlite3.Connection) -> Json:
    return import_watch_later_local(conn=conn, dry_run=True)


def _api(conn: sqlite3.Connection) -> Json:
    return import_watch_later(name=NAME, client=_Client(), conn=conn)


@pytest.mark.parametrize("run_import", [_local, _local_dry_run, _api])
def test_failed_read_is_an_error_not_an_empty_playlist(
    run_import: Callable[[sqlite3.Connection], Json],
    empty_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_yt_dlp(monkeypatch, returncode=1, stderr="ERROR: HTTP Error 503: Service Unavailable\n")

    with pytest.raises(SystemExit, match=r"(?s)\(exit 1\).*HTTP Error 503") as stopped:
        run_import(empty_conn)

    assert "logged into" not in str(stopped.value)  # a 503 is not a login problem
    assert empty_conn.execute("SELECT count(*) FROM playlist_items").fetchone()[0] == 0


def test_cookie_error_says_to_check_the_login(
    empty_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_yt_dlp(monkeypatch, returncode=1, stderr="ERROR: could not find chrome cookies\n")

    with pytest.raises(SystemExit, match="logged into YouTube"):
        _local(empty_conn)


@pytest.mark.parametrize("run_import", [_local_dry_run, _api])
def test_no_videos_from_a_successful_run_is_not_an_error(
    run_import: Callable[[sqlite3.Connection], Json],
    empty_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _fake_yt_dlp(monkeypatch, returncode=0)

    with caplog.at_level("INFO", logger="byp"):
        assert run_import(empty_conn)["videos"] == 0

    assert "Watch Later is empty, or it couldn't be read." in caplog.text


def test_partial_read_still_imports_what_it_got(
    empty_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_yt_dlp(monkeypatch, returncode=1, stdout='{"id": "v1"}\n', stderr="ERROR: one failed\n")

    assert _local(empty_conn)["inserted"] == 1
