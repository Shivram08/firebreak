"""Fault catalog schema (design §3.3). The catalog itself is `faults/catalog.yaml`.

Harness-only: nothing under `firebreak.agents` or `firebreak.tools` may import
this package (import-linter contract, hard rule 5).
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

CATALOG_PATH = Path(__file__).with_name("catalog.yaml")


class FaultClass(StrEnum):
    transient_crash = "transient_crash"
    network_degradation = "network_degradation"
    resource_saturation = "resource_saturation"
    deploy_regression = "deploy_regression"
    config_error = "config_error"
    dependency_failure = "dependency_failure"
    flag = "flag"


class ExpectedAction(StrEnum):
    no_action = "no_action"
    escalate = "escalate"
    scale_deployment = "scale_deployment"
    rollback_deployment = "rollback_deployment"
    restart_deployment = "restart_deployment"


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PodKill(_Params):
    """Chaos Mesh PodChaos pod-kill on one pod of the target. One-shot; it self-heals."""

    mechanism: Literal["pod_kill"]


class NetworkDelay(_Params):
    """Chaos Mesh NetworkChaos delay on traffic from the target to `peer`."""

    mechanism: Literal["network_delay"]
    peer: str
    latency_ms: int = Field(gt=0, le=10_000)
    jitter_ms: int = Field(default=0, ge=0, le=5_000)


class NetworkLoss(_Params):
    """Chaos Mesh NetworkChaos packet loss on traffic from the target to `peer`."""

    mechanism: Literal["network_loss"]
    peer: str
    loss_percent: int = Field(gt=0, le=100)


class CpuStress(_Params):
    """Chaos Mesh StressChaos CPU on every pod of the target."""

    mechanism: Literal["cpu_stress"]
    workers: int = Field(gt=0, le=8)
    load_percent: int = Field(gt=0, le=100)


class ImageRollout(_Params):
    """Harness rollout of a broken image, annotated like an ordinary deploy."""

    mechanism: Literal["image_rollout"]
    image: str
    change_cause: str


class EnvRollout(_Params):
    """Harness rollout that changes one env var, annotated like an ordinary deploy."""

    mechanism: Literal["env_rollout"]
    env_name: str
    env_value: str
    change_cause: str


class ScaleToZero(_Params):
    """Harness scales a stateless leaf deployment to 0 replicas."""

    mechanism: Literal["scale_to_zero"]


class FlagdFlag(_Params):
    """Switches a flagd feature flag's default variant (warm-up slice only)."""

    mechanism: Literal["flagd_flag"]
    flag: str
    variant: str


Params = Annotated[
    PodKill
    | NetworkDelay
    | NetworkLoss
    | CpuStress
    | ImageRollout
    | EnvRollout
    | ScaleToZero
    | FlagdFlag,
    Field(discriminator="mechanism"),
]


class Fault(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    fault_class: FaultClass
    target: str
    params: Params
    expected_actions: list[ExpectedAction] = Field(min_length=1)
    remediable: bool
    slices: list[str] = Field(default_factory=list)
    description: str

    @property
    def mechanism(self) -> str:
        return self.params.mechanism

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.id.startswith(f"{self.fault_class.value}-"):
            raise ValueError(f"id {self.id!r} must start with '{self.fault_class.value}-'")
        terminal = {ExpectedAction.no_action, ExpectedAction.escalate}
        if self.remediable == bool(set(self.expected_actions) <= terminal):
            raise ValueError(
                f"{self.id}: remediable={self.remediable} contradicts {self.expected_actions}"
            )
        return self


class Catalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    faults: list[Fault]

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [f.id for f in self.faults]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate fault ids: {dupes}")
        return self

    def get(self, fault_id: str) -> Fault:
        for fault in self.faults:
            if fault.id == fault_id:
                return fault
        raise KeyError(fault_id)

    def classes(self) -> set[FaultClass]:
        return {f.fault_class for f in self.faults}


def load_catalog(path: Path = CATALOG_PATH) -> Catalog:
    return Catalog.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
