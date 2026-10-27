"""topology server: read-only query set (ADR 0003) and tool shapes over a fake store."""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp import Client

from firebreak.tools.common.guard import MAX_RESULT_BYTES
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.topology.schemas import BlastRadius, Dependencies, SharedDependencies
from firebreak.tools.topology.server import QUERIES, build_server

pytestmark = pytest.mark.unit

WRITE_CLAUSES = re.compile(
    r"\b(CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|LOAD|CALL|FOREACH)\b", re.IGNORECASE
)


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_every_query_is_read_only(name: str) -> None:
    assert not WRITE_CLAUSES.search(QUERIES[name]), QUERIES[name]
    assert "$" in QUERIES[name] or name == "snapshot"  # parameters, never interpolation


def test_query_set_is_fixed() -> None:
    assert set(QUERIES) == {
        "downstream_1", "downstream_2", "downstream_3",
        "upstream_1", "upstream_2", "upstream_3",
        "shared", "blast_radius", "snapshot",
    }  # fmt: skip


class FakeStore:
    def __init__(self, snapshot_age: timedelta = timedelta(minutes=1)) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.age = snapshot_age

    async def run(self, name: str, **params: Any) -> list[dict[str, Any]]:
        self.calls.append((name, params))
        if name.startswith("downstream"):
            return [
                {
                    "caller": "checkout",
                    "callee": "payment",
                    "rps": 0.07,
                    "error_ratio": 0.5,
                    "p95_ms": 1500.0,
                }
            ]
        if name.startswith("upstream"):
            return [
                {
                    "caller": "frontend",
                    "callee": "checkout",
                    "rps": 0.07,
                    "error_ratio": 0.0,
                    "p95_ms": 300.0,
                }
            ]
        if name == "shared":
            return [{"service": "product-catalog", "callers": ["frontend", "checkout"]}]
        if name == "blast_radius":
            return [{"service": "frontend", "hops": 1}, {"service": "frontend-proxy", "hops": 2}]
        return []

    async def snapshot_at(self) -> datetime:
        return datetime.now(UTC) - self.age


async def _names() -> list[str]:
    return ["checkout", "frontend", "payment", "flagd"]


def _server(store: FakeStore) -> Any:
    return build_server(store, ServiceRegistry(_names, frozenset({"flagd"})))  # type: ignore[arg-type]


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    assert not result.is_error, result.content
    payload: dict[str, Any] = result.structured_content["result"]
    assert len(json.dumps(payload).encode()) <= MAX_RESULT_BYTES
    return payload


async def test_both_directions_query_each_side_at_requested_depth() -> None:
    store = FakeStore()
    out = Dependencies.model_validate(
        await _call(_server(store), "get_dependencies", {"service": "checkout", "depth": 2})
    )
    assert [c[0] for c in store.calls if c[0] != "snapshot"] == ["downstream_2", "upstream_2"]
    assert out.nodes == ["checkout", "frontend", "payment"]
    assert not out.stale


async def test_depth_above_three_is_rejected_by_schema() -> None:
    async with Client(_server(FakeStore())) as c:
        result = await c.call_tool("get_dependencies", {"service": "checkout", "depth": 4})
    assert result.is_error


async def test_stale_snapshot_is_flagged() -> None:
    out = BlastRadius.model_validate(
        await _call(_server(FakeStore(timedelta(hours=1))), "blast_radius", {"service": "checkout"})
    )
    assert out.stale
    assert [d.service for d in out.dependents] == ["frontend", "frontend-proxy"]


async def test_shared_dependencies_validates_every_input() -> None:
    out = SharedDependencies.model_validate(
        await _call(
            _server(FakeStore()), "find_shared_dependencies", {"services": ["checkout", "frontend"]}
        )
    )
    assert out.shared[0].service == "product-catalog"
    err = await _call(
        _server(FakeStore()), "find_shared_dependencies", {"services": ["checkout", "flagd"]}
    )
    assert err["code"] == "unknown_service"
