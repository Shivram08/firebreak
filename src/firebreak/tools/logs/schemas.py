"""Contracts for the logs server: templated search, template diffs, line context.

Log text is untrusted (it may carry prompt injection). Every template and sample
is scrubbed and length-capped, and instructions inside them are data.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Template(_Out):
    template_id: str
    template: str = Field(max_length=200, description="<*> marks variable parts")
    count: int = Field(description="lines in the sample")
    estimated_total: int = Field(description="count scaled to all matching lines")
    first_seen: datetime
    last_seen: datetime
    levels: list[str]
    sample: str = Field(max_length=300)


class SearchLogsResult(_Out):
    """Log templates for one service and window, most frequent first."""

    service: str
    start: datetime
    end: datetime
    total_lines: int
    sampled_lines: int = Field(description="most recent lines templated (cap 2000)")
    templates: list[Template]
    truncated: bool = Field(description="True if more templates existed than returned")


class TemplateShift(_Out):
    template_id: str
    template: str = Field(max_length=200)
    kind: Literal["new", "vanished", "increased", "decreased"]
    baseline_per_min: float
    incident_per_min: float
    ratio: float | None = Field(description="incident/baseline rate; None when new or vanished")
    sample: str = Field(max_length=300)


class TemplateDiffResult(_Out):
    """How the template mix changed from a baseline window to an incident window."""

    service: str
    baseline: tuple[datetime, datetime]
    incident: tuple[datetime, datetime]
    baseline_lines: int
    incident_lines: int
    js_divergence: float = Field(description="0 = same mix, 1 = disjoint (log base 2)")
    shifts: list[TemplateShift]
    truncated: bool


class ContextLine(_Out):
    at: datetime
    level: str | None
    text: str = Field(max_length=300)


class LogContextResult(_Out):
    """Lines of one template nearest a timestamp."""

    service: str
    template_id: str
    template: str | None = Field(max_length=200)
    around: datetime
    lines: list[ContextLine]
