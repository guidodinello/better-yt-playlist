"""Map playlist videos to a canonical (artist, track) via Last.fm.

For each live, available video without a ``track_metadata`` row: parse the
title (:mod:`.titles`) and confirm each artist/track candidate with
``track.getInfo`` (autocorrect on), which also canonicalizes the names. If no
candidate confirms, fall back to ``track.search`` on the cleaned title and
take the hit with the most listeners — not the first hit: search ranks
scrobbles of the raw YouTube title (``"pelomusicgroup — MIRANDA! Fantasmas"``,
26 listeners, no similarity data) above the real track (``"Miranda! —
Fantasmas"``, ~35k). Below :data:`MIN_LISTENERS` nothing is taken,
and a hit only counts if every word of its (normalized) track name is in the
video title — search otherwise returns a popular *different* song
(``"The Vamp Is Back"`` → ``"The Bitch Is Back"``).

The same floor guards the parsed path: ``track.getInfo`` "confirms" any name
someone once scrobbled, so ``"Loser - Tame Impala (Spider-Man ...)"`` read as
artist *Loser* matches a 27-listener junk entry. A confirmation below the
floor is only a fallback: the reversed ``Track - Artist`` order and search
are tried first, and the junk entry is kept only if nothing better exists
(so genuinely niche songs still match).

A video nothing confirms is stored as ``not_found`` so later runs skip it
unless ``retry`` is set. ``manual`` rows are never touched.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from .db import connect
from .lastfm import LastfmApi, TrackInfo
from .listenbrainz import ListenBrainzClient, ListenBrainzRequestFailed, MusicApi, RecordingHit
from .titles import (
    Agreement,
    agreement,
    artist_candidates,
    artists_agree,
    clean_title,
    norm,
    parse_title,
    track_candidates,
    words_within,
)

logger = logging.getLogger("byp")

# Persist progress every N videos so an interrupted run keeps its work.
_COMMIT_EVERY = 25
MIN_LISTENERS = 1_000
# ListenBrainz listen counts: the floor that best separated correct search hits from wrong
# ones in the 2026-12 spike (median 863 vs 3.5 listens; keeps 73% of the correct, 26% of the
# wrong). A match below it is flagged weak, not refused: names agreeing is what identifies it.
WEAK_LISTENS = 46
# Labs 503s some queries and not their shorter prefixes (a 16-word query failed, its first
# 12 words did not): on a rejected query, try this many leading words once.
_SHORT_QUERY_WORDS = 8
_SEARCH_LIMIT = 10


class MatchStatus(StrEnum):
    MATCHED = "matched"
    NOT_FOUND = "not_found"
    MANUAL = "manual"


class MatchSource(StrEnum):
    PARSED = "parsed"
    LASTFM_SEARCH = "lastfm_search"  # legacy: rows matched before the move to ListenBrainz
    LISTENBRAINZ_SEARCH = "listenbrainz_search"
    MANUAL = "manual"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class MatchResult:
    info: TrackInfo | None
    source: MatchSource


@dataclass(slots=True)
class MatchStats:
    matched: int = 0
    not_found: int = 0
    failed: int = 0  # the service rejected the query: no row, asked again next run
    unmatched_titles: list[str] = field(default_factory=list[str])


_UPSERT = """
INSERT INTO track_metadata
    (video_id, artist, track, status, source, lastfm_url, mbid, matched_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(video_id) DO UPDATE SET
    artist = excluded.artist, track = excluded.track, status = excluded.status,
    source = excluded.source, lastfm_url = excluded.lastfm_url, mbid = excluded.mbid,
    matched_at = excluded.matched_at,
    -- a new identity invalidates the old MBIDs; resolve_missing or store_identity refill them
    recording_mbid = NULL, artist_mbid = NULL, listens = NULL, resolved_at = NULL
"""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def identify(api: LastfmApi, title: str, channel_title: str | None) -> MatchResult:
    """Find the Last.fm track a video is, or ``MatchResult(None, NONE)``."""
    weak: MatchResult | None = None
    parsed = parse_title(title, channel_title)
    if parsed is not None:
        artist, track = parsed
        orders = [(artist, track), (track, artist)]
        for first_artist, first_track in orders:
            for a in artist_candidates(first_artist):
                for t in track_candidates(first_track):
                    info = api.track_info(a, t)
                    if info is None:
                        continue
                    if _is_established(info):
                        return MatchResult(info, MatchSource.PARSED)
                    weak = weak or MatchResult(info, MatchSource.PARSED)

    hits = [
        h
        for h in api.search_track(clean_title(title), limit=_SEARCH_LIMIT)
        if (h.listeners or 0) >= MIN_LISTENERS and words_within(norm("", h.track)[1], title)
    ]
    if hits:
        best = max(hits, key=lambda h: h.listeners or 0)
        info = api.track_info(best.artist, best.track)
        if info is not None:
            return MatchResult(info, MatchSource.LASTFM_SEARCH)
    return weak or MatchResult(None, MatchSource.NONE)


@dataclass(frozen=True, slots=True)
class Identity:
    """A song identified on ListenBrainz/MusicBrainz.

    ``recording_mbid`` is ``None`` when only the artist was identified (the artist
    matches a hit but the track doesn't): enough for artist-level similarity.
    ``weak``: the recording has few listens, or the artist-only match rests on a
    parsed title.
    """

    artist: str
    track: str
    recording_mbid: str | None
    artist_mbid: str | None
    listens: int | None
    weak: bool
    source: MatchSource


def identify_names(api: MusicApi, artist: str, track: str) -> Identity | None:
    """Find the recording for names already trusted (stored in ``track_metadata``)."""
    return _identify(api, f"{artist} {track}", [(artist, track)], [artist], track, trusted=True)


def identify_title(api: MusicApi, title: str, channel_title: str | None) -> Identity | None:
    """Find the recording a video is: parsed title first, then a free-text search.

    Both orders of the parsed title are tried against the hits of one search, so a
    reversed ``Track - Artist`` title costs no extra call. The free-text fallback
    keeps the old guards: every word of the hit's track must be in the title (search
    otherwise returns a popular *different* song, ``"The Vamp Is Back"`` →
    ``"The Bitch Is Back"``) and it needs :data:`WEAK_LISTENS`.
    """
    artist_only: Identity | None = None
    parsed = parse_title(title, channel_title)
    if parsed is not None:
        artist, track = parsed
        pairs = [
            (a, t)
            for first, second in [(artist, track), (track, artist)]
            for a in artist_candidates(first)
            for t in track_candidates(second)
        ]
        found = _identify(
            api, f"{artist} {track}", pairs, artist_candidates(artist), track, trusted=False
        )
        if found is not None and found.recording_mbid is not None:
            return found
        artist_only = found

    hits = _search(api, clean_title(title))
    listens = api.listens([h.recording_mbid for h in hits])
    popular = [
        h
        for h in hits
        if listens.get(h.recording_mbid, 0) >= WEAK_LISTENS
        and words_within(norm("", h.track)[1], title)
    ]
    if popular:
        best = max(popular, key=lambda h: listens[h.recording_mbid])
        return Identity(
            best.artist,
            best.track,
            best.recording_mbid,
            api.artist_mbid(best.recording_mbid),
            listens[best.recording_mbid],
            False,
            MatchSource.LISTENBRAINZ_SEARCH,
        )
    return artist_only


def _search(api: MusicApi, query: str) -> list[RecordingHit]:
    """``api.search_recordings``, retrying a query the service rejects with fewer words.

    A query still rejected raises :class:`ListenBrainzRequestFailed`: that is not "no such
    song", so the caller must not record the song as not found.
    """
    try:
        return api.search_recordings(query)
    except ListenBrainzRequestFailed:
        words = query.split()
        if len(words) <= _SHORT_QUERY_WORDS:
            raise
        return api.search_recordings(" ".join(words[:_SHORT_QUERY_WORDS]))


def _identify(
    api: MusicApi,
    query: str,
    pairs: list[tuple[str, str]],
    artists: list[str],
    track: str,
    *,
    trusted: bool,
) -> Identity | None:
    """Pick the hit of ``query`` that names one of ``pairs``; else just the artist.

    The best agreement wins (exact over loose), then the most listens: ListenBrainz
    has several recordings of one song and only the popular one has similarity data.
    """
    hits = _search(api, query)
    if not hits:
        return None
    listens = api.listens([h.recording_mbid for h in hits])

    def count(hit: RecordingHit) -> int:
        return listens.get(hit.recording_mbid, 0)

    def level(hit: RecordingHit) -> Agreement:
        return max(agreement(a, t, hit.artist, hit.track) for a, t in pairs)

    best_level = max(level(h) for h in hits)
    if best_level > Agreement.NONE:
        best = max((h for h in hits if level(h) == best_level), key=count)
        return Identity(
            best.artist,
            best.track,
            best.recording_mbid,
            api.artist_mbid(best.recording_mbid),
            count(best),
            count(best) < WEAK_LISTENS,
            MatchSource.PARSED,
        )
    same_artist = [h for h in hits if any(artists_agree(a, h.artist) for a in artists)]
    if not same_artist:
        return None
    top = max(same_artist, key=count)
    artist_mbid = api.artist_mbid(top.recording_mbid)
    if artist_mbid is None:
        return None
    return Identity(top.artist, track, None, artist_mbid, None, not trusted, MatchSource.PARSED)


def _is_established(info: TrackInfo) -> bool:
    return (info.listeners or 0) >= MIN_LISTENERS


def store_result(conn: sqlite3.Connection, video_id: str, result: MatchResult) -> None:
    info = result.info
    status = MatchStatus.MATCHED if info is not None else MatchStatus.NOT_FOUND
    conn.execute(
        _UPSERT,
        (
            video_id,
            info.artist if info else None,
            info.track if info else None,
            status,
            result.source,
            info.url if info else None,
            info.mbid if info else None,
            _now(),
        ),
    )


def store_identity(conn: sqlite3.Connection, video_id: str, identity: Identity) -> None:
    """Record a ListenBrainz identity: names, MBIDs and listens, resolved now."""
    now = _now()
    conn.execute(
        _UPSERT,
        (
            video_id,
            identity.artist,
            identity.track,
            MatchStatus.MATCHED,
            identity.source,
            None,
            None,
            now,
        ),
    )
    conn.execute(
        "UPDATE track_metadata SET recording_mbid = ?, artist_mbid = ?, listens = ?, "
        "resolved_at = ? WHERE video_id = ?",
        (identity.recording_mbid, identity.artist_mbid, identity.listens, now, video_id),
    )


def store_not_found(conn: sqlite3.Connection, video_id: str) -> None:
    """Record that ListenBrainz doesn't know the video: looked up, nothing found."""
    now = _now()
    conn.execute(
        _UPSERT, (video_id, None, None, MatchStatus.NOT_FOUND, MatchSource.NONE, None, None, now)
    )
    conn.execute("UPDATE track_metadata SET resolved_at = ? WHERE video_id = ?", (now, video_id))


def set_manual(conn: sqlite3.Connection, video_id: str, artist: str, track: str) -> None:
    """Pin a video's identity by hand; ``match`` never overwrites it."""
    exists = conn.execute(
        "SELECT 1 FROM playlist_items WHERE video_id = ? LIMIT 1", (video_id,)
    ).fetchone()
    if exists is None:
        raise SystemExit(f"no video {video_id!r} in the local mirror")
    conn.execute(
        _UPSERT,
        (video_id, artist, track, MatchStatus.MANUAL, MatchSource.MANUAL, None, None, _now()),
    )
    conn.commit()


def match_playlist(
    playlist_id: str,
    *,
    retry: bool = False,
    conn: sqlite3.Connection | None = None,
    api: MusicApi | None = None,
) -> MatchStats:
    """Identify the playlist's songs that have no ``track_metadata`` row yet.

    A song the service can't identify is stored ``not_found`` (``retry`` asks again); one
    whose query the service rejects gets no row, so the next run asks again.
    """
    conn = conn or connect()
    api = api or ListenBrainzClient.from_env()
    retry_clause = "OR m.status = 'not_found'" if retry else ""
    rows = conn.execute(
        f"""
        SELECT p.video_id, MIN(p.title) AS title, MIN(p.channel_title) AS channel_title
        FROM playlist_items p
        LEFT JOIN track_metadata m ON m.video_id = p.video_id
        WHERE p.playlist_id = ? AND p.removed_at IS NULL AND p.unavailable_at IS NULL
          AND (m.video_id IS NULL {retry_clause})
        GROUP BY p.video_id
        ORDER BY MIN(p.position)
        """,
        (playlist_id,),
    ).fetchall()
    logger.info("matching %d videos against ListenBrainz", len(rows))

    stats = MatchStats()
    try:
        for i, row in enumerate(rows, 1):
            try:
                found = identify_title(api, row["title"] or "", row["channel_title"])
            except ListenBrainzRequestFailed:
                stats.failed += 1
                continue
            if found is not None:
                store_identity(conn, row["video_id"], found)
                stats.matched += 1
            else:
                store_not_found(conn, row["video_id"])
                stats.not_found += 1
                stats.unmatched_titles.append(f"{row['video_id']}  {row['title']}")
            if i % _COMMIT_EVERY == 0:
                conn.commit()
                logger.info("  %d/%d", i, len(rows))
    finally:
        # Keep what's done even if ListenBrainz fails mid-run; a re-run resumes.
        conn.commit()
    return stats


@dataclass(slots=True)
class ResolveStats:
    resolved: int = 0
    not_found: int = 0
    failed: int = 0  # the service rejected the query: left unresolved for a later run


def resolve_missing(
    conn: sqlite3.Connection, api: MusicApi, *, retry: bool = False
) -> ResolveStats:
    """Fill the ListenBrainz identity of rows matched before it existed, by their names.

    Only ``recording_mbid``, ``artist_mbid``, ``listens`` and ``resolved_at`` are written:
    the stored names, status and source (a manual row's included) are never touched. A
    row is marked resolved once a lookup ran, found or not; an outage never marks it,
    so a rerun continues where this one stopped. ``retry`` also asks again for rows that
    were resolved without finding anything.
    """
    again = "OR (resolved_at IS NOT NULL AND recording_mbid IS NULL AND artist_mbid IS NULL)"
    rows = conn.execute(
        f"""
        SELECT video_id, artist, track FROM track_metadata
        WHERE status IN ('matched', 'manual') AND artist IS NOT NULL AND track IS NOT NULL
          AND (resolved_at IS NULL {again if retry else ""})
        ORDER BY matched_at, video_id
        """
    ).fetchall()
    logger.info("resolving %d rows against ListenBrainz", len(rows))
    stats = ResolveStats()
    try:
        for i, row in enumerate(rows, 1):
            try:
                found = identify_names(api, row["artist"], row["track"])
            except ListenBrainzRequestFailed:
                stats.failed += 1
                continue
            conn.execute(
                "UPDATE track_metadata SET recording_mbid = ?, artist_mbid = ?, listens = ?, "
                "resolved_at = ? WHERE video_id = ?",
                (
                    found.recording_mbid if found else None,
                    found.artist_mbid if found else None,
                    found.listens if found else None,
                    _now(),
                    row["video_id"],
                ),
            )
            if found:
                stats.resolved += 1
            else:
                stats.not_found += 1
            if i % _COMMIT_EVERY == 0:
                conn.commit()
                logger.info("  %d/%d", i, len(rows))
    finally:
        conn.commit()
    return stats
