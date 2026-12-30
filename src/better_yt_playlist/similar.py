"""``similar`` (songs in the playlist like a seed) and ``discover`` (songs outside it).

Both start from ListenBrainz's similar recordings for the seed's recording MBID
(stored in ``track_metadata``), cached for :data:`CACHE_TTL` (an empty answer for
:data:`EMPTY_TTL`). ``similar`` keeps the results that are already in the playlist;
``discover`` keeps the rest and finds each on YouTube with a yt-dlp search (zero API
quota), cached in ``youtube_lookups``. Names are compared through :func:`.titles.norm`
so ``"Song (Remastered)"`` and ``"song"`` meet.

Many less-known songs have no track-level similarity (even ones with tens of thousands
of listens), so when the track-level results come up short of ``limit`` both commands
fill the rest from **artist** similarity (similar artists by artist MBID, starting with
the seed's own artist): ``similar`` with playlist songs by those artists, ``discover``
with each artist's top recordings, up to three from the seed's own artist. Those rows
carry ``basis = "artist"``. A seed with no recording MBID goes straight to this fallback;
one with no MBIDs has only its own artist. An artist name shared by several acts makes the
fallback unreliable, though keying by MBID helps.

``discover`` runs its yt-dlp searches in parallel, in batches no bigger than
the number of songs still missing, so it never searches more than a one-by-one
run would. Only the searches leave the main thread; the connection doesn't.
A search that *fails* (yt-dlp error or timeout, e.g. YouTube throttling) is
skipped and never cached, unlike one that finds nothing, so it's retried later.

While ListenBrainz is down (:class:`.listenbrainz.ListenBrainzUnavailable`) a cached
result is served however old, so the page keeps working on what was fetched before. A seed
or artist never fetched still raises. An error is never cached.

``discover(new_artists=True)`` also drops songs by any artist the playlist
already has, the seed's own included: new songs *and* new names.
"""

import json
import logging
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import islice
from typing import Protocol, runtime_checkable

from .listenbrainz import (
    ListenBrainzRequestFailed,
    ListenBrainzUnavailable,
    MusicApi,
    SimilarRecording,
)
from .match import MatchStatus, identify_title, store_identity
from .search import rank
from .titles import artist_candidates, norm

logger = logging.getLogger("byp")

CACHE_TTL = timedelta(days=30)
# A successful but empty answer is kept for less: the Pi's old Last.fm cache went stale
# because empties (some of them false) were cached for the full CACHE_TTL.
EMPTY_TTL = timedelta(days=3)
_TOP_TRACKS_LIMIT = 5
# `discover`'s artist fill: more of the seed's own artist than of any related one.
_SEED_ARTIST_TRACKS = 3
_PER_ARTIST = 2
_YTDLP_TIMEOUT_S = 60
_PARALLEL_LOOKUPS = 5
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_IDENTIFIED = (MatchStatus.MATCHED, MatchStatus.MANUAL)


class SeedError(LookupError):
    """The seed query matched nothing usable."""


class AmbiguousSeed(SeedError):
    def __init__(self, query: str, candidates: Sequence[tuple[str, str]]) -> None:
        super().__init__(f"{query!r} matches {len(candidates)} songs")
        self.candidates = tuple(candidates)


@dataclass(frozen=True, slots=True)
class Seed:
    video_id: str
    title: str
    artist: str
    track: str
    recording_mbid: str | None = None  # None: not identified at recording level
    artist_mbid: str | None = None


class Basis(StrEnum):
    TRACK = "track"  # ListenBrainz similar recordings
    ARTIST = "artist"  # fallback: similar artists (+ their top recordings)


@dataclass(frozen=True, slots=True)
class Recommendation:
    artist: str
    track: str
    match: float
    url: str | None  # MusicBrainz page of the recording
    video_id: str | None
    title: str | None
    basis: Basis = Basis.TRACK


@dataclass(frozen=True, slots=True)
class Candidate:
    """A song ListenBrainz suggests: similar to the seed, or an artist's top recording."""

    artist: str
    track: str
    match: float = 0.0
    url: str | None = None


@dataclass(frozen=True, slots=True)
class _Related:
    name: str
    artist_mbid: str | None
    match: float


def _recording_url(mbid: str) -> str:
    return f"https://musicbrainz.org/recording/{mbid}"


@dataclass(frozen=True, slots=True)
class YoutubeHit:
    video_id: str
    title: str
    channel: str


@runtime_checkable
class YoutubeResolver(Protocol):
    def resolve(self, artist: str, track: str) -> YoutubeHit | None: ...


class YoutubeLookupFailed(RuntimeError):
    """The search itself failed, as opposed to finding nothing; never cached."""


class YtDlpResolver:
    """Satisfies :class:`YoutubeResolver` with a ``ytsearch1:`` yt-dlp call."""

    def resolve(self, artist: str, track: str) -> YoutubeHit | None:
        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--no-warnings",
            "--print",
            "%(id)s\t%(title)s\t%(channel)s",
            f"ytsearch1:{artist} - {track}",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=_YTDLP_TIMEOUT_S, check=False
            )
        except FileNotFoundError:
            raise SystemExit("yt-dlp not found. Install it: pip install yt-dlp") from None
        except subprocess.TimeoutExpired:
            raise YoutubeLookupFailed(f"yt-dlp timed out on {artist} - {track}") from None
        # A search with no results still exits 0, with nothing printed.
        if result.returncode != 0:
            detail = result.stderr.strip().splitlines()[-1:] or ["no output"]
            raise YoutubeLookupFailed(f"yt-dlp exited {result.returncode}: {detail[0]}")
        line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0]:
            return None
        return YoutubeHit(video_id=parts[0], title=parts[1], channel=parts[2])


def _ts(now: datetime) -> str:
    return now.strftime(_TS_FORMAT)


def resolve_seed(conn: sqlite3.Connection, playlist_id: str, query: str, *, api: MusicApi) -> Seed:
    """Pick the one playlist song ``query`` names (video id or title/artist/track text).

    A seed with no ``track_metadata`` yet is matched on the spot.
    """
    rows = conn.execute(
        """
        SELECT p.video_id, MIN(p.title) AS title, MIN(p.channel_title) AS channel_title,
               m.artist, m.track, m.status, m.recording_mbid, m.artist_mbid
        FROM playlist_items p
        LEFT JOIN track_metadata m ON m.video_id = p.video_id
        WHERE p.playlist_id = ? AND p.removed_at IS NULL
        GROUP BY p.video_id
        ORDER BY MIN(p.position)
        """,
        (playlist_id,),
    ).fetchall()
    exact = [r for r in rows if r["video_id"] == query]
    if exact:
        rows = exact
    else:
        # Forgiving like the page's search: any word order, accents, typos. Best first.
        ranked = rank(rows, query, _seed_text)
        if not ranked:
            raise SeedError(f"no song in the playlist matches {query!r}")
        top_score = ranked[0][1]
        top = [r for r, score in ranked if score == top_score]
        # Several uploads of one song ("Loser" official video + soundtrack upload)
        # aren't ambiguous: take the first. Different songs tied at the top are.
        keys = {
            norm(r["artist"], r["track"]) if r["status"] in _IDENTIFIED else r["video_id"]
            for r in top
        }
        if len(keys) > 1:
            raise AmbiguousSeed(query, [(r["video_id"], r["title"] or "") for r, _ in ranked])
        rows = top

    row = rows[0]
    if row["status"] in _IDENTIFIED:
        return Seed(
            row["video_id"],
            row["title"] or "",
            row["artist"],
            row["track"],
            row["recording_mbid"],
            row["artist_mbid"],
        )

    identity = identify_title(api, row["title"] or "", row["channel_title"])
    if identity is None:
        raise SeedError(
            f"ListenBrainz doesn't know {row['title']!r} — set it by hand: "
            f'byp match --set {row["video_id"]} "Artist" "Track"'
        )
    store_identity(conn, row["video_id"], identity)
    conn.commit()
    return Seed(
        row["video_id"],
        row["title"] or "",
        identity.artist,
        identity.track,
        identity.recording_mbid,
        identity.artist_mbid,
    )


def _seed_text(row: sqlite3.Row) -> str:
    fields: tuple[str | None, ...] = (row["artist"], row["track"], row["title"])
    return " ".join(f for f in fields if f)


def similar_for(
    conn: sqlite3.Connection, seed: Seed, *, api: MusicApi, now: datetime | None = None
) -> list[Candidate]:
    """Songs ListenBrainz rates similar to ``seed``; none without a recording MBID."""
    if seed.recording_mbid is None:
        return []
    return [
        Candidate(r.artist, r.track, r.score, _recording_url(r.recording_mbid))
        for r in similar_recordings_for(conn, seed.recording_mbid, api=api, now=now)
    ]


def similar_recordings_for(
    conn: sqlite3.Connection, seed_mbid: str, *, api: MusicApi, now: datetime | None = None
) -> list[SimilarRecording]:
    """ListenBrainz's similar recordings for a recording MBID, scores scaled so the top is 1.0.

    Cached by MBID: results for CACHE_TTL, an empty answer for EMPTY_TTL. An error is never
    cached; if the service is down a stale cache is served, however old.
    """
    now = now or datetime.now(UTC)
    fetched = conn.execute(
        "SELECT fetched_at, empty FROM similar_recording_fetches WHERE seed_mbid = ?", (seed_mbid,)
    ).fetchone()
    if fetched is not None:
        ttl = EMPTY_TTL if fetched["empty"] else CACHE_TTL
        if fetched["fetched_at"] >= _ts(now - ttl):
            return _cached_recordings(conn, seed_mbid)
    try:
        found = api.similar_recordings(seed_mbid)
    except ListenBrainzUnavailable as exc:
        if fetched is None:
            raise
        logger.info("ListenBrainz unavailable, using the stale cache for %s: %s", seed_mbid, exc)
        return _cached_recordings(conn, seed_mbid)
    except ListenBrainzRequestFailed as exc:
        # This one request is refused (e.g. it needs a token): skip it, never cache the skip.
        logger.info("ListenBrainz refused similar recordings for %s: %s", seed_mbid, exc)
        return _cached_recordings(conn, seed_mbid) if fetched is not None else []
    top = max((r.score for r in found), default=0.0)
    scaled = [
        SimilarRecording(r.recording_mbid, r.artist, r.track, r.score / top if top > 0 else 0.0)
        for r in found
    ]
    conn.execute("DELETE FROM similar_recordings WHERE seed_mbid = ?", (seed_mbid,))
    conn.executemany(
        "INSERT OR IGNORE INTO similar_recordings "
        "(seed_mbid, recording_mbid, artist, track, score) VALUES (?, ?, ?, ?, ?)",
        [(seed_mbid, r.recording_mbid, r.artist, r.track, r.score) for r in scaled],
    )
    conn.execute(
        "INSERT INTO similar_recording_fetches (seed_mbid, fetched_at, empty) VALUES (?, ?, ?) "
        "ON CONFLICT DO UPDATE SET fetched_at = excluded.fetched_at, empty = excluded.empty",
        (seed_mbid, _ts(now), int(not scaled)),
    )
    conn.commit()
    return scaled


def _cached_recordings(conn: sqlite3.Connection, seed_mbid: str) -> list[SimilarRecording]:
    return [
        SimilarRecording(r["recording_mbid"], r["artist"], r["track"], r["score"])
        for r in conn.execute(
            "SELECT * FROM similar_recordings WHERE seed_mbid = ? ORDER BY score DESC",
            (seed_mbid,),
        )
    ]


def _artist_key(name: str) -> str:
    return norm(name, "")[0]


def _cached_artist_call(
    conn: sqlite3.Connection,
    kind: str,
    artist_mbid: str,
    now: datetime,
    fetch: Callable[[], list[dict[str, object]]],
) -> list[dict[str, object]]:
    """``fetch()`` once per (kind, artist MBID) per TTL; rows stored as JSON.

    An empty answer is kept for EMPTY_TTL, not CACHE_TTL. An error is never cached; when
    the service is down a stale entry is served, however old.
    """
    row = conn.execute(
        "SELECT fetched_at, payload FROM artist_cache WHERE kind = ? AND artist = ?",
        (kind, artist_mbid),
    ).fetchone()
    if row is not None:
        ttl = EMPTY_TTL if row["payload"] == "[]" else CACHE_TTL
        if row["fetched_at"] >= _ts(now - ttl):
            return json.loads(row["payload"])
    try:
        payload = fetch()
    except ListenBrainzUnavailable as exc:
        if row is None:
            raise
        logger.info(
            "ListenBrainz unavailable, using the stale %s cache for %s: %s", kind, artist_mbid, exc
        )
        return json.loads(row["payload"])
    except ListenBrainzRequestFailed as exc:
        # This one request is refused (e.g. it needs a token): skip it, never cache the skip.
        logger.info("ListenBrainz refused %s for %s: %s", kind, artist_mbid, exc)
        return json.loads(row["payload"]) if row is not None else []
    conn.execute(
        "INSERT OR REPLACE INTO artist_cache (kind, artist, fetched_at, payload) "
        "VALUES (?, ?, ?, ?)",
        (kind, artist_mbid, _ts(now), json.dumps(payload, ensure_ascii=False)),
    )
    conn.commit()
    return payload


def _related_artists(
    conn: sqlite3.Connection, seed: Seed, *, api: MusicApi, now: datetime
) -> list[_Related]:
    """The seed's own artist (match 1.0), then ListenBrainz's similar artists.

    A seed whose artist has no MBID has only its own artist.
    """
    own = _Related(seed.artist, seed.artist_mbid, 1.0)
    if seed.artist_mbid is None:
        return [own]
    mbid = seed.artist_mbid
    rows = _cached_artist_call(
        conn,
        "lb_similar",
        mbid,
        now,
        lambda: [
            {"mbid": a.artist_mbid, "name": a.name, "score": a.score}
            for a in api.similar_artists(mbid)
        ],
    )
    top = max((float(str(r["score"])) for r in rows), default=0.0)
    return [own] + [
        _Related(str(r["name"]), str(r["mbid"]), float(str(r["score"])) / top if top > 0 else 0.0)
        for r in rows
    ]


def _top_tracks(
    conn: sqlite3.Connection, artist: _Related, *, api: MusicApi, now: datetime
) -> list[Candidate]:
    mbid = artist.artist_mbid
    if mbid is None:
        return []
    rows = _cached_artist_call(
        conn,
        "lb_top",
        mbid,
        now,
        lambda: [
            {"artist": t.artist, "track": t.track, "mbid": t.recording_mbid}
            for t in api.top_recordings(mbid)[:_TOP_TRACKS_LIMIT]
        ],
    )
    return [
        Candidate(str(r["artist"]), str(r["track"]), artist.match, _recording_url(str(r["mbid"])))
        for r in rows
    ]


@dataclass(slots=True)
class _PlaylistIndex:
    """Matched playlist songs by ``norm(artist, track)`` and by artist name, plus all video ids."""

    by_key: dict[tuple[str, str], tuple[str, str]] = field(
        default_factory=dict[tuple[str, str], tuple[str, str]]
    )
    by_artist: dict[str, list[tuple[str, str, str, str]]] = field(
        default_factory=dict[str, list[tuple[str, str, str, str]]]
    )
    video_ids: set[str] = field(default_factory=set[str])


def _playlist_index(conn: sqlite3.Connection, playlist_id: str) -> _PlaylistIndex:
    index = _PlaylistIndex()
    for r in conn.execute(
        """
        SELECT p.video_id, p.title, m.artist, m.track
        FROM playlist_items p
        LEFT JOIN track_metadata m
               ON m.video_id = p.video_id AND m.status IN ('matched', 'manual')
        WHERE p.playlist_id = ? AND p.removed_at IS NULL
        ORDER BY p.position
        """,
        (playlist_id,),
    ):
        index.video_ids.add(r["video_id"])
        artist, track = r["artist"], r["track"]
        if not (artist and track):
            continue
        key = norm(artist, track)
        if key in index.by_key:
            continue  # another upload of a song already indexed
        index.by_key[key] = (r["video_id"], r["title"])
        # "Dave, Central Cee" is findable under each credited name's first form.
        for name in {_artist_key(a) for a in artist_candidates(artist)}:
            index.by_artist.setdefault(name, []).append((r["video_id"], r["title"], artist, track))
    return index


def songs_by_artist(
    conn: sqlite3.Connection, playlist_id: str, artist: str
) -> list[Recommendation]:
    """Matched playlist songs credited to ``artist``, in playlist order.

    Matches the full credit or its first-listed name (see ``artist_candidates``),
    so "Dua Lipa, Tame Impala" is found by "Dua Lipa" but not "Tame Impala".
    """
    songs = _playlist_index(conn, playlist_id).by_artist.get(_artist_key(artist), [])
    return [Recommendation(a, t, 1.0, None, video_id, title) for video_id, title, a, t in songs]


def _has_artist(index: _PlaylistIndex, artist: str) -> bool:
    """Whether any name ``artist`` credits has songs in the playlist."""
    return any(_artist_key(a) in index.by_artist for a in artist_candidates(artist))


def similar(
    conn: sqlite3.Connection,
    playlist_id: str,
    seed: Seed,
    *,
    api: MusicApi,
    limit: int,
    now: datetime | None = None,
) -> list[Recommendation]:
    """Playlist songs ListenBrainz rates similar to ``seed``, best first."""
    now = now or datetime.now(UTC)
    index = _playlist_index(conn, playlist_id)
    seen = {norm(seed.artist, seed.track)}
    out: list[Recommendation] = []
    for t in similar_for(conn, seed, api=api, now=now):
        key = norm(t.artist, t.track)
        if key in seen or key not in index.by_key:
            continue
        seen.add(key)
        video_id, title = index.by_key[key]
        out.append(Recommendation(t.artist, t.track, t.match, t.url, video_id, title))
        if len(out) >= limit:
            return out

    # Best-matching artists first, but at most _PER_ARTIST songs each on the
    # first pass so one prolific artist doesn't fill the list; leftovers only
    # if it's still short.
    candidates: list[tuple[int, float, tuple[str, str, str, str]]] = []
    for related in _related_artists(conn, seed, api=api, now=now):
        # Drop already-listed songs (the seed, track-based results) first so
        # they don't use up the artist's slots.
        songs = [
            song
            for song in index.by_artist.get(_artist_key(related.name), [])
            if norm(song[2], song[3]) not in seen
        ]
        candidates += [(i // _PER_ARTIST, -related.match, song) for i, song in enumerate(songs)]
    # Stable sort: pass number, then match; ties keep artist and playlist order.
    for _, neg_match, (video_id, title, artist, track) in sorted(candidates, key=lambda c: c[:2]):
        key = norm(artist, track)
        if key in seen:
            continue
        seen.add(key)
        out.append(Recommendation(artist, track, -neg_match, None, video_id, title, Basis.ARTIST))
        if len(out) >= limit:
            break
    return out


def _cached_youtube(conn: sqlite3.Connection, key: tuple[str, str]) -> sqlite3.Row | None:
    """The stored lookup row for ``key``; its ``video_id`` is NULL when nothing was found."""
    return conn.execute(
        "SELECT video_id, title, channel FROM youtube_lookups WHERE artist = ? AND track = ?", key
    ).fetchone()


def _store_youtube(
    conn: sqlite3.Connection, key: tuple[str, str], hit: YoutubeHit | None, now: datetime
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO youtube_lookups "
        "(artist, track, video_id, title, channel, looked_up_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            *key,
            hit.video_id if hit else None,
            hit.title if hit else None,
            hit.channel if hit else None,
            _ts(now),
        ),
    )


def _lookup_youtube(
    conn: sqlite3.Connection,
    resolver: YoutubeResolver,
    artist: str,
    track: str,
    now: datetime,
) -> YoutubeHit | None:
    key = norm(artist, track)
    cached = _cached_youtube(conn, key)
    if cached is not None:
        if cached["video_id"] is None:
            return None
        return YoutubeHit(cached["video_id"], cached["title"], cached["channel"])
    hit = resolver.resolve(artist, track)
    _store_youtube(conn, key, hit, now)
    conn.commit()
    return hit


def _prefetch_youtube(
    conn: sqlite3.Connection,
    resolver: YoutubeResolver,
    tracks: Iterable[Candidate],
    now: datetime,
) -> set[tuple[str, str]]:
    """Search the uncached ``tracks`` in parallel and store them, so ``_lookup_youtube`` hits.

    Returns the keys whose search failed (not stored). Any other error a search
    raises is re-raised once the searches that did finish are stored.
    """
    todo: dict[tuple[str, str], tuple[str, str]] = {}  # norm key -> (artist, track) as named
    for t in tracks:
        key = norm(t.artist, t.track)
        if key not in todo and _cached_youtube(conn, key) is None:
            todo[key] = (t.artist, t.track)
    if not todo:
        return set()
    with ThreadPoolExecutor(max_workers=min(len(todo), _PARALLEL_LOOKUPS)) as pool:
        futures = {key: pool.submit(resolver.resolve, *named) for key, named in todo.items()}
    failed: set[tuple[str, str]] = set()
    stop: Exception | None = None
    for key, future in futures.items():
        try:
            hit = future.result()
        except YoutubeLookupFailed:
            failed.add(key)
            continue
        except Exception as exc:  # noqa: BLE001 - re-raised once the finished searches are stored
            # e.g. the caller's search budget ran out
            logger.debug("search for %s - %s raised: %s", *todo[key], exc)
            stop = stop or exc
            continue
        _store_youtube(conn, key, hit, now)
    conn.commit()
    if stop is not None:
        raise stop
    return failed


def discover(
    conn: sqlite3.Connection,
    playlist_id: str,
    seed: Seed,
    *,
    api: MusicApi,
    resolver: YoutubeResolver,
    limit: int,
    new_artists: bool = False,
    now: datetime | None = None,
) -> list[Recommendation]:
    """Songs similar to ``seed`` that are *not* in the playlist, each with a YouTube video.

    ``new_artists``: also skip songs by artists the playlist already has.
    """
    now = now or datetime.now(UTC)
    index = _playlist_index(conn, playlist_id)
    seen = {norm(seed.artist, seed.track)}
    failed: set[tuple[str, str]] = set()  # searches that errored: skip, don't retry now
    out: list[Recommendation] = []

    def eligible(t: Candidate) -> bool:
        key = norm(t.artist, t.track)
        if key in seen or key in index.by_key or key in failed:
            return False
        return not (new_artists and _has_artist(index, t.artist))

    def consider(t: Candidate, match: float, basis: Basis) -> bool:
        """Add ``t`` if it's new and on YouTube; report whether it was added."""
        if not eligible(t):
            return False
        key = norm(t.artist, t.track)
        seen.add(key)
        try:
            hit = _lookup_youtube(conn, resolver, t.artist, t.track, now)
        except YoutubeLookupFailed:
            failed.add(key)
            return False
        # A name variant `norm` missed can still be the very video you have.
        if hit is None or hit.video_id in index.video_ids:
            return False
        out.append(Recommendation(t.artist, t.track, match, t.url, hit.video_id, hit.title, basis))
        return True

    # Batches of at most the songs still missing: if every search hits, the
    # batch fills the list exactly, so none is wasted.
    pending = iter(similar_for(conn, seed, api=api, now=now))
    while len(out) < limit:
        batch: list[Candidate] = []
        for t in pending:
            if eligible(t):
                batch.append(t)
                if len(batch) == limit - len(out):
                    break
        if not batch:
            break
        failed |= _prefetch_youtube(conn, resolver, batch, now)
        for t in batch:
            consider(t, t.match, Basis.TRACK)
            if len(out) >= limit:
                return out

    # Up to _SEED_ARTIST_TRACKS top tracks from the seed's own artist, then one
    # per related artist, so the fill spans artists.
    related = [
        r
        for r in _related_artists(conn, seed, api=api, now=now)
        # Don't spend a top-tracks call on an artist we'd skip anyway.
        if not (new_artists and _has_artist(index, r.name))
    ]
    start = 0
    while start < len(related) and len(out) < limit:
        # As above: no more songs per batch than are still missing.
        batch_quota: list[tuple[_Related, int]] = []
        room = limit - len(out)
        while start < len(related) and room:
            a = related[start]
            start += 1
            want = min(_SEED_ARTIST_TRACKS if a.name == seed.artist else 1, room)
            batch_quota.append((a, want))
            room -= want
        top = {a.name: _top_tracks(conn, a, api=api, now=now) for a, _ in batch_quota}
        picks = [t for a, want in batch_quota for t in islice(filter(eligible, top[a.name]), want)]
        failed |= _prefetch_youtube(conn, resolver, picks, now)
        for a, want in batch_quota:
            added = 0
            for t in top[a.name]:
                if consider(t, a.match, Basis.ARTIST):
                    added += 1
                    if added == want:
                        break
            if len(out) >= limit:
                return out
    return out
