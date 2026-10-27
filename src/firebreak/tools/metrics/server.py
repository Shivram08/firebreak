"""metrics MCP server: RED metrics, baseline anomalies, and bounded PromQL (design §5).

Every query is pinned to the sandbox namespace. Series about excluded services
(flagd, load-generator, ...) are never returned.
"""

from __future__ import annotations

import asyncio
import statistics
from datetime import timedelta
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from firebreak.common.config import servers_config
from firebreak.common.logging import configure_logging
from firebreak.tools.common.errors import ErrorCode, ToolError, fail
from firebreak.tools.common.guard import tool_guard
from firebreak.tools.common.kube_reader import KubeReader
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.common.timerange import TimeRange, parse_range
from firebreak.tools.metrics.baselines import AppDbSettings, BaselineStore
from firebreak.tools.metrics.prom import Prometheus, check_pinned, points, step_for
from firebreak.tools.metrics.queries import red_queries
from firebreak.tools.metrics.schemas import (
    Anomaly,
    AnomalyResult,
    PromQLResult,
    PromSeries,
    RedResult,
    Series,
    Summary,
)

MAX_WINDOW = timedelta(hours=6)
MAX_SERIES = 10
CARDINALITY_CAP = 50
Z_THRESHOLD = 4.0
# (relative to median, absolute) scale floors, so a flat baseline (MAD ~ 0) can't
# turn noise into huge z-scores. p95 comes from histogram buckets (e.g. 10 -> 50 ms):
# one slow request moves an interpolated p95 by tens of ms, so below ~25 ms the
# latency scale isn't resolvable. With a 1 ms floor a healthy 5 ms service scored
# z = 275 from one slow request.
SCALE_FLOOR = {"rps": (0.1, 0.01), "error_ratio": (0.0, 0.01), "p95_ms": (0.25, 25.0)}

Service = Annotated[str, Field(description="service name, e.g. checkout")]
Start = Annotated[str, Field(description="UTC ISO-8601, e.g. 2026-10-27T05:30:00Z")]
End = Annotated[str, Field(description="UTC ISO-8601, after start; window <= 6h")]
# Module level: MCP evaluates annotations against module globals, not closures.
Expr = Annotated[
    str,
    Field(
        max_length=1000,
        description='PromQL; every selector must include k8s_namespace_name="otel-demo"',
    ),
]

INSTRUCTIONS = (
    "Sandbox metrics from Prometheus: per-service RED (rate, errors, duration), anomalies "
    "against clean-warmup baselines, and bounded PromQL pinned to the sandbox namespace."
)

MetricName = Literal["rps", "error_ratio", "p95_ms"]


UNITS = {"rps": "req/s", "error_ratio": "ratio", "p50_ms": "ms", "p95_ms": "ms", "p99_ms": "ms"}


def summarize(pts: list[tuple[int, float]]) -> Summary | None:
    if not pts:
        return None
    values = [v for _, v in pts]
    return Summary(
        min=min(values),
        max=max(values),
        mean=float(f"{statistics.fmean(values):.4g}"),
        last=values[-1],
    )


ZPoint = tuple[int, float, float]  # (seconds since start, value, robust z)


def _episodes(zs: list[ZPoint]) -> list[list[ZPoint]]:
    """Maximal runs of >= 2 consecutive points beyond |z| >= 4, all in one direction."""
    runs: list[list[ZPoint]] = []
    current: list[ZPoint] = []
    for point in zs:
        beyond = abs(point[2]) >= Z_THRESHOLD
        same_side = bool(current) and (point[2] > 0) == (current[-1][2] > 0)
        if beyond and (not current or same_side):
            current.append(point)
            continue
        if len(current) >= 2:
            runs.append(current)
        current = [point] if beyond else []
    if len(current) >= 2:
        runs.append(current)
    return runs


def strongest_episode(zs: list[ZPoint]) -> list[ZPoint] | None:
    """The sustained episode with the most extreme z. Reporting the first one instead
    let an earlier, smaller perturbation hide a real fault's onset."""
    runs = _episodes(zs)
    return max(runs, key=lambda run: max(abs(p[2]) for p in run)) if runs else None


def episodes_count(zs: list[ZPoint]) -> int:
    return len(_episodes(zs))


def robust_z(value: float, median: float, mad: float, metric: str) -> float:
    rel, absolute = SCALE_FLOOR[metric]
    scale = max(1.4826 * mad, rel * abs(median), absolute)
    return (value - median) / scale


def build_server(
    prom: Prometheus, registry: ServiceRegistry, baselines: BaselineStore, namespace: str,
    excluded: frozenset[str],
) -> MCPServer:  # fmt: skip
    server = MCPServer("metrics", instructions=INSTRUCTIONS)

    async def red_series(
        service: str, window: TimeRange, names: list[str]
    ) -> tuple[int, dict[str, list[tuple[int, float]]]]:
        step = step_for(window.seconds)
        start, end = window.start.timestamp(), window.end.timestamp()
        queries = red_queries(service, namespace)
        results = await asyncio.gather(
            *(prom.query_range(queries[n], start, end, step) for n in names)
        )
        out = {
            name: points(result[0]["values"], start)[:60] if result else []
            for name, result in zip(names, results, strict=True)
        }
        return step, out

    @server.tool()
    @tool_guard
    async def get_red(service: Service, start: Start, end: End) -> RedResult | ToolError:
        """Request rate, error ratio, and p50/p95/p99 latency for one service's server spans.

        The first metric to check for an alerting service. Each series has summary stats
        and at most 60 points. Not for comparing against normal (use detect_anomalies) or
        for arbitrary metrics (use query_promql). Cost: 5 Prometheus range queries.
        """
        name = await registry.validate(service)
        window = parse_range(start, end, MAX_WINDOW)
        step, series = await red_series(name, window, list(UNITS))
        return RedResult(
            service=name,
            start=window.start,
            end=window.end,
            step_s=step,
            series=[
                Series(name=n, unit=UNITS[n], summary=summarize(p), points=p)
                for n, p in series.items()
            ],
            note=None if series["rps"] else "no server-span traffic in this window",
        )

    @server.tool()
    @tool_guard
    async def detect_anomalies(
        service: Service, start: Start, end: End
    ) -> AnomalyResult | ToolError:
        """Which of rps, error_ratio, p95 left this service's clean-warmup baseline, and when.

        Onset is the first of 2 consecutive points with robust |z| >= 4. Use to time an
        incident and see whether a service is truly abnormal or just noisy. Needs stored
        baselines. Cost: 3 Prometheus range queries and one database read.
        """
        name = await registry.validate(service)
        window = parse_range(start, end, MAX_WINDOW)
        stored = await baselines.for_service(name)
        if not stored:
            raise fail(
                ErrorCode.not_found,
                f"no baseline stored for {name}",
                "use get_red and compare with an earlier window instead",
            )
        metrics: list[MetricName] = [m for m in ("rps", "error_ratio", "p95_ms") if m in stored]
        _, series = await red_series(name, window, list(metrics))
        anomalies: list[Anomaly] = []
        checked: list[str] = []
        for metric in metrics:
            pts = series[metric]
            if not pts:
                continue
            checked.append(metric)
            base = stored[metric]
            zs = [(t, v, robust_z(v, base.median, base.mad, metric)) for t, v in pts]
            episode = strongest_episode(zs)
            if episode is None:
                continue
            onset, extreme = episode[0], max(episode, key=lambda x: abs(x[2]))
            anomalies.append(
                Anomaly(
                    metric=metric,
                    direction="up" if onset[2] > 0 else "down",
                    onset=window.start + timedelta(seconds=onset[0]),
                    robust_z=round(extreme[2], 1),
                    baseline_median=float(f"{base.median:.4g}"),
                    observed_extreme=extreme[1],
                    episodes=episodes_count(zs),
                )
            )
        any_base = next(iter(stored.values()))
        return AnomalyResult(
            service=name,
            start=window.start,
            end=window.end,
            baseline_window=(any_base.window_start, any_base.window_end),
            anomalies=anomalies,
            checked=checked,
        )

    @server.tool()
    @tool_guard
    async def query_promql(
        expr: Expr,
        start: Start,
        end: End,
        step: Annotated[int, Field(ge=15, le=3600, description="step in seconds")] = 60,
    ) -> PromQLResult | ToolError:
        """Run a bounded PromQL range query over sandbox metrics.

        For questions get_red can't answer (pod CPU, memory, client-side latency per
        span name, kafka lag). Every selector must pin the sandbox namespace; aggregate
        with sum by (...) to stay under 10 series. Returns at most 10 series x 60 points.
        Cost: one parse plus one range query; prefer get_red when it suffices.
        """
        window = parse_range(start, end, MAX_WINDOW)
        check_pinned(await prom.parse(expr), namespace)
        eff_step = max(step, step_for(window.seconds))
        begin = window.start.timestamp()
        result = await prom.query_range(expr, begin, window.end.timestamp(), eff_step)
        visible = [
            r
            for r in result
            if not (
                {r["metric"].get("service_name"), r["metric"].get("k8s_deployment_name")} & excluded
            )
        ]
        if len(visible) > CARDINALITY_CAP:
            raise fail(
                ErrorCode.too_many_series,
                f"query matched {len(visible)} series (cap {CARDINALITY_CAP})",
                "aggregate, e.g. sum by (service_name) (...), or add label filters",
            )
        series = []
        for r in visible:
            pts = points(r["values"], begin)[:60]
            labels = {k: v for k, v in r["metric"].items() if k != "__name__"}
            series.append(
                PromSeries(
                    labels=dict(sorted(labels.items())[:12]), summary=summarize(pts), points=pts
                )
            )
        series.sort(key=lambda s: s.summary.max if s.summary else float("-inf"), reverse=True)
        return PromQLResult(
            expr=expr,
            start=window.start,
            end=window.end,
            step_s=eff_step,
            total_series=len(series),
            series=series[:MAX_SERIES],
            truncated=len(series) > MAX_SERIES,
        )

    return server


def main() -> None:
    configure_logging()
    cfg = servers_config()
    reader = KubeReader(cfg.namespace)
    registry = ServiceRegistry(reader.deployment_names, cfg.excluded_services)
    store = BaselineStore(AppDbSettings().conninfo())  # type: ignore[call-arg]
    server = build_server(
        Prometheus(cfg.backends.prometheus_url),
        registry,
        store,
        cfg.namespace,
        cfg.excluded_services,
    )
    server.run("streamable-http", host="127.0.0.1", port=cfg.servers["metrics"].port)


if __name__ == "__main__":
    main()
