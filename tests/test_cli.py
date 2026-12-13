"""CLI: a ListenBrainz outage must not fail the nightly `match` and `warm` steps."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from support.fakes import FakeMusicApi

from better_yt_playlist import cli
from better_yt_playlist.listenbrainz import ListenBrainzClient, ListenBrainzError


class _Broken(FakeMusicApi):
    def search_recordings(self, query: str):  # type: ignore[no-untyped-def]
        raise ListenBrainzError("search failed (HTTP 400)")


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *argv: str, api: FakeMusicApi) -> int:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    monkeypatch.setattr("sys.argv", ["byp", *argv])
    monkeypatch.setattr(ListenBrainzClient, "from_env", staticmethod(lambda: api))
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


def test_match_exits_zero_when_listenbrainz_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_unmatched_video(tmp_path)
    with caplog.at_level(logging.WARNING, logger="byp"):
        code = _run(
            monkeypatch, tmp_path, "match", "--playlist", "PL", api=FakeMusicApi(unavailable=True)
        )
    assert code == 0
    assert "ListenBrainz unavailable" in caplog.text


def test_match_other_listenbrainz_error_still_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_unmatched_video(tmp_path)
    with pytest.raises(SystemExit, match="HTTP 400") as exc:
        _run(monkeypatch, tmp_path, "match", "--playlist", "PL", api=_Broken())
    assert isinstance(exc.value.__cause__, ListenBrainzError)


def test_match_identifies_new_videos_and_resolves_old_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from support.fakes import music

    from better_yt_playlist import db

    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_unmatched_video(tmp_path)
    conn = db.connect()
    conn.execute(
        "INSERT INTO playlist_items (playlist_item_id, playlist_id, video_id, position, title, "
        "synced_at) VALUES ('i2', 'PL', 'v2', 1, 'Old - Row', '2026-12-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO track_metadata (video_id, artist, track, status, source, matched_at) "
        "VALUES ('v2', 'Old', 'Row', 'matched', 'lastfm_search', '2026-10-01T00:00:00Z')"
    )
    conn.commit()
    api = music(known=[("Artist", "Song"), ("Old", "Row")])
    assert _run(monkeypatch, tmp_path, "match", "--playlist", "PL", api=api) == 0
    rows = {
        r["video_id"]: r["recording_mbid"]
        for r in db.connect().execute("SELECT video_id, recording_mbid FROM track_metadata")
    }
    assert rows["v1"] is not None and rows["v2"] is not None


def test_warm_exits_zero_when_listenbrainz_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from support.playlist import give_mbids

    from better_yt_playlist import db

    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    _seed_matched_song(tmp_path)
    give_mbids(db.connect(), "v1", "Artist", "Song")  # so warm asks ListenBrainz
    with caplog.at_level(logging.WARNING, logger="byp"):
        code = _run(
            monkeypatch, tmp_path, "warm", "--playlist", "PL", api=FakeMusicApi(unavailable=True)
        )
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


def test_match_resolve_needs_a_contact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("BYP_CONTACT", raising=False)
    monkeypatch.setattr("sys.argv", ["byp", "match", "--playlist", "PLx", "--resolve"])
    with pytest.raises(SystemExit, match="BYP_CONTACT"):
        cli.main()
