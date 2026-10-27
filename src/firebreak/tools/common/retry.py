"""Shared HTTP client and retries: at most 3 attempts, jittered, retryable errors only."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=3.0)


def _retryable(err: BaseException) -> bool:
    if isinstance(err, httpx.TransportError):
        return True
    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code in {429, 502, 503, 504}
    return False


async def with_retry[T](call: Callable[[], Awaitable[T]], attempts: int = 3) -> T:
    """Run `call`, retrying transport errors and 429/5xx-gateway responses."""
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=wait_random_exponential(multiplier=0.2, max=2.0),
        retry=retry_if_exception(_retryable),
        reraise=True,
    ):
        with attempt:
            return await call()
    raise AssertionError("unreachable")  # pragma: no cover
