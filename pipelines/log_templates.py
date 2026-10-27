"""log_templates: train one Drain3 miner per service from sandbox logs (design §4).

1. Export a window from Elasticsearch to Parquet.
2. Group by service and run Drain3 with `applyInPandas`, using the logs
   server's own miner config, so offline and online templates agree.
3. Write a template table (Parquet + DuckDB) and each service's miner state to
   `.firebreak/drain3/<service>.pkl`, which the logs server seeds from.

    python -m pipelines.log_templates [--start ISO] [--end ISO] [--max-per-service 20000]
"""

from __future__ import annotations

import pickle
import ssl
from datetime import datetime, timedelta
from typing import Annotated, Any

import duckdb
import httpx
import pandas as pd
import typer

from firebreak.common.config import servers_config
from firebreak.tools.logs.fields import BODY_FIELD, INDEX, SERVICE_FIELD
from firebreak.tools.logs.templates import (
    STATE_DIR,
    mine,
    new_miner,
    template_id,
    templates_by_cluster,
)
from pipelines.common import DUCKDB_PATH, STATE, WAREHOUSE, PipelineSettings, backend, spark, window

app = typer.Typer()
TEMPLATE_SCHEMA = "service string, template_id string, template string, count long, first_seen timestamp, last_seen timestamp"


def export(
    es_url: str, password: str, start: datetime, end: datetime, cap: int
) -> list[dict[str, Any]]:
    """Scroll `sandbox-logs-*` as the read-only user; at most `cap` lines per service."""
    ctx = ssl.create_default_context(cafile=str(STATE / "es-ca.crt"))
    ctx.check_hostname = False
    excluded = servers_config().excluded_services
    rows: list[dict[str, Any]] = []
    per_service: dict[str, int] = {}
    query = {
        "bool": {
            "filter": [{"range": {"@timestamp": {"gte": start.isoformat(), "lt": end.isoformat()}}}]
        }
    }
    with httpx.Client(auth=("sandbox-logs-reader", password), verify=ctx, timeout=60) as client:
        body: dict[str, Any] = {"size": 5000, "query": query, "_source": ["@timestamp", BODY_FIELD, SERVICE_FIELD],
                                "sort": [{"@timestamp": "asc"}]}  # fmt: skip
        while True:
            resp = client.post(f"{es_url}/{INDEX}/_search", json=body)
            resp.raise_for_status()
            hits = resp.json()["hits"]["hits"]
            if not hits:
                return rows
            for h in hits:
                src = h["_source"]
                svc = ((src.get("resource") or {}).get("attributes") or {}).get("service.name")
                text = (src.get("body") or {}).get("text")
                if not svc or not text or svc in excluded or per_service.get(svc, 0) >= cap:
                    continue
                per_service[svc] = per_service.get(svc, 0) + 1
                rows.append({"service": svc, "ts": float(src["@timestamp"]), "body": str(text)})
            body["search_after"] = hits[-1]["sort"]


def train(group: pd.DataFrame) -> pd.DataFrame:
    """applyInPandas: one service's lines -> its templates; also saves the miner."""
    service = str(group["service"].iloc[0])
    group = group.sort_values("ts")
    miner = new_miner()
    clusters = mine(miner, group["body"].tolist())
    text = templates_by_cluster(miner)
    ids = [template_id(text[c]) for c in clusters]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"{service}.pkl").write_bytes(pickle.dumps(miner))
    # Epoch ms arrive fractional (e.g. ...601.127650); round to whole microseconds,
    # or Arrow refuses the ns -> us truncation when Spark collects the frame.
    micros = (group["ts"].to_numpy() * 1000).round().astype("int64")
    frame = pd.DataFrame({"template_id": ids, "ts": pd.to_datetime(micros, unit="us", utc=True)})
    out = (
        frame.groupby("template_id")
        .agg(count=("ts", "size"), first_seen=("ts", "min"), last_seen=("ts", "max"))
        .reset_index()
    )
    by_id = {template_id(t): t for t in text.values()}
    out["template"] = out["template_id"].map(by_id)
    out["service"] = service
    return out[["service", "template_id", "template", "count", "first_seen", "last_seen"]]


@app.command()
def main(
    start: Annotated[str | None, typer.Option(help="UTC ISO start (default: end - 1h)")] = None,
    end: Annotated[str | None, typer.Option(help="UTC ISO end (default: now)")] = None,
    max_per_service: Annotated[int, typer.Option(help="cap lines per service")] = 20000,
) -> None:
    s, e = window(start, end, timedelta(hours=1))
    password = PipelineSettings().es_reader_password.get_secret_value()  # type: ignore[call-arg]
    rows = export(backend("elasticsearch_url"), password, s, e, max_per_service)
    session = spark("log-templates")
    try:
        lines = session.createDataFrame(rows, "service string, ts double, body string")
        raw = WAREHOUSE / "logs_raw"
        lines.write.mode("overwrite").parquet(str(raw))
        templates = (
            session.read.parquet(str(raw))
            .groupBy("service")
            .applyInPandas(train, schema=TEMPLATE_SCHEMA)
        )
        out = WAREHOUSE / "log_templates"
        templates.write.mode("overwrite").parquet(str(out))
        n_templates = session.read.parquet(str(out)).count()
    finally:
        session.stop()
    with duckdb.connect(str(DUCKDB_PATH)) as db:
        db.execute(
            f"CREATE OR REPLACE VIEW log_templates AS SELECT * FROM read_parquet('{out.as_posix()}/*.parquet')"
        )
    typer.echo(f"{len(rows)} lines -> {n_templates} templates; miners in {STATE_DIR}")


if __name__ == "__main__":
    app()
