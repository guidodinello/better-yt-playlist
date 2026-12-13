# better-yt-playlist

Manage a large YouTube playlist the way its web UI won't let you: mirror it
into local SQLite, slice it with arbitrary SQL, and push a custom order back to
YouTube a little at a time.

## Why

The YouTube playlist UI only sorts by date-added or title. It can't answer
"everything from channel X", "everything with 'Y' in the title", or "put these
in *this* order". The Data API can do all of it — reads are almost free
(1 quota unit per 50 items), writes are expensive (50 units per move, against a
10,000/day budget), so ordering is done gradually over several days.

## Setup

1. In the [Google Cloud console](https://console.cloud.google.com/): create a
   project, enable **YouTube Data API v3**, configure an OAuth consent screen
   (External), and create an **OAuth Client ID** of type **Desktop app**.
2. Download the client JSON to `./client_secret.json` (git-ignored).
3. `uv sync --dev`

The first command that touches the API opens a browser for consent and writes
`./token.json`. A refresh token from a "Testing" consent screen expires after
7 days; when that happens the tool just re-runs consent — reorder progress is
stored in the database, not the token, so nothing is lost.

Paths are overridable: `BYP_DB`, `BYP_CLIENT_SECRET`, `BYP_TOKEN`.

## Usage

```bash
# 1. Mirror a playlist (accepts a bare id or any URL with list=)
byp sync "https://www.youtube.com/playlist?list=PLxxxxxxxx"

# 2. Import Watch Later (blocked from the YouTube API — reads via yt-dlp)
byp import-watch-later --browser firefox          # local DB, zero quota
byp import-watch-later --browser firefox --api    # create real YouTube playlist

# 3. Query it — full DuckDB SQL over the `playlist_items` table
byp query "SELECT title, channel_title, duration_s
           FROM playlist_items
           WHERE channel_title = 'Some Channel' AND removed_at IS NULL
           ORDER BY added_at"
byp query "SELECT count(*) FROM playlist_items WHERE title ILIKE '%live%'" --format csv

# 4. Define a target order — SQL returning playlist_item_id, in the order you want
byp order-from-query "SELECT playlist_item_id FROM playlist_items
                      WHERE removed_at IS NULL ORDER BY channel_title, title"

# 5. Apply it, respecting the daily quota (re-run daily until done)
byp reorder --status        # how many moves / days remain
byp reorder --dry-run       # list the moves without spending quota
byp reorder                 # apply up to --budget units today (default 9500)
```

### Songs: similar and discover (ListenBrainz)

For a music playlist, `byp` can find songs *like* one you already have, using
[ListenBrainz](https://listenbrainz.org) and [MusicBrainz](https://musicbrainz.org)
data. No account or API key is needed, only a contact address for the
User-Agent the ListenBrainz API asks every client to send; none of this spends
YouTube API quota.

Since December 2026 ListenBrainz answers some API requests with HTTP 401 unless
they carry a user token ("bad actors and AI scrapers"). Without
`BYP_LISTENBRAINZ_TOKEN` such a request is skipped: that song or artist gets no
suggestions, and it is asked again next time. A free ListenBrainz account's
token (on its settings page) fills them in.

```bash
export BYP_CONTACT=you@example.com        # required: your contact, sent in the User-Agent
export BYP_LISTENBRAINZ_TOKEN=...         # optional: some ListenBrainz requests need it (below)
export BYP_SONGS_PLAYLIST=PLxxxxxxxx     # default --playlist for the commands below

byp sync "$BYP_SONGS_PLAYLIST"           # mirror it first
byp match                                # map each video to a MusicBrainz (artist, track)
byp match --resolve                      # only fill the MusicBrainz ids of already-matched songs
byp match --retry                        # also retry ones not found last time
byp match --set VIDEO_ID "Artist" "Track"   # fix one by hand; never overwritten

byp similar "loser tame impala"          # songs in the playlist similar to that one
byp discover "loser tame impala"         # similar songs NOT in it, with YouTube links
byp discover vIdEoId --limit 5 --format json
byp discover "loser" --new-artists       # only by artists the playlist doesn't have
```

The seed is a video id or text from the song's title/artist/track, matched
forgivingly (any word order, no accents needed, typos and prefixes OK); the
best match wins, and only a tie between different songs gets you the list to
pick from. Many less-known songs
have no track-level similarity; then (and whenever track-level
results come up short) both commands fill in from **similar artists** —
marked `via artist` in the output. That fallback is unreliable for artist
names shared by several acts. `discover` finds each
recommendation on YouTube with a yt-dlp search (no quota). Similarity results
are cached for 30 days (an empty answer for 3) and YouTube lookups indefinitely, so repeat runs are
instant.

#### A page for the phone: `byp serve`

The same queues as a small web page: search the playlist, tap a song (or its
artist), tap **Play**. Search is forgiving: words in any order, case,
accents and punctuation ignored, prefixes (`sick` → SICKO MODE) and typos
(`goosbumps`) found, best match first. Shuffle and length are options on the
page. With yt-dlp installed, a song's queue mixes in 5 new songs by default (set
"+ new" to 0 for none) — up to 10 when the playlist has few songs related to
it — and "only new artists" keeps those to artists the playlist doesn't have. The first tap on a song is slower: each new song is a
yt-dlp search, cached after that. Server-rendered HTML, no login, no quota. It needs the
`serve` extra:

```bash
uv sync --extra serve                    # a plain `uv sync` removes it again
byp serve                                # http://127.0.0.1:8765
byp serve --host 0.0.0.0                 # reachable from other devices
```

There's no authentication: it's read-only apart from matching a seed song to
ListenBrainz, but anyone who can reach the port can use it. Keep it on a private
network. Ours runs on a Raspberry Pi and the phone reaches it over
[Tailscale](https://tailscale.com) (`systemd/byp-serve.service`, port 8765; it
reads the same `byp.env` as the daily timer below):

```bash
uv tool install yt-dlp                   # for new songs; `uv tool upgrade yt-dlp` when YouTube breaks it
ln -s "$PWD"/systemd/byp-serve.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now byp-serve.service
```

#### Keeping it current (daily timer)

`systemd/byp-sync.{service,timer}` run `byp sync` then `byp match` daily at
03:00 Montevideo, so new songs are mirrored and mapped to MusicBrainz without
running anything by hand. The same run then syncs the Watch Later (Import)
playlist (`BYP_TARGET_PLAYLIST`) and runs `byp clean` on it (~400 units
together); a failure there doesn't stop the songs steps. Matching only looks at songs not tried before. The
service reads a plain `KEY=value` file, `byp.env` (gitignored): systemd doesn't
understand `export` lines.

```bash
echo "BYP_CONTACT=you@example.com" > byp.env && chmod 600 byp.env
echo "BYP_SONGS_PLAYLIST=PLxxxxxxxx" >> byp.env
echo "BYP_TARGET_PLAYLIST=PLyyyyyyyy" >> byp.env   # Watch Later (Import)
ln -s "$PWD"/systemd/byp-{sync,warm}.service "$PWD"/systemd/byp-sync.timer ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now byp-sync.timer
journalctl --user -u byp-sync.service      # logs
journalctl --user -u byp-warm.service      # logs of the warm-up below
```

After a successful sync, `byp-warm.service` runs `byp warm`. It builds every
song's queue the way the page does (and again with "only new artists"), so the
ListenBrainz calls and yt-dlp searches a first tap would make are already cached and
the tap doesn't wait ~20 s. It searches one at a time with a pause in between,
stops after an hour (`--max-minutes`) or after 10 failed searches in a row
(YouTube throttling), and the next night continues where it stopped. The first
round over a whole playlist takes several nights. After that only new songs and
the 30-day cache refreshes cost anything. A failed search is never cached as
"not found", so it's retried later.

Headless, the stored OAuth token has to keep refreshing on its own. A Google
Cloud project left in *Testing* status issues tokens that expire after 7 days,
so publish it (Google Auth Platform → Audience → Publish app).

#### Play: a watch queue from a song or an artist

`byp play` turns those results into one YouTube link that plays them in order
(`watch_videos?video_ids=…`, which YouTube opens as a temporary, unsaved
playlist). No login and no API quota.

```bash
byp play "loser tame impala"             # the song, then similar playlist songs
byp play "loser" --new 5                 # mix in 5 similar songs you don't have yet
byp play "loser" --new 5 --new-artists   # ...by artists you don't have yet either
byp play --artist "Tame Impala"          # the playlist's songs by an artist
byp play "loser" --limit 40 --shuffle --open   # longer, shuffled, opened in the browser
```

`--shuffle` keeps the seed first and shuffles the best matches after it; with
`--artist` it picks from all of the artist's songs.

The queue is 25 songs by default and at most 50: the endpoint silently drops
every id past the 50th. It's undocumented, so each song's own link is printed
too. `--new` songs come from `discover` (a yt-dlp search per song the first
time, so slower). `--artist` matches the full credit or its first-listed name
— a song credited "Dua Lipa, Tame Impala" is found by "Dua Lipa" only.

To just list an artist's songs, query the mirror once songs are matched:

```bash
byp query "SELECT p.title FROM playlist_items p JOIN track_metadata m USING (video_id)
           WHERE m.artist = 'Tame Impala' AND p.removed_at IS NULL"
```

Similarity data: [ListenBrainz](https://listenbrainz.org) and [MusicBrainz](https://musicbrainz.org) (core data CC0; tags and ratings are never stored). See [`docs/ROADMAP.md`](docs/ROADMAP.md) for what's
next (audio-based similarity).

### Columns in `playlist_items`

`playlist_item_id` (PK), `video_id`, `position`, `title`, `channel_title`,
`channel_id`, `added_at`, `duration_s`, `description`, `tags` (JSON), `view_count`,
`published_at`, `synced_at`, `removed_at`, `unavailable_at`.

Deleted or private videos have `unavailable_at` set (when a sync first saw them
dead) — those rows stay in the mirror (and keep their playlist slot). They keep
whatever title/channel/duration an earlier sync recorded; one first seen
already dead only has YouTube's `Deleted video` / `Private video` placeholder. A row that
disappears from the playlist between syncs gets a `removed_at` timestamp rather
than being deleted.

## How reorder works

`order-from-query` stores the desired sequence of `playlist_item_id`s. Each
`reorder` run fetches the current live order, computes the minimum set of moves
to reach the target (keeping the longest already-correct subsequence fixed), and
applies them until the daily quota budget is hit or YouTube reports the quota
exhausted. Re-running the next day picks up where it left off. Run `byp sync`
again afterward to refresh local `position` values.

## Watch Later

YouTube's Watch Later playlist is blocked from the Data API (since 2016) — it
cannot be reordered or written to programmatically. This tool reads it via
yt-dlp using browser cookies and stores it in the local DB. Mirroring it into a
real playlist (API mode, below) is what lets `byp sync`/`query`/`reorder` be
used against Watch Later's contents at all, since those commands need a
playlist the API can write to.

**Local mode** (default) — zero quota, writes straight to SQLite:
```bash
byp import-watch-later --browser firefox
```

**API mode** — creates a real YouTube playlist and inserts videos via the API
(50 quota units per insert, ~199/day max per project):
```bash
byp import-watch-later --browser firefox --api --name "My Watch Later"
```

### Watch history

`byp import-history` stores the account's watch history in the `watch_history`
table, so queries can tell watched videos from unwatched ones. Like Watch
Later, history is out of the Data API's reach; yt-dlp reads the history feed
with browser cookies, at no quota cost. "Watched" means opened, not finished,
and the feed has no watch times, only order (`position`, 0 = most recent).
Re-running adds new entries and keeps old ones, even after Google deletes them.

```bash
byp import-history --browser firefox
# no browser (the Pi): dump on a machine with one, then load the file
yt-dlp --cookies-from-browser firefox --flat-playlist --dump-json \
  --playlist-end 1000000 :ythistory > history.jsonl   # without the end: no output
byp import-history --file history.jsonl
```

```sql
-- unwatched videos per channel in a playlist
SELECT channel_title, count(*) FROM playlist_items p
WHERE playlist_id = 'PL...' AND removed_at IS NULL
  AND video_id NOT IN (SELECT video_id FROM watch_history)
GROUP BY 1 ORDER BY 2 DESC;
```

### The API import backlog (done)

`byp import-wl-to-yt` pushed the Watch Later rows in the local DB into the
target playlist in daily batches until the backlog cleared (October 2026). Its
daily timer is retired: new videos now go straight into the Watch Later
(Import) playlist, which the daily `byp-sync` timer mirrors (see above). Watch
Later itself is no longer read.

`byp clean --playlist <id>` (or `BYP_TARGET_PLAYLIST`) deletes duplicate copies
and deleted/private videos from a playlist on YouTube (50 units each, plus ~200
for the listing and lookup), keeping YouTube's 5,000-item cap clear. The daily
`byp-sync` run does it after syncing. Nothing is lost locally: each deleted
entry keeps its row, with `cleaned_at` and `removed_at` set.

`byp sync` records why a video is gone in `unavailable_reason`: `private`,
`deleted` (from the entry's `status.privacyStatus`, which the API docs don't
describe but real playlists show), or `unknown`. A row keeps the title and
metadata from the last sync that saw the video alive. For example:

```sql
-- what's still watchable
SELECT title FROM playlist_items WHERE unavailable_at IS NULL AND removed_at IS NULL;
-- what went private, even after clean removed it from YouTube
SELECT title, unavailable_at FROM playlist_items WHERE unavailable_reason = 'private';
```

### Spreading the one-off backlog across two projects

A YouTube Data API quota increase was considered and rejected: the request
form routes through a compliance audit meant for public-facing apps with real
users (privacy policy, ToS, expected user base), not a personal single-user
script, so approval odds are low.

Using a second GCP project/OAuth client to add a second independent 10,000
unit/day budget was also considered risky — it's against the letter of the
YouTube API Services Terms, which prohibit working around one app's quota with
multiple projects, and could in principle get both projects suspended. It was
used anyway for this one-off backlog import, accepting that risk consciously
rather than as a default pattern: `import-wl-to-yt` spends against `PROJECTS =
["default", "2"]` in `import_wl_to_yt.py`, falling through to the second
project once the first's daily quota is exhausted. Each project needs its own
`client_secret_<name>.json` / `token_<name>.json` (see `auth.py`'s
`_paths_for`) and its own OAuth consent screen with your account added as a
test user — both `better-yt-playlist` (default) and `better-yt-playlist-2`'s
test-user allowlists are `guido.dinello@gmail.com`; picking a different
signed-in Google account (e.g. guidoobolso@gmail.com) in the consent screen's
account chooser fails with a 403 `access_denied` even though the tool itself
otherwise works fine. Once the backlog is caught up, drop back to a single
project.

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
pre-commit install
```

## Not (yet) included

Theme/genre clustering, and creating per-cluster playlists.
