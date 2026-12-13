"""Measure ListenBrainz as the Last.fm replacement (issue #70), with the shipped code.

Runs :func:`better_yt_playlist.match.identify_names` and the similarity calls of
:mod:`better_yt_playlist.listenbrainz` over the playlist's identified songs
(read-only on the DB), so what is measured is what runs in production.

Per song it records the identity (recording and artist MBIDs, listens), how many
similar recordings and similar artists are already in the playlist. The summary:

1. identification: the share with a recording MBID, and with at least an artist;
2. track-level coverage (>=1 and >=5 similar songs in the playlist), next to the same
   metric from the cached Last.fm ``similar_tracks`` *on the same songs* (the Pi's
   cache is polluted by false empties from 2026-11-07..09: treat that baseline as
   context, not as a bar);
3. artist-level coverage, and "any result" (track or artist);
4. coverage by the listens of the chosen recording (similarity exists mostly for 1000+).

Checkpoint, decided on a holdout (``--skip-from`` the JSONL of an earlier run, so the
rule isn't judged on the songs it was designed from; ``--only-from`` re-measures the
designed-from songs for the side-by-side): identification >= 85% and any
result >= 70%.

Per-song output holds the playlist's contents: it is written only under a git-ignored
path (the script refuses otherwise). Share the printed aggregates, never the JSONL.
A query Labs rejects (it 503s some inputs) is recorded as failed and the run goes on; a
ListenBrainz outage ends the run cleanly with the rows done so far; rerun with
``--skip-from`` that JSONL to continue. ``--only-from`` measures just an earlier run's songs.

    BYP_CONTACT=you@example.org uv run python scripts/spike_listenbrainz.py \
        --db playlist.db --playlist PL... [--limit N] [--skip-from earlier.jsonl]

Rate limit: ListenBrainz asks for at most one call per second (the client paces itself).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from better_yt_playlist.listenbrainz import (
    ListenBrainzClient,
    ListenBrainzRequestFailed,
    ListenBrainzUnavailable,
    MusicApi,
)
from better_yt_playlist.match import identify_names
from better_yt_playlist.titles import norm

CHECKPOINT_IDENTIFICATION = 0.85
CHECKPOINT_ANY_RESULT = 0.70
DEFAULT_OUT_DIR = Path("results/spike-lb")
_LISTENS_BUCKETS = (("0-45", 0, 46), ("46-999", 46, 1000), ("1000+", 1000, 10**12))


@dataclass(frozen=True, slots=True)
class Song:
    video_id: str
    artist: str
    track: str


@dataclass(slots=True)
class Row:
    song: Song
    recording_mbid: str | None = None
    artist_mbid: str | None = None
    listens: int | None = None
    weak: bool = False
    request_failed: bool = False  # Labs rejected this song's query: counted as unidentified
    similar_in_playlist: int | None = None
    similar_artists_in_playlist: int | None = None


def load_songs(conn: sqlite3.Connection, playlist_id: str) -> list[Song]:
    rows = conn.execute(
        """
        SELECT MIN(p.video_id) AS video_id, m.artist, m.track
        FROM playlist_items p
        JOIN track_metadata m ON m.video_id = p.video_id AND m.status IN ('matched', 'manual')
        WHERE p.playlist_id = ? AND p.removed_at IS NULL AND p.unavailable_at IS NULL
        GROUP BY m.artist, m.track
        ORDER BY MIN(p.position)
        """,
        (playlist_id,),
    ).fetchall()
    return [Song(r["video_id"], r["artist"], r["track"]) for r in rows]


def lastfm_baseline(
    conn: sqlite3.Connection, songs: list[Song], everyone: set[tuple[str, str]]
) -> dict[str, float]:
    """Stage B's metric from the cached Last.fm ``similar_tracks``, over ``songs``."""
    covered_1 = covered_5 = 0
    for s in songs:
        key = norm(s.artist, s.track)
        n = sum(
            1
            for r in conn.execute(
                "SELECT artist, track FROM similar_tracks WHERE seed_artist = ? AND seed_track = ?",
                key,
            )
            if (k := norm(r["artist"], r["track"])) in everyone and k != key
        )
        covered_1 += n >= 1
        covered_5 += n >= 5
    return {"lastfm_track_ge1": covered_1 / len(songs), "lastfm_track_ge5": covered_5 / len(songs)}


def measure(api: MusicApi, song: Song, in_playlist: set[tuple[str, str]]) -> Row:
    row = Row(song)
    identity = identify_names(api, song.artist, song.track)
    if identity is None:
        return row
    row.recording_mbid, row.artist_mbid = identity.recording_mbid, identity.artist_mbid
    row.listens, row.weak = identity.listens, identity.weak
    key = norm(song.artist, song.track)
    if identity.recording_mbid:
        row.similar_in_playlist = len(
            {
                k
                for s in api.similar_recordings(identity.recording_mbid)
                if (k := norm(s.artist, s.track)) in in_playlist and k != key
            }
        )
    if identity.artist_mbid:
        playlist_artists = {artist for artist, _ in in_playlist}
        row.similar_artists_in_playlist = sum(
            1
            for a in api.similar_artists(identity.artist_mbid)
            if norm(a.name, "")[0] in playlist_artists
        )
    return row


def summarize(rows: list[Row], baseline: dict[str, float]) -> dict[str, Any]:
    n = len(rows)

    def share(count: int) -> float:
        return round(count / n, 3)

    def has_track(r: Row) -> bool:
        return (r.similar_in_playlist or 0) >= 1

    def has_artist(r: Row) -> bool:
        return (r.similar_artists_in_playlist or 0) >= 1

    identified = sum(r.recording_mbid is not None for r in rows)
    any_result = sum(has_track(r) or has_artist(r) for r in rows)
    by_listens: dict[str, str] = {}
    for label, low, high in _LISTENS_BUCKETS:
        bucket = [r for r in rows if r.recording_mbid and low <= (r.listens or 0) < high]
        by_listens[label] = f"{sum(map(has_track, bucket))}/{len(bucket)}"
    out: dict[str, Any] = {
        "songs": n,
        "identified_recording": share(identified),
        "identified_artist_only": share(
            sum(r.recording_mbid is None and r.artist_mbid is not None for r in rows)
        ),
        "weak": share(sum(r.weak for r in rows)),
        "request_failed": sum(r.request_failed for r in rows),
        "track_ge1": share(sum(map(has_track, rows))),
        "track_ge5": share(sum((r.similar_in_playlist or 0) >= 5 for r in rows)),
        "artist_only": share(sum(has_artist(r) and not has_track(r) for r in rows)),
        "any_result": share(any_result),
        "nothing": share(n - any_result),
        "track_ge1_by_chosen_listens": by_listens,
        **{k: round(v, 3) for k, v in baseline.items()},
    }
    out["checkpoint_passed"] = (
        identified / n >= CHECKPOINT_IDENTIFICATION and any_result / n >= CHECKPOINT_ANY_RESULT
    )
    return out


def require_ignored(path: Path) -> None:
    probe = path / "x"
    if subprocess.run(["git", "check-ignore", "-q", str(probe)], check=False).returncode != 0:
        sys.exit(f"refusing to write per-song output: {path} is not git-ignored")


def video_ids(path: Path) -> set[str]:
    with path.open() as fh:
        return {json.loads(line)["song"]["video_id"] for line in fh if line.strip()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--playlist", required=True)
    ap.add_argument("--limit", type=int, help="measure only the first N songs left")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--skip-from", type=Path, help="JSONL of an earlier run: skip its songs")
    group.add_argument(
        "--only-from", type=Path, help="JSONL of an earlier run: measure only its songs"
    )
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = ap.parse_args()

    require_ignored(args.out_dir)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    songs = load_songs(conn, args.playlist)
    if not songs:
        sys.exit("no identified songs in that playlist")
    in_playlist = {norm(s.artist, s.track) for s in songs}
    skip = video_ids(args.skip_from) if args.skip_from else set()
    only = video_ids(args.only_from) if args.only_from else None
    todo = [s for s in songs if s.video_id not in skip and (only is None or s.video_id in only)]
    todo = todo[: args.limit] if args.limit else todo
    if not todo:
        sys.exit("nothing left to measure")
    print(f"measuring {len(todo)} of {len(songs)} songs ({len(skip)} skipped)", file=sys.stderr)

    api = ListenBrainzClient.from_env()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = args.out_dir / f"{stamp}.jsonl"
    rows: list[Row] = []
    stopped: str | None = None
    with path.open("w") as fh:
        for i, song in enumerate(todo, 1):
            try:
                row = measure(api, song, in_playlist)
            except ListenBrainzRequestFailed:
                row = Row(song, request_failed=True)
            except ListenBrainzUnavailable as exc:
                stopped = str(exc)
                break
            rows.append(row)
            fh.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")
            fh.flush()
            if i % 25 == 0:
                print(f"{i}/{len(todo)} songs", file=sys.stderr)
    if not rows:
        sys.exit(f"stopped before the first song: {stopped}")
    baseline = lastfm_baseline(conn, [r.song for r in rows], in_playlist)
    summary = summarize(rows, baseline)
    if stopped:
        summary["stopped_early"] = f"{len(rows)} of {len(todo)} songs: {stopped}"
    (args.out_dir / f"{stamp}.summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 2 if stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
