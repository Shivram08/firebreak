"""Live: each injector mechanism applies, looks like a normal change, and clears cleanly.

Needs `make up`. Do not run during a warmup or eval window: it injects faults.
"""

import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from pydantic import SecretStr

from faults.catalog import load_catalog
from faults.ground_truth import GroundTruthRecorder, GroundTruthSettings
from faults.injector import CHAOS_NS, FLAGD_FILE, RUN_LABEL, Injector, kubectl

pytestmark = pytest.mark.live

CATALOG = load_catalog()


def _gt_settings() -> GroundTruthSettings:
    return GroundTruthSettings()  # type: ignore[call-arg]


@pytest.fixture
def run_id() -> str:
    return f"live-test-{datetime.now(UTC):%Y%m%dT%H%M%S%f}"


@pytest.fixture
def injector(run_id: str) -> Iterator[Injector]:
    inj = Injector(GroundTruthRecorder(_gt_settings().conninfo()))
    yield inj
    inj.clear(run_id)  # never leave a fault behind, even on assertion failure


def _deploy(name: str) -> dict[str, object]:
    out: dict[str, object] = json.loads(
        kubectl("-n", "otel-demo", "get", "deployment", name, "-o", "json")
    )
    return out


def _wait_rollout(name: str) -> None:
    kubectl(
        "-n", "otel-demo", "rollout", "status", f"deployment/{name}", "--timeout=180s", timeout=200
    )


def _env(deploy: dict[str, object], container: str) -> dict[str, str]:
    spec = deploy["spec"]["template"]["spec"]  # type: ignore[index]
    (c,) = [c for c in spec["containers"] if c["name"] == container]
    return {e["name"]: e.get("value", "") for e in c.get("env", [])}


def _gt_rows(run_id: str) -> list[tuple[str, datetime | None]]:
    cfg = _gt_settings()
    reader_pw = _read_env_value("GT_READER_PASSWORD")
    conninfo = psycopg.conninfo.make_conninfo(
        host=cfg.gt_db_host,
        port=cfg.gt_db_port,
        dbname=cfg.gt_db_name,
        user="gt_reader",
        password=reader_pw.get_secret_value(),
    )
    with psycopg.connect(conninfo) as conn:
        return conn.execute(
            "SELECT fault_id, cleared_at FROM ground_truth.faults WHERE run_id = %s", (run_id,)
        ).fetchall()


def _read_env_value(key: str) -> SecretStr:
    for line in open(".env", encoding="utf-8").read().splitlines():  # noqa: SIM115
        if line.startswith(f"{key}="):
            return SecretStr(line.split("=", 1)[1])
    raise KeyError(key)


def test_scale_to_zero_and_restore(injector: Injector, run_id: str) -> None:
    before = _deploy("quote")["spec"]["replicas"]  # type: ignore[index]
    injector.inject(CATALOG.get("dependency_failure-quote"), run_id)
    assert _deploy("quote")["spec"]["replicas"] == 0  # type: ignore[index]

    injector.clear(run_id)
    assert _deploy("quote")["spec"]["replicas"] == before  # type: ignore[index]
    assert _gt_rows(run_id)[0][0] == "dependency_failure-quote"
    assert _gt_rows(run_id)[0][1] is not None
    _wait_rollout("quote")


def test_env_rollout_looks_like_a_deploy_and_undo_restores(injector: Injector, run_id: str) -> None:
    fault = CATALOG.get("config_error-checkout")
    before = _deploy("checkout")
    injector.inject(fault, run_id)

    after = _deploy("checkout")
    assert _env(after, "checkout")["PAYMENT_ADDR"] == "payment:8081"
    annotations = after["metadata"]["annotations"]  # type: ignore[index]
    assert annotations["kubernetes.io/change-cause"] == fault.params.change_cause  # type: ignore[union-attr]
    # Word-boundary match: "default" is everywhere in k8s JSON and is fine.
    leaks = re.findall(r"\b(?:firebreak|faults?|chaos|inject\w*)\b", json.dumps(after).lower())
    assert leaks == []

    injector.clear(run_id)
    _wait_rollout("checkout")
    restored = _deploy("checkout")
    assert _env(restored, "checkout") == _env(before, "checkout")


def test_image_rollout_and_undo_restores_image(injector: Injector, run_id: str) -> None:
    before = _deploy("currency")
    injector.inject(CATALOG.get("deploy_regression-currency"), run_id)
    spec = _deploy("currency")["spec"]["template"]  # type: ignore[index]
    assert spec["spec"]["containers"][0]["image"].endswith(":3.1.1-currency")
    assert spec["metadata"]["labels"]["app.kubernetes.io/version"] == "3.1.1"

    injector.clear(run_id)
    _wait_rollout("currency")
    restored = _deploy("currency")["spec"]["template"]  # type: ignore[index]
    original = before["spec"]["template"]  # type: ignore[index]
    assert restored["spec"]["containers"][0]["image"] == original["spec"]["containers"][0]["image"]
    assert restored["metadata"]["labels"] == original["metadata"]["labels"]


def test_chaos_object_lives_in_chaos_namespace_and_clears(injector: Injector, run_id: str) -> None:
    injector.inject(CATALOG.get("network_degradation-checkout-payment"), run_id)
    selector = f"{RUN_LABEL}={run_id}"
    listed = json.loads(
        kubectl("-n", CHAOS_NS, "get", "networkchaos", "-l", selector, "-o", "json")
    )
    assert len(listed["items"]) == 1
    otel_demo = kubectl("-n", "otel-demo", "get", "networkchaos", "-o", "name")
    assert otel_demo.strip() == ""

    injector.clear(run_id)
    for _ in range(10):
        listed = json.loads(
            kubectl("-n", CHAOS_NS, "get", "networkchaos", "-l", selector, "-o", "json")
        )
        if not listed["items"]:
            break
        time.sleep(2)
    assert listed["items"] == []


def test_flag_switch_and_restore(injector: Injector, run_id: str) -> None:
    # Read the file flagd actually watches, not the ConfigMap it was seeded from:
    # checking the ConfigMap once let this pass while the fault did nothing.
    def live_flags() -> dict[str, Any]:
        raw = kubectl(
            "-n", "otel-demo", "exec", "deploy/flagd", "-c", "flagd-ui", "--", "cat", FLAGD_FILE
        )
        flags: dict[str, Any] = json.loads(raw)["flags"]
        return flags

    def configmap_variant() -> str:
        cm = json.loads(
            kubectl("-n", "otel-demo", "get", "configmap", "flagd-config", "-o", "json")
        )
        variant: str = json.loads(cm["data"]["demo.flagd.json"])["flags"]["paymentFailure"][
            "defaultVariant"
        ]
        return variant

    before = live_flags()
    cm_before = configmap_variant()
    injector.inject(CATALOG.get("flag-payment"), run_id)
    assert live_flags()["paymentFailure"]["defaultVariant"] == "50%"
    assert configmap_variant() == cm_before  # no visible config change
    injector.clear(run_id)
    assert live_flags() == before
