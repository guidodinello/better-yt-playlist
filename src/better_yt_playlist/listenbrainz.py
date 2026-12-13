# pyright: basic
"""ListenBrainz / MusicBrainz client: recording search, listen counts, similar songs and artists.

Replaces Last.fm (read calls are Pro-only since 2026-12-01, issue #70). No key
is needed, but the API asks for at most one call per second and a User-Agent
with the maintainer's contact (``BYP_CONTACT``). The data is CC0 (MusicBrainz
core data, ListenBrainz listens), so caching it is fine.

Endpoints:

- ``labs.api.listenbrainz.org/recording-search``: fuzzy "artist track" → recordings,
  so MusicBrainz's own search (about one call per second, often "busy") isn't needed;
- ``…/recording-mbid-lookup``: a recording's artist MBID;
- ``api.listenbrainz.org/1/popularity/recording`` (POST) and
  ``…/1/popularity/top-recordings-for-artist/{artist_mbid}``: listen counts;
- ``…/similar-recordings`` and ``…/similar-artists``: session-based similarity.
  Similarity only exists for popular recordings (about 1000+ listens).

Labs answers 503 for stretches (it killed the 2026-12-12 spike run), so
429/5xx and network errors are retried with a long backoff before giving up
with :class:`ListenBrainzUnavailable`; callers stop the run there and resume
later. But Labs also answers 503, deterministically, to some individual queries
while serving every other one (found on the first song of the holdout run). After
the second failed attempt on a 5xx the client therefore asks Labs a known-good
query: if that works, the service is up and the request is the problem, so it
raises :class:`ListenBrainzRequestFailed` (skip this song) instead of ending the run.

Responses are parsed here into small frozen dataclasses, skipping entries that lack
a name or an MBID.
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Protocol, runtime_checkable

from . import __version__

LABS_URL = "https://labs.api.listenbrainz.org"
API_URL = "https://api.listenbrainz.org"
CONTACT_ENV = "BYP_CONTACT"
# Optional ListenBrainz user token. Since 2026-12 some api.listenbrainz.org requests answer
# HTTP 401 "you need to provide an Auth token" ("bad actors and AI scrapers"); with no token
# such a request is skipped (ListenBrainzRequestFailed), with one it is sent as
# ``Authorization: Token <token>``.
TOKEN_ENV = "BYP_LISTENBRAINZ_TOKEN"
# One algorithm for both: the longest-history variant the Labs pages list.
SIMILARITY_ALGORITHM = (
    "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
)
_TIMEOUT_S = 30.0
_POPULARITY_CHUNK = 50
_RETRYABLE = frozenset({429, 500, 502, 503, 504})
_HEALTH_URL = f"{LABS_URL}/recording-search/json?query=radiohead+creep"
_PROBE_AFTER_ATTEMPT = 2


class ListenBrainzError(RuntimeError):
    """Any ListenBrainz failure the caller can't work around."""


class ListenBrainzConfigError(ListenBrainzError):
    """No contact configured for the User-Agent."""


class ListenBrainzUnavailable(ListenBrainzError):
    """Still failing (429, 5xx or no network) after every retry: stop and resume later."""


class ListenBrainzRequestFailed(ListenBrainzError):
    """The service keeps answering 5xx to this request but answers others: skip it."""


@dataclass(frozen=True, slots=True)
class RecordingHit:
    recording_mbid: str
    artist: str
    track: str
    listens: int | None = None


@dataclass(frozen=True, slots=True)
class SimilarRecording:
    recording_mbid: str
    artist: str
    track: str
    score: float


@dataclass(frozen=True, slots=True)
class SimilarArtist:
    artist_mbid: str
    name: str
    score: float


@runtime_checkable
class MusicApi(Protocol):
    def search_recordings(self, query: str) -> list[RecordingHit]: ...
    def artist_mbid(self, recording_mbid: str) -> str | None: ...
    def listens(self, recording_mbids: Sequence[str]) -> dict[str, int]: ...
    def similar_recordings(self, recording_mbid: str) -> list[SimilarRecording]: ...
    def similar_artists(self, artist_mbid: str) -> list[SimilarArtist]: ...
    def top_recordings(self, artist_mbid: str) -> list[RecordingHit]: ...


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]


# (url, JSON body or None for GET, request headers) -> response
Transport = Callable[[str, bytes | None, Mapping[str, str]], HttpResponse]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 5
    backoff_s: float = 5.0
    max_backoff_s: float = 80.0
    max_retry_after_s: float = 300.0


def _urllib_transport(
    url: str, body: bytes | None, base_headers: Mapping[str, str]
) -> HttpResponse:
    headers = dict(base_headers)
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as resp:
            return HttpResponse(resp.status, resp.read(), dict(resp.headers))
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, exc.read(), dict(exc.headers or {}))


def _seconds(value: str | None) -> float | None:
    try:
        seconds = float(value) if value is not None else None
    except ValueError:
        return None
    return seconds if seconds is not None and 0 <= seconds < float("inf") else None


class ListenBrainzClient:
    """Satisfies :class:`MusicApi` against the real services."""

    def __init__(
        self,
        contact: str,
        *,
        token: str | None = None,
        transport: Transport = _urllib_transport,
        policy: RetryPolicy | None = None,
        min_interval_s: float = 1.1,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._headers = {"User-Agent": f"better-yt-playlist/{__version__} ({contact})"}
        if token:
            self._headers["Authorization"] = f"Token {token}"
        self._transport = transport
        self._policy = policy or RetryPolicy()
        self._min_interval_s = min_interval_s
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter
        self._last_call: float | None = None

    @classmethod
    def from_env(cls) -> ListenBrainzClient:
        contact = os.environ.get(CONTACT_ENV)
        if not contact:
            raise ListenBrainzConfigError(
                f"no contact for the ListenBrainz User-Agent — export {CONTACT_ENV} "
                "(an email or a URL; MetaBrainz asks for it)"
            )
        return cls(contact, token=os.environ.get(TOKEN_ENV) or None)

    @property
    def has_token(self) -> bool:
        return "Authorization" in self._headers

    def search_recordings(self, query: str) -> list[RecordingHit]:
        data = self._get(LABS_URL, "recording-search/json", query=query)
        return [
            RecordingHit(r["recording_mbid"], r["artist_credit_name"], r["recording_name"])
            for r in _items(data)
            if r.get("recording_mbid") and r.get("recording_name") and r.get("artist_credit_name")
        ]

    def artist_mbid(self, recording_mbid: str) -> str | None:
        data = self._get(LABS_URL, "recording-mbid-lookup/json", recording_mbid=recording_mbid)
        for entry in _items(data):
            for artist in entry.get("artists") or []:
                if artist.get("artist_mbid"):
                    return artist["artist_mbid"]
        return None

    def listens(self, recording_mbids: Sequence[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for start in range(0, len(recording_mbids), _POPULARITY_CHUNK):
            chunk = list(recording_mbids[start : start + _POPULARITY_CHUNK])
            data = self._post(API_URL, "1/popularity/recording", {"recording_mbids": chunk})
            for r in _items(data):
                if r.get("recording_mbid"):
                    out[r["recording_mbid"]] = int(r.get("total_listen_count") or 0)
        return out

    def similar_recordings(self, recording_mbid: str) -> list[SimilarRecording]:
        data = self._get(
            LABS_URL,
            "similar-recordings/json",
            recording_mbids=recording_mbid,
            algorithm=SIMILARITY_ALGORITHM,
        )
        return [
            SimilarRecording(
                r["recording_mbid"],
                r["artist_credit_name"],
                r["recording_name"],
                float(r.get("score") or 0),
            )
            for r in _items(data)
            if r.get("recording_mbid") and r.get("recording_name") and r.get("artist_credit_name")
        ]

    def similar_artists(self, artist_mbid: str) -> list[SimilarArtist]:
        data = self._get(
            LABS_URL,
            "similar-artists/json",
            artist_mbids=artist_mbid,
            algorithm=SIMILARITY_ALGORITHM,
        )
        return [
            SimilarArtist(a["artist_mbid"], a["name"], float(a.get("score") or 0))
            for a in _items(data)
            if a.get("artist_mbid") and a.get("name")
        ]

    def top_recordings(self, artist_mbid: str) -> list[RecordingHit]:
        data = self._get(API_URL, f"1/popularity/top-recordings-for-artist/{artist_mbid}")
        return [
            RecordingHit(
                r["recording_mbid"],
                r["artist_name"],
                r["recording_name"],
                int(r["total_listen_count"]) if r.get("total_listen_count") is not None else None,
            )
            for r in _items(data)
            if r.get("recording_mbid") and r.get("recording_name") and r.get("artist_name")
        ]

    def _get(self, base: str, path: str, **params: str) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._request(f"{base}/{path}{query}", None)

    def _post(self, base: str, path: str, body: Any) -> Any:
        return self._request(f"{base}/{path}", json.dumps(body).encode())

    def _pace(self) -> None:
        now = self._clock()
        if self._last_call is not None:
            wait = self._last_call + self._min_interval_s - now
            if wait > 0:
                self._sleep(wait)
                now += wait
        self._last_call = now

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        policy = self._policy
        if retry_after is not None:
            return min(retry_after, policy.max_retry_after_s)
        base = min(policy.backoff_s * 2 ** (attempt - 1), policy.max_backoff_s)
        return base * (0.9 + 0.2 * self._jitter())

    def _request(self, url: str, body: bytes | None) -> Any:
        """One call with retries. ``None`` means the service has nothing (404)."""
        path = urllib.parse.urlsplit(url).path
        failure = "no attempt made"
        for attempt in range(1, self._policy.max_attempts + 1):
            self._pace()
            retry_after: float | None = None
            try:
                resp = self._transport(url, body, self._headers)
            except OSError as exc:  # DNS failure, reset, timeout (URLError is an OSError)
                failure = f"network error: {exc}"
            else:
                if resp.status == HTTPStatus.OK:
                    self._wait_out_rate_limit(resp.headers)
                    return _decode(resp.body)
                if resp.status == HTTPStatus.NOT_FOUND:
                    return None
                if resp.status == HTTPStatus.UNAUTHORIZED:
                    if self.has_token:
                        raise ListenBrainzConfigError(
                            f"{path}: ListenBrainz rejected the token in {TOKEN_ENV}"
                        )
                    raise ListenBrainzRequestFailed(
                        f"{path} needs a ListenBrainz token (set {TOKEN_ENV}); skipped"
                    )
                if resp.status not in _RETRYABLE:
                    raise ListenBrainzError(
                        f"{path}: HTTP {resp.status}: {resp.body[:200].decode(errors='replace')}"
                    )
                failure = f"HTTP {resp.status}"
                retry_after = _seconds(resp.headers.get("Retry-After"))
                if (
                    resp.status >= HTTPStatus.INTERNAL_SERVER_ERROR
                    and attempt == _PROBE_AFTER_ATTEMPT
                    and self._service_ok()
                ):
                    raise ListenBrainzRequestFailed(
                        f"{path} was rejected ({failure}) while the service answers other requests"
                    )
            if attempt < self._policy.max_attempts:
                self._sleep(self._backoff(attempt, retry_after))
        raise ListenBrainzUnavailable(
            f"{path} failed after {self._policy.max_attempts} attempts ({failure})"
        )

    def _service_ok(self) -> bool:
        """Whether a known-good query is answered: tells a bad request from an outage."""
        self._pace()
        try:
            return self._transport(_HEALTH_URL, None, self._headers).status == HTTPStatus.OK
        except OSError:
            return False

    def _wait_out_rate_limit(self, headers: Mapping[str, str]) -> None:
        """When the window is used up, wait for it to reset before the next call."""
        if headers.get("X-RateLimit-Remaining") == "0":
            reset_in = _seconds(headers.get("X-RateLimit-Reset-In"))
            if reset_in is not None:
                self._sleep(reset_in + 1)


def _decode(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _items(data: Any) -> list[dict[str, Any]]:
    """The list of objects in a response; anything else (``None``, an error body) is empty."""
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
