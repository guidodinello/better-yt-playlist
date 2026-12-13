"""CLI entry point.

    byp sync <playlist>          mirror a playlist into ./playlist.db
    byp query "<SQL>"            run DuckDB SQL over the mirror
    byp order-from-query "<SQL>" store a target order (SQL returns playlist_item_id)
    byp reorder [--budget N]     push the target order to YouTube, a bit at a time
    byp reorder --status         show how many moves and days remain
    byp clean [--playlist ID]    delete duplicate and unavailable entries, a bit at a time
    byp import-history           store the account's watch history (yt-dlp, no quota)
    byp stats [PLAYLIST]         facts about a playlist: channels, durations, age, views
    byp match                    map songs to a canonical (artist, track)
    byp similar "<song>"         songs in the playlist similar to one of them
    byp discover "<song>"        similar songs not in the playlist, with YouTube links
    byp warm                     look up every song's new songs ahead of time (daily timer)
    byp play "<song>"            a watch link: the song, then similar ones (no quota)
    byp play --artist "<name>"   a watch link of the playlist's songs by an artist
    byp serve [--host H]         the same as a web page, for a phone (serve extra)

Paths are overridable with BYP_DB, BYP_CLIENT_SECRET, BYP_TOKEN. The song
commands use BYP_SONGS_PLAYLIST (default playlist) and BYP_CONTACT (a contact address
for the ListenBrainz User-Agent).
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__

if TYPE_CHECKING:
    import sqlite3

    from .listenbrainz import MusicApi
    from .similar import Seed

logger = logging.getLogger("byp")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(prog="byp", description="Better YT Playlist")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Mirror a YouTube playlist into local SQLite")
    p_sync.add_argument("playlist", help="Playlist id or any URL containing list=")

    p_query = sub.add_parser("query", help="Run DuckDB SQL against the local mirror")
    p_query.add_argument("sql")
    p_query.add_argument("--format", choices=("table", "csv", "json"), default="table", dest="fmt")

    p_order = sub.add_parser(
        "order-from-query",
        help="Store a target order; SQL must return playlist_item_id in desired order",
    )
    p_order.add_argument("sql")

    p_import = sub.add_parser(
        "import-watch-later",
        help="Import Watch Later via yt-dlp (local DB or YouTube API)",
    )
    p_import.add_argument(
        "--browser",
        default="chrome",
        choices=["chrome", "brave", "edge", "firefox"],
        help="Browser to read YouTube cookies from (default: chrome)",
    )
    p_import.add_argument("--name", default="Watch Later (Import)", help="New playlist name")
    p_import.add_argument(
        "--budget",
        type=int,
        default=10000,
        help="Max quota units to spend today (default 10000)",
    )
    p_import.add_argument(
        "--dry-run", action="store_true", help="Show what would happen, do nothing"
    )
    p_import.add_argument(
        "--api",
        action="store_true",
        help="Create a real playlist on YouTube via the API (default: local-only, zero quota)",
    )

    p_reorder = sub.add_parser("reorder", help="Push the stored target order to YouTube")
    p_reorder.add_argument(
        "--budget",
        type=int,
        default=9500,
        help="Max quota units to spend today (default 9500; daily cap is 10000)",
    )
    p_reorder.add_argument("--status", action="store_true", help="Show progress, do nothing")
    p_reorder.add_argument("--dry-run", action="store_true", help="List moves, do not apply")

    p_wl = sub.add_parser(
        "import-wl-to-yt",
        help="Import remaining Watch Later videos into a target YouTube playlist (daily timer)",
    )
    p_wl.add_argument(
        "--target-playlist",
        default=os.environ.get("BYP_TARGET_PLAYLIST"),
        help="Playlist id to import into (default: $BYP_TARGET_PLAYLIST)",
    )

    p_history = sub.add_parser(
        "import-history",
        help="Store the account's YouTube watch history via yt-dlp (no quota)",
    )
    source = p_history.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--browser",
        choices=["chrome", "brave", "edge", "firefox"],
        help="Browser to read YouTube cookies from",
    )
    source.add_argument(
        "--file",
        type=Path,
        help="yt-dlp --dump-json output of :ythistory, saved on a machine with a browser",
    )

    p_stats = sub.add_parser(
        "stats", help="Facts about a mirrored playlist: channels, durations, age, views"
    )
    p_stats.add_argument(
        "playlist",
        nargs="?",
        default=os.environ.get("BYP_TARGET_PLAYLIST"),
        help="Playlist id or URL (default: $BYP_TARGET_PLAYLIST)",
    )

    p_clean = sub.add_parser(
        "clean",
        help="Delete duplicate and deleted/private entries from a playlist (daily timer)",
    )
    p_clean.add_argument(
        "--playlist",
        default=os.environ.get("BYP_TARGET_PLAYLIST"),
        help="Playlist id to clean (default: $BYP_TARGET_PLAYLIST)",
    )

    songs_default = os.environ.get("BYP_SONGS_PLAYLIST")
    p_match = sub.add_parser(
        "match", help="Map playlist songs to a canonical (artist, track) on ListenBrainz"
    )
    p_match.add_argument("--playlist", default=songs_default, help="(default: $BYP_SONGS_PLAYLIST)")
    p_match.add_argument(
        "--retry", action="store_true", help="Also retry songs previously not found"
    )
    p_match.add_argument(
        "--resolve",
        action="store_true",
        help="Fill the ListenBrainz identity of already-matched songs (needs BYP_CONTACT); "
        "with --retry, also those looked up without a result",
    )
    p_match.add_argument(
        "--set",
        nargs=3,
        metavar=("VIDEO_ID", "ARTIST", "TRACK"),
        help="Pin one video's artist/track by hand (never overwritten by match)",
    )
    for name, help_text in (
        ("similar", "Songs in the playlist similar to a seed song (ListenBrainz)"),
        ("discover", "Similar songs NOT in the playlist, found on YouTube (ListenBrainz + yt-dlp)"),
    ):
        p_rec = sub.add_parser(name, help=help_text)
        p_rec.add_argument("seed", help="Video id, or text in the song's title/artist/track")
        p_rec.add_argument(
            "--playlist", default=songs_default, help="(default: $BYP_SONGS_PLAYLIST)"
        )
        p_rec.add_argument("--limit", type=int, default=10)
        p_rec.add_argument("--format", choices=("table", "json"), default="table", dest="fmt")
        if name == "discover":
            p_rec.add_argument(
                "--new-artists",
                action="store_true",
                help="Skip songs by artists the playlist already has",
            )

    p_play = sub.add_parser(
        "play", help="A YouTube watch link: a song then similar ones, or an artist's songs"
    )
    p_play.add_argument(
        "seed", nargs="?", help="Video id, or text in the song's title/artist/track"
    )
    p_play.add_argument("--artist", help="Play the playlist's songs by this artist instead")
    p_play.add_argument("--playlist", default=songs_default, help="(default: $BYP_SONGS_PLAYLIST)")
    p_play.add_argument(
        "--limit", type=int, default=25, help="Queue length, seed included (YouTube caps it at 50)"
    )
    p_play.add_argument(
        "--new", type=int, default=0, metavar="N", help="Mix in N similar songs not in the playlist"
    )
    p_play.add_argument(
        "--new-artists",
        action="store_true",
        help="The --new songs are only by artists the playlist doesn't have",
    )
    p_play.add_argument("--shuffle", action="store_true", help="Shuffle all but the seed")
    p_play.add_argument("--open", action="store_true", help="Open the link in the browser")

    p_warm = sub.add_parser(
        "warm", help="Look up every song's new songs ahead of time, so the page is fast"
    )
    p_warm.add_argument("--playlist", default=songs_default, help="(default: $BYP_SONGS_PLAYLIST)")
    p_warm.add_argument(
        "--max-minutes",
        type=float,
        default=60,
        help="Stop after this long; the next run continues (default: 60)",
    )

    p_serve = sub.add_parser(
        "serve", help="A web page for play, made for a phone (needs the serve extra)"
    )
    p_serve.add_argument("--playlist", default=songs_default, help="(default: $BYP_SONGS_PLAYLIST)")
    p_serve.add_argument(
        "--host", default="127.0.0.1", help="Address to listen on (default: 127.0.0.1)"
    )
    p_serve.add_argument("--port", type=int, default=8765, help="(default: 8765)")

    args = parser.parse_args()

    if args.command == "play":
        if not args.playlist:
            raise SystemExit("no playlist — pass --playlist or set BYP_SONGS_PLAYLIST")
        if (args.seed is None) == (args.artist is None):
            raise SystemExit("pass either a seed song or --artist")
        if args.artist and args.new:
            raise SystemExit("--new needs a seed song")
        if args.new_artists and not args.new:
            raise SystemExit("--new-artists needs --new N")
        if args.limit < 1 or args.new < 0:
            raise SystemExit("--limit must be at least 1 and --new can't be negative")
        from .listenbrainz import ListenBrainzError

        try:
            _run_play(args)
        except ListenBrainzError as exc:
            raise SystemExit(f"ListenBrainz: {exc}") from exc
        return 0

    if args.command == "serve":
        if not args.playlist:
            raise SystemExit("no playlist — pass --playlist or set BYP_SONGS_PLAYLIST")
        _run_serve(args)
        return 0

    if args.command == "warm":
        if not args.playlist:
            raise SystemExit("no playlist — pass --playlist or set BYP_SONGS_PLAYLIST")
        if args.max_minutes <= 0:
            raise SystemExit("--max-minutes must be positive")
        from .listenbrainz import ListenBrainzError, ListenBrainzUnavailable

        try:
            _run_warm(args)
        except ListenBrainzUnavailable as exc:
            # Nightly unit: an outage ListenBrainz imposes isn't a failure of this run.
            logger.warning("ListenBrainz unavailable, skipping warm: %s", exc)
        except ListenBrainzError as exc:
            raise SystemExit(f"ListenBrainz: {exc}") from exc
        return 0

    if args.command == "match" and args.resolve:
        from .listenbrainz import ListenBrainzError

        try:
            _run_resolve(args)
        except ListenBrainzError as exc:
            raise SystemExit(f"ListenBrainz: {exc}") from exc
        return 0

    if args.command in ("match", "similar", "discover"):
        if not args.playlist:
            raise SystemExit("no playlist — pass --playlist or set BYP_SONGS_PLAYLIST")
        from .listenbrainz import ListenBrainzError, ListenBrainzUnavailable

        try:
            _run_song_command(args)
        except ListenBrainzUnavailable as exc:
            if args.command != "match":
                raise SystemExit(f"ListenBrainz: {exc}") from exc
            # Nightly unit: keep the sync going; rows already stored are kept.
            logger.warning("ListenBrainz unavailable, skipping match: %s", exc)
        except ListenBrainzError as exc:
            raise SystemExit(f"ListenBrainz: {exc}") from exc
        return 0

    if args.command == "sync":
        from .sync import sync

        stats = sync(args.playlist)
        logger.info(
            "synced %(items)d items (%(videos_resolved)d videos resolved, "
            "%(dead_entries)d dead entries, %(newly_removed)d newly removed) "
            "— %(quota_spent)d quota units",
            stats,
        )
    elif args.command == "query":
        from .query import run_query

        run_query(args.sql, args.fmt)
    elif args.command == "order-from-query":
        from .query import fetch_column
        from .service import save_target_order

        save_target_order(fetch_column(args.sql))
    elif args.command == "import-watch-later":
        if args.api:
            from .import_watch_later import import_watch_later

            stats = import_watch_later(
                browser=args.browser,
                name=args.name,
                budget=args.budget,
                dry_run=args.dry_run,
            )
            if stats["imported"]:
                logger.info(
                    "imported %(imported)d of %(videos)d videos — %(quota_spent)d quota units",
                    stats,
                )
        else:
            from .import_watch_later import import_watch_later_local

            stats = import_watch_later_local(
                browser=args.browser,
                dry_run=args.dry_run,
            )
            if stats["inserted"]:
                logger.info(
                    "inserted %(inserted)d of %(videos)d videos into local DB — 0 quota units",
                    stats,
                )
    elif args.command == "reorder":
        from .service import reorder_status, run_reorder

        if args.status:
            reorder_status()
        else:
            run_reorder(budget=args.budget, dry_run=args.dry_run)
    elif args.command == "import-wl-to-yt":
        if not args.target_playlist:
            raise SystemExit(
                "no target playlist — pass --target-playlist or set BYP_TARGET_PLAYLIST"
            )
        from .import_wl_to_yt import import_remaining

        stats = import_remaining(args.target_playlist)
        logger.info(
            "imported %(imported)d (already %(already)d, skipped %(skipped)d) of %(total)d "
            "Watch Later videos; %(failed)d permanently failed",
            stats,
        )
    elif args.command == "import-history":
        from .history import import_history

        stats = import_history(browser=args.browser, file=args.file)
        logger.info("watch history: %(videos)d videos read, %(new)d new, %(total)d stored", stats)
    elif args.command == "stats":
        if not args.playlist:
            raise SystemExit("no playlist — pass one or set BYP_TARGET_PLAYLIST")
        from .stats import stats
        from .youtube import parse_playlist_id

        print(stats(parse_playlist_id(args.playlist)))
    elif args.command == "clean":
        if not args.playlist:
            raise SystemExit("no playlist — pass --playlist or set BYP_TARGET_PLAYLIST")
        from .clean import clean

        clean(args.playlist)

    return 0


def _run_serve(args: argparse.Namespace) -> None:
    import shutil

    from .db import connect, db_path
    from .listenbrainz import ListenBrainzClient
    from .similar import YtDlpResolver

    try:
        from .serve import create_app, run
    except ImportError as exc:
        raise SystemExit("byp serve needs the serve extra: uv sync --extra serve") from exc
    # connect() would silently create an empty database and serve no songs.
    if not db_path().is_file():
        raise SystemExit(f"no database at {db_path().resolve()} — run byp sync first")
    ListenBrainzClient.from_env()  # fail now, not on the first tap, when BYP_CONTACT is missing
    resolver = YtDlpResolver() if shutil.which("yt-dlp") else None
    if resolver is None:
        logger.info("yt-dlp not found: the page won't offer new songs")
    app = create_app(
        args.playlist, connect=connect, music=ListenBrainzClient.from_env, resolver=resolver
    )
    run(app, host=args.host, port=args.port)


def _run_warm(args: argparse.Namespace) -> None:
    import shutil

    from .db import connect
    from .listenbrainz import ListenBrainzClient
    from .similar import YtDlpResolver
    from .warm import warm

    if shutil.which("yt-dlp") is None:
        raise SystemExit("yt-dlp not found. Install it: uv tool install yt-dlp")
    stats = warm(
        connect(),
        args.playlist,
        api=ListenBrainzClient.from_env(),
        resolver=YtDlpResolver(),
        max_minutes=args.max_minutes,
    )
    logger.info(
        "warmed %d of %d (%d songs, then only new artists): %d searches, %d failed",
        stats.warmed,
        2 * stats.songs,
        stats.songs,
        stats.searches,
        stats.failed,
    )
    if stats.stopped:
        logger.info("stopped early: %s — the next run continues", stats.stopped)


def _run_resolve(args: argparse.Namespace) -> None:
    from .db import connect
    from .listenbrainz import ListenBrainzClient
    from .match import resolve_missing

    stats = resolve_missing(connect(), ListenBrainzClient.from_env(), retry=args.retry)
    logger.info(
        "resolved %d, not found %d, rejected %d (rerun to retry those)",
        stats.resolved,
        stats.not_found,
        stats.failed,
    )


def _run_song_command(args: argparse.Namespace) -> None:
    from .db import connect

    conn = connect()
    if args.command == "match":
        from .match import match_playlist, set_manual

        if args.set:
            set_manual(conn, *args.set)
            logger.info("pinned %s as %s — %s", *args.set)
            return
        from .listenbrainz import ListenBrainzClient
        from .match import resolve_missing

        api = ListenBrainzClient.from_env()
        stats = match_playlist(args.playlist, retry=args.retry, conn=conn, api=api)
        logger.info(
            "matched %d, not found %d, rejected %d", stats.matched, stats.not_found, stats.failed
        )
        # Rows matched before the move to ListenBrainz get their MBIDs here (the first run
        # does them all); an outage stops this and the next run continues.
        resolved = resolve_missing(conn, api, retry=args.retry)
        logger.info("resolved %d, not found %d", resolved.resolved, resolved.not_found)
        for line in stats.unmatched_titles:
            logger.info("  not found: %s", line)
        if stats.unmatched_titles:
            logger.info('fix one with: byp match --set VIDEO_ID "Artist" "Track"')
        return

    import json
    import sys
    from dataclasses import asdict

    from .listenbrainz import ListenBrainzClient
    from .query import format_table
    from .similar import YtDlpResolver, discover, similar

    api = ListenBrainzClient.from_env()
    seed = _resolve_seed_or_exit(conn, args.playlist, args.seed, api)

    if args.command == "similar":
        recs = similar(conn, args.playlist, seed, api=api, limit=args.limit)
    else:
        recs = discover(
            conn,
            args.playlist,
            seed,
            api=api,
            resolver=YtDlpResolver(),
            limit=args.limit,
            new_artists=args.new_artists,
        )

    if args.fmt == "json":
        payload = {"seed": asdict(seed), "results": [asdict(r) for r in recs]}
        json.dump(payload, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
        return
    print(f"Seed: {seed.artist} — {seed.track}\n")
    rows = [
        (
            f"{r.match:.2f}",
            r.basis,
            r.artist,
            r.track,
            f"https://youtu.be/{r.video_id}" if r.video_id else "",
        )
        for r in recs
    ]
    sys.stdout.write(format_table(["match", "via", "artist", "track", "youtube"], rows))
    if not recs:
        print("(nothing found)")
    if any(r.basis == "artist" for r in recs):
        print("\nvia artist: ListenBrainz has no track-level data here; picked by similar artists")
    print("\nSimilarity data: ListenBrainz / MusicBrainz")


def _resolve_seed_or_exit(
    conn: sqlite3.Connection, playlist_id: str, query: str, api: MusicApi
) -> Seed:
    from .similar import AmbiguousSeed, SeedError, resolve_seed

    try:
        return resolve_seed(conn, playlist_id, query, api=api)
    except AmbiguousSeed as exc:
        lines = "\n".join(f"  {vid}  {title}" for vid, title in exc.candidates[:20])
        raise SystemExit(f"{exc} — be more specific, or pass a video id:\n{lines}") from exc
    except SeedError as exc:
        raise SystemExit(str(exc)) from exc


def _run_play(args: argparse.Namespace) -> None:
    import sys
    import webbrowser

    from .db import connect
    from .play import WATCH_VIDEOS_MAX, artist_queue, seed_queue, watch_url
    from .query import format_table

    conn = connect()
    if args.limit > WATCH_VIDEOS_MAX:
        logger.info("YouTube plays at most %d videos per link; capping --limit", WATCH_VIDEOS_MAX)

    if args.artist:
        queue = artist_queue(
            conn, args.playlist, args.artist, limit=args.limit, shuffle=args.shuffle
        )
        if not queue:
            raise SystemExit(f"no matched songs by {args.artist!r} in the playlist — run byp match")
    else:
        from .listenbrainz import ListenBrainzClient
        from .similar import YtDlpResolver

        api = ListenBrainzClient.from_env()
        seed = _resolve_seed_or_exit(conn, args.playlist, args.seed, api)
        queue = seed_queue(
            conn,
            args.playlist,
            seed,
            api=api,
            limit=args.limit,
            new=args.new,
            new_artists=args.new_artists,
            resolver=YtDlpResolver() if args.new else None,
            shuffle=args.shuffle,
        )
    rows = [
        (str(i), e.reason, e.artist, e.track, f"https://youtu.be/{e.video_id}")
        for i, e in enumerate(queue, 1)
    ]
    sys.stdout.write(format_table(["#", "via", "artist", "track", "youtube"], rows))
    url = watch_url([e.video_id for e in queue])
    print(f"\nPlay ({len(queue)} songs): {url}")
    if args.open:
        webbrowser.open(url)


if __name__ == "__main__":
    raise SystemExit(main())
