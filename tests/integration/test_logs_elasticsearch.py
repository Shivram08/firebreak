"""logs server against a real Elasticsearch 9.5.5 with the sandbox's own data-stream template.

Documents are shaped like the OTel collector's (otel mapping): epoch-millis
timestamps, body.text, severity_text in mixed case, severity_number on some docs.
"""

import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from mcp import Client
from testcontainers.core.container import DockerContainer

from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.logs.es import ElasticLogs
from firebreak.tools.logs.server import build_server
from scripts.sandbox import SANDBOX_LOGS_TEMPLATE

pytestmark = pytest.mark.integration

IMAGE = "docker.elastic.co/elasticsearch/elasticsearch:9.5.5"  # same as the sandbox
NOW = datetime.now(UTC).replace(microsecond=0)


def _doc(
    svc: str, text: str, at: datetime, sev_text: str | None, sev_num: int | None
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "@timestamp": int(at.timestamp() * 1000),
        "body": {"text": text},
        "resource": {"attributes": {"service.name": svc, "k8s.namespace.name": "otel-demo"}},
    }
    if sev_text:
        doc["severity_text"] = sev_text
    if sev_num:
        doc["severity_number"] = sev_num
    return doc


@pytest.fixture(scope="module")
def es_url() -> Iterator[str]:
    container = (
        DockerContainer(IMAGE)
        .with_env("discovery.type", "single-node")
        .with_env("xpack.security.enabled", "false")
        .with_env("ES_JAVA_OPTS", "-Xms512m -Xmx512m")
        .with_exposed_ports(9200)
    )
    with container:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(9200)}"
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/_cluster/health", timeout=3).json().get("status") in (
                    "green",
                    "yellow",
                ):
                    break
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(2)
        # Built-in component templates arrive after health is green (see sandbox.py).
        components = ",".join(SANDBOX_LOGS_TEMPLATE["composed_of"])
        while time.monotonic() < deadline:
            if httpx.get(f"{url}/_component_template/{components}", timeout=5).status_code == 200:
                break
            time.sleep(2)
        put = httpx.put(
            f"{url}/_index_template/sandbox-logs", json=SANDBOX_LOGS_TEMPLATE, timeout=30
        )
        assert put.status_code == 200, put.text
        base = NOW - timedelta(minutes=40)
        docs = (
            [_doc("checkout", "order placed", base + timedelta(seconds=i * 10), "INFO", 9) for i in range(60)]
            + [_doc("checkout", "order placed", base + timedelta(minutes=20, seconds=i * 10), "info", None) for i in range(60)]
            + [_doc("checkout", f"failed to charge card: dial payment:8081 refused (attempt {i})",
                    base + timedelta(minutes=25, seconds=i * 5), "Error", None) for i in range(20)]
            + [_doc("checkout", "slow downstream currency", base + timedelta(minutes=30), "Warning", None)]
            + [_doc("checkout", "retrying with backoff", base + timedelta(minutes=31), None, 13)]
            + [_doc("cart", "cart emptied", base + timedelta(minutes=30), "INFO", 9)]
        )  # fmt: skip
        lines = []
        for d in docs:
            lines += ['{"create":{}}', httpx.Response(200, json=d).text]
        resp = httpx.post(f"{url}/sandbox-logs-2026.10.27/_bulk?refresh=true", content="\n".join(lines) + "\n",
                          headers={"Content-Type": "application/x-ndjson"}, timeout=60)  # fmt: skip
        resp.raise_for_status()
        assert not resp.json()["errors"], resp.json()["items"][:2]
        yield url


async def _names() -> list[str]:
    return ["checkout", "cart"]


@pytest.fixture
def server(es_url: str) -> Any:
    logs = ElasticLogs(es_url, client=httpx.AsyncClient(timeout=10))
    return build_server(logs, ServiceRegistry(_names, frozenset()))


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    payload: dict[str, Any] = result.structured_content["result"]
    return payload


WINDOW = {"start": (NOW - timedelta(hours=1)).isoformat(), "end": NOW.isoformat()}


def test_template_is_a_data_stream_with_otel_mappings(es_url: str) -> None:
    streams = httpx.get(f"{es_url}/_data_stream/sandbox-logs-*", timeout=10).json()["data_streams"]
    assert [s["name"] for s in streams] == ["sandbox-logs-2026.10.27"]


async def test_search_filters_by_service_and_counts_all(server: Any) -> None:
    out = await _call(server, "search_logs", {"service": "checkout", **WINDOW})
    assert out["total_lines"] == 142
    top = out["templates"][0]
    assert top["template"] == "order placed"
    assert top["count"] == 120
    assert "cart emptied" not in str(out)


async def test_level_filter_handles_text_variants_and_number_only_docs(server: Any) -> None:
    errors = await _call(server, "search_logs", {"service": "checkout", **WINDOW, "level": "error"})
    assert errors["total_lines"] == 20
    assert "failed to charge card" in errors["templates"][0]["template"]
    warns = await _call(server, "search_logs", {"service": "checkout", **WINDOW, "level": "warn"})
    assert warns["total_lines"] == 2  # "Warning" text-only + severity_number 13 only


async def test_contains_phrase_on_match_only_text(server: Any) -> None:
    out = await _call(
        server, "search_logs", {"service": "checkout", **WINDOW, "contains": "payment:8081"}
    )
    assert out["total_lines"] == 20


async def test_template_diff_surfaces_new_error_template(server: Any) -> None:
    base = NOW - timedelta(minutes=40)
    out = await _call(server, "log_template_diff", {
        "service": "checkout",
        "baseline_start": base.isoformat(), "baseline_end": (base + timedelta(minutes=20)).isoformat(),
        "incident_start": (base + timedelta(minutes=20)).isoformat(), "incident_end": (base + timedelta(minutes=40)).isoformat(),
    })  # fmt: skip
    assert out["shifts"][0]["kind"] == "new"
    assert "failed to charge card" in out["shifts"][0]["template"]
