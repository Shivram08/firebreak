"""Shared conventions for every tool on every server (CLAUDE.md: Tool contracts, Bounded outputs).

- Every tool goes through `tool_guard`, which enforces the 12 KB result budget,
  turns failures into `ToolError`, and never lets an exception reach the model.
- Every tool's description says what it costs.
- Every tool returns `Model | ToolError`.
"""

from typing import Any

import pytest

from firebreak.tools.common.guard import is_guarded
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.k8s_read.server import build_server as k8s_read_server
from firebreak.tools.knowledge.server import build_server as knowledge_server
from firebreak.tools.logs.server import build_server as logs_server
from firebreak.tools.metrics.server import build_server as metrics_server
from firebreak.tools.topology.server import build_server as topology_server

pytestmark = pytest.mark.unit


async def _names() -> list[str]:
    return []


REGISTRY = ServiceRegistry(_names, frozenset())
SERVERS = {
    "k8s_read": lambda: k8s_read_server(None, REGISTRY),  # type: ignore[arg-type]
    "metrics": lambda: metrics_server(None, REGISTRY, None, "otel-demo", frozenset()),  # type: ignore[arg-type]
    "logs": lambda: logs_server(None, REGISTRY),  # type: ignore[arg-type]
    "topology": lambda: topology_server(None, REGISTRY),  # type: ignore[arg-type]
    "knowledge": lambda: knowledge_server(None, None),  # type: ignore[arg-type]
}
EXPECTED = {
    "k8s_read": {
        "get_workload_status",
        "get_rollout_history",
        "get_config_diff",
        "get_recent_events",
    },
    "metrics": {"get_red", "detect_anomalies", "query_promql"},
    "logs": {"search_logs", "log_template_diff", "get_log_context"},
    "topology": {"get_dependencies", "find_shared_dependencies", "blast_radius"},
    "knowledge": {"search_runbooks", "search_postmortems", "write_postmortem"},
}


def _tools(name: str) -> list[Any]:
    tools: list[Any] = SERVERS[name]()._tool_manager.list_tools()
    return tools


@pytest.mark.parametrize("name", sorted(SERVERS))
def test_server_exposes_exactly_the_designed_tools(name: str) -> None:
    assert {t.name for t in _tools(name)} == EXPECTED[name]


@pytest.mark.parametrize("name", sorted(SERVERS))
def test_every_tool_is_guarded(name: str) -> None:
    unguarded = [t.name for t in _tools(name) if not is_guarded(t.fn)]
    assert unguarded == []


@pytest.mark.parametrize("name", sorted(SERVERS))
def test_every_tool_documents_its_cost(name: str) -> None:
    missing = [t.name for t in _tools(name) if "cost" not in (t.description or "").lower()]
    assert missing == []


@pytest.mark.parametrize("name", sorted(SERVERS))
def test_every_tool_returns_model_or_tool_error(name: str) -> None:
    for tool in _tools(name):
        annotation = str(tool.fn.__annotations__.get("return", ""))
        assert annotation.endswith("| ToolError"), (tool.name, annotation)
