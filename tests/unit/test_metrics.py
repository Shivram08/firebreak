"""metrics server over a fake Prometheus and baseline store."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp import Client

from firebreak.tools.common.errors import ToolCallError
from firebreak.tools.common.guard import MAX_RESULT_BYTES
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.metrics.baselines import Baseline
from firebreak.tools.metrics.prom import check_pinned, points, selectors, step_for
from firebreak.tools.metrics.queries import red_queries
from firebreak.tools.metrics.schemas import AnomalyResult, PromQLResult, RedResult
from firebreak.tools.metrics.server import build_server, robust_z

pytestmark = pytest.mark.unit

NS = "otel-demo"
END = datetime.now(UTC).replace(microsecond=0)
START = END - timedelta(minutes=30)


def _selector(name: str, matchers: list[tuple[str, str, str]]) -> dict[str, Any]:
    return {
        "type": "vectorSelector",
        "name": name,
        "matchers": [{"name": n, "type": t, "value": v} for n, t, v in matchers]
        + [{"name": "__name__", "type": "=", "value": name}],
    }


PINNED = ("k8s_namespace_name", "=", NS)


def test_check_pinned_accepts_nested_pinned_selectors() -> None:
    tree = {
        "type": "binaryExpr",
        "lhs": {
            "type": "call",
            "args": [
                {
                    "type": "matrixSelector",
                    "matchers": [{"name": "k8s_namespace_name", "type": "=", "value": NS}],
                }
            ],
        },
        "rhs": _selector("up", [PINNED]),
    }
    check_pinned(tree, NS)
    assert len(selectors(tree)) == 2


@pytest.mark.parametrize(
    "matchers",
    [
        [],
        [("k8s_namespace_name", "=~", "otel-demo|chaos-mesh")],
        [("k8s_namespace_name", "!=", "chaos-mesh")],
        [("k8s_namespace_name", "=", "chaos-mesh")],
    ],
)
def test_check_pinned_rejects_unpinned_or_loose_matchers(
    matchers: list[tuple[str, str, str]],
) -> None:
    tree = {"type": "binaryExpr", "lhs": _selector("up", [PINNED]), "rhs": _selector("x", matchers)}
    with pytest.raises(ToolCallError) as exc:
        check_pinned(tree, NS)
    assert exc.value.error.code == "forbidden_query"


def test_check_pinned_rejects_constant_only_query() -> None:
    with pytest.raises(ToolCallError):
        check_pinned({"type": "numberLiteral", "val": "1"}, NS)


def test_red_queries_are_pinned_to_server_spans() -> None:
    for expr in red_queries("checkout", NS).values():
        assert 'k8s_namespace_name="otel-demo"' in expr
        assert 'span_kind="SPAN_KIND_SERVER"' in expr


def test_points_drop_nan_and_round() -> None:
    assert points([[100, "1.23456789"], [130, "NaN"], [160, "+Inf"]], 100) == [(0, 1.235)]
    assert step_for(30 * 60) == 30
    assert step_for(60) == 15


def test_robust_z_floors_flat_baselines() -> None:
    # MAD 0 would make any wiggle infinite; the floor keeps a 1-point error blip modest.
    assert robust_z(0.02, 0.0, 0.0, "error_ratio") == pytest.approx(2.0)
    assert robust_z(500, 50, 0.0, "p95_ms") == pytest.approx(18.0)  # floor 25 ms
    # healthy 5 ms service, one slow request lifts p95 to 45 ms: not anomalous
    assert abs(robust_z(45, 5.2, 0.4, "p95_ms")) < 4


class FakeProm:
    def __init__(
        self,
        series: dict[str, list[float]],
        tree: dict[str, Any] | None = None,
        raw: list[dict[str, Any]] | None = None,
    ) -> None:
        self.series = series
        self.tree = tree or _selector("up", [PINNED])
        self.raw = raw

    async def parse(self, expr: str) -> dict[str, Any]:
        return self.tree

    async def query_range(
        self, expr: str, start: float, end: float, step: int
    ) -> list[dict[str, Any]]:
        if self.raw is not None:
            return self.raw
        for key, values in self.series.items():
            if key in expr:
                return [
                    {
                        "metric": {},
                        "values": [[start + i * step, str(v)] for i, v in enumerate(values)],
                    }
                ]
        return []


class FakeBaselines:
    def __init__(self, stored: dict[str, Baseline]) -> None:
        self.stored = stored

    async def for_service(self, service: str) -> dict[str, Baseline]:
        return self.stored


async def _names() -> list[str]:
    return ["checkout", "flagd"]


def _server(prom: FakeProm, stored: dict[str, Baseline] | None = None) -> Any:
    return build_server(
        prom,
        ServiceRegistry(_names, frozenset({"flagd"})),
        FakeBaselines(stored or {}),  # type: ignore[arg-type]
        NS,
        frozenset({"flagd"}),
    )


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    assert not result.is_error, result.content
    payload: dict[str, Any] = result.structured_content["result"]
    assert len(json.dumps(payload).encode()) <= MAX_RESULT_BYTES
    return payload


WINDOW = {"start": START.isoformat(), "end": END.isoformat()}


async def test_get_red_returns_bounded_series() -> None:
    prom = FakeProm(
        {
            "histogram_quantile(0.95": [10.0] * 200,
            "sum(rate(traces_span_metrics_calls_total": [2.0] * 200,
        }
    )
    out = RedResult.model_validate(
        await _call(_server(prom), "get_red", {"service": "checkout", **WINDOW})
    )
    by_name = {s.name: s for s in out.series}
    assert len(by_name["p95_ms"].points) == 60
    assert by_name["p95_ms"].summary is not None
    assert by_name["p95_ms"].summary.max == 10.0


async def test_get_red_rejects_excluded_service() -> None:
    out = await _call(_server(FakeProm({})), "get_red", {"service": "flagd", **WINDOW})
    assert out["code"] == "unknown_service"


def _baseline(metric: str, median: float, mad: float) -> Baseline:
    return Baseline(metric, median, mad, START - timedelta(hours=2), START - timedelta(hours=1))


async def test_detect_anomalies_finds_onset_of_latency_jump() -> None:
    latency = [20.0] * 20 + [400.0] * 40
    prom = FakeProm({"histogram_quantile(0.95": latency})
    out = AnomalyResult.model_validate(
        await _call(
            _server(prom, {"p95_ms": _baseline("p95_ms", 20, 3)}),
            "detect_anomalies",
            {"service": "checkout", **WINDOW},
        )
    )
    (anomaly,) = out.anomalies
    assert anomaly.metric == "p95_ms"
    assert anomaly.direction == "up"
    assert anomaly.onset == START + timedelta(seconds=20 * 30)  # step is 30 s for a 30 min window
    assert anomaly.observed_extreme == 400.0


async def test_detect_anomalies_ignores_single_point_spikes() -> None:
    latency = [20.0] * 30 + [500.0] + [20.0] * 29
    prom = FakeProm({"histogram_quantile(0.95": latency})
    out = AnomalyResult.model_validate(
        await _call(
            _server(prom, {"p95_ms": _baseline("p95_ms", 20, 3)}),
            "detect_anomalies",
            {"service": "checkout", **WINDOW},
        )
    )
    assert out.anomalies == []
    assert out.checked == ["p95_ms"]


async def test_detect_anomalies_without_baseline_is_tool_error() -> None:
    out = await _call(_server(FakeProm({})), "detect_anomalies", {"service": "checkout", **WINDOW})
    assert out["code"] == "not_found"
    assert out["hint"]


async def test_query_promql_caps_series_and_hides_excluded() -> None:
    raw = [
        {
            "metric": {"service_name": f"svc{i}", "x": "y" * 50},
            "values": [[START.timestamp() + j, str(i)] for j in range(0, 1800, 30)],
        }
        for i in range(30)
    ] + [{"metric": {"service_name": "flagd"}, "values": [[START.timestamp(), "999"]]}]
    out = PromQLResult.model_validate(
        await _call(_server(FakeProm({}, raw=raw)), "query_promql", {"expr": "q", **WINDOW})
    )
    assert out.total_series == 30
    assert len(out.series) == 10
    assert out.truncated
    assert all(s.labels.get("service_name") != "flagd" for s in out.series)
    assert out.series[0].labels["service_name"] == "svc29"  # sorted by max, desc


async def test_query_promql_rejects_high_cardinality() -> None:
    raw = [{"metric": {"i": str(i)}, "values": [[START.timestamp(), "1"]]} for i in range(51)]
    out = await _call(_server(FakeProm({}, raw=raw)), "query_promql", {"expr": "q", **WINDOW})
    assert out["code"] == "too_many_series"


async def test_query_promql_rejects_unpinned_before_querying() -> None:
    prom = FakeProm({}, tree=_selector("up", []), raw=[{"metric": {}, "values": []}])
    out = await _call(_server(prom), "query_promql", {"expr": "up", **WINDOW})
    assert out["code"] == "forbidden_query"


async def test_detect_anomalies_reports_the_strongest_episode_not_the_first() -> None:
    # A small sustained bump early, then the real incident later in the window.
    latency = [20.0] * 10 + [150.0] * 5 + [20.0] * 15 + [900.0] * 30
    prom = FakeProm({"histogram_quantile(0.95": latency})
    out = AnomalyResult.model_validate(
        await _call(
            _server(prom, {"p95_ms": _baseline("p95_ms", 20, 3)}),
            "detect_anomalies",
            {"service": "checkout", **WINDOW},
        )
    )
    (anomaly,) = out.anomalies
    assert anomaly.onset == START + timedelta(seconds=30 * 30)  # the 900 ms episode
    assert anomaly.episodes == 2
    assert anomaly.observed_extreme == 900.0
