"""HTTP client for the Jolpica F1 API (Ergast-compatible successor).

Responsibilities, and only these (single responsibility):
  * Send throttled GET requests under Jolpica's burst + sustained limits.
  * Survive transient 429s by honouring Retry-After / backing off.
  * Walk pagination over the ``MRData.total`` count and yield each page.
  * Hand back the raw ``MRData`` envelope as a dict.

It deliberately does NOT know about endpoint-specific shapes (RaceTable
vs DriverTable), does NOT cast field values, and does NOT decide that an
empty result is acceptable. Those are the ingestion layer's concerns;
mixing them in here would couple this client to every endpoint.

Why sync, not async: every request is gated by a 4 req/s limiter, so the
bottleneck is the rate limit, not I/O concurrency. Async would add
machinery and buy nothing. This matches the project's sync-everywhere
decision for its CPU/DB-bound workload.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from app.clients.throttle import DualRateLimiter, TokenBucket

log = logging.getLogger(__name__)


class JolpicaError(RuntimeError):
    """Any unrecoverable problem talking to Jolpica."""


class JolpicaRateLimitError(JolpicaError):
    """Raised when 429s persist past our retry budget."""


@dataclass(frozen=True)
class JolpicaConfig:
    """Tuning for the client. These are fixed API facts, not env config.

    The one environment-varying value (base URL) defaults from Settings
    so tests/staging can point at a mock server.
    """

    base_url: str = "https://api.jolpi.ca/ergast/f1"
    page_limit: int = 100  # Jolpica's hard maximum; NOT Ergast's old 1000.
    burst_capacity: float = 4.0
    burst_rate: float = 4.0  # 4 requests / second
    sustained_capacity: float = 450.0  # safety margin under the real 500
    sustained_rate: float = 450.0 / 3600.0  # 450 requests / hour
    timeout_seconds: float = 30.0
    max_retries: int = 5
    backoff_base_seconds: float = 2.0  # used only if Retry-After is absent
    user_agent: str = "f1-analysis-platform/0.1 (portfolio project; +github)"


class JolpicaClient:
    """Throttled, paginating client for the Jolpica F1 API."""

    def __init__(
        self,
        config: JolpicaConfig | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        limiter: DualRateLimiter | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        self.config = config or JolpicaConfig()
        self._sleep = sleep
        self._limiter = limiter or DualRateLimiter(
            TokenBucket(self.config.burst_capacity, self.config.burst_rate),
            TokenBucket(self.config.sustained_capacity, self.config.sustained_rate),
        )
        # transport is injectable so tests can use httpx.MockTransport.
        self._http = httpx.Client(
            base_url=self.config.base_url,
            headers={"User-Agent": self.config.user_agent},
            timeout=self.config.timeout_seconds,
            transport=transport,
        )

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> JolpicaClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- internals ---------------------------------------------------------
    @staticmethod
    def _normalise(path: str) -> str:
        """Every Jolpica path must end in .json; we standardise on it."""
        path = path.strip("/")
        if not path.endswith(".json"):
            path = f"{path}.json"
        return path

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Fetch one page and return its ``MRData`` dict.

        Retries only on 429. Any other non-2xx is a fail-fast JolpicaError.
        """
        url = self._normalise(path)
        query = dict(params or {})

        for attempt in range(self.config.max_retries + 1):
            self._limiter.acquire()
            try:
                response = self._http.get(url, params=query)
            except httpx.HTTPError as exc:
                raise JolpicaError(f"network error for {url}: {exc}") from exc

            if response.status_code == 429:
                wait = self._retry_after_seconds(response, attempt)
                log.warning(
                    "Jolpica 429 on %s (attempt %d/%d); waiting %.1fs",
                    url,
                    attempt + 1,
                    self.config.max_retries,
                    wait,
                )
                self._sleep(wait)
                continue

            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise JolpicaError(
                    f"{response.status_code} from {url}: {response.text[:200]}"
                ) from exc

            payload = response.json()
            mrdata = payload.get("MRData")
            if mrdata is None:
                raise JolpicaError(f"response from {url} has no MRData envelope")
            return mrdata

        raise JolpicaRateLimitError(
            f"exceeded {self.config.max_retries} retries against {url} (429)"
        )

    def _retry_after_seconds(self, response: httpx.Response, attempt: int) -> float:
        header = response.headers.get("Retry-After")
        if header is not None:
            try:
                return float(header)
            except ValueError:
                pass  # Retry-After can be an HTTP-date; fall through to backoff.
        return self.config.backoff_base_seconds * (2.0**attempt)

    def paginate(self, path: str, params: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
        """Yield each page's ``MRData`` dict until ``total`` is exhausted.

        The caller reads its endpoint-specific records out of each yielded
        envelope (e.g. ``mrdata["RaceTable"]["Races"]``). Looping on
        ``total`` is the one correct termination condition; never guess
        from a short page, since Jolpica may cap ``limit`` below what we
        asked.
        """
        query = dict(params or {})
        limit = self.config.page_limit
        offset = 0

        while True:
            page = self.get(path, {**query, "limit": limit, "offset": offset})
            yield page

            total = int(page["total"])
            applied_limit = int(page.get("limit", limit))
            offset += applied_limit
            if offset >= total or applied_limit == 0:
                break