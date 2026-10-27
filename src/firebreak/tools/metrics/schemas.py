"""Contracts for the metrics server: RED series, anomalies, bounded PromQL results.

Points are `[seconds_since_start, value]` pairs, at most 60 per series.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Summary(_Out):
    min: float
    max: float
    mean: float
    last: float


class Series(_Out):
    name: str
    unit: str
    summary: Summary | None = Field(description="None when the series has no data")
    points: list[tuple[int, float]] = Field(description="[seconds since start, value], <= 60")


class RedResult(_Out):
    """Request rate, error ratio, and p50/p95/p99 latency of one service's server spans."""

    service: str
    start: datetime
    end: datetime
    step_s: int
    series: list[Series]
    note: str | None = None


class Anomaly(_Out):
    metric: Literal["rps", "error_ratio", "p95_ms"]
    direction: Literal["up", "down"]
    onset: datetime = Field(
        description="start of the strongest sustained episode (>= 2 points beyond |z| >= 4)"
    )
    robust_z: float = Field(description="most extreme robust z-score in that episode")
    baseline_median: float
    observed_extreme: float
    episodes: int = Field(
        default=1, description="sustained episodes in the window; >1 means several"
    )


class AnomalyResult(_Out):
    """Metrics that left their clean-warmup baseline, with onset time and robust z."""

    service: str
    start: datetime
    end: datetime
    baseline_window: tuple[datetime, datetime] | None
    anomalies: list[Anomaly]
    checked: list[str] = Field(description="metrics that had both baseline and data")


class PromSeries(_Out):
    labels: dict[str, str]
    summary: Summary | None
    points: list[tuple[int, float]]


class PromQLResult(_Out):
    """A bounded range query: at most 10 series of at most 60 points."""

    expr: str
    start: datetime
    end: datetime
    step_s: int
    total_series: int
    series: list[PromSeries]
    truncated: bool = Field(description="True if more than 10 series matched")
