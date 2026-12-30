"""similar / discover: seed resolution, playlist join, exclusion, and caching."""

import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from support.fakes import FakeMusicApi, FakeResolver, art_mbid, music, rec_mbid
from support.playlist import PLAYLIST, give_mbids, seed_playlist

from better_yt_playlist import db
from better_yt_playlist.listenbrainz import ListenBrainzUnavailable
from better_yt_playlist.match import set_manual
from better_yt_playlist.similar import (
    EMPTY_TTL,
    AmbiguousSeed,
    Basis,
    Seed,
    SeedError,
    YoutubeHit,
    YoutubeLookupFailed,
    YtDlpResolver,
    discover,
    resolve_seed,
    similar,
)

NOW = datetime(2026, 10, 1, tzinfo=UTC)
LOSER = ("Tame Impala", "Loser")


def _sim(artist: str, track: str, match: float) -> tuple[str, str, float]:
    return (artist, track, match)


@pytest.fixture
def conn(tmp_path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("BYP_DB", str(tmp_path / "s.db"))
    conn = db.connect()
    seed_playlist(
        conn,
        [
            ("vLoser", "Tame Impala - Loser (Official Video)", "tameimpalaVEVO"),
            ("vRoll", "Adele - Rolling in the Deep (Official Music Video)", "Adele"),
            ("vLost", "Tame Impala - Lost In Yesterday (Official Video)", "tameimpalaVEVO"),
            ("vHello", "Adele - Hello", "Adele"),
        ],
    )
    for vid, artist, track in [
        ("vRoll", "Adele", "Rolling in the Deep"),
        ("vLost", "Tame Impala", "Lost in Yesterday"),
        ("vHello", "Adele", "Hello"),
    ]:
        set_manual(conn, vid, artist, track)
        give_mbids(conn, vid, artist, track)
    return conn


def test_resolve_seed_matches_unmatched_seed_on_the_spot(conn: sqlite3.Connection) -> None:
    seed = resolve_seed(conn, PLAYLIST, "loser", api=music(known=[LOSER]))
    assert (seed.video_id, seed.artist, seed.track) == ("vLoser", "Tame Impala", "Loser")
    row = conn.execute("SELECT status FROM track_metadata WHERE video_id = 'vLoser'").fetchone()
    assert row["status"] == "matched"


def test_resolve_seed_by_video_id_and_by_artist(conn: sqlite3.Connection) -> None:
    assert resolve_seed(conn, PLAYLIST, "vHello", api=music()).track == "Hello"
    assert resolve_seed(conn, PLAYLIST, "rolling", api=music()).video_id == "vRoll"


def test_resolve_seed_ambiguous_lists_candidates(conn: sqlite3.Connection) -> None:
    with pytest.raises(AmbiguousSeed) as exc:
        resolve_seed(conn, PLAYLIST, "adele", api=music())
    assert [vid for vid, _ in exc.value.candidates] == ["vRoll", "vHello"]


def test_resolve_seed_two_uploads_of_one_song_are_not_ambiguous(
    conn: sqlite3.Connection,
) -> None:
    seed_playlist(
        conn,
        [("vRoll2", "Rolling in the Deep - Adele (Live at the Royal Albert Hall)", "x")],
        playlist_id=PLAYLIST,
    )
    conn.execute("UPDATE playlist_items SET position = 99 WHERE video_id = 'vRoll2'")
    set_manual(conn, "vRoll2", "Adele", "Rolling in the Deep (Live)")
    assert resolve_seed(conn, PLAYLIST, "rolling", api=music()).video_id == "vRoll"


@pytest.mark.parametrize("query", ["yesterday tame", "lost in yesterdy", "TAME impala lost"])
def test_resolve_seed_is_forgiving(conn: sqlite3.Connection, query: str) -> None:
    assert resolve_seed(conn, PLAYLIST, query, api=music()).video_id == "vLost"


def test_resolve_seed_takes_a_clear_winner_over_weaker_matches(
    conn: sqlite3.Connection,
) -> None:
    seed_playlist(conn, [("vRollin", "Limp Bizkit - Rollin", None)], playlist_id=PLAYLIST)
    set_manual(conn, "vRollin", "Limp Bizkit", "Rollin")
    # "rollin" is a whole word of vRollin but only a prefix in "Rolling in the Deep".
    assert resolve_seed(conn, PLAYLIST, "rollin", api=music()).video_id == "vRollin"


def test_resolve_seed_ambiguous_only_when_different_songs_tie_at_the_top(
    conn: sqlite3.Connection,
) -> None:
    with pytest.raises(AmbiguousSeed) as exc:
        resolve_seed(conn, PLAYLIST, "tame impala", api=music())
    assert [vid for vid, _ in exc.value.candidates] == ["vLoser", "vLost"]


def test_resolve_seed_none_or_unknown_to_listenbrainz(conn: sqlite3.Connection) -> None:
    with pytest.raises(SeedError, match="no song"):
        resolve_seed(conn, PLAYLIST, "nirvana", api=music())
    with pytest.raises(SeedError, match="match --set"):
        resolve_seed(conn, PLAYLIST, "loser", api=music())


def _api_with_similar(*tracks: tuple[str, str, float]) -> FakeMusicApi:
    return music(known=[LOSER], similar={("tame impala", "loser"): list(tracks)})


def test_similar_keeps_only_playlist_songs_under_name_variants(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(
        _sim("Tame Impala", "Lost in Yesterday (Remastered)", 0.9),
        _sim("MGMT", "Electric Feel", 0.8),  # not in the playlist
        _sim("ADELE", "Hello - Live", 0.4),
        _sim("Tame Impala", "Loser", 0.3),  # the seed itself
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    # Scores are scaled so the best one is 1.0.
    assert [(r.video_id, r.match) for r in recs] == [
        ("vLost", 1.0),
        ("vHello", pytest.approx(0.4 / 0.9)),
    ]


def test_similar_respects_limit(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(
        _sim("Tame Impala", "Lost in Yesterday", 0.9), _sim("Adele", "Hello", 0.4)
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    assert len(similar(conn, PLAYLIST, seed, api=api, limit=1, now=NOW)) == 1


def test_discover_excludes_playlist_songs_by_name_and_by_video(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(
        _sim("MGMT", "Electric Feel", 0.9),
        _sim("Tame Impala", "Lost in Yesterday", 0.8),  # in playlist by name
        _sim("Tame Impala", "Lost Yesterday", 0.7),  # same video, name norm misses
        _sim("Nobody", "Unfindable", 0.6),  # yt-dlp finds nothing
        _sim("Pond", "Sitting Up on Our Crane", 0.5),
    )
    resolver = FakeResolver(
        hits={
            "MGMT - Electric Feel": YoutubeHit("vMGMT", "MGMT - Electric Feel", "MGMT"),
            "Tame Impala - Lost Yesterday": YoutubeHit("vLost", "t", "c"),
            "Pond - Sitting Up on Our Crane": YoutubeHit("vPond", "Pond - Crane", "Pond"),
        }
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=10, now=NOW)
    assert [r.video_id for r in recs] == ["vMGMT", "vPond"]
    assert "Tame Impala - Lost in Yesterday" not in resolver.calls


def test_similarity_and_youtube_lookups_are_cached(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(_sim("MGMT", "Electric Feel", 0.9))
    resolver = FakeResolver(hits={"MGMT - Electric Feel": YoutubeHit("vMGMT", "t", "c")})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)

    first = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=5, now=NOW)
    again = discover(
        conn, PLAYLIST, seed, api=api, resolver=resolver, limit=5, now=NOW + timedelta(days=29)
    )
    assert first == again
    assert (api.similar_calls, len(resolver.calls)) == (1, 1)

    discover(
        conn, PLAYLIST, seed, api=api, resolver=resolver, limit=5, now=NOW + timedelta(days=31)
    )
    assert api.similar_calls == 2


def test_empty_similarity_result_is_cached_too(conn: sqlite3.Connection) -> None:
    api = _api_with_similar()
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    similar(conn, PLAYLIST, seed, api=api, limit=5, now=NOW)
    similar(conn, PLAYLIST, seed, api=api, limit=5, now=NOW)
    assert api.similar_calls == 1


def test_manual_correction_reads_a_fresh_cache_key(conn: sqlite3.Connection) -> None:
    api = music(
        known=[LOSER],
        similar={
            ("tame impala", "loser"): [_sim("Adele", "Hello", 0.5)],
            ("beck", "loser"): [_sim("Tame Impala", "Lost in Yesterday", 0.7)],
        },
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    assert [r.video_id for r in similar(conn, PLAYLIST, seed, api=api, limit=1, now=NOW)] == [
        "vHello"
    ]

    set_manual(conn, "vLoser", "Beck", "Loser")
    give_mbids(conn, "vLoser", "Beck", "Loser")  # what `byp match --resolve` does next
    seed = resolve_seed(conn, PLAYLIST, "vLoser", api=api)
    assert [r.video_id for r in similar(conn, PLAYLIST, seed, api=api, limit=1, now=NOW)] == [
        "vLost"
    ]


def test_similar_fills_with_artist_similarity_when_no_track_data(
    conn: sqlite3.Connection,
) -> None:
    # Real shape: there is no track-level similarity for the seed, but there is
    # for its artist (Zeballos → La Nueva Escuela, ...).
    seed_playlist(
        conn,
        [
            ("vZeb", "LO QUE SOY - ZEBALLOS", "Zeballos 17"),
            ("vZeb2", "Zeballos - Otra", "x"),
            ("vLNE", "La Nueva Escuela - Qué Dolor (Video Oficial)", "x"),
        ],
    )
    for vid, artist, track in [
        ("vZeb", "Zeballos", "Lo Que Soy"),
        ("vZeb2", "Zeballos", "Otra"),
        ("vLNE", "La Nueva Escuela", "Que Dolor"),
    ]:
        set_manual(conn, vid, artist, track)
        give_mbids(conn, vid, artist, track)
    api = music(similar_artists={"zeballos": [("La Nueva Escuela", 0.8), ("Wos", 0.5)]})
    seed = resolve_seed(conn, PLAYLIST, "vZeb", api=api)

    recs = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)

    # Seed's own artist first (match 1.0), then similar artists; all artist-based.
    assert [(r.video_id, r.match, r.basis) for r in recs] == [
        ("vZeb2", 1.0, Basis.ARTIST),
        ("vLNE", 1.0, Basis.ARTIST),  # similar-artist scores are scaled so the top is 1.0
    ]


def test_track_results_come_before_artist_fill_without_duplicates(
    conn: sqlite3.Connection,
) -> None:
    api = music(
        known=[LOSER],
        similar={("tame impala", "loser"): [_sim("Adele", "Hello", 0.5)]},
        similar_artists={"tame impala": [("Adele", 0.3)]},
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    assert [(r.video_id, r.basis) for r in recs] == [
        ("vHello", Basis.TRACK),
        ("vLost", Basis.ARTIST),  # seed's own artist
        ("vRoll", Basis.ARTIST),  # Adele, minus Hello already listed
    ]


def test_no_artist_fill_when_track_results_reach_the_limit(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(_sim("Adele", "Hello", 0.5))
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    similar(conn, PLAYLIST, seed, api=api, limit=1, now=NOW)
    assert api.artist_calls == 0


def test_discover_fills_with_one_top_track_per_similar_artist(conn: sqlite3.Connection) -> None:
    api = music(
        known=[LOSER],
        similar_artists={"tame impala": [("MGMT", 0.9), ("Pond", 0.7)]},
        top={
            "tame impala": [("Tame Impala", "Lost in Yesterday")],  # have it
            "mgmt": [
                ("MGMT", "Electric Feel"),
                ("MGMT", "Kids"),
            ],
            "pond": [("Pond", "Sitting Up on Our Crane")],
        },
    )
    resolver = FakeResolver(
        hits={
            "MGMT - Electric Feel": YoutubeHit("vMGMT", "t", "c"),
            "MGMT - Kids": YoutubeHit("vKids", "t", "c"),
            "Pond - Sitting Up on Our Crane": YoutubeHit("vPond", "t", "c"),
        }
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=10, now=NOW)
    assert [(r.video_id, r.match, r.basis) for r in recs] == [
        ("vMGMT", 1.0, Basis.ARTIST),
        ("vPond", pytest.approx(0.7 / 0.9), Basis.ARTIST),
    ]


def test_discover_takes_more_top_tracks_from_the_seeds_own_artist(
    conn: sqlite3.Connection,
) -> None:
    def top(artist: str, *tracks: str) -> list[tuple[str, str]]:
        return [(artist, t) for t in tracks]

    api = music(
        known=[LOSER],
        similar_artists={"tame impala": [("MGMT", 0.9)]},
        top={
            # Loser is the seed and Lost in Yesterday is in the playlist: both skipped.
            "tame impala": top(
                "Tame Impala",
                "Loser",
                "Lost in Yesterday",
                "Borderline",
                "Elephant",
                "Let It Happen",
                "The Less I Know the Better",
            ),
            "mgmt": top("MGMT", "Electric Feel", "Kids"),
        },
    )
    hits = ["Borderline", "Elephant", "Let It Happen", "The Less I Know the Better"]
    resolver = FakeResolver(
        hits={f"Tame Impala - {t}": YoutubeHit(f"v{t}", "t", "c") for t in hits}
        | {"MGMT - Electric Feel": YoutubeHit("vMGMT", "t", "c")}
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=10, now=NOW)
    assert [r.video_id for r in recs] == ["vBorderline", "vElephant", "vLet It Happen", "vMGMT"]
    # Only as many searches as songs taken.
    assert len(resolver.calls) == 4


def test_discover_seed_artist_quota_never_searches_past_the_limit(
    conn: sqlite3.Connection,
) -> None:
    api = music(
        known=[LOSER],
        similar_artists={"tame impala": [("MGMT", 0.9)]},
        top={
            "tame impala": [("Tame Impala", t) for t in "ABC"],
            "mgmt": [("MGMT", "Kids")],
        },
    )
    resolver = FakeResolver(
        hits={f"Tame Impala - {t}": YoutubeHit(f"v{t}", "t", "c") for t in "ABC"}
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=2, now=NOW)
    assert [r.video_id for r in recs] == ["vA", "vB"]
    assert resolver.calls == ["Tame Impala - A", "Tame Impala - B"]


def test_artist_calls_are_cached(conn: sqlite3.Connection) -> None:
    api = music(known=[LOSER], similar_artists={"tame impala": [("X", 0.5)]})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + timedelta(days=1))
    assert api.artist_calls == 1


def test_artist_fill_caps_songs_per_artist_before_leftovers(conn: sqlite3.Connection) -> None:
    seed_playlist(
        conn,
        [
            ("vRoll2", "Adele - Skyfall", "x"),
            ("vLost2", "Tame Impala - Elephant", "x"),
            ("vLost3", "Tame Impala - Borderline", "x"),
        ],
    )
    set_manual(conn, "vRoll2", "Adele", "Skyfall")
    set_manual(conn, "vLost2", "Tame Impala", "Elephant")
    set_manual(conn, "vLost3", "Tame Impala", "Borderline")
    api = music(known=[LOSER], similar_artists={"tame impala": [("Adele", 0.3)]})
    seed = resolve_seed(conn, PLAYLIST, "vLoser", api=api)
    recs = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    # Two Tame Impala (match 1.0), two Adele (the only similar artist: 1.0), then the leftovers.
    assert [(r.artist, r.match) for r in recs] == [
        ("Tame Impala", 1.0), ("Tame Impala", 1.0), ("Adele", 1.0), ("Adele", 1.0),
        ("Tame Impala", 1.0), ("Adele", 1.0),
    ]  # fmt: skip


def test_discover_new_artists_skips_every_artist_the_playlist_has(
    conn: sqlite3.Connection,
) -> None:
    api = music(
        known=[LOSER],
        similar={
            ("tame impala", "loser"): [
                _sim("Adele", "Skyfall", 0.9),  # new song, known artist
                _sim("MGMT", "Electric Feel", 0.8),
                _sim("Adele & MGMT", "Duet", 0.7),  # credits a known artist first
            ]
        },
        similar_artists={"tame impala": [("Adele", 0.6), ("Pond", 0.5)]},
        top={
            "tame impala": [("Tame Impala", "Elephant")],
            "adele": [("Adele", "Easy on Me")],
            "pond": [("Pond", "Sitting Up on Our Crane")],
        },
    )
    resolver = FakeResolver(
        hits={
            "Adele - Skyfall": YoutubeHit("vSky", "t", "c"),
            "MGMT - Electric Feel": YoutubeHit("vMGMT", "t", "c"),
            "Adele & MGMT - Duet": YoutubeHit("vDuet", "t", "c"),
            "Tame Impala - Elephant": YoutubeHit("vEle", "t", "c"),
            "Adele - Easy on Me": YoutubeHit("vEasy", "t", "c"),
            "Pond - Sitting Up on Our Crane": YoutubeHit("vPond", "t", "c"),
        }
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)

    everything = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=10, now=NOW)
    assert [r.video_id for r in everything] == ["vSky", "vMGMT", "vDuet", "vEle", "vEasy", "vPond"]

    fresh = discover(
        conn, PLAYLIST, seed, api=api, resolver=resolver, limit=10, new_artists=True, now=NOW
    )
    assert [r.video_id for r in fresh] == ["vMGMT", "vPond"]


def test_discover_runs_its_youtube_searches_in_parallel(conn: sqlite3.Connection) -> None:
    import threading

    names = ["A", "B", "C"]
    api = _api_with_similar(*(_sim(n, "Song", 0.5) for n in names))
    # Each search waits for all three to be in flight: one-by-one would time out.
    barrier = threading.Barrier(len(names), timeout=5)

    class Concurrent(FakeResolver):
        def resolve(self, artist: str, track: str) -> YoutubeHit | None:
            barrier.wait()
            return FakeResolver.resolve(self, artist, track)

    resolver = Concurrent(hits={f"{n} - Song": YoutubeHit(f"v{n}", "t", "c") for n in names})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=3, now=NOW)
    assert [r.video_id for r in recs] == ["vA", "vB", "vC"]  # still ranked


def test_discover_batches_never_search_more_than_needed(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(*(_sim(n, "Song", 0.5) for n in "ABCDEF"))
    resolver = FakeResolver(
        hits={f"{n} - Song": YoutubeHit(f"v{n}", "t", "c") for n in "ACDEF"}  # B: not found
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=3, now=NOW)
    assert [r.video_id for r in recs] == ["vA", "vC", "vD"]
    # A, B, C in the first batch; one still missing, so only D next. E, F untouched.
    assert sorted(resolver.calls) == ["A - Song", "B - Song", "C - Song", "D - Song"]


def test_a_failed_search_is_skipped_and_not_cached(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(_sim("A", "Song", 0.9), _sim("B", "Song", 0.8))

    class FailsOnA(FakeResolver):
        def resolve(self, artist: str, track: str) -> YoutubeHit | None:
            if artist == "A":
                raise YoutubeLookupFailed("HTTP Error 429")
            return FakeResolver.resolve(self, artist, track)

    resolver = FailsOnA(hits={"B - Song": YoutubeHit("vB", "t", "c")})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    recs = discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=5, now=NOW)
    assert [r.video_id for r in recs] == ["vB"]
    assert resolver.calls == ["B - Song"]  # A tried once (in the batch), not again
    cached = {r["artist"] for r in conn.execute("SELECT artist FROM youtube_lookups")}
    assert cached == {"b"}  # A is retried next time


def test_an_unexpected_search_error_is_raised_after_the_finished_searches_are_stored(
    conn: sqlite3.Connection,
) -> None:
    api = _api_with_similar(*(_sim(n, "Song", 0.5) for n in "ABC"))

    class StopsOnA(FakeResolver):
        def resolve(self, artist: str, track: str) -> YoutubeHit | None:
            if artist == "A":
                raise RuntimeError("out of search budget")
            return FakeResolver.resolve(self, artist, track)

    resolver = StopsOnA(hits={f"{n} - Song": YoutubeHit(f"v{n}", "t", "c") for n in "BC"})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)

    with pytest.raises(RuntimeError, match="out of search budget"):
        discover(conn, PLAYLIST, seed, api=api, resolver=resolver, limit=3, now=NOW)

    other = db.connect()  # a new connection sees only what was committed
    stored = {r["artist"] for r in other.execute("SELECT artist FROM youtube_lookups")}
    assert stored == {"b", "c"}


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [(0, "", None), (0, "vX\tX - Song\tX\n", YoutubeHit("vX", "X - Song", "X"))],
)
def test_ytdlp_resolver_no_results_is_none(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str, expected: YoutubeHit | None
) -> None:
    done = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: done)
    assert YtDlpResolver().resolve("X", "Song") == expected


def test_ytdlp_resolver_raises_when_yt_dlp_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    done = subprocess.CompletedProcess([], 1, stdout="", stderr="ERROR: HTTP Error 429\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: done)
    with pytest.raises(YoutubeLookupFailed, match="429"):
        YtDlpResolver().resolve("X", "Song")


# --- ListenBrainz unavailable: serve what is cached, however old ---------


def test_similar_uses_stale_cache_when_listenbrainz_unavailable(conn: sqlite3.Connection) -> None:
    api = _api_with_similar(_sim("Adele", "Hello", 0.9))
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    fresh = similar(conn, PLAYLIST, seed, api=api, limit=5, now=NOW)
    assert fresh[0].video_id == "vHello" and fresh[0].basis == Basis.TRACK

    api.unavailable = True
    stale = similar(conn, PLAYLIST, seed, api=api, limit=5, now=NOW + timedelta(days=90))
    assert stale == fresh


def test_similar_uses_stale_artist_cache_when_listenbrainz_unavailable(
    conn: sqlite3.Connection,
) -> None:
    api = music(known=[LOSER], similar_artists={"tame impala": [("Adele", 0.5)]})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    fresh = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    assert {r.basis for r in fresh} == {Basis.ARTIST} and fresh

    api.unavailable = True
    stale = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + timedelta(days=90))
    assert stale == fresh


def test_similar_without_cache_raises_when_listenbrainz_unavailable(
    conn: sqlite3.Connection,
) -> None:
    api = music(known=[LOSER])
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    api.unavailable = True
    with pytest.raises(ListenBrainzUnavailable):
        similar(conn, PLAYLIST, seed, api=api, limit=5, now=NOW)


def test_an_artist_that_needs_a_token_is_skipped_and_not_cached(
    conn: sqlite3.Connection,
) -> None:
    api = music(known=[LOSER], similar_artists={"tame impala": [("Adele", 0.5)]})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    api.needs_token = {art_mbid("Tame Impala")}
    skipped = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)  # no raise
    assert not any(r.artist == "Adele" for r in skipped)

    api.needs_token = set()
    after = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    assert any(r.artist == "Adele" for r in after)  # asked again: the skip was not cached


def test_a_recording_that_needs_a_token_is_skipped_and_not_cached(
    conn: sqlite3.Connection,
) -> None:
    api = music(known=[LOSER], similar={("tame impala", "loser"): [_sim("Adele", "Hello", 0.9)]})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    api.needs_token = {rec_mbid(*LOSER)}
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)  # no raise
    first = api.similar_calls

    api.needs_token = set()
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    assert api.similar_calls == first + 1


def test_a_cached_artist_is_served_stale_when_a_token_is_now_required(
    conn: sqlite3.Connection,
) -> None:
    api = music(known=[LOSER], similar_artists={"tame impala": [("Adele", 0.5)]})
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    fresh = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    api.needs_token = {art_mbid("Tame Impala")}
    stale = similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + timedelta(days=90))
    assert stale == fresh


def test_stale_fallback_keeps_fetched_at_so_a_working_provider_refreshes(
    conn: sqlite3.Connection,
) -> None:
    api = music(
        known=[LOSER],
        similar={("tame impala", "loser"): [_sim("Adele", "Hello", 0.9)]},
        similar_artists={"tame impala": [("Adele", 0.5)]},
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    before = (
        conn.execute("SELECT fetched_at FROM similar_recording_fetches").fetchall(),
        conn.execute("SELECT fetched_at FROM artist_cache").fetchall(),
    )

    api.unavailable = True
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + timedelta(days=90))
    after = (
        conn.execute("SELECT fetched_at FROM similar_recording_fetches").fetchall(),
        conn.execute("SELECT fetched_at FROM artist_cache").fetchall(),
    )
    assert after == before

    api.unavailable = False
    api.calls.clear()
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + timedelta(days=91))
    assert api.similar_calls == 1


def test_seed_without_recording_mbid_uses_the_artist_fallback(conn: sqlite3.Connection) -> None:
    api = music(
        known=[LOSER],
        similar={("tame impala", "loser"): [_sim("Adele", "Hello", 0.9)]},
        similar_artists={"tame impala": [("Adele", 0.5)]},
    )
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    artist_only = Seed(seed.video_id, seed.title, seed.artist, seed.track, None, seed.artist_mbid)
    recs = similar(conn, PLAYLIST, artist_only, api=api, limit=10, now=NOW)
    assert recs and {r.basis for r in recs} == {Basis.ARTIST}
    assert api.similar_calls == 0  # no recording MBID: no track-level call at all


def test_seed_with_no_mbids_asks_nothing_and_only_has_its_own_artist(
    conn: sqlite3.Connection,
) -> None:
    api = music()
    nameless = Seed("vX", "t", "Tame Impala", "Loser", None, None)
    recs = similar(conn, PLAYLIST, nameless, api=api, limit=10, now=NOW)
    assert api.calls == []
    assert recs and {r.basis for r in recs} == {Basis.ARTIST}
    assert {r.video_id for r in recs} <= {"vLost", "vLoser"}


def test_an_empty_artist_answer_expires_after_empty_ttl(conn: sqlite3.Connection) -> None:
    api = music(known=[LOSER])
    seed = resolve_seed(conn, PLAYLIST, "loser", api=api)
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW)
    first = api.artist_calls
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + EMPTY_TTL - timedelta(hours=1))
    assert api.artist_calls == first  # still cached
    similar(conn, PLAYLIST, seed, api=api, limit=10, now=NOW + EMPTY_TTL + timedelta(hours=1))
    assert api.artist_calls == first * 2  # asked again long before CACHE_TTL
