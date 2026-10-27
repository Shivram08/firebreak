import inspect
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer


@pytest.hookimpl(tryfirst=True)
def pytest_pycollect_makeitem(collector: pytest.Collector, name: str, obj: object) -> None:
    """Run `async def` tests on anyio's plugin (already installed via mcp/httpx).

    The mark goes on the function before collection so parametrization sees it;
    adding it later (in collection_modifyitems) breaks parametrized async tests.
    """
    if name.startswith("test") and inspect.iscoroutinefunction(obj):
        pytest.mark.anyio(obj)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


PG_DIR = Path(__file__).resolve().parents[1] / "infra" / "docker" / "postgres"
PG_PASSWORDS = {
    "firebreak_admin": "admin-pw",
    "gt_writer": "w-pw",
    "gt_reader": "r-pw",
    "firebreak_app": "a-pw",
}


@pytest.fixture(scope="session")
def firebreak_pg() -> Iterator[PostgresContainer]:
    """Postgres 18 initialized with the same scripts as infra/docker/compose.yaml."""
    container = (
        PostgresContainer(
            "postgres:18",
            username="firebreak_admin",
            password=PG_PASSWORDS["firebreak_admin"],
            dbname="firebreak",
        )
        .with_env("GT_WRITER_PASSWORD", PG_PASSWORDS["gt_writer"])
        .with_env("GT_READER_PASSWORD", PG_PASSWORDS["gt_reader"])
        .with_env("APP_DB_PASSWORD", PG_PASSWORDS["firebreak_app"])
        .with_volume_mapping(str(PG_DIR / "init"), "/docker-entrypoint-initdb.d", "ro")
        .with_volume_mapping(str(PG_DIR / "sql"), "/firebreak-sql", "ro")
    )
    with container:
        yield container


def pg_conninfo(pg: PostgresContainer, role: str) -> str:
    return psycopg.conninfo.make_conninfo(
        host=pg.get_container_host_ip(),
        port=int(pg.get_exposed_port(5432)),
        dbname="firebreak",
        user=role,
        password=PG_PASSWORDS[role],
    )
