# ADR 0002: PySpark pipelines run in a Linux container

- Status: accepted
- Date: 2026-10-27

## Context

The dev host is native Windows. PySpark 4.2 with Java 17 computes fine there, but every file write (Parquet) fails: Hadoop's local filesystem on Windows needs `winutils.exe` and `hadoop.dll`, which Apache does not ship. Measured: `df.count()` succeeds and `df.write.parquet()` raises `Py4JJavaError`.

Alternatives considered:

- winutils binaries from a third-party GitHub repo: unofficial native code on the dev machine (a supply-chain risk).
- Compute in Spark, write with pyarrow/DuckDB: works, but it isn't how Spark jobs run anywhere else, and the reads would hit the same problem later.

## Decision

`make pipelines` runs the PySpark jobs (`export_metrics`, `baselines`, `log_templates`) in a container built from `pipelines/Dockerfile`, on top of the official `apache/spark` Python image, with the repo mounted read-only and an output volume. The container reaches the sandbox through the same host ports as everything else (`host.docker.internal`). `build_topology` is plain Python and runs on the host.

## Consequences

- Same jobs, same image in CI (Linux runners) and locally.
- ~1–2 GB RAM only while a job runs; the user is warned before memory-heavy runs.
- Job code stays importable on the host for unit tests of the pure transforms, which don't need Spark's file I/O.
