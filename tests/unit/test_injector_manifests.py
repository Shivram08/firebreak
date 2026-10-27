import pytest

from faults.catalog import load_catalog
from faults.injector import CHANGE_CAUSE, CHAOS_NS, RUN_LABEL, chaos_manifest, rollout_patch

pytestmark = pytest.mark.unit

CATALOG = load_catalog()


def test_network_delay_shapes_peer_replies_to_caller() -> None:
    # Rule lives on the peer (payment), filtering replies to the caller (checkout):
    # a filter inside the caller never matches ClusterIP-addressed packets.
    m = chaos_manifest(CATALOG.get("network_degradation-checkout-payment"), "run 1")
    assert m is not None
    assert m["kind"] == "NetworkChaos"
    assert m["metadata"]["namespace"] == CHAOS_NS
    assert m["metadata"]["labels"][RUN_LABEL] == "run-1"
    spec = m["spec"]
    assert spec["selector"] == {
        "namespaces": ["otel-demo"],
        "labelSelectors": {"opentelemetry.io/name": "payment"},
    }
    assert spec["direction"] == "to"
    assert spec["target"]["selector"]["labelSelectors"] == {"opentelemetry.io/name": "checkout"}
    assert spec["delay"]["latency"] == "1500ms"


def test_pod_kill_hits_one_pod() -> None:
    m = chaos_manifest(CATALOG.get("transient_crash-cart"), "r")
    assert m is not None
    assert (m["kind"], m["spec"]["action"], m["spec"]["mode"]) == ("PodChaos", "pod-kill", "one")


def test_cpu_stress() -> None:
    m = chaos_manifest(CATALOG.get("resource_saturation-product-catalog"), "r")
    assert m is not None
    assert m["spec"]["stressors"] == {"cpu": {"workers": 4, "load": 100}}


def test_chaos_names_are_valid_k8s_names() -> None:
    for fault in CATALOG.faults:
        m = chaos_manifest(fault, "manual-20261026T120000Z")
        if m is not None:
            name = m["metadata"]["name"]
            assert len(name) <= 63
            assert name == name.lower()
            assert "_" not in name


def test_image_rollout_bumps_version_and_change_cause() -> None:
    patch = rollout_patch(CATALOG.get("deploy_regression-currency"))
    assert patch is not None
    assert patch["metadata"]["annotations"][CHANGE_CAUSE] == "bump currency to 3.1.1"
    template = patch["spec"]["template"]
    assert template["metadata"]["labels"]["app.kubernetes.io/version"] == "3.1.1"
    assert template["spec"]["containers"] == [
        {"name": "currency", "image": "ghcr.io/open-telemetry/demo:3.1.1-currency"}
    ]


def test_env_rollout_changes_one_var() -> None:
    patch = rollout_patch(CATALOG.get("config_error-checkout"))
    assert patch is not None
    (container,) = patch["spec"]["template"]["spec"]["containers"]
    assert container == {
        "name": "checkout",
        "env": [{"name": "PAYMENT_ADDR", "value": "payment:8081"}],
    }


def test_nothing_in_otel_demo_says_fault() -> None:
    for fault in CATALOG.faults:
        patch = rollout_patch(fault)
        if patch is not None:
            assert "fault" not in str(patch).lower()
            assert "firebreak" not in str(patch).lower()


def test_non_chaos_faults_have_no_manifest() -> None:
    assert chaos_manifest(CATALOG.get("dependency_failure-quote"), "r") is None
    assert rollout_patch(CATALOG.get("dependency_failure-quote")) is None
