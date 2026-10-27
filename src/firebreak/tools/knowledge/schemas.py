"""Contracts for the knowledge server: runbook and postmortem search, postmortem writes."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

FAULT_CLASSES = (
    "transient_crash",
    "network_degradation",
    "resource_saturation",
    "deploy_regression",
    "config_error",
    "dependency_failure",
    "flag",
    "unknown",
)


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunbookHit(_Out):
    title: str
    fault_class: str
    section: str
    text: str = Field(max_length=1200)
    score: float


class RunbookResult(_Out):
    """Runbook sections most similar to the query, best first."""

    query: str
    hits: list[RunbookHit]


class Postmortem(BaseModel):
    """What the scribe records after an incident, from the incident record only."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(max_length=80)
    fault_class: str = Field(description=f"one of {', '.join(FAULT_CLASSES)}")
    service: str = Field(max_length=80, description="the service diagnosed as the cause")
    symptoms: str = Field(max_length=600)
    root_cause: str = Field(max_length=600, description="as diagnosed, not ground truth")
    action: str = Field(
        max_length=200, description="no_action, escalate, or the catalog action taken"
    )
    verification: str = Field(
        max_length=200, description="recovered, not_recovered, inconclusive, n/a"
    )
    summary: str = Field(max_length=1000)


class PostmortemHit(_Out):
    incident_id: str
    fault_class: str
    service: str
    summary: str = Field(max_length=1000)
    root_cause: str = Field(max_length=600)
    action: str
    verification: str
    created_at: datetime
    score: float


class PostmortemResult(_Out):
    """Past incidents most similar to the query, best first. Diagnoses are past opinions."""

    query: str
    hits: list[PostmortemHit]


class WriteResult(_Out):
    incident_id: str
    collection: str
    point_id: str
