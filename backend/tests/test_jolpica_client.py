"""Tests for JolpicaClient using a mocked transport (no network)."""

from __future__ import annotations

import httpx
import pytest

from app.clients.jolpica import JolpicaClient, JolpicaConfig, JolpicaError
from app.clients.throttle import DualRateLimiter, TokenBucket


def _no_wait_limiter() -> DualRateLimiter:
    """A limiter that never sleeps, so tests don't pace themselves."""
    return DualRateLimiter(TokenBucket(1_000_000, 1_000_000))


def _client(handler, **overrides) -> JolpicaClient:
    config = JolpicaConfig(base_url="https://mock.test/ergast/f1", **overrides)
    return JolpicaClient(
        config,
        transport=httpx.MockTransport(handler),
        limiter=_no_wait_limiter(),
        sleep=lambda _s: None,  # never block on retries
    )


def _mrdata(records: list[dict], *, total: int, limit: int, offset: int) -> dict:
    return {
        "MRData": {
            "limit": str(limit),
            "offset": str(offset),
            "total": str(total),
            "SeasonTable": {"Seasons": records},
        }
    }


def test_get_unwraps_mrdata_and_appends_json() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json=_mrdata([{"season": "1950"}], total=1, limit=100, offset=0))

    with _client(handler) as client:
        mrdata = client.get("seasons")

    assert seen["path"].endswith("/seasons.json")  # .json auto-appended
    assert mrdata["SeasonTable"]["Seasons"] == [{"season": "1950"}]


def test_paginate_walks_all_pages_by_total() -> None:
    # 5 seasons, 2 per page -> 3 pages (offsets 0, 2, 4).
    all_seasons = [{"season": str(1950 + i)} for i in range(5)]

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        chunk = all_seasons[offset : offset + limit]
        return httpx.Response(200, json=_mrdata(chunk, total=5, limit=limit, offset=offset))

    with _client(handler, page_limit=2) as client:
        pages = list(client.paginate("seasons"))

    assert len(pages) == 3
    collected = [s for page in pages for s in page["SeasonTable"]["Seasons"]]
    assert collected == all_seasons


def test_retries_on_429_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="throttled")
        return httpx.Response(200, json=_mrdata([{"season": "2025"}], total=1, limit=100, offset=0))

    with _client(handler) as client:
        mrdata = client.get("current/seasons")

    assert calls["n"] == 2  # one 429, one success
    assert mrdata["SeasonTable"]["Seasons"] == [{"season": "2025"}]


def test_persistent_429_raises_after_budget() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "0"}, text="throttled")

    with _client(handler, max_retries=2) as client:
        with pytest.raises(JolpicaError):
            client.get("seasons")


def test_non_429_error_fails_fast() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with _client(handler) as client:
        with pytest.raises(JolpicaError):
            client.get("seasons")


def test_missing_envelope_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"not": "mrdata"})

    with _client(handler) as client:
        with pytest.raises(JolpicaError):
            client.get("seasons")