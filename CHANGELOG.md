# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- `byp import-watch-later` (with or without `--api`) no longer reports Watch Later
  as empty when yt-dlp fails: if it fails and returns no videos, the command exits
  1 and shows yt-dlp's exit code and error. Before, it exited 0, except that
  `--api` already exited 1 for cookie and "Unable to extract" errors. If yt-dlp
  succeeds but returns no videos, the command says Watch Later is empty or
  couldn't be read

### Changed
- `byp import-watch-later --api` and `byp import-wl-to-yt` still skip a video on
  an API or network failure; any other error (such as a database error) now stops
  the run instead of being reported as a skipped video
- Python 3.14 or later is required (was 3.13). After upgrading, run `uv sync`
  again (`uv sync --extra serve` where `byp serve` runs)
- Song similarity now comes from ListenBrainz and MusicBrainz instead of Last.fm,
  whose read API became Pro-only on 2026-12-01. `byp match`, `byp similar`,
  `byp discover`, `byp play`, `byp warm` and `byp serve` need `BYP_CONTACT` (a
  contact address for the ListenBrainz User-Agent) instead of
  `BYP_LASTFM_API_KEY`. Songs are keyed by MusicBrainz ids; `byp match` fills
  them in for songs matched before. Results are cached for 30 days, an empty
  answer for 3. Coverage is lower than Last.fm's was (see `docs/ROADMAP.md`).
  A ListenBrainz outage makes `match` and `warm` log a warning and exit 0
- Removed the Last.fm client and `BYP_LASTFM_API_KEY`. The old Last.fm cache
  tables and `lastfm_url`/`mbid` columns stay in the database, unread
- Run `byp match --resolve` once after upgrading, before `byp serve` or
  `byp warm` need the new ids

### Added
- `byp match --resolve` fills a ListenBrainz/MusicBrainz identity
  (`recording_mbid`, `artist_mbid`, `listens`, `resolved_at` on `track_metadata`)
  for already-matched songs by their stored names, never touching the names,
  status or source. Needs `BYP_CONTACT` (a contact for the ListenBrainz
  User-Agent); `--retry` also asks again for songs looked up without a result
- `byp stats [PLAYLIST]`: facts about a playlist's live videos (size, top
  channels, durations, age, views, added per month), with watched counts when
  the watch history is imported. Defaults to `BYP_TARGET_PLAYLIST`
- `byp import-history`: stores the account's YouTube watch history
  (`watch_history` table) via yt-dlp and browser cookies, or from a saved
  `--dump-json` file on a machine without a browser. No API quota
- Song similarity via Last.fm: `byp match` maps playlist videos to a canonical
  (artist, track) (`track_metadata` table, with `--set` manual overrides),
  `byp similar` lists playlist songs similar to a seed song, and `byp discover`
  lists similar songs outside the playlist, found on YouTube with yt-dlp (zero
  API quota). When Last.fm has no track-level similarity for a song, both
  fill in from artist similarity (`via artist`). Last.fm results are cached for
  30 days. Needs `BYP_LASTFM_API_KEY`;
  `BYP_SONGS_PLAYLIST` sets the default playlist
- `docs/ROADMAP.md`, including the planned audio-embedding similarity pipeline
- `byp play`: a single YouTube watch link (no API quota) that plays a seed song
  followed by similar playlist songs, optionally mixed with `--new N` songs from
  `discover`, or (`--artist`) the playlist's songs by an artist. `--limit`
  (default 25, max 50), `--shuffle`, `--open`
- `systemd/byp-sync.{service,timer}`: daily `byp sync` + `byp match` of the songs
  playlist, reading a plain `byp.env` (systemd can't parse `.lastfm.env`'s
  `export` lines)
- `PRIVACY.md`, linked from the OAuth consent screen
- `byp serve`: the `play` queues as a phone-sized web page (search, tap a song or
  artist, one Play button). FastAPI + uvicorn in a new optional `serve` extra;
  `systemd/byp-serve.service` runs it on an always-on host
- `byp serve` search matches words in any order, ignores case, accents and
  punctuation, takes prefixes and typos, and ranks the best match first
  (stdlib `difflib`, no new dependency)
- The seed text of `similar`, `discover` and `play` uses the same forgiving
  search; the best match wins, and only a tie between different songs is ambiguous
- `discover --new-artists` and `play --new-artists` skip songs by artists the
  playlist already has (the seed's own included), for songs *and* names you
  don't know yet; `byp serve` has it as an "only new artists" checkbox

- `byp warm`: builds every song's page queue ahead of time (with and without
  "only new artists"), so the page's first tap on a song reads cached results.
  One paced search at a time; a run stops after `--max-minutes` (60) or 10
  failed searches in a row, and the next run continues. `systemd/byp-warm.service`
  runs it after each successful daily sync (`OnSuccess=`)

### Changed
- The daily `byp-sync` timer also syncs the Watch Later (Import) playlist
  (`BYP_TARGET_PLAYLIST` in `byp.env`) and then runs `byp clean` on it. The
  `byp-import-wl` timer is retired: its backlog is done
- `byp sync` records why a video is gone (`unavailable_reason`: `private`,
  `deleted` or `unknown`), and `byp clean` marks the rows of entries it deletes
  (`cleaned_at`) instead of leaving them indistinguishable from your removals
- `byp serve` mixes 5 new songs (from `discover`) into a song's queue by
  default, so discovering doesn't need opting into; set "+ new" to 0 to turn it
  off. `byp play --new` still defaults to 0
- `discover` (and so `play --new` and the page's new songs) runs its yt-dlp
  searches up to 5 at a time, never more than a one-by-one run would make; a
  song's first tap on the page went from ~12 s to ~2–8 s
- When `discover` falls back to artist similarity (Last.fm has no similar
  tracks for the seed), it takes up to 3 top tracks from the seed's own artist
  before one each from similar artists, instead of just 1
- A song with few related songs in the playlist gets new songs filling the gap,
  up to 10 instead of the 5 asked for, so its queue isn't just the seed
  (`play.FILL_NEW_MAX`; "+ new" at 0 still means none). `byp warm` searches as
  many for those songs

### Fixed
- A ListenBrainz request that needs a token (HTTP 401, required for some
  requests since 2026-12) no longer stops `byp warm` or the page: that song or
  artist is skipped, served from a stale cache if one exists, and never cached
  as empty. An optional `BYP_LISTENBRAINZ_TOKEN` is sent as
  `Authorization: Token …`; a token ListenBrainz rejects is a config error.
- While Last.fm refuses reads (error 33), `similar`, `discover`, `play`, `warm`
  and the page keep serving the cached similarity data however old, instead of
  failing once the 30-day cache expires. The cache's timestamp is left alone, so
  a working source refreshes it
- Last.fm answers every read call with error 33 ("Pro Required") since
  2026-12-01. `byp match` and `byp warm` now log a warning and exit 0 instead of
  failing `byp-sync.service` every night, and Last.fm's own message is kept in
  every error (it was dropped, hiding the cause)
- A failed yt-dlp search (error exit or timeout, e.g. YouTube throttling) is no
  longer cached as "not on YouTube" forever; it's skipped and retried later
- `sync` no longer overwrites a video's stored title, channel and metadata with
  YouTube's "Deleted video" / "Private video" placeholder once it becomes
  unavailable; such rows are now flagged with a new `unavailable_at` column
- `import-wl-to-yt` no longer records a "playlist not found" rejection as a
  permanent per-video failure; it stops the run instead, since the error is about
  the target playlist and the video may be fine
- `import-wl-to-yt`'s summary now counts only Watch Later videos as "already"
  imported (it used to include anything else in the target playlist) and reports
  how many are permanently failed
- `import-wl-to-yt` no longer records YouTube's "playlist contains maximum
  number of items" rejection as a permanent per-video failure; it stops the run
  instead, so those videos are retried once the playlist has room
- `import-wl-to-yt` now records a video as permanently failed (`import_failures`
  table) instead of retrying it against the API forever once YouTube rejects it
  outright (dead/private/region-locked)
- Auth: a project needing interactive OAuth re-consent (e.g. after the 7-day
  Testing-app token expiry) is skipped instead of crashing the whole run when
  no browser is available, such as under the systemd timer

### Added
- `byp clean` — delete duplicate copies of the same video (keeping the
  earliest-added one) and deleted/private videos from a playlist, within the
  daily quota (resumes across days); the daily timer runs it before
  `import-wl-to-yt`
- `byp sync` — mirror a YouTube playlist into local SQLite (`playlistItems.list`
  + `videos.list`), with left-join video enrichment and soft-deletion of items
  that disappear between syncs
- `byp query` — run arbitrary DuckDB SQL over the local mirror, `--format
  table|csv|json`
- `byp order-from-query` — store a target playlist order from a SQL result,
  validated as a permutation of the synced items
- `byp reorder` — apply the target order via `playlistItems.update`, bounded by a
  daily quota budget (`--budget`, `--status`, `--dry-run`); LIS-based planner
  keeps moves to a minimum and the run resumes across days
- `byp import-watch-later` — read YouTube Watch Later via yt-dlp (blocked from the
  Data API) into the local DB (`--local`, zero quota) or into a real YouTube
  playlist (`--api`, 50 units per insert; resumable across runs)
- `byp import-wl-to-yt` — daily incremental job that imports remaining Watch Later
  videos into a target playlist, respecting the daily quota, idempotently
- systemd timer/service for automated daily Watch Later import at the PT quota reset
- OAuth 2.0 installed-app flow with automatic re-consent on refresh-token expiry
- Quota accounting table, measured against the midnight-Pacific reset
- Initial project structure with src layout
- GitHub Actions CI (lint, typecheck, security, tests with coverage)
- Pre-commit hooks (ruff, pyupgrade)
- Dependabot for automated dependency updates
- pyright type checking (strict on `src/`, standard on tests)
- pip-audit for vulnerability scanning

## [0.1.0] - 2026-08-28

### Added
- Project bootstrap with dev-standards baseline
- Basic CLI entry point
- Initial test suite
