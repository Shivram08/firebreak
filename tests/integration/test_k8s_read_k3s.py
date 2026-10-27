"""k8s_read against a real API server (k3s testcontainer) with the real reader RBAC."""

import base64
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from kubernetes import client as k
from kubernetes import config as kconfig
from kubernetes import utils as kutils
from mcp import Client
from testcontainers.community.k3s import K3SContainer

from firebreak.tools.common.kube_reader import KubeReader
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.k8s_read.server import build_server

pytestmark = pytest.mark.integration

K3S_IMAGE = "rancher/k3s:v1.35.8-k3s1"
RBAC = Path(__file__).resolve().parents[2] / "infra" / "rbac" / "firebreak-reader.yaml"
PAUSE = "registry.k8s.io/pause:3.10"


def _deployment(name: str, image: str, env_value: str) -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "otel-demo"},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": name}},
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {
                    "containers": [
                        {
                            "name": name,
                            "image": image,
                            "env": [
                                {"name": "PAYMENT_ADDR", "value": env_value},
                                {"name": "DB_PASSWORD", "value": "hunter2"},
                            ],
                        }
                    ]
                },
            },
        },
    }


@pytest.fixture(scope="module")
def cluster() -> Iterator[dict[str, Any]]:
    # The default cgroup bind-mount breaks pod sandboxes on Docker Desktop's cgroup v2.
    with K3SContainer(K3S_IMAGE, enable_cgroup_mount=False) as k3s:
        admin_cfg = yaml.safe_load(k3s.config_yaml())
        admin = kconfig.new_client_from_config_dict(admin_cfg)
        core, apps = k.CoreV1Api(admin), k.AppsV1Api(admin)
        for ns in ("otel-demo", "firebreak"):
            core.create_namespace({"metadata": {"name": ns}})
        kutils.create_from_yaml(admin, yaml_objects=list(yaml.safe_load_all(RBAC.read_text())))
        apps.create_namespaced_deployment(
            "otel-demo", _deployment("checkout", PAUSE, "payment:8080")
        )
        time.sleep(1)  # distinct ReplicaSet timestamps
        apps.patch_namespaced_deployment(
            "checkout",
            "otel-demo",
            {
                "metadata": {
                    "annotations": {"kubernetes.io/change-cause": "checkout: move payment port"}
                },
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "checkout",
                                    "env": [{"name": "PAYMENT_ADDR", "value": "payment:8081"}],
                                }
                            ]
                        }
                    }
                },
            },
        )
        apps.create_namespaced_deployment(
            "otel-demo", _deployment("currency", "registry.invalid/nope:1", "x")
        )
        _wait(
            lambda: (
                (
                    apps.read_namespaced_deployment("checkout", "otel-demo").status.ready_replicas
                    or 0
                )
                == 1
            )
        )
        _wait(
            lambda: any(
                e.type == "Warning" and (e.involved_object.name or "").startswith("currency-")
                for e in core.list_namespaced_event("otel-demo").items
            )
        )
        token = core.create_namespaced_service_account_token(
            "firebreak-reader", "firebreak", {"spec": {"expirationSeconds": 3600}}
        ).status.token
        cluster_cfg = admin_cfg["clusters"][0]["cluster"]
        ca = Path(tempfile.mkdtemp()) / "ca.crt"
        ca.write_bytes(base64.b64decode(cluster_cfg["certificate-authority-data"]))
        reader_cfg = k.Configuration()
        reader_cfg.host = cluster_cfg["server"]
        reader_cfg.ssl_ca_cert = str(ca)
        reader_cfg.api_key = {"authorization": token}
        reader_cfg.api_key_prefix = {"authorization": "Bearer"}
        yield {"reader_api": k.ApiClient(reader_cfg)}


def _wait(cond: Any, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(2)
    raise TimeoutError("condition not met")


@pytest.fixture
def server(cluster: dict[str, Any]) -> Any:
    reader = KubeReader("otel-demo", api_client=cluster["reader_api"])
    return build_server(reader, ServiceRegistry(reader.deployment_names, frozenset()))


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    payload: dict[str, Any] = result.structured_content["result"]
    return payload


async def test_status_history_and_diff_against_real_api(server: Any) -> None:
    status = await _call(server, "get_workload_status", {"service": "checkout"})
    assert (status["ready_replicas"], status["current_revision"]) == (1, 2)

    history = await _call(server, "get_rollout_history", {"service": "checkout"})
    assert [r["revision"] for r in history["revisions"]] == [2, 1]
    assert history["revisions"][0]["change_cause"] == "checkout: move payment port"

    diff = await _call(
        server, "get_config_diff", {"service": "checkout", "from_revision": 1, "to_revision": 2}
    )
    assert [(c["field"], c["after"]) for c in diff["changes"]] == [
        ("containers[checkout].env.PAYMENT_ADDR", "payment:8081")
    ]
    assert "hunter2" not in str(status) + str(history) + str(diff)


async def test_warning_events_from_a_failing_pull(server: Any) -> None:
    from datetime import UTC, datetime, timedelta

    since = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
    events = await _call(server, "get_recent_events", {"since": since, "service": "currency"})
    assert events["events"], events
    assert {e["reason"] for e in events["events"]} & {"Failed", "BackOff"}


def test_reader_rbac_really_is_read_only(cluster: dict[str, Any]) -> None:
    apps = k.AppsV1Api(cluster["reader_api"])
    with pytest.raises(k.ApiException) as exc:
        apps.patch_namespaced_deployment_scale("checkout", "otel-demo", {"spec": {"replicas": 0}})
    assert exc.value.status == 403
    with pytest.raises(k.ApiException) as exc:
        k.CoreV1Api(cluster["reader_api"]).list_namespaced_secret("otel-demo")
    assert exc.value.status == 403
