"""Alert poller (design §3.2): evaluates config/alerts.yaml against Prometheus.

The chart ships Alertmanager disabled, so this is the intake path. Until the
API exists (`POST /alerts`), fired alerts go to a sink callback.
"""

from __future__ import annotations

import asyncio
import json
import math
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import structlog

from firebreak.alerts.rules import (
    Alert,
    AlertsConfig,
    AlertTracker,
    RuleName,
    error_ratio_query,
    p95_query,
    rate_query,
    threshold,
)

log = structlog.get_logger(__name__)

AlertSink = Callable[[Alert], Awaitable[None]]
QUERY_TIMEOUT_S = 10.0


class PrometheusError(RuntimeError):
    pass


def _instant_query_sync(base_url: str, expr: str) -> dict[str, float]:
    url = f"{base_url}/api/v1/query?{urllib.parse.urlencode({'query': expr})}"
    with urllib.request.urlopen(url, timeout=QUERY_TIMEOUT_S) as resp:  # noqa: S310
        body = json.loads(resp.read())
    if body.get("status") != "success":
        raise PrometheusError(body.get("error", "query failed"))
    out: dict[str, float] = {}
    for series in body["data"]["result"]:
        service = series["metric"].get("service_name")
        value = float(series["value"][1])
        if service and math.isfinite(value):
            out[service] = value
    return out


async def instant_query(base_url: str, expr: str) -> dict[str, float]:
    """service_name -> value for an instant vector query."""
    return await asyncio.wait_for(
        asyncio.to_thread(_instant_query_sync, base_url, expr), QUERY_TIMEOUT_S + 2
    )


class Poller:
    def __init__(self, cfg: AlertsConfig, sink: AlertSink) -> None:
        self._cfg = cfg
        self._sink = sink
        self._tracker = AlertTracker(cfg.consecutive)

    async def evaluate_once(self, at: datetime | None = None) -> list[Alert]:
        now = at or datetime.now(UTC)
        url = self._cfg.prometheus_url
        rates, ratios, p95s = await asyncio.gather(
            instant_query(url, rate_query(self._cfg)),
            instant_query(url, error_ratio_query(self._cfg)),
            instant_query(url, p95_query(self._cfg)),
        )
        fired: list[Alert] = []
        for rule, values in ((RuleName.error_ratio, ratios), (RuleName.p95_latency_ms, p95s)):
            for service, value in sorted(values.items()):
                if rates.get(service, 0.0) < self._cfg.min_rps:
                    continue
                limit = threshold(self._cfg, rule, service)
                alert, resolved = self._tracker.observe(service, rule, value, limit, now)
                if alert is not None:
                    fired.append(alert)
                    await self._sink(alert)
                if resolved:
                    log.info("alert_resolved", service=service, rule=rule.value)
        return fired

    def firing(self) -> list[tuple[str, RuleName]]:
        return self._tracker.firing()

    def breaching(self) -> list[tuple[str, RuleName]]:
        return self._tracker.breaching()

    async def run(self) -> None:
        while True:
            try:
                await self.evaluate_once()
            except (OSError, TimeoutError, PrometheusError) as err:
                log.warning("alert_poll_failed", error=str(err))
            await asyncio.sleep(self._cfg.interval_s)
