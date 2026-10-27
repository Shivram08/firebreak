"""metrics server against a real Prometheus (testcontainer) scraping itself.

Two scrape jobs carry sandbox-style labels: one pinned to otel-demo, one to
chaos-mesh. That exercises the real parse_query pin, range queries, the
cardinality cap, and error mapping without needing span metrics.
"""

import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client
from testcontainers.core.container import DockerContainer

from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.metrics.prom import Prometheus
from firebreak.tools.metrics.server import build_server

pytestmark = pytest.mark.integration

IMAGE = "quay.io/prometheus/prometheus:v3.14.0"  # same as the demo chart
CONFIG = """
global: {scrape_interval: 1s}
scrape_configs:
  - job_name: sandbox
    static_configs:
      - targets: ["localhost:9090"]
        labels: {k8s_namespace_name: otel-demo, service_name: checkout}
  - job_name: chaos
    static_configs:
      - targets: ["localhost:9090"]
        labels: {k8s_namespace_name: chaos-mesh, service_name: chaos-controller}
"""


@pytest.fixture(scope="module")
def prom_url() -> Iterator[str]:
    cfg_dir = Path(tempfile.mkdtemp())
    (cfg_dir / "prometheus.yml").write_text(CONFIG, encoding="utf-8")
    container = (
        DockerContainer(IMAGE)
        .with_volume_mapping(str(cfg_dir), "/etc/prometheus", "ro")
        .with_command("--config.file=/etc/prometheus/prometheus.yml")
        .with_exposed_ports(9090)
    )
    with container:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(9090)}"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                q = httpx.get(
                    f"{url}/api/v1/query", params={"query": "count(up)"}, timeout=2
                ).json()
                if q["data"]["result"] and float(q["data"]["result"][0]["value"][1]) >= 2:
                    break
            except (httpx.HTTPError, KeyError, ValueError):
                pass
            time.sleep(1)
        time.sleep(5)  # a few samples per series
        yield url


async def _names() -> list[str]:
    return ["checkout"]


class NoBaselines:
    async def for_service(self, service: str) -> dict[str, Any]:
        return {}


@pytest.fixture
def server(prom_url: str) -> Any:
    return build_server(
        Prometheus(prom_url),
        ServiceRegistry(_names, frozenset()),
        NoBaselines(),  # type: ignore[arg-type]
        "otel-demo",
        frozenset(),
    )


def _window() -> dict[str, str]:
    end = datetime.now(UTC)
    return {"start": (end - timedelta(minutes=5)).isoformat(), "end": end.isoformat()}


async def _call(server: Any, expr: str) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool("query_promql", {"expr": expr, **_window(), "step": 15})
    payload: dict[str, Any] = result.structured_content["result"]
    return payload


async def test_pinned_query_returns_sandbox_series_only(server: Any) -> None:
    out = await _call(server, 'sum by (job) (up{k8s_namespace_name="otel-demo"})')
    assert [s["labels"] for s in out["series"]] == [{"job": "sandbox"}]
    assert out["series"][0]["summary"]["max"] == 1.0


@pytest.mark.parametrize(
    "expr",
    [
        "up",
        'up{k8s_namespace_name="chaos-mesh"}',
        'up{k8s_namespace_name=~".+"}',
        'up{k8s_namespace_name="otel-demo"} + on() group_left count(up)',
        'rate(prometheus_http_requests_total{k8s_namespace_name!="otel-demo"}[1m])',
    ],
)
async def test_unpinned_selectors_rejected_by_real_parser(server: Any, expr: str) -> None:
    assert (await _call(server, expr))["code"] == "forbidden_query"


async def test_cardinality_cap_against_real_series(server: Any) -> None:
    out = await _call(server, '{k8s_namespace_name="otel-demo", __name__=~"prometheus_.+"}')
    assert out["code"] == "too_many_series"


async def test_syntax_error_is_tool_error(server: Any) -> None:
    out = await _call(server, "sum(rate(")
    assert out["code"] == "invalid_args"


async def test_get_red_without_span_metrics_reports_no_traffic(server: Any) -> None:
    async with Client(server) as c:
        result = await c.call_tool("get_red", {"service": "checkout", **_window()})
    out = result.structured_content["result"]
    assert out["note"] == "no server-span traffic in this window"
    assert all(s["summary"] is None for s in out["series"])
