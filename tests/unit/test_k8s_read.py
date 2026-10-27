"""k8s_read tools over a fake reader built from real kubernetes model objects."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from kubernetes import client as k
from mcp import Client

from firebreak.tools.common.guard import MAX_RESULT_BYTES
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.k8s_read.schemas import (
    ConfigDiff,
    RecentEvents,
    RolloutHistory,
    WorkloadStatus,
)
from firebreak.tools.k8s_read.server import build_server

pytestmark = pytest.mark.unit

NOW = datetime.now(UTC)
UID = "dep-uid"


def _template(image: str, env: list[k.V1EnvVar], version: str = "3.1.0") -> k.V1PodTemplateSpec:
    return k.V1PodTemplateSpec(
        metadata=k.V1ObjectMeta(labels={"app": "checkout", "app.kubernetes.io/version": version}),
        spec=k.V1PodSpec(
            containers=[
                k.V1Container(
                    name="checkout",
                    image=image,
                    env=env,
                    resources=k.V1ResourceRequirements(limits={"memory": "20Mi"}),
                )
            ]
        ),
    )


ENV_V1 = [
    k.V1EnvVar(name="PAYMENT_ADDR", value="payment:8080"),
    k.V1EnvVar(name="DB_PASSWORD", value="hunter2"),
    k.V1EnvVar(
        name="API_TOKEN",
        value_from=k.V1EnvVarSource(secret_key_ref=k.V1SecretKeySelector(name="s", key="t")),
    ),
]
ENV_V2 = [ENV_V1[0].__class__(name="PAYMENT_ADDR", value="payment:8081"), *ENV_V1[1:]]


def _rs(revision: int, template: k.V1PodTemplateSpec, cause: str | None, replicas: int) -> Any:
    annotations = {"deployment.kubernetes.io/revision": str(revision)}
    if cause:
        annotations["kubernetes.io/change-cause"] = cause
    return k.V1ReplicaSet(
        metadata=k.V1ObjectMeta(
            name=f"checkout-{revision}",
            annotations=annotations,
            labels={"pod-template-hash": f"h{revision}"},
            creation_timestamp=NOW - timedelta(minutes=60 - revision),
            owner_references=[
                k.V1OwnerReference(
                    api_version="apps/v1", kind="Deployment", name="checkout", uid=UID
                )
            ],
        ),
        spec=k.V1ReplicaSetSpec(
            selector=k.V1LabelSelector(match_labels={"app": "checkout"}), template=template
        ),
        status=k.V1ReplicaSetStatus(replicas=replicas),
    )


def _pod(name: str, restarts: int, oom: bool, waiting: str | None) -> Any:
    last = (
        k.V1ContainerState(
            terminated=k.V1ContainerStateTerminated(
                exit_code=137, reason="OOMKilled", finished_at=NOW
            )
        )
        if oom
        else None
    )
    state = (
        k.V1ContainerState(waiting=k.V1ContainerStateWaiting(reason=waiting)) if waiting else None
    )
    return k.V1Pod(
        metadata=k.V1ObjectMeta(name=name),
        status=k.V1PodStatus(
            phase="Running",
            container_statuses=[
                k.V1ContainerStatus(
                    name="checkout",
                    image="i",
                    image_id="i",
                    ready=waiting is None,
                    restart_count=restarts,
                    last_state=last,
                    state=state,
                )
            ],
        ),
    )


def _event(
    name: str,
    reason: str,
    message: str,
    *,
    kind: str = "Pod",
    type_: str = "Warning",
    api_version: str = "v1",
    component: str = "kubelet",
    count: int = 1,
    age_min: int = 5,
) -> Any:
    when = NOW - timedelta(minutes=age_min)
    return k.CoreV1Event(
        metadata=k.V1ObjectMeta(name=f"{name}.{reason}", creation_timestamp=when),
        involved_object=k.V1ObjectReference(kind=kind, name=name, api_version=api_version),
        reason=reason,
        message=message,
        type=type_,
        count=count,
        first_timestamp=when,
        last_timestamp=when,
        source=k.V1EventSource(component=component),
    )


class FakeReader:
    def __init__(self, pods: list[Any] | None = None, events: list[Any] | None = None) -> None:
        self._pods = (
            pods if pods is not None else [_pod("checkout-2-abc", 3, True, "CrashLoopBackOff")]
        )
        self._events = events if events is not None else []
        self._rs = [
            _rs(1, _template("demo:3.1.0-checkout", ENV_V1), None, 0),
            _rs(2, _template("demo:3.1.0-checkout", ENV_V2), "checkout: move payment port", 1),
        ]

    async def deployment_names(self) -> list[str]:
        return ["checkout", "cart", "flagd"]

    async def deployment(self, name: str) -> Any:
        return k.V1Deployment(
            metadata=k.V1ObjectMeta(
                name=name, uid=UID, annotations={"deployment.kubernetes.io/revision": "2"}
            ),
            spec=k.V1DeploymentSpec(
                replicas=1,
                selector=k.V1LabelSelector(match_labels={"app": name}),
                template=_template("demo:3.1.0-checkout", ENV_V2),
            ),
            status=k.V1DeploymentStatus(
                ready_replicas=0,
                updated_replicas=1,
                available_replicas=0,
                conditions=[
                    k.V1DeploymentCondition(
                        type="Available",
                        status="False",
                        reason="MinimumReplicasUnavailable",
                        message="user ops@example.com paged",
                    )
                ],
            ),
        )

    async def replica_sets(self, deployment: Any) -> list[Any]:
        return self._rs

    async def pods(self, deployment: Any) -> list[Any]:
        return self._pods

    async def events(self) -> list[Any]:
        return self._events


def _server(reader: FakeReader) -> Any:
    return build_server(reader, ServiceRegistry(reader.deployment_names, frozenset({"flagd"})))  # type: ignore[arg-type]


async def _call(server: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as c:
        result = await c.call_tool(name, args)
    assert not result.is_error, result.content
    payload: dict[str, Any] = result.structured_content["result"]
    assert len(json.dumps(payload).encode()) <= MAX_RESULT_BYTES
    return payload


async def test_workload_status_reports_crashloop_and_oom() -> None:
    out = WorkloadStatus.model_validate(
        await _call(_server(FakeReader()), "get_workload_status", {"service": "checkout"})
    )
    assert (out.desired_replicas, out.ready_replicas, out.current_revision) == (1, 0, 2)
    assert out.total_restarts == 3
    assert out.oom_killed_pods == 1
    assert out.pods[0].waiting_reason == "CrashLoopBackOff"
    assert out.pods[0].last_termination_reason == "OOMKilled"
    assert out.conditions[0].message == "user [email] paged"  # scrubbed


async def test_rollout_history_newest_first_with_change_cause() -> None:
    out = RolloutHistory.model_validate(
        await _call(_server(FakeReader()), "get_rollout_history", {"service": "checkout"})
    )
    assert [r.revision for r in out.revisions] == [2, 1]
    assert out.revisions[0].change_cause == "checkout: move payment port"


async def test_config_diff_shows_env_change_and_hides_secrets() -> None:
    out = ConfigDiff.model_validate(
        await _call(
            _server(FakeReader()),
            "get_config_diff",
            {"service": "checkout", "from_revision": 1, "to_revision": 2},
        )
    )
    assert [(c.field, c.before, c.after) for c in out.changes] == [
        ("containers[checkout].env.PAYMENT_ADDR", "payment:8080", "payment:8081")
    ]
    assert not out.identical
    # identical revision compares secrets too: nothing leaks even in "unchanged" fields
    same = ConfigDiff.model_validate(
        await _call(
            _server(FakeReader()),
            "get_config_diff",
            {"service": "checkout", "from_revision": 2, "to_revision": 2},
        )
    )
    assert same.identical


async def test_config_diff_unknown_revision_is_tool_error() -> None:
    out = await _call(
        _server(FakeReader()),
        "get_config_diff",
        {"service": "checkout", "from_revision": 1, "to_revision": 9},
    )
    assert out["code"] == "not_found"
    assert "[1, 2]" in out["hint"]


async def test_secret_values_never_appear_in_any_output() -> None:
    server = _server(FakeReader())
    blobs = [
        json.dumps(await _call(server, tool, args))
        for tool, args in [
            ("get_workload_status", {"service": "checkout"}),
            ("get_rollout_history", {"service": "checkout"}),
            ("get_config_diff", {"service": "checkout", "from_revision": 1, "to_revision": 2}),
        ]
    ]
    assert not any("hunter2" in b for b in blobs)


async def test_events_drop_chaos_normal_and_excluded_and_old() -> None:
    since = (NOW - timedelta(minutes=30)).isoformat()
    events = [
        _event("checkout-2-abc", "BackOff", "Back-off restarting failed container", count=4),
        _event("checkout-2-abc", "BackOff", "Back-off restarting failed container", count=2),
        _event(
            "checkout-2-abc",
            "Updated",
            "Successfully update ObservedGeneration and FailedMessage of resource",
            kind="PodNetworkChaos",
            api_version="chaos-mesh.org/v1alpha1",
            component="podnetworkchaos",
        ),
        _event("checkout-2-abc", "Failed", "chaos-daemon applied tc rule"),
        _event("cart-7-x", "Started", "Started container", type_="Normal"),
        _event("flagd-1-y", "Unhealthy", "Readiness probe failed"),
        _event("cart-7-x", "Unhealthy", "Readiness probe failed", age_min=45),
    ]
    out = RecentEvents.model_validate(
        await _call(_server(FakeReader(events=events)), "get_recent_events", {"since": since})
    )
    assert [(e.reason, e.object_name, e.count) for e in out.events] == [
        ("BackOff", "checkout-2-abc", 6)
    ]
    assert "chaos" not in out.model_dump_json().lower()


async def test_events_filtered_by_service() -> None:
    since = (NOW - timedelta(minutes=30)).isoformat()
    events = [_event("checkout-2-abc", "BackOff", "x"), _event("cart-7-x", "Unhealthy", "y")]
    out = RecentEvents.model_validate(
        await _call(
            _server(FakeReader(events=events)),
            "get_recent_events",
            {"since": since, "service": "cart"},
        )
    )
    assert [e.object_name for e in out.events] == ["cart-7-x"]


async def test_unknown_and_excluded_services_are_tool_errors() -> None:
    server = _server(FakeReader())
    assert (await _call(server, "get_workload_status", {"service": "flagd"}))[
        "code"
    ] == "unknown_service"
    assert (await _call(server, "get_rollout_history", {"service": "chekout"}))["hint"].startswith(
        "did you mean"
    )


async def test_worst_case_outputs_stay_within_budget() -> None:
    since = (NOW - timedelta(minutes=30)).isoformat()
    long = "x" * 2000
    pods = [_pod(f"checkout-2-{'p' * 50}{i}", 99, True, "CrashLoopBackOff") for i in range(40)]
    events = [_event(f"checkout-{i}-{'e' * 40}", f"Reason{i}", f"{long}{i}") for i in range(60)]
    server = _server(FakeReader(pods=pods, events=events))
    status = WorkloadStatus.model_validate(
        await _call(server, "get_workload_status", {"service": "checkout"})
    )
    assert len(status.pods) == 10
    assert status.pods_truncated
    ev = RecentEvents.model_validate(await _call(server, "get_recent_events", {"since": since}))
    assert len(ev.events) == 20
    assert ev.truncated
    assert all(len(e.message) <= 300 for e in ev.events)


@pytest.mark.parametrize("model", [WorkloadStatus, RolloutHistory, ConfigDiff, RecentEvents])
def test_schema_round_trip(model: Any) -> None:
    schema = model.model_json_schema()
    assert schema["type"] == "object"
    assert model.__doc__
