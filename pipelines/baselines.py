"""baselines: robust per-service, per-metric statistics from a clean warmup (design §4).

Reads `metrics_history` (written by export_metrics) for the warmup window only,
computes median, MAD, and p95 with Spark, and upserts `app.baselines`. The
window must be clean: baselines come from warmups, never from fault labels.

    python -m pipelines.baselines --start ISO --end ISO
"""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Any

import psycopg
import typer

from pipelines.common import WAREHOUSE, PipelineSettings, db_host, spark, window

app = typer.Typer()
MIN_SAMPLES = 10

UPSERT = """
INSERT INTO app.baselines (service, metric, median, mad, p95, n, window_start, window_end, computed_at)
VALUES (%(service)s, %(metric)s, %(median)s, %(mad)s, %(p95)s, %(n)s, %(window_start)s, %(window_end)s, now())
ON CONFLICT (service, metric) DO UPDATE SET
    median = EXCLUDED.median, mad = EXCLUDED.mad, p95 = EXCLUDED.p95, n = EXCLUDED.n,
    window_start = EXCLUDED.window_start, window_end = EXCLUDED.window_end, computed_at = now()
"""


def compute(df: Any) -> Any:
    """(service, metric, value) -> (service, metric, median, mad, p95, n), exact percentiles."""
    from pyspark.sql import Window
    from pyspark.sql import functions as F

    by_key = Window.partitionBy("service", "metric")
    with_median = df.withColumn("median", F.percentile("value", 0.5).over(by_key))
    with_dev = with_median.withColumn("abs_dev", F.abs(F.col("value") - F.col("median")))
    return with_dev.groupBy("service", "metric").agg(
        F.first("median").alias("median"),
        F.percentile("abs_dev", 0.5).alias("mad"),
        F.percentile("value", 0.95).alias("p95"),
        F.count("value").alias("n"),
    )


@app.command()
def main(
    start: Annotated[str, typer.Option(help="clean warmup start, UTC ISO")],
    end: Annotated[str, typer.Option(help="clean warmup end, UTC ISO")],
) -> None:
    from pyspark.sql import functions as F

    s, e = window(start, end, timedelta(minutes=20))
    session = spark("baselines")
    try:
        history = session.read.parquet(str(WAREHOUSE / "metrics_history"))
        warm = history.where((F.col("ts") >= F.lit(s)) & (F.col("ts") < F.lit(e))).dropDuplicates(
            ["service", "metric", "ts"]
        )
        stats = [r.asDict() for r in compute(warm).where(F.col("n") >= MIN_SAMPLES).collect()]
    finally:
        session.stop()
    settings = PipelineSettings()  # type: ignore[call-arg]
    conninfo = psycopg.conninfo.make_conninfo(
        host=db_host(), port=15432, dbname="firebreak", user="firebreak_app",
        password=settings.app_db_password.get_secret_value(), connect_timeout=10,
    )  # fmt: skip
    with psycopg.connect(conninfo) as conn, conn.cursor() as cur:
        cur.executemany(UPSERT, [{**r, "window_start": s, "window_end": e} for r in stats])
    typer.echo(
        f"baselines for {len({r['service'] for r in stats})} services, {len(stats)} rows ({s:%H:%M}-{e:%H:%M}Z)"
    )


if __name__ == "__main__":
    app()
