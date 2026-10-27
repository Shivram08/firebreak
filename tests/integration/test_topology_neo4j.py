"""topology against a real Neo4j: pipeline writes, server reads, READ sessions can't write."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import neo4j
import pytest
from mcp import Client
from testcontainers.community.neo4j import Neo4jContainer

from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.topology.server import TopologyStore, build_server
from pipelines.build_topology import Edge, build_edges, write_snapshot

pytestmark = pytest.mark.integration

IMAGE = "neo4j:5.26.12-community"  # same as infra/docker/compose.yaml
PASSWORD = "test-password-123"


@pytest.fixture(scope="module")
def neo() -> Iterator[str]:
    with Neo4jContainer(IMAGE, password=PASSWORD) as container:
        uri = container.get_connection_url()
        deps = [
            {"parent": "frontend-proxy", "child": "frontend", "callCount": 900},
            {"parent": "frontend", "child": "checkout", "callCount": 60},
            {"parent": "frontend", "child": "product-catalog", "callCount": 600},
            {"parent": "checkout", "child": "product-catalog", "callCount": 90},
            {"parent": "checkout", "child": "shipping", "callCount": 60},
            {"parent": "shipping", "child": "quote", "callCount": 60},
            {"parent": "cart", "child": "flagd", "callCount": 30},
            {"parent": "checkout", "child": "checkout", "callCount": 500},
        ]
        stats = {"product-catalog": (0.0, 97.0), "quote": (0.6, 2.0)}
        edges = build_edges(deps, stats, 900, frozenset({"flagd"}))
        assert write_snapshot(uri, PASSWORD, edges, datetime.now(UTC)) == len(edges)
        yield uri


def test_pipeline_drops_self_loops_and_excluded() -> None:
    edges = build_edges(
        [{"parent": "a", "child": "a", "callCount": 9}, {"parent": "a", "child": "flagd", "callCount": 9},
         {"parent": "a", "child": "b", "callCount": 90}],
        {"b": (0.1, 5.0)}, 900, frozenset({"flagd"}),
    )  # fmt: skip
    assert edges == [Edge("a", "b", 90, 0.1, 0.1, 5.0)]


def test_snapshot_replaces_previous_edges(neo: str) -> None:
    one = [Edge("x", "y", 1, 0.0, None, None)]
    assert write_snapshot(neo, PASSWORD, one, datetime.now(UTC)) == 1
    # restore the full graph for the other tests
    deps = [{"parent": "frontend", "child": "checkout", "callCount": 60}]
    assert (
        write_snapshot(neo, PASSWORD, build_edges(deps, {}, 900, frozenset()), datetime.now(UTC))
        == 1
    )


@pytest.fixture
async def server(neo: str) -> Any:
    write_snapshot(neo, PASSWORD, build_edges([
        {"parent": "frontend-proxy", "child": "frontend", "callCount": 900},
        {"parent": "frontend", "child": "checkout", "callCount": 60},
        {"parent": "frontend", "child": "product-catalog", "callCount": 600},
        {"parent": "checkout", "child": "product-catalog", "callCount": 90},
        {"parent": "checkout", "child": "shipping", "callCount": 60},
        {"parent": "shipping", "child": "quote", "callCount": 60},
    ], {"quote": (0.6, 2.0)}, 900, frozenset()), datetime.now(UTC))  # fmt: skip
    driver = neo4j.AsyncGraphDatabase.driver(neo, auth=("neo4j", PASSWORD))

    async def names() -> list[str]:
        return ["frontend-proxy", "frontend", "checkout", "product-catalog", "shipping", "quote"]

    yield build_server(TopologyStore(driver), ServiceRegistry(names, frozenset()))
    await driver.close()


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    payload: dict[str, Any] = result.structured_content["result"]
    return payload


async def test_upstream_of_a_leaf_reaches_the_edge(server: Any) -> None:
    out = await _call(
        server, "get_dependencies", {"service": "quote", "direction": "upstream", "depth": 3}
    )
    assert out["nodes"] == ["checkout", "frontend", "quote", "shipping"]
    quote_edge = next(e for e in out["edges"] if e["callee"] == "quote")
    assert quote_edge["error_ratio"] == 0.6
    assert not out["stale"]


async def test_shared_dependency_and_blast_radius(server: Any) -> None:
    shared = await _call(server, "find_shared_dependencies", {"services": ["frontend", "checkout"]})
    # Within 3 hops both reach product-catalog, and shipping/quote via checkout.
    assert [s["service"] for s in shared["shared"]] == ["product-catalog", "quote", "shipping"]
    radius = await _call(server, "blast_radius", {"service": "quote"})
    assert [(d["service"], d["hops"]) for d in radius["dependents"]] == [
        ("shipping", 1),
        ("checkout", 2),
        ("frontend", 3),
        ("frontend-proxy", 4),
    ]


async def test_read_session_refuses_writes(neo: str) -> None:
    driver = neo4j.AsyncGraphDatabase.driver(neo, auth=("neo4j", PASSWORD))
    try:
        async with driver.session(default_access_mode=neo4j.READ_ACCESS) as session:

            async def write(tx: neo4j.AsyncManagedTransaction) -> None:
                await (await tx.run("CREATE (:Service {name: 'evil'})")).consume()

            with pytest.raises(neo4j.exceptions.ClientError):
                await session.execute_read(write)
    finally:
        await driver.close()
