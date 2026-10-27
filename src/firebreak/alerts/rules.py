"""Alert rules: config model, PromQL builders, and the pending/firing state machine."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

ALERTS_CONFIG = Path(__file__).resolve().parents[3] / "config" / "alerts.yaml"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ErrorRatioRule(_Frozen):
    calls_metric: str
    server_selector: str
    error_selector: str
    default_threshold: float = Field(gt=0, le=1)
    per_service: dict[str, float] = Field(default_factory=dict)


class LatencyRule(_Frozen):
    bucket_metric: str
    server_selector: str
    default_threshold: float = Field(gt=0)
    per_service: dict[str, float] = Field(default_factory=dict)


class AlertsConfig(_Frozen):
    prometheus_url: str
    interval_s: float = Field(gt=0)
    consecutive: int = Field(ge=1)
    window: str
    min_rps: float = Field(ge=0)
    error_ratio: ErrorRatioRule
    p95_latency_ms: LatencyRule


def load_alerts_config(path: Path = ALERTS_CONFIG) -> AlertsConfig:
    return AlertsConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


class RuleName(StrEnum):
    error_ratio = "error_ratio"
    p95_latency_ms = "p95_latency_ms"


def rate_query(cfg: AlertsConfig) -> str:
    r = cfg.error_ratio
    return f"sum by (service_name) (rate({r.calls_metric}{{{r.server_selector}}}[{cfg.window}]))"


def error_ratio_query(cfg: AlertsConfig) -> str:
    r = cfg.error_ratio
    errors = (
        f"sum by (service_name) "
        f"(rate({r.calls_metric}{{{r.server_selector},{r.error_selector}}}[{cfg.window}]))"
    )
    # `or 0 * total` keeps services with zero errors in the result.
    total = rate_query(cfg)
    return f"({errors} or 0 * {total}) / {total}"


def p95_query(cfg: AlertsConfig) -> str:
    r = cfg.p95_latency_ms
    return (
        f"histogram_quantile(0.95, sum by (service_name, le) "
        f"(rate({r.bucket_metric}{{{r.server_selector}}}[{cfg.window}])))"
    )


def threshold(cfg: AlertsConfig, rule: RuleName, service: str) -> float:
    r = cfg.error_ratio if rule is RuleName.error_ratio else cfg.p95_latency_ms
    return r.per_service.get(service, r.default_threshold)


class AlertState(StrEnum):
    pending = "pending"
    firing = "firing"


class Alert(_Frozen):
    service: str
    rule: RuleName
    value: float
    threshold: float
    started_at: datetime
    fired_at: datetime


class _Track(BaseModel):
    breaches: int = 0
    clears: int = 0
    started_at: datetime | None = None
    firing: bool = False


class AlertTracker:
    """Turns per-evaluation breaches into fire/resolve events with hysteresis."""

    def __init__(self, consecutive: int) -> None:
        self._consecutive = consecutive
        self._tracks: dict[tuple[str, RuleName], _Track] = {}

    def observe(
        self,
        service: str,
        rule: RuleName,
        value: float,
        limit: float,
        at: datetime,
    ) -> tuple[Alert | None, bool]:
        """Return (newly fired alert or None, whether a firing alert just resolved)."""
        track = self._tracks.setdefault((service, rule), _Track())
        if value > limit:
            track.clears = 0
            track.breaches += 1
            if track.started_at is None:
                track.started_at = at
            if not track.firing and track.breaches >= self._consecutive:
                track.firing = True
                return Alert(
                    service=service,
                    rule=rule,
                    value=value,
                    threshold=limit,
                    started_at=track.started_at,
                    fired_at=at,
                ), False
            return None, False
        track.breaches = 0
        track.started_at = None if not track.firing else track.started_at
        if track.firing:
            track.clears += 1
            if track.clears >= self._consecutive:
                self._tracks[(service, rule)] = _Track()
                return None, True
        return None, False

    def firing(self) -> list[tuple[str, RuleName]]:
        return [key for key, t in self._tracks.items() if t.firing]
