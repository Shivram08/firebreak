# PySpark pipelines on Linux (ADR 0002). Python 3.12 + JDK 17 to match the host,
# with every package pinned to the version in uv.lock. The repo is mounted at
# /repo (read-only) and /repo/.firebreak (read-write) at run time; nothing from
# the repo is baked into the image.
FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jre-headless procps \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    pyspark==4.2.1 pandas==3.1.0 pyarrow==26.0.0 \
    drain3==0.9.11 duckdb==2.0.0 httpx==0.28.1 "psycopg[binary]==3.3.6" \
    pydantic==2.14.1 pydantic-settings==2.16.1 pyyaml==6.0.3 typer==0.27.3 structlog==26.1.0

ENV PYTHONPATH=/repo/src:/repo \
    PYSPARK_PYTHON=python3 \
    FIREBREAK_HOST=host.docker.internal
WORKDIR /repo
ENTRYPOINT ["python", "-m"]
