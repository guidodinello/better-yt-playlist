"""match: titles → confirmed Last.fm identity, stored in track_metadata."""

from __future__ import annotations

import sqlite3

import pytest
from support.fakes import FakeLastfm, FakeMusicApi
from support.playlist import PLAYLIST, seed_playlist

from better_yt_playlist import db
from better_yt_playlist.lastfm import TrackInfo
from better_yt_playlist.listenbrainz import (
    ListenBrainzRequestFailed,
    ListenBrainzUnavailable,
    RecordingHit,
)
from better_yt_playlist.match import (
    WEAK_LISTENS,
    Identity,
    MatchSource,
    identify,
    identify_names,
    identify_title,
    match_playlist,
    resolve_missing,
    set_manual,
)
from better_yt_playlist.titles import clean_title


@pytest.fixture
def conn(tmp_path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "m.db"))
    return db.connect()


def _meta(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {r["video_id"]: r for r in conn.execute("SELECT * FROM track_metadata")}


def test_parsed_title_confirmed_and_canonicalized() -> None:
    loser = TrackInfo("Tame Impala", "Loser", None, "u", listeners=674_666)
    api = FakeLastfm(known=[loser])
    result = identify(api, "tame impala - LOSER (Official Video)", "tameimpalaVEVO")
    assert result.info == loser
    assert result.source == "parsed"


def test_track_first_title_beats_a_junk_scrobble_entry() -> None:
    # Real case: Last.fm has a 27-listener entry for artist "Loser".
    junk = TrackInfo(
        "Loser", "Tame Impala (Spider-Man: Brand New Day Soundtrack)", None, None, listeners=27
    )
    real = TrackInfo("Tame Impala", "Loser", None, None, listeners=674_666)
    api = FakeLastfm(known=[junk, real])
    result = identify(api, "Loser - Tame Impala (Spider-Man: Brand New Day Soundtrack)", "x")
    assert result.info == real


def test_niche_song_still_matches_when_nothing_bigger_exists() -> None:
    niche = TrackInfo("Small Band", "Local Song", None, None, listeners=40)
    api = FakeLastfm(known=[niche])
    assert identify(api, "Small Band - Local Song", "x").info == niche


def test_multi_artist_credit_falls_back_to_first_artist() -> None:
    api = FakeLastfm(known=[TrackInfo("Bad Bunny", "No Te Hagas", None, None, listeners=90_000)])
    result = identify(api, "Bad Bunny x Jory Boy - No Te Hagas (Video Oficial)", "x")
    assert result.info is not None
    assert result.info.artist == "Bad Bunny"
    assert api.info_calls == [("Bad Bunny x Jory Boy", "No Te Hagas"), ("Bad Bunny", "No Te Hagas")]


def test_unparseable_title_uses_most_listened_search_hit() -> None:
    # Shape of the real track.search response for this title (2026-10-05).
    junk = TrackInfo("pelomusicgroup", "MIRANDA! Fantasmas", None, None, listeners=26)
    real = TrackInfo("Miranda!", "Fantasmas", None, None, listeners=35_394)
    acoustic = TrackInfo("Miranda!", "Fantasmas - Versión acústica", None, None, listeners=2_010)
    api = FakeLastfm(
        known=[junk, real, acoustic],
        search_results={"MIRANDA! Fantasmas": [junk, real, acoustic]},
    )
    result = identify(api, "MIRANDA! Fantasmas (Video Oficial)", "Pelo Music Group")
    assert result.info == real
    assert result.source == "lastfm_search"


def test_search_hit_must_be_named_in_the_title() -> None:
    # Real wrong match before this rule: a popular *different* song.
    elton = TrackInfo("Elton John", "The Bitch Is Back", None, None, listeners=900_000)
    api = FakeLastfm(known=[elton], search_results={"The Vamp Is Back": [elton]})
    assert identify(api, "The Vamp Is Back", "Some Channel").info is None


def test_search_hits_below_listener_floor_are_not_taken() -> None:
    junk = TrackInfo("Buttonik", "GTA San Andreas Theme Song Full ! !", None, None, listeners=862)
    api = FakeLastfm(known=[junk], search_results={"GTA San Andreas Theme Song Full ! !": [junk]})
    result = identify(api, "GTA San Andreas Theme Song Full ! !", "Buttonik")
    assert result.info is None


def test_match_playlist_stores_matches_and_not_found(conn: sqlite3.Connection) -> None:
    seed_playlist(
        conn,
        [
            ("v1", "Aria Vega - Night Drive (Official Video)", "Aria Vega"),
            ("v2", "GTA San Andreas Theme Song Full ! !", "Buttonik"),
            ("v1", "Aria Vega - Night Drive (Official Video)", "Aria Vega"),  # duplicate
        ],
    )

    stats = match_playlist(PLAYLIST, conn=conn, api=_api(NIGHT))

    assert (stats.matched, stats.not_found) == (1, 1)
    meta = _meta(conn)
    assert (meta["v1"]["artist"], meta["v1"]["status"]) == ("Aria Vega", "matched")
    assert (meta["v1"]["recording_mbid"], meta["v1"]["artist_mbid"]) == ("m-night", ARTIST_MBID)
    assert meta["v1"]["source"] == "parsed" and meta["v1"]["resolved_at"] is not None
    assert meta["v2"]["status"] == "not_found"


def test_rerun_skips_known_and_retry_revisits_not_found(conn: sqlite3.Connection) -> None:
    seed_playlist(conn, [("v1", "Aria Vega - Night Drive", None)])
    match_playlist(PLAYLIST, conn=conn, api=FakeMusicApi())
    assert _meta(conn)["v1"]["status"] == "not_found"

    api = _api(NIGHT)
    assert match_playlist(PLAYLIST, conn=conn, api=api).matched == 0
    assert api.queries == []  # a known row, even not_found, is not asked again
    assert match_playlist(PLAYLIST, conn=conn, api=api, retry=True).matched == 1
    assert _meta(conn)["v1"]["artist"] == "Aria Vega"


def test_manual_rows_are_never_overwritten(conn: sqlite3.Connection) -> None:
    seed_playlist(conn, [("v1", "Aria Vega - Night Drive", "Aria Vega")])
    set_manual(conn, "v1", "Aria Vega", "Night Drive (Live)")

    match_playlist(PLAYLIST, conn=conn, api=_api(NIGHT), retry=True)

    row = _meta(conn)["v1"]
    assert (row["track"], row["status"]) == ("Night Drive (Live)", "manual")


def test_set_manual_rejects_unknown_video(conn: sqlite3.Connection) -> None:
    with pytest.raises(SystemExit, match="no video"):
        set_manual(conn, "nope", "A", "B")


def test_progress_is_kept_when_listenbrainz_fails_mid_run(conn: sqlite3.Connection) -> None:
    seed_playlist(
        conn, [("v1", "Aria Vega - Night Drive", None), ("v2", "Zed Moon - Low Tide", None)]
    )
    api = _api(NIGHT)
    api.unavailable_after = 1  # the second song's search hits an outage
    with pytest.raises(ListenBrainzUnavailable):
        match_playlist(PLAYLIST, conn=conn, api=api)
    assert set(_meta(conn)) == {"v1"}


def test_a_rejected_query_is_left_unmatched_for_the_next_run(conn: sqlite3.Connection) -> None:
    seed_playlist(conn, [("v1", "Aria Vega - Night Drive", None)])
    api = _api(NIGHT)
    api.rejected = {"Aria Vega Night Drive"}
    stats = match_playlist(PLAYLIST, conn=conn, api=api)
    assert (stats.matched, stats.not_found, stats.failed) == (0, 0, 1)
    assert _meta(conn) == {}  # no row: the next run asks again


def test_dead_and_removed_videos_are_skipped(conn: sqlite3.Connection) -> None:
    seed_playlist(
        conn, [("dead", "Deleted video", None), ("gone", "Aria Vega - Night Drive", None)]
    )
    conn.execute("UPDATE playlist_items SET unavailable_at = 'x' WHERE video_id = 'dead'")
    conn.execute("UPDATE playlist_items SET removed_at = 'x' WHERE video_id = 'gone'")
    stats = match_playlist(PLAYLIST, conn=conn, api=FakeMusicApi())
    assert (stats.matched, stats.not_found) == (0, 0)


# --- ListenBrainz identification ------------------------------------------------

NIGHT = RecordingHit("m-night", "Aria Vega", "Night Drive")
ARTIST_MBID = "a-aria"


def _api(*hits: RecordingHit, listens: dict[str, int] | None = None) -> FakeMusicApi:
    return FakeMusicApi(
        hits={"Aria Vega Night Drive": list(hits)},
        listen_counts=listens or {h.recording_mbid: 5000 for h in hits},
        artist_mbids={h.recording_mbid: ARTIST_MBID for h in hits},
    )


def test_names_exact_hit_is_identified_with_its_artist_and_listens() -> None:
    got = identify_names(_api(NIGHT), "Aria Vega", "Night Drive")
    assert got == Identity(
        "Aria Vega", "Night Drive", "m-night", ARTIST_MBID, 5000, False, MatchSource.PARSED
    )


def test_names_query_is_artist_then_track() -> None:
    api = _api(NIGHT)
    identify_names(api, "Aria Vega", "Night Drive")
    assert api.queries == ["Aria Vega Night Drive"]


def test_accepts_artist_credit_with_extra_name() -> None:
    hit = RecordingHit("m1", "Aria Vega & Noor", "Night Drive")
    got = identify_names(_api(hit), "Aria Vega", "Night Drive")
    assert got is not None and got.recording_mbid == "m1"


def test_accepts_track_token_equal_variant() -> None:
    api = FakeMusicApi(
        hits={"Noor Dancing in the Dark": [RecordingHit("m1", "Noor", "Dancing in Dark")]},
        listen_counts={"m1": 900},
        artist_mbids={"m1": "a1"},
    )
    got = identify_names(api, "Noor", "Dancing in the Dark")
    assert got is not None and got.recording_mbid == "m1"


def test_prefers_exact_over_loose_even_if_less_popular() -> None:
    loose = RecordingHit("loose", "Aria Vega & Noor", "Night Drive")
    exact = RecordingHit("exact", "Aria Vega", "Night Drive")
    got = identify_names(
        _api(loose, exact, listens={"loose": 90_000, "exact": 100}), "Aria Vega", "Night Drive"
    )
    assert got is not None and got.recording_mbid == "exact"


def test_picks_the_most_listened_duplicate_not_the_first() -> None:
    dupes = [RecordingHit(f"d{i}", "Aria Vega", "Night Drive") for i in range(3)]
    got = identify_names(
        _api(*dupes, listens={"d0": 0, "d1": 3, "d2": 40_000}), "Aria Vega", "Night Drive"
    )
    assert got is not None and (got.recording_mbid, got.listens, got.weak) == ("d2", 40_000, False)


def test_a_match_below_the_floor_is_weak() -> None:
    got = identify_names(
        _api(NIGHT, listens={"m-night": WEAK_LISTENS - 1}), "Aria Vega", "Night Drive"
    )
    assert got is not None and got.weak


def test_same_artist_other_track_yields_only_the_artist() -> None:
    other = RecordingHit("m-other", "Aria Vega", "Day Drive")
    got = identify_names(_api(other), "Aria Vega", "Night Drive")
    assert got == Identity(
        "Aria Vega", "Night Drive", None, ARTIST_MBID, None, False, MatchSource.PARSED
    )


def test_artist_only_rejects_a_distinct_longer_named_artist() -> None:
    # "Prince" must not borrow "Prince Royce"'s artist MBID because the words overlap.
    other = RecordingHit("m-royce", "Prince Royce", "Stand By Me")
    api = FakeMusicApi(
        hits={"Prince Purple Rain": [other]},
        listen_counts={"m-royce": 900_000},
        artist_mbids={"m-royce": "a-royce"},
    )
    assert identify_names(api, "Prince", "Purple Rain") is None


@pytest.mark.parametrize("credit", ["Aria Vega feat. Noor", "Aria Vega & Noor", "Aria Vega, Noor"])
def test_artist_only_accepts_a_featured_or_joint_credit(credit: str) -> None:
    other = RecordingHit("m-other", credit, "Day Drive")
    got = identify_names(_api(other), "Aria Vega", "Night Drive")
    assert got is not None and (got.recording_mbid, got.artist_mbid) == (None, ARTIST_MBID)


def test_artist_only_prefers_the_real_artist_over_a_more_popular_namesake() -> None:
    real = RecordingHit("m-real", "Aria Vega", "Day Drive")
    namesake = RecordingHit("m-ext", "Aria Vega Quartet", "Day Drive")
    api = FakeMusicApi(
        hits={"Aria Vega Night Drive": [namesake, real]},
        listen_counts={"m-real": 10, "m-ext": 800_000},
        artist_mbids={"m-real": ARTIST_MBID, "m-ext": "a-quartet"},
    )
    got = identify_names(api, "Aria Vega", "Night Drive")
    assert got is not None and got.artist_mbid == ARTIST_MBID


def test_artist_only_uses_the_most_listened_artist_hit() -> None:
    a = RecordingHit("m-a", "Aria Vega", "Day Drive")
    b = RecordingHit("m-b", "Aria Vega", "Noon Drive")
    api = FakeMusicApi(
        hits={"Aria Vega Night Drive": [a, b]},
        listen_counts={"m-a": 1, "m-b": 500},
        artist_mbids={"m-a": "wrong", "m-b": ARTIST_MBID},
    )
    got = identify_names(api, "Aria Vega", "Night Drive")
    assert got is not None and got.artist_mbid == ARTIST_MBID


def test_title_artist_only_result_is_weak() -> None:
    hit = RecordingHit("m-other", "Aria Vega", "Day Drive")
    api = FakeMusicApi(
        hits={"Aria Vega Unreleased Thing": [hit]},
        listen_counts={"m-other": 5000},
        artist_mbids={"m-other": ARTIST_MBID},
    )
    got = identify_title(api, "Aria Vega - Unreleased Thing", None)
    assert got is not None and (got.recording_mbid, got.artist_mbid, got.weak) == (
        None,
        ARTIST_MBID,
        True,
    )


def test_nothing_agreeing_is_none() -> None:
    assert identify_names(_api(), "Aria Vega", "Night Drive") is None
    stranger = RecordingHit("m-x", "Somebody Else", "Other Song")
    assert identify_names(_api(stranger), "Aria Vega", "Night Drive") is None


def test_unavailable_propagates() -> None:
    api = _api(NIGHT)
    api.unavailable = True
    with pytest.raises(ListenBrainzUnavailable):
        identify_names(api, "Aria Vega", "Night Drive")


def test_title_parsed_path() -> None:
    api = _api(NIGHT)
    got = identify_title(api, "Aria Vega - Night Drive (Official Video)", "AriaVEVO")
    assert got is not None and got.recording_mbid == "m-night"


def test_title_with_reversed_order_is_found() -> None:
    api = FakeMusicApi(
        hits={"Night Drive Aria Vega": [NIGHT]},
        listen_counts={"m-night": 5000},
        artist_mbids={"m-night": ARTIST_MBID},
    )
    got = identify_title(api, "Night Drive - Aria Vega", None)
    assert got is not None and got.recording_mbid == "m-night"


def test_title_free_text_fallback_finds_a_popular_hit() -> None:
    title = "freshbeats group — ARIA! Night Drive"
    hit = RecordingHit("m-aria", "ARIA!", "Night Drive")
    api = FakeMusicApi(
        hits={clean_title(title): [hit]},
        listen_counts={"m-aria": 35_000},
        artist_mbids={"m-aria": "a"},
    )
    got = identify_title(api, title, None)
    assert got is not None and got.recording_mbid == "m-aria"


def test_title_free_text_guard_rejects_a_different_popular_song() -> None:
    title = "Some Words - The Vamp Is Back"
    hit = RecordingHit("m-b", "Other Band", "The Bitch Is Back")
    api = FakeMusicApi(
        hits={"Some Words The Vamp Is Back": [hit], clean_title(title): [hit]},
        listen_counts={"m-b": 900_000},
        artist_mbids={"m-b": "a"},
    )
    assert identify_title(api, title, None) is None


def test_title_free_text_hit_below_the_floor_is_ignored() -> None:
    title = "freshbeats group — ARIA! Night Drive"
    hit = RecordingHit("m-aria", "ARIA!", "Night Drive")
    api = FakeMusicApi(
        hits={clean_title(title): [hit]},
        listen_counts={"m-aria": WEAK_LISTENS - 1},
        artist_mbids={"m-aria": "a"},
    )
    assert identify_title(api, title, None) is None


def test_a_rejected_query_is_retried_with_fewer_words() -> None:
    long_track = "one two three four five six seven eight nine ten"
    full = f"Aria Vega {long_track}"
    short = " ".join(full.split()[:8])
    hit = RecordingHit("m-long", "Aria Vega", long_track)
    api = FakeMusicApi(
        hits={short: [hit]},
        listen_counts={"m-long": 5000},
        artist_mbids={"m-long": ARTIST_MBID},
        rejected={full},
    )
    got = identify_names(api, "Aria Vega", long_track)
    assert got is not None and got.recording_mbid == "m-long"
    assert api.queries == [full, short]


def test_a_query_rejected_twice_raises_rather_than_reporting_not_found() -> None:
    long_track = "one two three four five six seven eight nine ten"
    full = f"Aria Vega {long_track}"
    api = FakeMusicApi(rejected={full, " ".join(full.split()[:8])})
    with pytest.raises(ListenBrainzRequestFailed):
        identify_names(api, "Aria Vega", long_track)


def test_a_short_rejected_query_has_nothing_shorter_to_try() -> None:
    api = FakeMusicApi(rejected={"Aria Vega Night Drive"})
    with pytest.raises(ListenBrainzRequestFailed):
        identify_names(api, "Aria Vega", "Night Drive")
    assert api.queries == ["Aria Vega Night Drive"]


# --- resolving existing rows -----------------------------------------------------


def _insert_meta(
    conn: sqlite3.Connection,
    video_id: str,
    artist: str | None,
    track: str | None,
    *,
    status: str = "matched",
    source: str = "lastfm_search",
    resolved_at: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO track_metadata (video_id, artist, track, status, source, matched_at, "
        "resolved_at) VALUES (?, ?, ?, ?, ?, '2026-10-01T00:00:00Z', ?)",
        (video_id, artist, track, status, source, resolved_at),
    )
    conn.commit()


def test_old_lastfm_rows_stay_readable_and_untouched(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO track_metadata (video_id, artist, track, status, source, lastfm_url, mbid, "
        "matched_at) VALUES ('v1', 'Aria Vega', 'Night Drive', 'matched', 'lastfm_search', "
        "'http://lfm', 'old-mbid', '2026-10-01T00:00:00Z')"
    )
    conn.commit()
    resolve_missing(conn, _api(NIGHT))
    row = _meta(conn)["v1"]
    assert (row["artist"], row["track"], row["status"], row["source"]) == (
        "Aria Vega",
        "Night Drive",
        "matched",
        "lastfm_search",
    )
    assert (row["lastfm_url"], row["mbid"], row["matched_at"]) == (
        "http://lfm",
        "old-mbid",
        "2026-10-01T00:00:00Z",
    )
    assert (row["recording_mbid"], row["artist_mbid"], row["listens"]) == (
        "m-night",
        ARTIST_MBID,
        5000,
    )
    assert row["resolved_at"] is not None


def test_resolve_never_overwrites_manual_names(conn: sqlite3.Connection) -> None:
    _insert_meta(conn, "v1", "Aria Vega", "Night Drive (my edit)", status="manual", source="manual")
    api = FakeMusicApi(
        hits={"Aria Vega Night Drive (my edit)": [RecordingHit("m1", "Aria Vega", "Night Drive")]},
        listen_counts={"m1": 5000},
        artist_mbids={"m1": ARTIST_MBID},
    )
    resolve_missing(conn, api)
    row = _meta(conn)["v1"]
    assert (row["artist"], row["track"], row["status"], row["source"]) == (
        "Aria Vega",
        "Night Drive (my edit)",
        "manual",
        "manual",
    )


def test_unavailable_does_not_mark_resolved(conn: sqlite3.Connection) -> None:
    _insert_meta(conn, "v1", "Aria Vega", "Night Drive")
    with pytest.raises(ListenBrainzUnavailable):
        resolve_missing(conn, FakeMusicApi(unavailable=True))
    assert _meta(conn)["v1"]["resolved_at"] is None


def test_a_rejected_query_is_skipped_and_left_unresolved(conn: sqlite3.Connection) -> None:
    _insert_meta(conn, "v1", "Aria Vega", "Night Drive")
    _insert_meta(conn, "v2", "Zed Moon", "Low Tide")
    api = FakeMusicApi(
        hits={"Zed Moon Low Tide": [RecordingHit("m2", "Zed Moon", "Low Tide")]},
        listen_counts={"m2": 5000},
        artist_mbids={"m2": "a-zed"},
        rejected={"Aria Vega Night Drive"},
    )
    stats = resolve_missing(conn, api)
    assert stats.failed == 1 and stats.resolved == 1
    assert _meta(conn)["v1"]["resolved_at"] is None
    assert _meta(conn)["v2"]["recording_mbid"] == "m2"


def test_not_found_is_marked_resolved_and_not_asked_again(conn: sqlite3.Connection) -> None:
    _insert_meta(conn, "v1", "Nobody Known", "Nothing")
    api = FakeMusicApi()
    assert resolve_missing(conn, api).not_found == 1
    assert _meta(conn)["v1"]["resolved_at"] is not None
    api.queries.clear()
    resolve_missing(conn, api)
    assert api.queries == []


def test_retry_asks_again_for_rows_that_were_not_found(conn: sqlite3.Connection) -> None:
    _insert_meta(conn, "v1", "Aria Vega", "Night Drive", resolved_at="2026-12-01T00:00:00Z")
    resolve_missing(conn, _api(NIGHT), retry=True)
    assert _meta(conn)["v1"]["recording_mbid"] == "m-night"


def test_resolve_resumes_where_it_stopped(conn: sqlite3.Connection) -> None:
    for i, (artist, track) in enumerate([("Aria Vega", "Night Drive"), ("Zed Moon", "Low Tide")]):
        _insert_meta(conn, f"v{i}", artist, track)
    api = FakeMusicApi(
        hits={
            "Aria Vega Night Drive": [NIGHT],
            "Zed Moon Low Tide": [RecordingHit("m2", "Zed Moon", "Low Tide")],
        },
        listen_counts={"m-night": 5000, "m2": 5000},
        artist_mbids={"m-night": ARTIST_MBID, "m2": "a-zed"},
    )
    api.unavailable_after = 1  # the second song's search hits an outage
    with pytest.raises(ListenBrainzUnavailable):
        resolve_missing(conn, api)
    assert _meta(conn)["v0"]["resolved_at"] is not None
    assert _meta(conn)["v1"]["resolved_at"] is None
    api.unavailable_after = None
    api.queries.clear()
    resolve_missing(conn, api)
    assert api.queries == ["Zed Moon Low Tide"]
    assert _meta(conn)["v1"]["recording_mbid"] == "m2"


def test_artist_only_identity_stores_the_artist_mbid(conn: sqlite3.Connection) -> None:
    _insert_meta(conn, "v1", "Aria Vega", "Night Drive")
    other = RecordingHit("m9", "Aria Vega", "A Different Song")
    resolve_missing(conn, _api(other))
    row = _meta(conn)["v1"]
    assert row["recording_mbid"] is None and row["artist_mbid"] == ARTIST_MBID
    assert row["resolved_at"] is not None


def test_a_manual_correction_clears_the_old_mbids(conn: sqlite3.Connection) -> None:
    seed_playlist(conn, [("v1", "Aria Vega - Night Drive", None)])
    _insert_meta(conn, "v1", "Aria Vega", "Night Drive")
    resolve_missing(conn, _api(NIGHT))
    assert _meta(conn)["v1"]["recording_mbid"] == "m-night"
    set_manual(conn, "v1", "Zed Moon", "Low Tide")
    row = _meta(conn)["v1"]
    assert (row["recording_mbid"], row["artist_mbid"], row["listens"], row["resolved_at"]) == (
        None,
        None,
        None,
        None,
    )
