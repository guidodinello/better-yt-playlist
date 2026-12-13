"""CLI: a Last.fm outage (error 33) must not fail the nightly `match` and `warm` steps."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from better_yt_playlist import cli
from better_yt_playlist.lastfm import (
    HttpResponse,
    LastfmClient,
    LastfmError,
    RetryPolicy,
)

_PRO_REQUIRED = {"error": 33, "message": "Pro Required - the API key owner needs Pro"}


def _transport_returning(status: int, body: dict[str, object]):
    def transport(_url: str) -> HttpResponse:
        return HttpResponse(status, json.dumps(body).encode(), {})

    return transport


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *argv: str,
    status: int,
    body: dict[str, object],
) -> int:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    monkeypatch.setattr("sys.argv", ["byp", *argv])
    client = LastfmClient(
        "k",
        transport=_transport_returning(status, body),
        policy=RetryPolicy(max_attempts=1),
        sleep=lambda _s: None,
    )
    monkeypatch.setattr(LastfmClient, "from_env", staticmethod(lambda: client))
    # warm refuses to start without yt-dlp; it is never called here.
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/yt-dlp")
    return cli.main()


def _seed_unmatched_video(tmp_path: Path) -> None:
    from better_yt_playlist import db

    conn = db.connect()
    conn.execute(
        "INSERT INTO playlist_items (playlist_item_id, playlist_id, video_id, position, title, "
        "synced_at) VALUES ('i1', 'PL', 'v1', 0, 'Artist - Song', '2026-12-01T00:00:00Z')"
    )
    conn.commit()


def test_match_exits_zero_when_lastfm_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_unmatched_video(tmp_path)
    with caplog.at_level(logging.WARNING, logger="byp"):
        code = _run(
            monkeypatch, tmp_path, "match", "--playlist", "PL", status=403, body=_PRO_REQUIRED
        )
    assert code == 0
    assert "Pro Required" in caplog.text


def test_warm_exits_zero_when_listenbrainz_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from support.fakes import FakeMusicApi
    from support.playlist import give_mbids

    from better_yt_playlist import db
    from better_yt_playlist.listenbrainz import ListenBrainzClient

    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_matched_song(tmp_path)
    give_mbids(db.connect(), "v1", "Artist", "Song")  # so warm asks ListenBrainz
    monkeypatch.setattr(
        ListenBrainzClient, "from_env", staticmethod(lambda: FakeMusicApi(unavailable=True))
    )
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/yt-dlp")
    monkeypatch.setattr("sys.argv", ["byp", "warm", "--playlist", "PL"])
    with caplog.at_level(logging.WARNING, logger="byp"):
        code = cli.main()
    assert code == 0
    assert "ListenBrainz unavailable" in caplog.text


def _seed_matched_song(tmp_path: Path) -> None:
    _seed_unmatched_video(tmp_path)
    from better_yt_playlist import db

    conn = db.connect()
    conn.execute(
        "INSERT INTO track_metadata (video_id, artist, track, status, source, matched_at) "
        "VALUES ('v1', 'Artist', 'Song', 'matched', 'parsed', '2026-12-01T00:00:00Z')"
    )
    conn.commit()


def test_match_other_lastfm_error_still_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_unmatched_video(tmp_path)
    with pytest.raises(SystemExit, match="Invalid method signature") as exc:
        _run(
            monkeypatch,
            tmp_path,
            "match",
            "--playlist",
            "PL",
            status=400,
            body={"error": 13, "message": "Invalid method signature"},
        )
    assert isinstance(exc.value.__cause__, LastfmError)


def test_match_resolve_needs_a_contact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("BYP_CONTACT", raising=False)
    monkeypatch.setattr("sys.argv", ["byp", "match", "--playlist", "PLx", "--resolve"])
    with pytest.raises(SystemExit, match="BYP_CONTACT"):
        cli.main()
