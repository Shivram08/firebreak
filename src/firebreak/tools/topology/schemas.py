"""Contracts for the topology server: dependency neighborhoods and blast radius.

Edges come from traces (Jaeger call counts) with the *callee's* server-side
error ratio and p95, so two callers of one service show the same edge stats.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Edge(_Out):
    caller: str
    callee: str
    rps: float
    error_ratio: float | None = Field(description="callee's server-side error ratio")
    p95_ms: float | None = Field(description="callee's server-side p95 latency")


class Dependencies(_Out):
    """Services within `depth` hops of one service, with the latest edge stats."""

    service: str
    direction: Literal["upstream", "downstream", "both"]
    depth: int
    nodes: list[str]
    edges: list[Edge]
    snapshot_at: datetime | None
    stale: bool = Field(description="True if the topology snapshot is over 15 minutes old")


class SharedDependency(_Out):
    service: str
    depended_on_by: list[str]


class SharedDependencies(_Out):
    """Downstream services (within 3 hops) that every input service depends on."""

    services: list[str]
    shared: list[SharedDependency]
    snapshot_at: datetime | None
    stale: bool


class Dependent(_Out):
    service: str
    hops: int


class BlastRadius(_Out):
    """Upstream services that depend on this one (directly or transitively), nearest first."""

    service: str
    dependents: list[Dependent]
    snapshot_at: datetime | None
    stale: bool
