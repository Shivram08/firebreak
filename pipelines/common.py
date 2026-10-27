"""Shared pieces for the PySpark pipelines (run in the container, ADR 0002)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from firebreak.common.config import servers_config

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".firebreak"
WAREHOUSE = STATE / "warehouse"
DUCKDB_PATH = STATE / "warehouse.duckdb"


class PipelineSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(ROOT / ".env"), extra="ignore")

    app_db_password: SecretStr
    es_reader_password: SecretStr


def host_url(url: str) -> str:
    """Backend URLs use 127.0.0.1; inside the container that's `host.docker.internal`."""
    host = os.environ.get("FIREBREAK_HOST")
    return url.replace("127.0.0.1", host) if host else url


def backend(name: str) -> str:
    url: str = getattr(servers_config().backends, name)
    return host_url(url)


def db_host() -> str:
    return os.environ.get("FIREBREAK_HOST", "127.0.0.1")


def window(start: str | None, end: str | None, default: timedelta) -> tuple[datetime, datetime]:
    e = datetime.fromisoformat(end).astimezone(UTC) if end else datetime.now(UTC)
    s = datetime.fromisoformat(start).astimezone(UTC) if start else e - default
    if s >= e:
        raise ValueError("start must be before end")
    return s, e


def spark(app: str) -> Any:
    from pyspark.sql import SparkSession

    return (
        SparkSession.builder.master("local[*]")
        .appName(f"firebreak-{app}")
        .config("spark.driver.memory", "1g")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.sql.execution.arrow.pyspark.enabled", "true")
        .getOrCreate()
    )
