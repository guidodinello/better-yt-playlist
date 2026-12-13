# Roadmap

Where the song features are going. The core playlist tooling (sync, query,
reorder, clean, Watch Later import) is described in [`SPEC.md`](SPEC.md).

## Stage A — song similarity ✅ (Last.fm until 2026-12, now ListenBrainz)

`byp match` / `byp similar` / `byp discover` (see the README). Similarity is
collaborative: "listeners who like X also like Y", from ListenBrainz's
similar-recordings and similar-artists datasets (Last.fm's `track.getSimilar`
until its read API became Pro-only on 2026-12-01). Strong on cultural/scene
links across genres; weak on obscure tracks (slowed/sped-up edits, small
uploaders), where there is no data and the commands return nothing.

**The move to ListenBrainz (2026-12).** Measured on the playlist's songs: a
holdout of 264 songs the tuning never saw gave 86% identified to a MusicBrainz
recording, 42% with track-level similar songs already in the playlist, 36%
artist fallback only and 22% nothing (78% any result); the 513 songs the
identification rule was tuned on gave 88% / 41% / 30% / 29%. All 813 matched
rows resolved to 88% recordings. That is below Last.fm's clean October numbers
(92% any result, 71.5% track-level on a comparable slice): the datasets only
exist for popular recordings (1000+ listens reached ~57-63%, under that 0%).
Lesson from the migration: a relative gate ("at least 55% of Last.fm's
coverage") was sound, but the Pi's Last.fm cache it was first compared with had
been polluted by false-empty answers cached for 30 days, so empty answers now
expire after 3 days.

## Stage B — audio-embedding similarity (deferred)

**Deferred (2026-10-07).** A coverage run over all 714 identified songs found
Last.fm gives 69% of them track-level similar songs already in the playlist
(54% with five or more), 23% only the artist fallback, and 8% nothing. With
~92% covered, Stage B would serve the ~8% plus the unmatched songs — not worth
the pipeline and ToS cost yet. Revisit if the artist-fallback results (23%)
feel weak in practice. **Revisit now (2026-12):** on ListenBrainz about a fifth
of songs get nothing and a third only the artist fallback, so Stage B would cover
much more than it did against Last.fm.

"Sounds like" similarity (tempo, timbre, energy, mood) from the audio itself,
to cover what Stage A can't: tracks Last.fm doesn't know, and "more with this
vibe" across artists nobody links together.

**Pipeline**

1. **Download** each live song's audio with yt-dlp.
2. **Decode/resample** with ffmpeg to the rate and channel layout the chosen
   model expects.
3. **Embed** with a pretrained music model; keep one vector per song in a
   `track_embeddings(video_id, model, vector BLOB, embedded_at)` table.
4. **Delete the audio** immediately — only vectors are stored.
5. **Query**: cosine nearest neighbours. At ~800 songs, brute force in numpy is
   instant; no vector index or pgvector needed.
6. **Combine** with Stage A: rank by Last.fm when it has data, fall back to (or
   blend in) audio similarity when it doesn't.

**Cost.** ~800 songs × ~3.5 min ≈ 2–3 GB of audio streamed through, never kept.
First run is a one-off batch of a few hours on a laptop; afterwards only newly
added songs. The real costs are not compute: downloading audio from YouTube is
against its Terms of Service (grey area for personal use), and it means
maintaining an ML pipeline rather than an API call.

**Design notes from the thesis** (`proyecto-grado/tesis`, the OpenFING lecture
RAG pipeline, which used yt-dlp + ffmpeg + Whisper):

- Reuse its yt-dlp Python-API options
  (`backend/services/downloader/core/downloader_service.py:130-152`):
  `format: bestaudio/best`, an `FFmpegExtractAudio` postprocessor,
  `retries`/`fragment_retries: 3`, `continuedl`.
- Reuse the per-item try/except so one failed video doesn't abort the batch —
  but record the failure (like `import_failures`) instead of swallowing it.
- Reuse the scratch-space pattern from `scripts/download_transcrive.py:53-80`:
  resample into `/dev/shm`, process, then delete both the download and the
  temp WAV.
- Change the resample target: it used 16 kHz mono (right for Whisper); music
  models typically want 44.1/48 kHz — set it per model.
- Add what it didn't need (it mostly fetched university-hosted MP4s):
  `download_archive` keyed by video id rather than a filename-glob skip check,
  `sleep_interval`/`sleep_requests` throttling, and `cookiesfrombrowser`
  (already used by `import-watch-later`) for age-gated videos.
- Optionally embed a 30–60 s excerpt instead of the whole track to cut download
  and compute time.

**Open decisions** (when Stage B starts): the model — e.g. CLAP or Essentia's
Discogs-EffNet — after checking its license and expected input; whether to
embed excerpts or full tracks; whether the heavy deps (torch/essentia) live in
an optional dependency group.

## Stage C — the "play" wrapper ✅

`byp play` (see the README): a seed song then its similar playlist songs
(optionally mixed with `--new N` from `discover`), or `--artist`'s songs, as one
`watch_videos?video_ids=…` link. Chosen over a temporary YouTube playlist
because it spends no quota and needs no OAuth (a playlist would cost 50 units
per song). The endpoint is undocumented and caps at 50 ids (verified: 51+
returns the same list as 50), so the queue is capped there and per-song links
are printed as a fallback.

## Stage D — a page for the phone ✅

`byp serve` (see the README): search the playlist, tap a song or an artist, tap
Play. It hands the phone the same `watch_videos` link as `byp play`, which was
checked first on an Android phone: the YouTube app plays the whole queue.

**Where it runs.** On the Raspberry Pi since 2026-10-20, next to the daily
`byp-sync.timer` (sync + match), reached over Tailscale. It moves to the HP
homelab box once that has a fixed place (more RAM; the Pi's 4GB is already the
bottleneck there). The move: clone, `uv sync --extra serve` (a plain
`uv sync` drops FastAPI and the service won't start), copy `playlist.db`,
`token.json`, `client_secret.json` and `byp.env`, then link and enable
`byp-sync.timer` and `byp-serve.service`. Running headless
needed the OAuth app published out of *Testing*, whose refresh tokens expire
after 7 days.

**Why FastAPI.** The routes only parse the request and call the same
`play.seed_queue` / `play.artist_queue` as the CLI. Plain `def` routes run in a
thread pool, so each request opens its own SQLite connection and ListenBrainz client
(a connection can't cross threads; the client's rate limiter isn't
thread-safe). It's an optional extra so the CLI stays at three dependencies.

**Not yet.** Fixing a bad match from the page (`match --set`): it writes
to the database, and the page has no authentication.

## Smaller follow-ups

- **Find featured artists.** The playlist's artist index (`_playlist_index` in
  `similar.py`) files a song only under its full credit and the first-listed
  name (`titles.artist_candidates`). So "Dua Lipa, Tame Impala" is found by
  "Dua Lipa" but not "Tame Impala", both in `byp play --artist` and in the
  similar-artist fallback of `similar`. Index every credited name instead.
  Splitting on `&`/`and`/`x` breaks acts named that way ("Wisin & Yandel"), so
  keep the full credit as a key alongside the split names.
