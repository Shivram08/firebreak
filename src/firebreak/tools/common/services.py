"""Service-name validation against the live deployment list in the sandbox."""

from __future__ import annotations

import difflib
import time
from collections.abc import Awaitable, Callable

from firebreak.tools.common.errors import ErrorCode, fail

ListDeployments = Callable[[], Awaitable[list[str]]]


class ServiceRegistry:
    """Caches `otel-demo` deployment names (minus excluded ones) for `ttl_s` seconds."""

    def __init__(
        self, list_deployments: ListDeployments, excluded: frozenset[str], ttl_s: float = 60.0
    ) -> None:
        self._list = list_deployments
        self._excluded = excluded
        self._ttl_s = ttl_s
        self._names: frozenset[str] = frozenset()
        self._fetched_at = float("-inf")

    async def names(self) -> frozenset[str]:
        if time.monotonic() - self._fetched_at > self._ttl_s:
            self._names = frozenset(await self._list()) - self._excluded
            self._fetched_at = time.monotonic()
        return self._names

    async def validate(self, service: str) -> str:
        """Return the service name, or raise `unknown_service` with the closest matches."""
        names = await self.names()
        if service in names:
            return service
        close = difflib.get_close_matches(service, sorted(names), n=3, cutoff=0.4)
        hint = (
            f"did you mean: {', '.join(close)}" if close else f"known: {', '.join(sorted(names))}"
        )
        raise fail(ErrorCode.unknown_service, f"no service named {service!r}", hint)
