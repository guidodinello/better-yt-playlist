"""listenbrainz: response parsing, error classification, retry/backoff and pacing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from better_yt_playlist.listenbrainz import (
    CONTACT_ENV,
    TOKEN_ENV,
    HttpResponse,
    ListenBrainzClient,
    ListenBrainzConfigError,
    ListenBrainzError,
    ListenBrainzRequestFailed,
    ListenBrainzUnavailable,
    RecordingHit,
    RetryPolicy,
    SimilarArtist,
    SimilarRecording,
)

MBID = "11111111-1111-1111-1111-111111111111"
ARTIST = "22222222-2222-2222-2222-222222222222"


class ScriptedTransport:
    """Returns the scripted responses in order; records each (url, body, headers)."""

    def __init__(self, *responses: tuple[int, Any] | tuple[int, Any, dict[str, str]]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, Any, dict[str, str]]] = []

    def __call__(self, url: str, body: bytes | None, headers: Mapping[str, str]) -> HttpResponse:
        self.calls.append((url, None if body is None else json.loads(body), dict(headers)))
        status, payload, *rest = self._responses.pop(0)
        return HttpResponse(status, json.dumps(payload).encode(), rest[0] if rest else {})


class FlakyNetwork:
    def __init__(self, failures: int, then: tuple[int, Any] = (200, [])) -> None:
        self.failures = failures
        self.then = then
        self.calls = 0

    def __call__(self, url: str, body: bytes | None, headers: Mapping[str, str]) -> HttpResponse:
        self.calls += 1
        if self.calls <= self.failures:
            raise OSError("connection reset")
        return HttpResponse(self.then[0], json.dumps(self.then[1]).encode(), {})


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


def _client(transport: Any, time: FakeTime | None = None, **kw: Any) -> ListenBrainzClient:
    time = time or FakeTime()
    return ListenBrainzClient(
        "me@example.org",
        transport=transport,
        policy=RetryPolicy(max_attempts=3, backoff_s=5.0, max_backoff_s=20.0, max_retry_after_s=30),
        sleep=time.sleep,
        clock=time.clock,
        jitter=lambda: 0.5,
        **kw,
    )


def test_search_recordings_parses_hits_and_skips_incomplete_ones() -> None:
    transport = ScriptedTransport(
        (
            200,
            [
                {
                    "recording_mbid": MBID,
                    "recording_name": "Night Drive",
                    "artist_credit_name": "Aria",
                },
                {"recording_mbid": "x", "recording_name": None, "artist_credit_name": "Aria"},
                {"recording_mbid": "y", "recording_name": "T", "artist_credit_name": None},
            ],
        )
    )
    hits = _client(transport).search_recordings("aria night drive")
    assert hits == [RecordingHit(MBID, "Aria", "Night Drive")]
    assert "recording-search/json" in transport.calls[0][0]
    assert "query=aria+night+drive" in transport.calls[0][0]


def test_search_with_no_results_is_empty() -> None:
    assert _client(ScriptedTransport((200, []))).search_recordings("zzz") == []
    assert _client(ScriptedTransport((404, {}))).search_recordings("zzz") == []


def test_artist_mbid_reads_the_first_artist() -> None:
    body = [{"recording_name": "N", "artists": [{"artist_mbid": ARTIST}, {"artist_mbid": "b"}]}]
    assert _client(ScriptedTransport((200, body))).artist_mbid(MBID) == ARTIST


@pytest.mark.parametrize(
    "body",
    [[], [{"recording_name": None, "artists": []}], [{"artists": [{"artist_mbid": None}]}]],
)
def test_artist_mbid_unknown_recording_is_none(body: list[dict[str, Any]]) -> None:
    assert _client(ScriptedTransport((200, body))).artist_mbid(MBID) is None


def test_listens_posts_in_chunks_and_treats_null_as_zero() -> None:
    mbids = [f"m{i}" for i in range(60)]
    transport = ScriptedTransport(
        (200, [{"recording_mbid": "m0", "total_listen_count": 5}]),
        (200, [{"recording_mbid": "m59", "total_listen_count": None}]),
    )
    got = _client(transport).listens(mbids)
    assert got == {"m0": 5, "m59": 0}
    assert [len(c[1]["recording_mbids"]) for c in transport.calls] == [50, 10]
    assert transport.calls[0][0].endswith("/1/popularity/recording")


def test_listens_of_nothing_makes_no_call() -> None:
    transport = ScriptedTransport()
    assert _client(transport).listens([]) == {}
    assert transport.calls == []


def test_similar_recordings_parses_scores() -> None:
    body = [
        {"recording_mbid": "a", "recording_name": "One", "artist_credit_name": "A", "score": 1697},
        {"recording_mbid": "b", "recording_name": None, "artist_credit_name": "B", "score": 5},
    ]
    transport = ScriptedTransport((200, body))
    assert _client(transport).similar_recordings(MBID) == [
        SimilarRecording("a", "A", "One", 1697.0)
    ]
    assert f"recording_mbids={MBID}" in transport.calls[0][0]
    assert "algorithm=session_based" in transport.calls[0][0]


def test_similar_artists_parses_scores() -> None:
    body = [{"artist_mbid": "a", "name": "Nirvana", "score": 11782}, {"artist_mbid": "b"}]
    assert _client(ScriptedTransport((200, body))).similar_artists(ARTIST) == [
        SimilarArtist("a", "Nirvana", 11782.0)
    ]


def test_top_recordings_uses_the_mbid_as_a_path_segment() -> None:
    body = [
        {
            "recording_mbid": "a",
            "recording_name": "Hit",
            "artist_name": "A",
            "total_listen_count": 99,
        }
    ]
    transport = ScriptedTransport((200, body))
    assert _client(transport).top_recordings(ARTIST) == [RecordingHit("a", "A", "Hit", 99)]
    assert transport.calls[0][0].endswith(f"/1/popularity/top-recordings-for-artist/{ARTIST}")


def test_503_is_retried_with_backoff_then_succeeds() -> None:
    time = FakeTime()
    # attempt 1: 503; attempt 2: 503, so a health probe (also 503: the service is down);
    # attempt 3 succeeds
    transport = ScriptedTransport((503, {}), (503, {}), (503, {}), (200, []))
    _client(transport, time).search_recordings("q")
    assert len(transport.calls) == 4
    assert [s for s in time.sleeps if s > 2] == [5.0, 10.0]  # backoffs, not pacing


def test_retry_after_is_honoured_and_capped() -> None:
    time = FakeTime()
    transport = ScriptedTransport(
        (429, {}, {"Retry-After": "7"}),
        (503, {}, {"Retry-After": "9999"}),
        (503, {}),  # the health probe after the second failure
        (200, []),
    )
    _client(transport, time).search_recordings("q")
    assert [s for s in time.sleeps if s > 2] == [7.0, 30.0]


def test_persistent_503_raises_unavailable_after_max_attempts() -> None:
    transport = ScriptedTransport(*[(503, {})] * 4)  # 3 attempts and the probe after the 2nd
    with pytest.raises(ListenBrainzUnavailable, match="503"):
        _client(transport).search_recordings("q")
    assert len(transport.calls) == 4


def test_a_request_the_service_keeps_rejecting_is_not_an_outage() -> None:
    # Labs answers 503 for some inputs, deterministically, while serving everything else.
    # attempt 1: 503; attempt 2: 503, then the probe (a known-good query) answers 200.
    transport = ScriptedTransport((503, {}), (503, {}), (200, []))
    with pytest.raises(ListenBrainzRequestFailed) as exc:
        _client(transport).search_recordings("one poisonous query")
    assert not isinstance(exc.value, ListenBrainzUnavailable)
    assert len(transport.calls) == 3
    assert "radiohead" in transport.calls[2][0]  # the probe is a fixed, known-good query


def test_rate_limiting_never_triggers_the_probe() -> None:
    transport = ScriptedTransport(*[(429, {})] * 3)
    with pytest.raises(ListenBrainzUnavailable):
        _client(transport).search_recordings("q")
    assert len(transport.calls) == 3


def test_network_error_is_retried_then_unavailable() -> None:
    flaky = FlakyNetwork(1)
    _client(flaky).search_recordings("q")
    assert flaky.calls == 2
    with pytest.raises(ListenBrainzUnavailable, match="network error"):
        _client(FlakyNetwork(3)).search_recordings("q")


def test_client_error_fails_without_retry() -> None:
    transport = ScriptedTransport((400, {"error": "bad param"}))
    with pytest.raises(ListenBrainzError, match="400"):
        _client(transport).search_recordings("q")
    assert len(transport.calls) == 1


def test_exhausted_rate_limit_window_is_waited_out() -> None:
    time = FakeTime()
    transport = ScriptedTransport(
        (200, [], {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-In": "4"}), (200, [])
    )
    client = _client(transport, time)
    client.search_recordings("a")
    client.search_recordings("b")
    assert 5.0 in time.sleeps


def test_calls_are_paced() -> None:
    time = FakeTime()
    transport = ScriptedTransport(*[(200, [])] * 3)
    client = _client(transport, time)
    for _ in range(3):
        client.search_recordings("q")
    assert time.sleeps == [1.1, 1.1]


def test_user_agent_carries_the_contact() -> None:
    transport = ScriptedTransport((200, []))
    _client(transport).search_recordings("q")
    assert "me@example.org" in transport.calls[0][2]["User-Agent"]


NEEDS_TOKEN = {"code": 401, "error": "you need to provide an Auth token for this endpoint."}


def test_a_request_that_needs_a_token_fails_alone_without_retry() -> None:
    transport = ScriptedTransport((401, NEEDS_TOKEN))
    with pytest.raises(ListenBrainzRequestFailed, match=TOKEN_ENV):
        _client(transport).top_recordings(ARTIST)
    assert len(transport.calls) == 1


def test_without_a_token_no_authorization_header_is_sent() -> None:
    transport = ScriptedTransport((200, []))
    _client(transport).search_recordings("q")
    assert "Authorization" not in transport.calls[0][2]


def test_a_token_is_sent_as_an_authorization_header() -> None:
    transport = ScriptedTransport((200, []))
    _client(transport, token="tok-123").top_recordings(ARTIST)
    assert transport.calls[0][2]["Authorization"] == "Token tok-123"


def test_a_rejected_token_is_a_config_error() -> None:
    with pytest.raises(ListenBrainzConfigError, match=TOKEN_ENV):
        _client(ScriptedTransport((401, NEEDS_TOKEN)), token="bad").top_recordings(ARTIST)


def test_from_env_reads_the_optional_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONTACT_ENV, "me@example.org")
    monkeypatch.setenv(TOKEN_ENV, "tok-123")
    assert ListenBrainzClient.from_env().has_token
    monkeypatch.delenv(TOKEN_ENV)
    assert not ListenBrainzClient.from_env().has_token


def test_from_env_requires_a_contact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTACT_ENV, raising=False)
    with pytest.raises(ListenBrainzConfigError, match=CONTACT_ENV):
        ListenBrainzClient.from_env()
    monkeypatch.setenv(CONTACT_ENV, "me@example.org")
    assert isinstance(ListenBrainzClient.from_env(), ListenBrainzClient)
