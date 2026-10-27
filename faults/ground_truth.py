"""Ground-truth recorder (design §3.4). Connects as `gt_writer`, the only role
that can insert labels; it can stamp `cleared_at` but never rewrite a label."""

from __future__ import annotations

from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from faults.catalog import Fault


class GroundTruthSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gt_db_host: str = "127.0.0.1"
    gt_db_port: int = 15432
    gt_db_name: str = "firebreak"
    gt_writer_password: SecretStr

    def conninfo(self) -> str:
        return psycopg.conninfo.make_conninfo(
            host=self.gt_db_host,
            port=self.gt_db_port,
            dbname=self.gt_db_name,
            user="gt_writer",
            password=self.gt_writer_password.get_secret_value(),
            connect_timeout=10,
        )


class GroundTruthRecorder:
    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo

    def record_injection(self, run_id: str, fault: Fault, injected_at: datetime) -> None:
        with psycopg.connect(self._conninfo, autocommit=True) as conn:
            conn.execute(
                """
                INSERT INTO ground_truth.faults
                    (run_id, fault_id, class, target, mechanism, params, injected_at,
                     expected_actions, remediable, slices)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    run_id,
                    fault.id,
                    fault.fault_class.value,
                    fault.target,
                    fault.mechanism,
                    Jsonb(fault.params.model_dump()),
                    injected_at,
                    [a.value for a in fault.expected_actions],
                    fault.remediable,
                    fault.slices,
                ),
            )

    def record_clear(self, run_id: str, cleared_at: datetime) -> int:
        """Stamp `cleared_at` on every open fault in the run; returns rows updated."""
        with psycopg.connect(self._conninfo, autocommit=True) as conn:
            cur = conn.execute(
                "UPDATE ground_truth.faults SET cleared_at = %s"
                " WHERE run_id = %s AND cleared_at IS NULL",
                (cleared_at, run_id),
            )
            return cur.rowcount
