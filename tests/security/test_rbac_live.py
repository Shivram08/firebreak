"""Live RBAC checks against kind-firebreak via `kubectl auth can-i --as`."""

import subprocess

import pytest

from firebreak.common.kube import kubectl_cmd

pytestmark = pytest.mark.live

READER = "system:serviceaccount:firebreak:firebreak-reader"
REMEDIATOR = "system:serviceaccount:firebreak:firebreak-remediator"


def can_i(who: str, verb: str, resource: str, namespace: str) -> bool:
    proc = subprocess.run(
        kubectl_cmd("auth", "can-i", verb, resource, "-n", namespace, "--as", who),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    answer = proc.stdout.strip()
    assert answer in {"yes", "no"}, proc.stderr
    return answer == "yes"


@pytest.mark.parametrize(
    ("verb", "resource"),
    [
        ("get", "deployments.apps"),
        ("list", "replicasets.apps"),
        ("watch", "pods"),
        ("list", "events"),
    ],
)
def test_reader_can_read_otel_demo(verb: str, resource: str) -> None:
    assert can_i(READER, verb, resource, "otel-demo")


@pytest.mark.parametrize(
    ("verb", "resource", "namespace"),
    [
        ("patch", "deployments.apps", "otel-demo"),
        ("update", "deployments.apps", "otel-demo"),
        ("delete", "pods", "otel-demo"),
        ("create", "pods", "otel-demo"),
        ("patch", "deployments.apps/scale", "otel-demo"),
        ("get", "secrets", "otel-demo"),
        ("get", "configmaps", "otel-demo"),
        ("create", "pods/exec", "otel-demo"),
        ("list", "pods", "chaos-mesh"),
        ("list", "podchaos.chaos-mesh.org", "otel-demo"),
        ("list", "pods", "elastic"),
        ("get", "secrets", "elastic"),
    ],
)
def test_reader_denied(verb: str, resource: str, namespace: str) -> None:
    assert not can_i(READER, verb, resource, namespace)


@pytest.mark.parametrize(
    ("verb", "resource"),
    [
        ("get", "deployments.apps"),
        ("patch", "deployments.apps"),
        ("patch", "deployments.apps/scale"),
    ],
)
def test_remediator_can_act_in_otel_demo(verb: str, resource: str) -> None:
    assert can_i(REMEDIATOR, verb, resource, "otel-demo")


@pytest.mark.parametrize(
    ("verb", "resource", "namespace"),
    [
        ("delete", "deployments.apps", "otel-demo"),
        ("create", "deployments.apps", "otel-demo"),
        ("delete", "pods", "otel-demo"),
        ("patch", "pods", "otel-demo"),
        ("get", "secrets", "otel-demo"),
        ("create", "pods/exec", "otel-demo"),
        ("patch", "statefulsets.apps", "otel-demo"),
        ("patch", "deployments.apps", "chaos-mesh"),
        ("list", "pods", "chaos-mesh"),
        ("create", "podchaos.chaos-mesh.org", "otel-demo"),
        ("delete", "podchaos.chaos-mesh.org", "chaos-mesh"),
        ("patch", "deployments.apps", "elastic"),
        ("patch", "deployments.apps", "firebreak"),
    ],
)
def test_remediator_denied(verb: str, resource: str, namespace: str) -> None:
    assert not can_i(REMEDIATOR, verb, resource, namespace)
