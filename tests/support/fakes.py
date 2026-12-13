"""Hand-written fakes for the package's outside dependencies.

Each fake satisfies its Protocol structurally; the module-level ``_*_conforms``
assignments make pyright flag any drift between a fake and its Protocol.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from better_yt_playlist.listenbrainz import (
    ListenBrainzRequestFailed,
    ListenBrainzUnavailable,
    MusicApi,
    RecordingHit,
)
from better_yt_playlist.listenbrainz import SimilarArtist as LbSimilarArtist
from better_yt_playlist.listenbrainz import SimilarRecording as LbSimilarRecording
from better_yt_playlist.similar import YoutubeHit, YoutubeResolver
from better_yt_playlist.titles import norm


@dataclass(slots=True)
class FakeResolver:
    """Satisfies :class:`YoutubeResolver` from a fixed ``"artist - track" -> hit`` map."""

    hits: dict[str, YoutubeHit] = field(default_factory=dict[str, YoutubeHit])
    calls: list[str] = field(default_factory=list[str])

    def resolve(self, artist: str, track: str) -> YoutubeHit | None:
        query = f"{artist} - {track}"
        self.calls.append(query)
        return self.hits.get(query)


@dataclass(slots=True)
class FakeMusicApi:
    """Satisfies :class:`MusicApi` from fixed maps; records the queries it is asked."""

    hits: dict[str, list[RecordingHit]] = field(default_factory=dict[str, list[RecordingHit]])
    listen_counts: dict[str, int] = field(default_factory=dict[str, int])
    artist_mbids: dict[str, str] = field(default_factory=dict[str, str])
    similar_recording_map: dict[str, list[LbSimilarRecording]] = field(
        default_factory=dict[str, list[LbSimilarRecording]]
    )
    similar_artist_map: dict[str, list[LbSimilarArtist]] = field(
        default_factory=dict[str, list[LbSimilarArtist]]
    )
    top: dict[str, list[RecordingHit]] = field(default_factory=dict[str, list[RecordingHit]])
    queries: list[str] = field(default_factory=list[str])
    # Every similar_recordings / similar_artists / top_recordings call, as 'kind:mbid'.
    calls: list[str] = field(default_factory=list[str])
    unavailable: bool = False
    # Queries the service rejects (503) while serving every other one.
    rejected: set[str] = field(default_factory=set[str])
    # Searches answered before the service goes down (None: never).
    unavailable_after: int | None = None
    # MBIDs whose similarity / top-recordings call needs a token (HTTP 401) the client lacks.
    needs_token: set[str] = field(default_factory=set[str])

    @property
    def similar_calls(self) -> int:
        return sum(c.startswith("similar_recordings:") for c in self.calls)

    @property
    def artist_calls(self) -> int:
        return sum(c.startswith(("similar_artists:", "top_recordings:")) for c in self.calls)

    def _check(self) -> None:
        if self.unavailable:
            raise ListenBrainzUnavailable("503")

    def search_recordings(self, query: str) -> list[RecordingHit]:
        self._check()
        if self.unavailable_after is not None and len(self.queries) >= self.unavailable_after:
            raise ListenBrainzUnavailable("503")
        self.queries.append(query)
        if query in self.rejected:
            raise ListenBrainzRequestFailed(f"rejected {query!r}")
        return self.hits.get(query, [])

    def artist_mbid(self, recording_mbid: str) -> str | None:
        self._check()
        return self.artist_mbids.get(recording_mbid)

    def listens(self, recording_mbids: Sequence[str]) -> dict[str, int]:
        self._check()
        return {m: self.listen_counts[m] for m in recording_mbids if m in self.listen_counts}

    def similar_recordings(self, recording_mbid: str) -> list[LbSimilarRecording]:
        self._check()
        self.calls.append(f"similar_recordings:{recording_mbid}")
        if recording_mbid in self.needs_token:
            raise ListenBrainzRequestFailed(f"{recording_mbid} needs a token")
        return self.similar_recording_map.get(recording_mbid, [])

    def similar_artists(self, artist_mbid: str) -> list[LbSimilarArtist]:
        self._check()
        self.calls.append(f"similar_artists:{artist_mbid}")
        if artist_mbid in self.needs_token:
            raise ListenBrainzRequestFailed(f"{artist_mbid} needs a token")
        return self.similar_artist_map.get(artist_mbid, [])

    def top_recordings(self, artist_mbid: str) -> list[RecordingHit]:
        self._check()
        self.calls.append(f"top_recordings:{artist_mbid}")
        if artist_mbid in self.needs_token:
            raise ListenBrainzRequestFailed(f"{artist_mbid} needs a token")
        return self.top.get(artist_mbid, [])


def rec_mbid(artist: str, track: str) -> str:
    """A deterministic recording MBID for a song, so tests can stay name-based."""
    a, t = norm(artist, track)
    return f"rec:{a}|{t}"


def art_mbid(artist: str) -> str:
    return f"art:{norm(artist, '')[0]}"


def music(
    *,
    known: Sequence[tuple[str, str]] = (),
    similar: dict[tuple[str, str], Sequence[tuple[str, str, float]]] | None = None,
    similar_artists: dict[str, Sequence[tuple[str, float]]] | None = None,
    top: dict[str, Sequence[tuple[str, str]]] | None = None,
    unavailable: bool = False,
) -> FakeMusicApi:
    """A :class:`FakeMusicApi` from names: MBIDs are derived with :func:`rec_mbid`/:func:`art_mbid`.

    ``known`` songs are found by an "artist track" search (5000 listens). ``similar`` maps a
    seed ``(artist, track)`` to ``(artist, track, score)``; ``similar_artists`` an artist to
    ``(name, score)``; ``top`` an artist to its ``(artist, track)`` top recordings.
    """
    api = FakeMusicApi(unavailable=unavailable)
    for artist, track in known:
        mbid = rec_mbid(artist, track)
        api.hits[f"{artist} {track}"] = [RecordingHit(mbid, artist, track)]
        api.listen_counts[mbid] = 5000
        api.artist_mbids[mbid] = art_mbid(artist)
    for (artist, track), rows in (similar or {}).items():
        api.similar_recording_map[rec_mbid(artist, track)] = [
            LbSimilarRecording(rec_mbid(a, t), a, t, score) for a, t, score in rows
        ]
    for artist, artist_rows in (similar_artists or {}).items():
        api.similar_artist_map[art_mbid(artist)] = [
            LbSimilarArtist(art_mbid(name), name, score) for name, score in artist_rows
        ]
    for artist, song_rows in (top or {}).items():
        api.top[art_mbid(artist)] = [RecordingHit(rec_mbid(a, t), a, t) for a, t in song_rows]
    return api


_music_conforms: MusicApi = FakeMusicApi()
_resolver_conforms: YoutubeResolver = FakeResolver()
