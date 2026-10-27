"""build_topology: service-to-service edges from traces into Neo4j (design §4).

Edges come from Jaeger's dependencies API (call counts over a lookback). Jaeger
has no per-edge latency or errors, so each edge carries its *callee's*
server-side error ratio and p95 from span metrics. That's an approximation:
a callee shared by two callers shows the same stats on both edges.

Self-loops (in-process spans) and excluded services (flagd, load-generator, ...)
are dropped. Each run replaces the previous snapshot.

    uv run python -m pipelines.build_topology [--lookback-min 15] [--every-min 0]
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
import typer
from neo4j import GraphDatabase
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from firebreak.common.config import servers_config
from firebreak.common.logging import configure_logging

app = typer.Typer()

CALLS = "traces_span_metrics_calls_total"
BUCKETS = "traces_span_metrics_duration_milliseconds_bucket"


class Neo4jSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    neo4j_password: SecretStr


@dataclass(frozen=True)
class Edge:
    caller: str
    callee: str
    calls: int
    rps: float
    error_ratio: float | None
    p95_ms: float | None


def fetch_dependencies(jaeger_url: str, lookback_s: int, now: datetime) -> list[dict[str, Any]]:
    resp = httpx.get(
        f"{jaeger_url}/api/dependencies",
        params={"endTs": int(now.timestamp() * 1000), "lookback": lookback_s * 1000},
        timeout=30,
    )
    resp.raise_for_status()
    deps: list[dict[str, Any]] = resp.json().get("data") or []
    return deps


def callee_stats(prom_url: str, namespace: str, window_s: int) -> dict[str, tuple[float, float]]:
    """service -> (error_ratio, p95_ms) of its server spans over the window."""
    sel = f'span_kind="SPAN_KIND_SERVER",k8s_namespace_name="{namespace}"'
    w = f"{max(window_s, 120)}s"
    total = f"sum by (service_name) (rate({CALLS}{{{sel}}}[{w}]))"
    errs = f'sum by (service_name) (rate({CALLS}{{{sel},status_code="STATUS_CODE_ERROR"}}[{w}]))'
    # `or 0 * total`: a service with no error series must read 0, not vanish.
    error_ratio = f"({errs} or 0 * {total}) / {total}"
    p95 = f"histogram_quantile(0.95, sum by (service_name, le) (rate({BUCKETS}{{{sel}}}[{w}])))"

    def query(expr: str) -> dict[str, float]:
        resp = httpx.get(f"{prom_url}/api/v1/query", params={"query": expr}, timeout=30)
        resp.raise_for_status()
        return {
            r["metric"]["service_name"]: float(r["value"][1]) for r in resp.json()["data"]["result"]
        }

    ratios, latencies = query(error_ratio), query(p95)
    return {
        s: (ratios.get(s, math.nan), latencies.get(s, math.nan))
        for s in ratios.keys() | latencies.keys()
    }


def build_edges(
    deps: list[dict[str, Any]],
    stats: dict[str, tuple[float, float]],
    lookback_s: int,
    excluded: frozenset[str],
) -> list[Edge]:
    edges = []
    for d in deps:
        caller, callee, calls = d["parent"], d["child"], int(d["callCount"])
        if caller == callee or caller in excluded or callee in excluded:
            continue
        err, p95 = stats.get(callee, (math.nan, math.nan))
        edges.append(
            Edge(
                caller=caller,
                callee=callee,
                calls=calls,
                rps=round(calls / lookback_s, 4),
                error_ratio=round(err, 4) if math.isfinite(err) else None,
                p95_ms=round(p95, 1) if math.isfinite(p95) else None,
            )
        )
    return sorted(edges, key=lambda e: (e.caller, e.callee))


# Separate statements: chaining `MATCH ... DELETE WITH ... UNWIND` yields zero rows
# on an empty graph, so the CREATE never ran (it silently wrote nothing).
DELETE_EDGES = "MATCH ()-[old:CALLS]->() DELETE old"
CREATE_EDGES = """
UNWIND $edges AS e
MERGE (a:Service {name: e.caller})
MERGE (b:Service {name: e.callee})
CREATE (a)-[:CALLS {calls: e.calls, rps: e.rps, error_ratio: e.error_ratio,
                    p95_ms: e.p95_ms, snapshot_at: datetime($at)}]->(b)
"""
MARK_SNAPSHOT = "MERGE (m:Meta {key: 'topology'}) SET m.snapshot_at = datetime($at), m.edges = $n"


def write_snapshot(uri: str, password: str, edges: list[Edge], at: datetime) -> int:
    """Replace the snapshot atomically; return the number of edges now stored."""
    rows = [e.__dict__ for e in edges]

    def replace(tx: Any) -> int:
        tx.run(DELETE_EDGES).consume()
        tx.run(CREATE_EDGES, edges=rows, at=at.isoformat()).consume()
        tx.run(MARK_SNAPSHOT, at=at.isoformat(), n=len(rows)).consume()
        stored: int = tx.run("MATCH ()-[r:CALLS]->() RETURN count(r) AS n").single()["n"]
        return stored

    with GraphDatabase.driver(uri, auth=("neo4j", password)) as driver:
        driver.execute_query(
            "CREATE CONSTRAINT service_name IF NOT EXISTS FOR (s:Service) REQUIRE s.name IS UNIQUE"
        )
        with driver.session() as session:
            stored: int = session.execute_write(replace)
    if stored != len(rows):
        raise RuntimeError(f"topology snapshot stored {stored} edges, expected {len(rows)}")
    return stored


def run_once(lookback_s: int) -> list[Edge]:
    cfg = servers_config()
    now = datetime.now(UTC)
    deps = fetch_dependencies(cfg.backends.jaeger_url, lookback_s, now)
    stats = callee_stats(cfg.backends.prometheus_url, cfg.namespace, lookback_s)
    edges = build_edges(deps, stats, lookback_s, cfg.excluded_services)
    settings = Neo4jSettings()  # type: ignore[call-arg]
    write_snapshot(cfg.backends.neo4j_uri, settings.neo4j_password.get_secret_value(), edges, now)
    return edges


@app.command()
def main(
    lookback_min: Annotated[int, typer.Option(help="trace window for call counts")] = 15,
    every_min: Annotated[int, typer.Option(help="repeat every N minutes; 0 = once")] = 0,
) -> None:
    configure_logging()
    while True:
        edges = run_once(lookback_min * 60)
        typer.echo(f"{datetime.now(UTC):%H:%M:%S} wrote {len(edges)} edges")
        if not every_min:
            return
        time.sleep(every_min * 60)


if __name__ == "__main__":
    app()
