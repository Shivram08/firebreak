"""knowledge server against a real Qdrant with read-only and full API keys."""

import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from mcp import Client
from qdrant_client import AsyncQdrantClient, QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse
from testcontainers.core.container import DockerContainer

from firebreak.tools.knowledge.server import build_server
from pipelines.index_runbooks import index

pytestmark = [pytest.mark.integration, pytest.mark.filterwarnings("ignore:Api key is used")]

IMAGE = "qdrant/qdrant:v1.20.0"  # same as infra/docker/compose.yaml
FULL, READ_ONLY = "full-key-123", "read-key-456"


@pytest.fixture(scope="module")
def qdrant_url() -> Iterator[str]:
    container = (
        DockerContainer(IMAGE)
        .with_env("QDRANT__SERVICE__API_KEY", FULL)
        .with_env("QDRANT__SERVICE__READ_ONLY_API_KEY", READ_ONLY)
        .with_exposed_ports(6333)
    )
    with container:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(6333)}"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/readyz", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        assert index(QdrantClient(url=url, api_key=FULL)) == 28
        yield url


@pytest.fixture
async def server(qdrant_url: str) -> Any:
    reader = AsyncQdrantClient(url=qdrant_url, api_key=READ_ONLY)
    writer = AsyncQdrantClient(url=qdrant_url, api_key=FULL)
    yield build_server(reader, writer)
    await reader.close()
    await writer.close()


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    payload: dict[str, Any] = result.structured_content["result"]
    return payload


async def test_search_runbooks_ranks_the_matching_class_first(server: Any) -> None:
    out = await _call(
        server, "search_runbooks", {"query": "new release crash loops right after the rollout"}
    )
    assert out["hits"][0]["fault_class"] == "deploy_regression"


async def test_postmortem_round_trip_and_class_filter(server: Any) -> None:
    pm = {
        "incident_id": "it-1", "fault_class": "dependency_failure", "service": "quote",
        "symptoms": "shipping errors; quote had zero ready replicas", "root_cause": "quote scaled to zero",
        "action": "scale_deployment", "verification": "recovered", "summary": "scaled quote back; pager 415-555-0100",
    }  # fmt: skip
    written = await _call(server, "write_postmortem", {"postmortem": pm})
    assert written["collection"] == "postmortems"
    found = await _call(
        server,
        "search_postmortems",
        {"query": "shipping failing", "fault_class": "dependency_failure"},
    )
    assert found["hits"][0]["incident_id"] == "it-1"
    assert "555-0100" not in found["hits"][0]["summary"]  # scrubbed on write
    other = await _call(
        server, "search_postmortems", {"query": "shipping failing", "fault_class": "flag"}
    )
    assert other["hits"] == []


async def test_search_without_collection_is_tool_error(qdrant_url: str) -> None:
    QdrantClient(url=qdrant_url, api_key=FULL).delete_collection("postmortems")
    reader = AsyncQdrantClient(url=qdrant_url, api_key=READ_ONLY)
    server = build_server(reader, None)
    out = await _call(server, "search_postmortems", {"query": "anything at all"})
    assert out["code"] == "not_found"
    no_writer = await _call(server, "write_postmortem", {"postmortem": {
        "incident_id": "x", "fault_class": "flag", "service": "s", "symptoms": "s", "root_cause": "r",
        "action": "escalate", "verification": "n/a", "summary": "s"}})  # fmt: skip
    assert no_writer["code"] == "backend_error"
    await reader.close()


def test_read_only_key_cannot_write(qdrant_url: str) -> None:
    reader = QdrantClient(url=qdrant_url, api_key=READ_ONLY)
    with pytest.raises(UnexpectedResponse) as exc:
        reader.upsert("runbooks", points=[models.PointStruct(id=1, vector=[0.0] * 384, payload={})])
    assert exc.value.status_code == 403
    with pytest.raises(UnexpectedResponse):
        reader.delete_collection("runbooks")
