from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from firebreak.alerts.rules import (
    AlertTracker,
    RuleName,
    error_ratio_query,
    load_alerts_config,
    p95_query,
    threshold,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
STEP = timedelta(seconds=15)


def test_config_loads_and_queries_use_server_spans() -> None:
    cfg = load_alerts_config()
    assert 'span_kind="SPAN_KIND_SERVER"' in error_ratio_query(cfg)
    assert "[2m]" in p95_query(cfg)
    assert threshold(cfg, RuleName.error_ratio, "anything") == cfg.error_ratio.default_threshold


def test_fires_after_consecutive_breaches_with_first_breach_as_start() -> None:
    tracker = AlertTracker(consecutive=2)
    alert, _ = tracker.observe("cart", RuleName.error_ratio, 0.2, 0.05, T0)
    assert alert is None
    alert, _ = tracker.observe("cart", RuleName.error_ratio, 0.3, 0.05, T0 + STEP)
    assert alert is not None
    assert alert.started_at == T0
    assert alert.fired_at == T0 + STEP


def test_single_spike_does_not_fire() -> None:
    tracker = AlertTracker(consecutive=2)
    tracker.observe("cart", RuleName.error_ratio, 0.2, 0.05, T0)
    alert, _ = tracker.observe("cart", RuleName.error_ratio, 0.01, 0.05, T0 + STEP)
    assert alert is None
    alert, _ = tracker.observe("cart", RuleName.error_ratio, 0.2, 0.05, T0 + 2 * STEP)
    assert alert is None


def test_fires_once_then_resolves_with_hysteresis() -> None:
    tracker = AlertTracker(consecutive=2)
    for i in range(5):
        tracker.observe("quote", RuleName.p95_latency_ms, 5000, 1000, T0 + i * STEP)
    assert tracker.firing() == [("quote", RuleName.p95_latency_ms)]
    _, resolved = tracker.observe("quote", RuleName.p95_latency_ms, 10, 1000, T0 + 5 * STEP)
    assert not resolved
    _, resolved = tracker.observe("quote", RuleName.p95_latency_ms, 10, 1000, T0 + 6 * STEP)
    assert resolved
    assert tracker.firing() == []


def test_rules_and_services_are_tracked_independently() -> None:
    tracker = AlertTracker(consecutive=1)
    a, _ = tracker.observe("cart", RuleName.error_ratio, 1, 0.05, T0)
    b, _ = tracker.observe("cart", RuleName.p95_latency_ms, 5000, 1000, T0)
    c, _ = tracker.observe("quote", RuleName.error_ratio, 1, 0.05, T0)
    assert a
    assert b
    assert c


def test_tuned_thresholds_merge_over_defaults(tmp_path: Path) -> None:
    tuned = tmp_path / "alert_thresholds.yaml"
    tuned.write_text(
        "p95_latency_ms: {checkout: 300.0}\nerror_ratio: {frontend: 0.08}\n", encoding="utf-8"
    )
    cfg = load_alerts_config(thresholds=tuned)
    assert threshold(cfg, RuleName.p95_latency_ms, "checkout") == 300.0
    assert threshold(cfg, RuleName.error_ratio, "frontend") == 0.08
    assert threshold(cfg, RuleName.p95_latency_ms, "cart") == cfg.p95_latency_ms.default_threshold


def test_missing_thresholds_file_is_fine(tmp_path: Path) -> None:
    cfg = load_alerts_config(thresholds=tmp_path / "absent.yaml")
    assert cfg.p95_latency_ms.per_service == {}


def test_breaching_includes_pending_and_clears_on_recovery() -> None:
    tracker = AlertTracker(consecutive=2)
    tracker.observe("cart", RuleName.error_ratio, 0.2, 0.05, T0)
    assert tracker.breaching() == [("cart", RuleName.error_ratio)]
    assert tracker.firing() == []
    tracker.observe("cart", RuleName.error_ratio, 0.01, 0.05, T0 + STEP)
    assert tracker.breaching() == []
