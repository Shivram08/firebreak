"""topology MCP server: dependency graph reads over Neo4j (design §5, ADR 0003).

Read-only by construction: agents never send Cypher. Every query is a fixed
string in `QUERIES`, run in a READ-mode session with parameters only. Cypher
can't parameterize a variable-length bound, so each depth has its own query.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import neo4j
from mcp.server.mcpserver import MCPServer
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from firebreak.common.config import servers_config
from firebreak.common.logging import configure_logging
from firebreak.tools.common.errors import ErrorCode, ToolError, fail
from firebreak.tools.common.guard import tool_guard
from firebreak.tools.common.kube_reader import KubeReader
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.topology.schemas import (
    BlastRadius,
    Dependencies,
    Dependent,
    Edge,
    SharedDependencies,
    SharedDependency,
)

STALE_AFTER = timedelta(minutes=15)
QUERY_TIMEOUT_S = 10.0

_EDGES = (
    "UNWIND relationships(p) AS r WITH DISTINCT r "
    "RETURN startNode(r).name AS caller, endNode(r).name AS callee, "
    "r.rps AS rps, r.error_ratio AS error_ratio, r.p95_ms AS p95_ms"
)
_DOWN = "MATCH p=(:Service {{name: $service}})-[:CALLS*1..{d}]->(:Service) "
_UP = "MATCH p=(:Service {{name: $service}})<-[:CALLS*1..{d}]-(:Service) "
QUERIES: dict[str, str] = {
    **{f"downstream_{d}": _DOWN.format(d=d) + _EDGES for d in (1, 2, 3)},
    **{f"upstream_{d}": _UP.format(d=d) + _EDGES for d in (1, 2, 3)},
    "shared": (
        "MATCH (s:Service)-[:CALLS*1..3]->(t:Service) "
        "WHERE s.name IN $services AND NOT t.name IN $services "
        "WITH t, collect(DISTINCT s.name) AS callers WHERE size(callers) = size($services) "
        "RETURN t.name AS service, callers ORDER BY service"
    ),
    "blast_radius": (
        "MATCH (s:Service {name: $service}) "
        "MATCH p=shortestPath((u:Service)-[:CALLS*1..6]->(s)) WHERE u <> s "
        "RETURN u.name AS service, length(p) AS hops ORDER BY hops, service"
    ),
    "snapshot": "MATCH (m:Meta {key: 'topology'}) RETURN m.snapshot_at AS at",
}

Service = Annotated[str, Field(description="service name, e.g. checkout")]

INSTRUCTIONS = (
    "Service dependency graph built from traces: who calls whom, shared downstream "
    "dependencies, and blast radius. Edge stats are the callee's server-side metrics."
)


class Neo4jReadSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    neo4j_password: SecretStr


class TopologyStore:
    """Runs only the fixed `QUERIES`, in READ access mode."""

    def __init__(self, driver: neo4j.AsyncDriver) -> None:
        self._driver = driver

    async def run(self, name: str, **params: Any) -> list[dict[str, Any]]:
        query = QUERIES[name]

        @neo4j.unit_of_work(timeout=QUERY_TIMEOUT_S)
        async def read(tx: neo4j.AsyncManagedTransaction) -> list[dict[str, Any]]:
            result = await tx.run(query, **params)
            return [record.data() async for record in result]

        async with self._driver.session(default_access_mode=neo4j.READ_ACCESS) as session:
            rows: list[dict[str, Any]] = await session.execute_read(read)
        return rows

    async def snapshot_at(self) -> datetime | None:
        rows = await self.run("snapshot")
        if not rows or rows[0]["at"] is None:
            return None
        at: datetime = rows[0]["at"].to_native()
        return at.astimezone(UTC)


def _stale(at: datetime | None) -> bool:
    return at is None or datetime.now(UTC) - at > STALE_AFTER


def _edges(rows: list[dict[str, Any]]) -> list[Edge]:
    return sorted(
        (Edge(caller=r["caller"], callee=r["callee"], rps=r["rps"] or 0.0,
              error_ratio=r["error_ratio"], p95_ms=r["p95_ms"]) for r in rows),
        key=lambda e: (e.caller, e.callee),
    )  # fmt: skip


def build_server(store: TopologyStore, registry: ServiceRegistry) -> MCPServer:
    server = MCPServer("topology", instructions=INSTRUCTIONS)

    @server.tool()
    @tool_guard
    async def get_dependencies(
        service: Service,
        direction: Annotated[
            Literal["upstream", "downstream", "both"],
            Field(description="callers, callees, or both"),
        ] = "both",
        depth: Annotated[int, Field(ge=1, le=3)] = 1,
    ) -> Dependencies | ToolError:
        """Who this service calls (downstream) and who calls it (upstream), up to 3 hops.

        Use to localize: an alerting service's downstream with high error_ratio or p95 is a
        suspect cause. Edge stats are the callee's own server metrics. Cost: 1-2 graph reads.
        """
        name = await registry.validate(service)
        rows: list[dict[str, Any]] = []
        for side in ("downstream", "upstream") if direction == "both" else (direction,):
            rows += await store.run(f"{side}_{depth}", service=name)
        edges = _edges(rows)
        nodes = sorted({name, *(e.caller for e in edges), *(e.callee for e in edges)})
        at = await store.snapshot_at()
        return Dependencies(service=name, direction=direction, depth=depth, nodes=nodes,
                            edges=edges[:60], snapshot_at=at, stale=_stale(at))  # fmt: skip

    @server.tool()
    @tool_guard
    async def find_shared_dependencies(
        services: Annotated[
            list[str], Field(min_length=2, max_length=6, description="alerting services")
        ],
    ) -> SharedDependencies | ToolError:
        """Downstream services (within 3 hops) that all the given services depend on.

        Use when several services alert together: a shared dependency is often the common
        cause. Cost: one graph read.
        """
        names = sorted({await registry.validate(s) for s in services})
        if len(names) < 2:
            raise fail(
                ErrorCode.invalid_args,
                "need at least 2 distinct services",
                "pass the alerting services",
            )
        rows = await store.run("shared", services=names)
        at = await store.snapshot_at()
        return SharedDependencies(
            services=names,
            shared=[
                SharedDependency(service=r["service"], depended_on_by=sorted(r["callers"]))
                for r in rows[:30]
            ],
            snapshot_at=at,
            stale=_stale(at),
        )

    @server.tool()
    @tool_guard
    async def blast_radius(service: Service) -> BlastRadius | ToolError:
        """Every upstream service that depends on this one, with hop distance, nearest first.

        Use to judge impact before acting, and to tell cause from symptom: a service whose
        blast radius covers all the alerting services can explain them. Cost: one graph read.
        """
        name = await registry.validate(service)
        rows = await store.run("blast_radius", service=name)
        at = await store.snapshot_at()
        return BlastRadius(
            service=name,
            dependents=[Dependent(service=r["service"], hops=r["hops"]) for r in rows[:40]],
            snapshot_at=at,
            stale=_stale(at),
        )

    return server


def main() -> None:
    configure_logging()
    cfg = servers_config()
    reader = KubeReader(cfg.namespace)
    registry = ServiceRegistry(reader.deployment_names, cfg.excluded_services)
    password = Neo4jReadSettings().neo4j_password.get_secret_value()  # type: ignore[call-arg]
    driver = neo4j.AsyncGraphDatabase.driver(cfg.backends.neo4j_uri, auth=("neo4j", password))
    build_server(TopologyStore(driver), registry).run(
        "streamable-http", host="127.0.0.1", port=cfg.servers["topology"].port
    )


if __name__ == "__main__":
    main()
