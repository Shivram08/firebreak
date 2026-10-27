# ADR 0002: PySpark pipelines run in a Linux container

- Status: accepted
- Date: 2026-10-27

## Context

The dev host is native Windows. PySpark 4.2 with Java 17 computes fine there, but every file write (Parquet) fails: Hadoop's local filesystem on Windows needs `winutils.exe` and `hadoop.dll`, which Apache does not ship. Measured: `df.count()` succeeds and `df.write.parquet()` raises `Py4JJavaError`.

Alternatives considered:

- winutils binaries from a third-party GitHub repo: unofficial native code on the dev machine (a supply-chain risk).
- Compute in Spark, write with pyarrow/DuckDB: works, but it isn't how Spark jobs run anywhere else, and the reads would hit the same problem later.

## Decision

`make pipelines` runs the PySpark jobs (`export_metrics`, `baselines`, `log_templates`) in a container built from `pipelines/Dockerfile`, with the repo mounted read-only, `.firebreak/` writable for outputs, and `.env` read-only. The container reaches the sandbox through the same host ports as everything else (`host.docker.internal`, verified for kind NodePorts and Compose ports). `build_topology` and the runbook indexer are plain Python and run on the host.

Base image: `python:3.12-slim-bookworm` plus `openjdk-17-jre-headless`, with every Python package pinned to its `uv.lock` version. The official `apache/spark` image was considered first, but its Python is older than 3.11, and the jobs import firebreak code that needs 3.11+ (e.g. `datetime.UTC`). Matching the host's Python also keeps the Drain3 miner pickles compatible between the container (writer) and the logs server (reader).

## Consequences

- Same jobs, same image in CI (Linux runners) and locally.
- ~1–2 GB RAM only while a job runs; the user is warned before memory-heavy runs.
- Job code stays importable on the host for unit tests of the pure transforms, which don't need Spark's file I/O.
