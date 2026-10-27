"""`make pipelines`: run the data pipelines (design §4).

PySpark jobs run in the Linux container from pipelines/Dockerfile (ADR 0002) with
the repo mounted read-only and only .firebreak/ writable. build_topology and the
runbook indexer are plain Python and run on the host.

    uv run python -m scripts.pipelines [--warmup-start ISO --warmup-end ISO] [--only ...]
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer

from scripts.servers import es_ca

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "firebreak-pipelines:local"
SPARK_JOBS = ("export_metrics", "baselines", "log_templates")
HOST_JOBS = ("build_topology", "index_runbooks")

app = typer.Typer()


def _run(cmd: list[str], timeout: float) -> None:
    typer.echo(f"$ {' '.join(cmd)}")
    proc = subprocess.run(cmd, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise typer.Exit(proc.returncode)


def build_image() -> None:
    _run(["docker", "build", "-q", "-t", IMAGE, str(ROOT / "pipelines")], timeout=1800)


def spark_job(job: str, *args: str) -> None:
    root = ROOT.as_posix()
    _run(
        [
            "docker", "run", "--rm",
            "-v", f"{root}:/repo:ro",
            "-v", f"{root}/.firebreak:/repo/.firebreak",
            "-v", f"{root}/.env:/repo/.env:ro",
            IMAGE, f"pipelines.{job}", *args,
        ],
        timeout=3600,
    )  # fmt: skip


@app.command()
def main(
    warmup_start: Annotated[
        str | None, typer.Option(help="clean warmup start for baselines")
    ] = None,
    warmup_end: Annotated[str | None, typer.Option(help="clean warmup end for baselines")] = None,
    only: Annotated[str | None, typer.Option(help="comma-separated job names")] = None,
) -> None:
    jobs = only.split(",") if only else [*SPARK_JOBS, *HOST_JOBS]
    end = datetime.now(UTC)
    w_end = warmup_end or end.isoformat()
    w_start = warmup_start or (end - timedelta(minutes=20)).isoformat()
    if not warmup_start:
        typer.echo(
            "note: no --warmup-start; baselines use the last 20 min, which must be fault-free"
        )
    (ROOT / ".firebreak").mkdir(exist_ok=True)
    es_ca()  # the log export verifies ES TLS against ECK's CA
    if any(j in SPARK_JOBS for j in jobs):
        build_image()
    for job in jobs:
        if job == "baselines":
            spark_job(job, "--start", w_start, "--end", w_end)
        elif job in SPARK_JOBS:
            spark_job(job)
        elif job in HOST_JOBS:
            _run([sys.executable, "-m", f"pipelines.{job}"], timeout=1800)
        else:
            raise typer.BadParameter(f"unknown job {job}")


if __name__ == "__main__":
    app()
