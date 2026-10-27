from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from faults.catalog import load_catalog
from faults.ground_truth import GroundTruthRecorder
from tests.conftest import pg_conninfo

pytestmark = pytest.mark.integration


def test_injection_and_clear_round_trip(firebreak_pg: PostgresContainer) -> None:
    fault = load_catalog().get("config_error-checkout")
    recorder = GroundTruthRecorder(pg_conninfo(firebreak_pg, "gt_writer"))
    injected = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)

    recorder.record_injection("rec-1", fault, injected)
    assert recorder.record_clear("rec-1", injected + timedelta(minutes=5)) == 1
    assert recorder.record_clear("rec-1", injected + timedelta(minutes=6)) == 0

    with psycopg.connect(pg_conninfo(firebreak_pg, "gt_reader")) as conn:
        row = conn.execute(
            "SELECT class, target, mechanism, params, expected_actions, remediable, slices,"
            " cleared_at - injected_at FROM ground_truth.faults WHERE run_id = 'rec-1'"
        ).fetchone()
    assert row == (
        "config_error",
        "checkout",
        "env_rollout",
        fault.params.model_dump(),
        ["rollback_deployment"],
        True,
        ["headline"],
        timedelta(minutes=5),
    )
