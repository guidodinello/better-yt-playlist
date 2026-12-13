"""``play``: turn a seed song (or an artist) into a YouTube watch queue.

The queue is a ``watch_videos`` link: YouTube expands it into a temporary,
unsaved playlist on open. No login, no API quota — but the endpoint is
undocumented and silently drops every id past the 50th (checked live), so
queues are capped at :data:`WATCH_VIDEOS_MAX` and the per-song links are
printed too as a fallback.
"""

from __future__ import annotations

import random
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from .listenbrainz import MusicApi
from .similar import (
    Recommendation,
    Seed,
    YoutubeResolver,
    discover,
    similar,
    songs_by_artist,
)

WATCH_VIDEOS_MAX = 50
# The page's queue for a song; `byp warm` builds the same one ahead of time.
DEFAULT_LIMIT = 25
DEFAULT_NEW = 5  # new songs mixed in
# A seed with few related songs in the playlist gets more new ones than asked
# for, up to this many, so its queue isn't just the seed. Each is a yt-dlp
# search on first use, so keep a tap quick.
FILL_NEW_MAX = 10
_WATCH_VIDEOS_URL = "https://www.youtube.com/watch_videos?video_ids="


class Reason(StrEnum):
    SEED = "seed"
    TRACK = "track"  # ListenBrainz track similarity, song already in the playlist
    ARTIST = "artist"  # similar-artist fallback, song already in the playlist
    NEW = "new"  # from discover: not in the playlist yet
    BY_ARTIST = "by artist"  # `play --artist`


@dataclass(frozen=True, slots=True)
class QueueEntry:
    video_id: str
    artist: str
    track: str
    reason: Reason
    title: str | None = None  # the YouTube upload's title, when known


def seed_entry(seed: Seed) -> QueueEntry:
    return QueueEntry(seed.video_id, seed.artist, seed.track, Reason.SEED, seed.title)


def from_similar(recs: Sequence[Recommendation]) -> list[QueueEntry]:
    """``similar`` results, tagged by how ListenBrainz found them (track or artist)."""
    return [
        QueueEntry(r.video_id, r.artist, r.track, Reason(r.basis), r.title)
        for r in recs
        if r.video_id
    ]


def tagged(recs: Sequence[Recommendation], reason: Reason) -> list[QueueEntry]:
    return [QueueEntry(r.video_id, r.artist, r.track, reason, r.title) for r in recs if r.video_id]


def build_queue(
    head: Sequence[QueueEntry],
    main: Sequence[QueueEntry],
    extra: Sequence[QueueEntry] = (),
    *,
    limit: int,
) -> list[QueueEntry]:
    """``head`` first, then ``main`` with ``extra`` spread evenly through it.

    At most ``limit`` entries (and never more than WATCH_VIDEOS_MAX), each
    video once. ``extra`` keeps all its entries that fit; ``main`` is trimmed
    from the tail — it's ordered best first.
    """
    limit = min(limit, WATCH_VIDEOS_MAX)
    seen: set[str] = set()

    def fresh(entries: Sequence[QueueEntry]) -> list[QueueEntry]:
        out: list[QueueEntry] = []
        for e in entries:
            if e.video_id not in seen:
                seen.add(e.video_id)
                out.append(e)
        return out

    first = fresh(head)[:limit]
    room = limit - len(first)
    rest_extra = fresh(extra)[:room]
    rest_main = fresh(main)[: room - len(rest_extra)]
    return first + _interleave(rest_main, rest_extra)


def seed_queue(
    conn: sqlite3.Connection,
    playlist_id: str,
    seed: Seed,
    *,
    api: MusicApi,
    limit: int,
    new: int = 0,
    new_artists: bool = False,
    resolver: YoutubeResolver | None = None,
    shuffle: bool = False,
    rng: random.Random | None = None,
) -> list[QueueEntry]:
    """``seed``, then its similar playlist songs, with ``new`` songs from ``discover`` mixed in.

    When the playlist has too few related songs to fill ``limit``, new songs
    fill the gap, up to :data:`FILL_NEW_MAX` (or ``new``, if more). ``new=0``
    still means none.

    ``new_artists``: the new songs are only by artists the playlist doesn't have.
    """
    if new and resolver is None:
        raise ValueError("new songs need a YouTube resolver")
    limit = min(limit, WATCH_VIDEOS_MAX)
    head = [seed_entry(seed)]
    main = from_similar(similar(conn, playlist_id, seed, api=api, limit=limit - 1))
    extra: list[QueueEntry] = []
    if new and resolver is not None:
        gap = limit - 1 - len(main)
        found = discover(
            conn,
            playlist_id,
            seed,
            api=api,
            resolver=resolver,
            # Each is a yt-dlp search; don't fetch more than fit.
            limit=min(max(new, min(gap, FILL_NEW_MAX)), limit - 1),
            new_artists=new_artists,
        )
        extra = tagged(found, Reason.NEW)
    queue = build_queue(head, main, extra, limit=limit)
    if shuffle:  # ranked: shuffle after the cut so the best songs still play
        rest = queue[len(head) :]
        (rng or random).shuffle(rest)
        queue[len(head) :] = rest
    return queue


def artist_queue(
    conn: sqlite3.Connection,
    playlist_id: str,
    artist: str,
    *,
    limit: int,
    shuffle: bool = False,
    rng: random.Random | None = None,
) -> list[QueueEntry]:
    """The playlist's matched songs by ``artist``; empty if it has none."""
    main = tagged(songs_by_artist(conn, playlist_id, artist), Reason.BY_ARTIST)
    if shuffle:  # unranked: shuffle before the cut so any of their songs can play
        (rng or random).shuffle(main)
    return build_queue([], main, limit=limit)


def _interleave(main: list[QueueEntry], extra: list[QueueEntry]) -> list[QueueEntry]:
    """``extra`` spread evenly through ``main``, both keeping their order."""
    out = list(main)
    # Rounded up, so a short ``main`` still leads with its best entry. Inserted
    # back to front so the earlier insertion points stay valid.
    for i in reversed(range(len(extra))):
        out.insert(-(-(i + 1) * len(main) // (len(extra) + 1)), extra[i])
    return out


def watch_url(video_ids: Sequence[str]) -> str:
    """One link that plays ``video_ids`` in order as a temporary playlist."""
    if not video_ids:
        raise ValueError("no videos to play")
    if len(video_ids) > WATCH_VIDEOS_MAX:
        raise ValueError(f"watch_videos takes at most {WATCH_VIDEOS_MAX} ids")
    return _WATCH_VIDEOS_URL + ",".join(video_ids)
