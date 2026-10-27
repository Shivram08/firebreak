"""Inject and clear catalog faults (design §3.3), recording ground truth.

Chaos Mesh objects live in the `chaos-mesh` namespace, which agents have no RBAC
on. Rollout faults are a single strategic-merge patch, so the new ReplicaSet
carries an ordinary change-cause and nothing in `otel-demo` says "fault".
Undo information is kept in a local state file so `clear` can restore it.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from faults.catalog import (
    CpuStress,
    EnvRollout,
    Fault,
    FlagdFlag,
    ImageRollout,
    NetworkDelay,
    NetworkLoss,
    PodKill,
    ScaleToZero,
)
from faults.ground_truth import GroundTruthRecorder
from firebreak.common.kube import kubectl_cmd

TARGET_NS = "otel-demo"
CHAOS_NS = "chaos-mesh"
RUN_LABEL = "firebreak.harness/run-id"
POD_SELECTOR_KEY = "opentelemetry.io/name"
CHANGE_CAUSE = "kubernetes.io/change-cause"
FLAGD_DEPLOYMENT = "deploy/flagd"
FLAGD_UI_CONTAINER = "flagd-ui"
FLAGD_FILE = "/app/data/demo.flagd.json"  # shared emptyDir; flagd reads it as ./etc/flagd/...
CHAOS_KINDS = ("podchaos", "networkchaos", "stresschaos")
STATE_FILE = Path(__file__).resolve().parents[1] / ".firebreak" / "active-faults.json"


class InjectionError(RuntimeError):
    pass


def kubectl(*args: str, stdin: str | None = None, timeout: float = 120) -> str:
    proc = subprocess.run(
        kubectl_cmd(*args),
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise InjectionError(f"kubectl {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


@dataclass
class ActiveFault:
    run_id: str
    fault_id: str
    injected_at: str
    undo: dict[str, Any] = field(default_factory=dict)


def _load_state() -> list[ActiveFault]:
    if not STATE_FILE.exists():
        return []
    return [ActiveFault(**a) for a in json.loads(STATE_FILE.read_text(encoding="utf-8"))]


def _save_state(active: list[ActiveFault]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps([asdict(a) for a in active], indent=2), encoding="utf-8")


def _k8s_name(fault: Fault, run_id: str) -> str:
    suffix = hashlib.sha256(run_id.encode()).hexdigest()[:8]
    return f"{fault.id.replace('_', '-')}-{suffix}"[:63]


def _selector(service: str) -> dict[str, Any]:
    return {"namespaces": [TARGET_NS], "labelSelectors": {POD_SELECTOR_KEY: service}}


def chaos_manifest(fault: Fault, run_id: str) -> dict[str, Any] | None:
    """The Chaos Mesh object for a fault, or None if it isn't a Chaos Mesh fault."""
    p = fault.params
    spec: dict[str, Any]
    selected = fault.target
    match p:
        case PodKill():
            kind, spec = "PodChaos", {"action": "pod-kill", "mode": "one"}
        case NetworkDelay(peer=peer, latency_ms=latency, jitter_ms=jitter):
            kind, selected = "NetworkChaos", peer
            spec = {
                "action": "delay",
                **_reply_path(fault.target),
                "delay": {"latency": f"{latency}ms", "jitter": f"{jitter}ms", "correlation": "0"},
            }
        case NetworkLoss(peer=peer, loss_percent=loss):
            kind, selected = "NetworkChaos", peer
            spec = {
                "action": "loss",
                **_reply_path(fault.target),
                "loss": {"loss": str(loss), "correlation": "0"},
            }
        case CpuStress(workers=workers, load_percent=load):
            kind = "StressChaos"
            spec = {"mode": "all", "stressors": {"cpu": {"workers": workers, "load": load}}}
        case _:
            return None
    return {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": kind,
        "metadata": {
            "name": _k8s_name(fault, run_id),
            "namespace": CHAOS_NS,
            "labels": {RUN_LABEL: _label_value(run_id)},
        },
        "spec": {"selector": _selector(selected), **spec},
    }


def _reply_path(caller: str) -> dict[str, Any]:
    """Shape traffic on the peer's replies to `caller`, not on the caller's requests.

    The caller dials a Service ClusterIP; kube-proxy only rewrites it to a pod IP
    after the packet leaves the caller's netns, so a tc filter on the peer's pod
    IPs inside the caller never matches (measured: no added latency). Replies
    leaving the peer carry the caller's real pod IP, so filtering there works.
    """
    return {
        "mode": "all",
        "direction": "to",
        "target": {"mode": "all", "selector": _selector(caller)},
    }


def _label_value(run_id: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)[:63].strip("-_.")
    return value or "run"


def _version_from_image(image: str) -> str | None:
    match = re.search(r":(\d+\.\d+\.\d+)(?:-|$)", image)
    return match.group(1) if match else None


def rollout_patch(fault: Fault) -> dict[str, Any] | None:
    """Strategic-merge patch for a rollout fault, or None for other mechanisms."""
    p = fault.params
    template: dict[str, Any]
    match p:
        case ImageRollout(image=image, change_cause=cause):
            template = {"spec": {"containers": [{"name": fault.target, "image": image}]}}
            version = _version_from_image(image)
            if version:
                template["metadata"] = {"labels": {"app.kubernetes.io/version": version}}
        case EnvRollout(env_name=name, env_value=value, change_cause=cause):
            env = [{"name": name, "value": value}]
            template = {"spec": {"containers": [{"name": fault.target, "env": env}]}}
        case _:
            return None
    return {"metadata": {"annotations": {CHANGE_CAUSE: cause}}, "spec": {"template": template}}


class Injector:
    def __init__(self, recorder: GroundTruthRecorder) -> None:
        self._recorder = recorder

    def inject(self, fault: Fault, run_id: str) -> ActiveFault:
        active = _load_state()
        if any(a.fault_id == fault.id and a.run_id == run_id for a in active):
            raise InjectionError(f"{fault.id} is already active in run {run_id}")
        injected_at = datetime.now(UTC)
        undo = self._apply(fault, run_id)
        entry = ActiveFault(run_id, fault.id, injected_at.isoformat(), undo)
        _save_state([*active, entry])
        self._recorder.record_injection(run_id, fault, injected_at)
        return entry

    def _apply(self, fault: Fault, run_id: str) -> dict[str, Any]:
        manifest = chaos_manifest(fault, run_id)
        if manifest is not None:
            kubectl("apply", "-f", "-", stdin=yaml.safe_dump(manifest))
            return {"chaos": {"kind": manifest["kind"], "name": manifest["metadata"]["name"]}}

        deploy = f"deployment/{fault.target}"
        patch = rollout_patch(fault)
        if patch is not None:
            revision = kubectl(
                "-n", TARGET_NS, "get", deploy,
                "-o", "jsonpath={.metadata.annotations.deployment\\.kubernetes\\.io/revision}",
            ).strip()  # fmt: skip
            kubectl(
                "-n", TARGET_NS, "patch", deploy, "--type", "strategic", "-p", json.dumps(patch)
            )
            return {"rollout": {"deployment": fault.target, "revision": revision}}

        match fault.params:
            case ScaleToZero():
                replicas = kubectl(
                    "-n", TARGET_NS, "get", deploy, "-o", "jsonpath={.spec.replicas}"
                ).strip()  # fmt: skip
                kubectl("-n", TARGET_NS, "scale", deploy, "--replicas=0")
                return {"scale": {"deployment": fault.target, "replicas": int(replicas)}}
            case FlagdFlag(flag=flag, variant=variant):
                previous = self._set_flag(flag, variant)
                return {"flag": {"flag": flag, "variant": previous}}
        raise InjectionError(f"no injector for mechanism {fault.mechanism}")

    def _set_flag(self, flag: str, variant: str) -> str:
        """Rewrite flagd's live flag file, the way the demo's flag UI does.

        flagd watches a copy in an emptyDir that an init container fills from the
        ConfigMap at pod start, so patching the ConfigMap never reaches it.
        """
        exec_ = ("-n", TARGET_NS, "exec", FLAGD_DEPLOYMENT, "-c", FLAGD_UI_CONTAINER)
        flags = json.loads(kubectl(*exec_, "--", "cat", FLAGD_FILE))
        if variant not in flags["flags"][flag]["variants"]:
            raise InjectionError(f"flag {flag} has no variant {variant!r}")
        previous: str = flags["flags"][flag]["defaultVariant"]
        flags["flags"][flag]["defaultVariant"] = variant
        kubectl(
            *exec_[:3], "-i", *exec_[3:], "--", "sh", "-c", f"cat > {FLAGD_FILE}",
            stdin=json.dumps(flags, indent=2),
        )  # fmt: skip
        return previous

    def clear(self, run_id: str | None = None) -> list[str]:
        """Undo every active fault (or those of one run) and stamp `cleared_at`."""
        active = _load_state()
        todo = [a for a in active if run_id is None or a.run_id == run_id]
        cleared: list[str] = []
        for entry in todo:
            self._undo(entry.undo)
            cleared.append(entry.fault_id)
        # Belt and braces: remove any harness chaos object, even ones the state file lost.
        selector = f"{RUN_LABEL}={_label_value(run_id)}" if run_id else RUN_LABEL
        kubectl(
            "-n", CHAOS_NS, "delete", ",".join(CHAOS_KINDS), "-l", selector, "--ignore-not-found"
        )
        now = datetime.now(UTC)
        for rid in sorted({a.run_id for a in todo}):
            self._recorder.record_clear(rid, now)
        _save_state([a for a in active if a not in todo])
        return cleared

    def _undo(self, undo: dict[str, Any]) -> None:
        if chaos := undo.get("chaos"):
            kubectl(
                "-n", CHAOS_NS, "delete", chaos["kind"].lower(), chaos["name"], "--ignore-not-found"
            )
        elif rollout := undo.get("rollout"):
            kubectl(
                "-n", TARGET_NS, "rollout", "undo", f"deployment/{rollout['deployment']}",
                f"--to-revision={rollout['revision']}",
            )  # fmt: skip
        elif scale := undo.get("scale"):
            kubectl(
                "-n", TARGET_NS, "scale", f"deployment/{scale['deployment']}",
                f"--replicas={scale['replicas']}",
            )  # fmt: skip
        elif flag := undo.get("flag"):
            self._set_flag(flag["flag"], flag["variant"])
