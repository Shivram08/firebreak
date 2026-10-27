"""Live, hard rule 5: while a Chaos Mesh fault is active, no k8s_read output reveals it.

Chaos Mesh writes events about PodNetworkChaos objects (named after the target
pod) into otel-demo, which the reader can list. The server must drop them.
"""

import json
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest
from mcp import Client

from faults.catalog import load_catalog
from faults.ground_truth import GroundTruthRecorder, GroundTruthSettings
from faults.injector import Injector
from firebreak.common.config import servers_config
from firebreak.common.kube import kubectl_cmd
from firebreak.tools.common.kube_reader import KubeReader
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.k8s_read.server import build_server

pytestmark = pytest.mark.live

CHAOS_FAULTS = [
    "network_degradation-checkout-payment",
    "resource_saturation-product-catalog",
    "transient_crash-cart",
]


@pytest.fixture(scope="module")
def server() -> Any:
    token = subprocess.run(
        kubectl_cmd("-n", "firebreak", "create", "token", "firebreak-reader", "--duration=15m"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
    cfg = servers_config()
    reader = KubeReader(cfg.namespace, token)
    return build_server(reader, ServiceRegistry(reader.deployment_names, cfg.excluded_services))


@pytest.fixture
def injector() -> Iterator[tuple[Injector, str]]:
    run_id = f"leak-test-{datetime.now(UTC):%Y%m%dT%H%M%S%f}"
    inj = Injector(GroundTruthRecorder(GroundTruthSettings().conninfo()))  # type: ignore[call-arg]
    yield inj, run_id
    inj.clear(run_id)


@pytest.mark.parametrize("fault_id", CHAOS_FAULTS)
async def test_no_chaos_reference_in_any_k8s_read_output(
    server: Any, injector: tuple[Injector, str], fault_id: str
) -> None:
    inj, run_id = injector
    fault = load_catalog().get(fault_id)
    inj.inject(fault, run_id)
    await anyio.sleep(15)  # let Chaos Mesh reconcile and emit its events
    services = {fault.target, getattr(fault.params, "peer", fault.target)}
    since = (datetime.now(UTC) - timedelta(minutes=50)).isoformat()
    calls: list[tuple[str, dict[str, Any]]] = [("get_recent_events", {"since": since})]
    for svc in services:
        calls += [
            ("get_workload_status", {"service": svc}),
            ("get_rollout_history", {"service": svc}),
            ("get_recent_events", {"since": since, "service": svc}),
        ]
    async with Client(server) as client:
        for name, args in calls:
            result = await client.call_tool(name, args)
            blob = json.dumps(result.structured_content).lower()
            assert "chaos" not in blob, f"{name}({args}) leaked: {blob[:300]}"
