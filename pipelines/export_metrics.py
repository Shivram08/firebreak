"""export_metrics: per-service RED series from Prometheus into Parquet and DuckDB (design §4).

Uses exactly the metrics server's RED definitions (`red_queries`), so baselines
computed from this table match what `detect_anomalies` compares against.

    python -m pipelines.export_metrics [--start ISO] [--end ISO] [--step 30]
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Any

import duckdb
import httpx
import typer

from firebreak.common.config import servers_config
from firebreak.tools.metrics.queries import red_queries
from pipelines.common import DUCKDB_PATH, WAREHOUSE, backend, spark, window

app = typer.Typer()
METRICS = ("rps", "error_ratio", "p95_ms")


def fetch(prom_url: str, services: list[str], start: datetime, end: datetime, step: int,
          namespace: str) -> list[dict[str, Any]]:  # fmt: skip
    """Rows of (service, metric, ts, value) for every service and RED metric."""
    rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=60) as client:
        for service in services:
            queries = red_queries(service, namespace)
            for metric in METRICS:
                resp = client.get(
                    f"{prom_url}/api/v1/query_range",
                    params={"query": queries[metric], "start": start.timestamp(),
                            "end": end.timestamp(), "step": step},
                )  # fmt: skip
                resp.raise_for_status()
                for series in resp.json()["data"]["result"]:
                    for ts, value in series["values"]:
                        v = float(value)
                        if v == v and abs(v) != float("inf"):  # drop NaN/Inf
                            rows.append({"service": service, "metric": metric,
                                         "ts": datetime.fromtimestamp(float(ts)).astimezone(), "value": v})  # fmt: skip
    return rows


def services(prom_url: str, namespace: str) -> list[str]:
    resp = httpx.get(
        f"{prom_url}/api/v1/label/service_name/values",
        params={
            "match[]": f'traces_span_metrics_calls_total{{span_kind="SPAN_KIND_SERVER",k8s_namespace_name="{namespace}"}}'
        },
        timeout=30,
    )
    resp.raise_for_status()
    excluded = servers_config().excluded_services
    return sorted(s for s in resp.json()["data"] if s not in excluded)


@app.command()
def main(
    start: Annotated[str | None, typer.Option(help="UTC ISO start (default: end - 1h)")] = None,
    end: Annotated[str | None, typer.Option(help="UTC ISO end (default: now)")] = None,
    step: Annotated[int, typer.Option(help="seconds")] = 30,
) -> None:
    s, e = window(start, end, timedelta(hours=1))
    prom = backend("prometheus_url")
    namespace = servers_config().namespace
    svc = services(prom, namespace)
    rows = fetch(prom, svc, s, e, step, namespace)
    session = spark("export-metrics")
    try:
        df = session.createDataFrame(
            rows, "service string, metric string, ts timestamp, value double"
        )
        out = WAREHOUSE / "metrics_history"
        df.withColumn("date", df.ts.cast("date")).write.mode("append").partitionBy("date").parquet(
            str(out)
        )
    finally:
        session.stop()
    with duckdb.connect(str(DUCKDB_PATH)) as db:
        db.execute(
            "CREATE OR REPLACE VIEW metrics_history AS "
            f"SELECT DISTINCT service, metric, ts, value FROM read_parquet('{out.as_posix()}/**/*.parquet', hive_partitioning = true)"
        )
        n = db.execute("SELECT count(*) FROM metrics_history").fetchone()
    typer.echo(
        f"exported {len(rows)} points for {len(svc)} services ({s:%H:%M}-{e:%H:%M}Z); metrics_history rows: {n[0] if n else 0}"
    )


if __name__ == "__main__":
    app()
