"""One-off spike for issue #70: can ListenBrainz replace Last.fm for byp?

Measures, over the playlist's identified songs (read-only on the DB):

1. identification: how many songs get a ListenBrainz recording MBID, from the
   MBID Last.fm stored or from a fuzzy search on "artist track", and how many of
   those agree with the stored artist/track (``titles.norm``);
2. track-level coverage, ROADMAP Stage B's metric: the share of songs whose
   similar recordings include >=1 and >=5 songs already in the playlist,
   next to the same number computed from the cached Last.fm ``similar_tracks``;
3. artist-level coverage: the share with >=1 similar artist in the playlist;
4. floor calibration: listen counts of correct vs wrong search hits, and the
   threshold that best separates them (the replacement for ``MIN_LISTENERS``).

Decision gate, fixed before running: track-level coverage (>=1) of at least 55%
(80% of Last.fm's 69%) and identification of at least 85% -> plan the
ListenBrainz migration; below that -> artist-only design or Stage B.

Per-song output holds the playlist's contents: it is written only under a
git-ignored path (the script refuses otherwise). Share the printed aggregates,
never the JSONL.

    uv run python scripts/spike_listenbrainz.py --db playlist.db --playlist PL... \
        --contact you@example.com --limit 20

Rate limit: ListenBrainz asks for at most one call per second and a User-Agent
with contact info (https://listenbrainz.readthedocs.io/en/latest/users/api/).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from better_yt_playlist.titles import norm

LABS = "https://labs.api.listenbrainz.org"
API = "https://api.listenbrainz.org"
SIMILAR_RECORDINGS_ALGORITHM = (
    "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
)
SIMILAR_ARTISTS_ALGORITHM = (
    "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
)
MIN_INTERVAL_S = 1.1
SEARCH_HITS = 5
TIMEOUT_S = 30.0
MAX_ATTEMPTS = 4
GATE_TRACK_COVERAGE = 0.55
GATE_IDENTIFICATION = 0.85
DEFAULT_OUT_DIR = Path("results/spike-lb")


class Client:
    """Paced JSON client: one call per ``MIN_INTERVAL_S``, retries on 429/5xx."""

    def __init__(self, contact: str) -> None:
        self._agent = f"byp-listenbrainz-spike/0.1 ({contact})"
        self._last = 0.0
        self.calls = 0

    def _request(self, url: str, body: Any | None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        headers = {"User-Agent": self._agent}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            wait = self._last + MIN_INTERVAL_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                    reset_in = resp.headers.get("X-RateLimit-Reset-In")
                    if resp.headers.get("X-RateLimit-Remaining") == "0" and reset_in:
                        time.sleep(float(reset_in) + 1)
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return None
                retryable = exc.code == 429 or exc.code >= 500
                if not retryable or attempt == MAX_ATTEMPTS:
                    raise
                time.sleep(float(exc.headers.get("Retry-After") or 5 * attempt))
            except (urllib.error.URLError, TimeoutError):
                if attempt == MAX_ATTEMPTS:
                    raise
                time.sleep(5 * attempt)
        raise AssertionError("unreachable")

    def get(self, base: str, path: str, **params: str) -> Any:
        return self._request(f"{base}/{path}?{urllib.parse.urlencode(params)}", None)

    def post(self, base: str, path: str, body: Any) -> Any:
        return self._request(f"{base}/{path}", body)


@dataclass(frozen=True, slots=True)
class Song:
    video_id: str
    artist: str
    track: str
    mbid: str | None
    source: str


@dataclass(slots=True)
class Row:
    """One song's measurements: names only, no aggregates."""

    song: Song
    stored_mbid_known: bool = False
    search_top1_agrees: bool = False
    search_any_agrees: bool = False
    recording_mbid: str | None = None
    mbid_origin: str | None = None
    similar_in_playlist: int | None = None
    similar_artists_in_playlist: int | None = None
    hits: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])


def load_songs(conn: sqlite3.Connection, playlist_id: str) -> list[Song]:
    rows = conn.execute(
        """
        SELECT MIN(p.video_id) AS video_id, m.artist, m.track, MAX(m.mbid) AS mbid,
               MIN(m.source) AS source
        FROM playlist_items p
        JOIN track_metadata m ON m.video_id = p.video_id AND m.status IN ('matched', 'manual')
        WHERE p.playlist_id = ? AND p.removed_at IS NULL AND p.unavailable_at IS NULL
        GROUP BY m.artist, m.track
        ORDER BY MIN(p.position)
        """,
        (playlist_id,),
    ).fetchall()
    return [Song(r["video_id"], r["artist"], r["track"], r["mbid"], r["source"]) for r in rows]


def lastfm_baseline(conn: sqlite3.Connection, songs: list[Song]) -> dict[str, float]:
    """Stage B's metric from the cached Last.fm ``similar_tracks``."""
    in_playlist = {norm(s.artist, s.track) for s in songs}
    covered_1 = covered_5 = 0
    for s in songs:
        key = norm(s.artist, s.track)
        n = sum(
            1
            for r in conn.execute(
                "SELECT artist, track FROM similar_tracks WHERE seed_artist = ? AND seed_track = ?",
                key,
            )
            if (k := norm(r["artist"], r["track"])) in in_playlist and k != key
        )
        covered_1 += n >= 1
        covered_5 += n >= 5
    return {"lastfm_track_ge1": covered_1 / len(songs), "lastfm_track_ge5": covered_5 / len(songs)}


def _key(item: dict[str, Any]) -> tuple[str, str] | None:
    """``norm`` key of a ListenBrainz recording, or ``None`` when it lacks a name."""
    artist, track = item.get("artist_credit_name"), item.get("recording_name")
    return norm(artist, track) if artist and track else None


def _artist_key(name: str | None) -> str | None:
    return norm(name, "")[0] if name else None


def measure(client: Client, song: Song, in_playlist: set[tuple[str, str]]) -> Row:
    row = Row(song)
    key = norm(song.artist, song.track)
    artist_mbid: str | None = None

    if song.mbid:
        found = client.get(LABS, "recording-mbid-lookup/json", recording_mbid=song.mbid) or []
        info = found[0] if found else {}
        row.stored_mbid_known = bool(info.get("recording_name"))
        if row.stored_mbid_known and _key(info) == key:
            row.recording_mbid, row.mbid_origin = song.mbid, "stored"
            artist_mbid = (info.get("artists") or [{}])[0].get("artist_mbid")

    hits = client.get(LABS, "recording-search/json", query=f"{song.artist} {song.track}") or []
    hits = hits[:SEARCH_HITS]
    agree = [_key(h) == key for h in hits]
    row.search_top1_agrees = bool(agree and agree[0])
    row.search_any_agrees = any(agree)
    if hits:
        pops = client.post(
            API, "1/popularity/recording", {"recording_mbids": [h["recording_mbid"] for h in hits]}
        )
        listens = {p["recording_mbid"]: p["total_listen_count"] or 0 for p in pops or []}
        row.hits = [
            {"correct": ok, "listens": listens.get(h["recording_mbid"], 0)}
            for h, ok in zip(hits, agree, strict=True)
        ]
    if row.recording_mbid is None and row.search_any_agrees:
        best = hits[agree.index(True)]
        row.recording_mbid, row.mbid_origin = best["recording_mbid"], "search"

    if row.recording_mbid is None:
        return row
    similar = client.get(
        LABS,
        "similar-recordings/json",
        recording_mbids=row.recording_mbid,
        algorithm=SIMILAR_RECORDINGS_ALGORITHM,
    )
    row.similar_in_playlist = len(
        {k for r in similar or [] if (k := _key(r)) in in_playlist and k != key}
    )
    if artist_mbid is None:
        found = client.get(LABS, "recording-mbid-lookup/json", recording_mbid=row.recording_mbid)
        artist_mbid = ((found or [{}])[0].get("artists") or [{}])[0].get("artist_mbid")
    if artist_mbid:
        artists = client.get(
            LABS,
            "similar-artists/json",
            artist_mbids=artist_mbid,
            algorithm=SIMILAR_ARTISTS_ALGORITHM,
        )
        playlist_artists = {artist for artist, _ in in_playlist}
        row.similar_artists_in_playlist = sum(
            1 for a in artists or [] if _artist_key(a.get("name")) in playlist_artists
        )
    return row


def best_threshold(correct: list[int], wrong: list[int]) -> dict[str, float]:
    """The listen floor maximizing (share of correct kept) - (share of wrong kept)."""
    best = (-1.0, 0, 0.0, 0.0)
    for t in sorted({0, *correct, *wrong}):
        kept_ok = sum(x >= t for x in correct) / len(correct)
        kept_bad = sum(x >= t for x in wrong) / len(wrong)
        if kept_ok - kept_bad > best[0]:
            best = (kept_ok - kept_bad, t, kept_ok, kept_bad)
    return {"floor": best[1], "correct_kept": best[2], "wrong_kept": best[3]}


def summarize(rows: list[Row], baseline: dict[str, float]) -> dict[str, Any]:
    n = len(rows)

    def share(count: int) -> float:
        return round(count / n, 3)

    identified = sum(r.recording_mbid is not None for r in rows)
    with_mbid = [r for r in rows if r.song.mbid]
    correct = [h["listens"] for r in rows for h in r.hits if h["correct"]]
    wrong = [h["listens"] for r in rows for h in r.hits if not h["correct"]]
    track_ge1 = sum((r.similar_in_playlist or 0) >= 1 for r in rows)
    out: dict[str, Any] = {
        "songs": n,
        "identified": share(identified),
        "identified_via_stored_mbid": share(sum(r.mbid_origin == "stored" for r in rows)),
        "identified_via_search": share(sum(r.mbid_origin == "search" for r in rows)),
        "search_top1_agrees": share(sum(r.search_top1_agrees for r in rows)),
        "stored_mbid_rows": len(with_mbid),
        "stored_mbid_known_to_listenbrainz": share(sum(r.stored_mbid_known for r in with_mbid))
        if with_mbid
        else None,
        "track_ge1": share(track_ge1),
        "track_ge5": share(sum((r.similar_in_playlist or 0) >= 5 for r in rows)),
        "artist_ge1": share(sum((r.similar_artists_in_playlist or 0) >= 1 for r in rows)),
        **{k: round(v, 3) for k, v in baseline.items()},
    }
    if len(correct) >= 2 and len(wrong) >= 2:
        out["listens_correct_median"] = statistics.median(correct)
        out["listens_wrong_median"] = statistics.median(wrong)
        out["floor"] = best_threshold(correct, wrong)
    out["gate_passed"] = (
        track_ge1 / n >= GATE_TRACK_COVERAGE and identified / n >= GATE_IDENTIFICATION
    )
    return out


def require_ignored(path: Path) -> None:
    probe = path / "x"
    if subprocess.run(["git", "check-ignore", "-q", str(probe)], check=False).returncode != 0:
        sys.exit(f"refusing to write per-song output: {path} is not git-ignored")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--playlist", required=True)
    ap.add_argument("--contact", required=True, help="email or URL for the User-Agent (required)")
    ap.add_argument("--limit", type=int, help="measure only the first N songs")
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
    baseline = lastfm_baseline(conn, songs)
    todo = songs[: args.limit] if args.limit else songs

    client = Client(args.contact)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = args.out_dir / f"{stamp}.jsonl"
    rows: list[Row] = []
    with path.open("w") as fh:
        for i, song in enumerate(todo, 1):
            row = measure(client, song, in_playlist)
            rows.append(row)
            fh.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")
            fh.flush()
            if i % 25 == 0:
                print(f"{i}/{len(todo)} songs, {client.calls} calls", file=sys.stderr)
    summary = summarize(rows, baseline)
    (args.out_dir / f"{stamp}.summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
