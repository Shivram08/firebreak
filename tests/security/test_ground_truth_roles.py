"""Hard rule 5: only the harness writes ground truth, only the scorer reads it."""

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from tests.conftest import pg_conninfo

pytestmark = pytest.mark.integration

INSERT = """
INSERT INTO ground_truth.faults
    (run_id, fault_id, class, target, mechanism, injected_at, expected_actions, remediable)
VALUES ('r1', 'transient_crash-cart', 'transient_crash', 'cart', 'pod_kill', now(),
        '{no_action}', false)
"""


@pytest.fixture
def pg(firebreak_pg: PostgresContainer) -> PostgresContainer:
    return firebreak_pg


def _connect(pg: PostgresContainer, role: str) -> psycopg.Connection[tuple[object, ...]]:
    return psycopg.connect(pg_conninfo(pg, role), autocommit=True)


def test_writer_can_record_and_clear(pg: PostgresContainer) -> None:
    with _connect(pg, "gt_writer") as conn:
        conn.execute(INSERT)
        conn.execute("UPDATE ground_truth.faults SET cleared_at = now() WHERE run_id = 'r1'")


def test_writer_cannot_rewrite_labels(pg: PostgresContainer) -> None:
    with (
        _connect(pg, "gt_writer") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("UPDATE ground_truth.faults SET class = 'unknown'")


def test_writer_cannot_delete(pg: PostgresContainer) -> None:
    with (
        _connect(pg, "gt_writer") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("DELETE FROM ground_truth.faults")


def test_reader_reads_but_cannot_write(pg: PostgresContainer) -> None:
    with _connect(pg, "gt_reader") as conn:
        conn.execute("SELECT count(*) FROM ground_truth.faults").fetchone()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(INSERT)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM ground_truth.faults",
        "SELECT count(*) FROM ground_truth.faults",
        INSERT,
    ],
)
def test_app_role_has_no_access(pg: PostgresContainer, sql: str) -> None:
    with (
        _connect(pg, "firebreak_app") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute(sql)


def test_app_role_cannot_grant_itself_access(pg: PostgresContainer) -> None:
    with (
        _connect(pg, "firebreak_app") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("GRANT SELECT ON ground_truth.faults TO firebreak_app")
