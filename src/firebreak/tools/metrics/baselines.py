"""Read-only access to `app.baselines` (written by pipelines/baselines from warmups)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime

import psycopg
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppDbSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_db_host: str = "127.0.0.1"
    app_db_port: int = 15432
    app_db_name: str = "firebreak"
    app_db_password: SecretStr

    def conninfo(self) -> str:
        return psycopg.conninfo.make_conninfo(
            host=self.app_db_host,
            port=self.app_db_port,
            dbname=self.app_db_name,
            user="firebreak_app",
            password=self.app_db_password.get_secret_value(),
            connect_timeout=5,
        )


@dataclass(frozen=True)
class Baseline:
    metric: str
    median: float
    mad: float
    window_start: datetime
    window_end: datetime


class BaselineStore:
    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo

    async def for_service(self, service: str) -> dict[str, Baseline]:
        # Sync driver in a thread: psycopg's async mode can't run on Windows'
        # default ProactorEventLoop, and one small read doesn't need it.
        return await asyncio.wait_for(asyncio.to_thread(self._read, service), timeout=10)

    def _read(self, service: str) -> dict[str, Baseline]:
        with psycopg.connect(self._conninfo) as conn:
            rows = conn.execute(
                "SELECT metric, median, mad, window_start, window_end FROM app.baselines"
                " WHERE service = %s",
                (service,),
            ).fetchall()
        return {r[0]: Baseline(r[0], r[1], r[2], r[3], r[4]) for r in rows}
