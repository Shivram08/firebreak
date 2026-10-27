"""Prometheus HTTP client plus the sandbox pin for free-form PromQL.

`check_pinned` walks Prometheus's own parse tree (`/api/v1/parse_query`), so
every vector and matrix selector must carry `k8s_namespace_name="otel-demo"`.
That keeps queries off Chaos Mesh's metrics (hard rule 5) and firebreak's own
(hard rule 7) without trying to rewrite PromQL by hand.
"""

from __future__ import annotations

import math
from typing import Any

import httpx

from firebreak.tools.common.errors import ErrorCode, fail
from firebreak.tools.common.retry import DEFAULT_TIMEOUT, with_retry

SELECTOR_TYPES = {"vectorSelector", "matrixSelector"}


class Prometheus:
    def __init__(self, base_url: str, client: httpx.AsyncClient | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        async def call() -> httpx.Response:
            resp = await self._client.get(f"{self._base}{path}", params=params)
            if resp.status_code >= 500 or resp.status_code == 429:
                resp.raise_for_status()
            return resp

        resp = await with_retry(call)
        body = resp.json()
        if body.get("status") != "success":
            raise fail(
                ErrorCode.backend_error if resp.status_code >= 500 else ErrorCode.invalid_args,
                f"prometheus: {body.get('error', 'query failed')}"[:500],
                "check the PromQL syntax" if resp.status_code < 500 else "retry later",
                retryable=resp.status_code >= 500,
            )
        return body["data"]

    async def parse(self, expr: str) -> dict[str, Any]:
        tree: dict[str, Any] = await self._get("/api/v1/parse_query", {"query": expr})
        return tree

    async def query_range(
        self, expr: str, start: float, end: float, step: int
    ) -> list[dict[str, Any]]:
        data = await self._get(
            "/api/v1/query_range", {"query": expr, "start": start, "end": end, "step": step}
        )
        result: list[dict[str, Any]] = data["result"]
        return result


def selectors(node: Any) -> list[dict[str, Any]]:
    """Every vector/matrix selector in a parse tree, depth first."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") in SELECTOR_TYPES:
            found.append(node)
        for value in node.values():
            found.extend(selectors(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(selectors(value))
    return found


def check_pinned(tree: dict[str, Any], namespace: str) -> None:
    """Raise `forbidden_query` unless every selector pins the sandbox namespace exactly."""
    found = selectors(tree)
    if not found:
        raise fail(
            ErrorCode.forbidden_query,
            "query has no metric selector",
            f'select a metric with {{k8s_namespace_name="{namespace}"}}',
        )
    for sel in found:
        pinned = any(
            m.get("name") == "k8s_namespace_name"
            and m.get("type") == "="
            and m.get("value") == namespace
            for m in sel.get("matchers", [])
        )
        if not pinned:
            raise fail(
                ErrorCode.forbidden_query,
                f"selector {sel.get('name') or '{...}'} is not pinned to the sandbox namespace",
                f'add k8s_namespace_name="{namespace}" to every selector',
            )


def points(values: list[list[Any]], start: float) -> list[tuple[int, float]]:
    """[(seconds since start, value)] with NaN/Inf dropped and 4 significant digits."""
    out: list[tuple[int, float]] = []
    for ts, raw in values:
        value = float(raw)
        if math.isfinite(value):
            out.append((int(float(ts) - start), float(f"{value:.4g}")))
    return out


def step_for(window_s: float, min_step: int = 15, max_points: int = 60) -> int:
    return max(min_step, math.ceil(window_s / max_points))
