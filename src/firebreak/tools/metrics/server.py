"""metrics MCP server: RED metrics, baseline anomalies, and bounded PromQL (design §5).

Every query is pinned to the sandbox namespace. Series about excluded services
(flagd, load-generator, ...) are never returned.
"""

from __future__ import annotations

import asyncio
import itertools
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
CALLS = "traces_span_metrics_calls_total"
BUCKETS = "traces_span_metrics_duration_milliseconds_bucket"
# Scale floors keep a flat baseline (MAD = 0) from turning noise into huge z-scores.
SCALE_FLOOR = {"rps": (0.1, 0.01), "error_ratio": (0.0, 0.01), "p95_ms": (0.1, 1.0)}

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


def red_queries(service: str, namespace: str) -> dict[str, str]:
    sel = f'service_name="{service}",span_kind="SPAN_KIND_SERVER",k8s_namespace_name="{namespace}"'
    total = f"sum(rate({CALLS}{{{sel}}}[2m]))"
    errors = f'sum(rate({CALLS}{{{sel},status_code="STATUS_CODE_ERROR"}}[2m]))'
    quantile = "histogram_quantile({q}, sum by (le) (rate(" + BUCKETS + "{{" + sel + "}}[2m])))"
    return {
        "rps": total,
        "error_ratio": f"({errors} or 0 * {total}) / {total}",
        "p50_ms": quantile.format(q=0.5),
        "p95_ms": quantile.format(q=0.95),
        "p99_ms": quantile.format(q=0.99),
    }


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
            onset = next(
                (
                    a
                    for a, b in itertools.pairwise(zs)
                    if abs(a[2]) >= Z_THRESHOLD
                    and abs(b[2]) >= Z_THRESHOLD
                    and (a[2] > 0) == (b[2] > 0)
                ),
                None,
            )
            if onset is None:
                continue
            extreme = max(zs, key=lambda x: abs(x[2]))
            anomalies.append(
                Anomaly(
                    metric=metric,
                    direction="up" if onset[2] > 0 else "down",
                    onset=window.start + timedelta(seconds=onset[0]),
                    robust_z=round(extreme[2], 1),
                    baseline_median=float(f"{base.median:.4g}"),
                    observed_extreme=extreme[1],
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
