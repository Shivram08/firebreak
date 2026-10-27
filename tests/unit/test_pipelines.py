"""Pure pipeline transforms (no Spark, no backends)."""

import pickle
from pathlib import Path

import pandas as pd
import pytest

from firebreak.tools.logs import templates
from firebreak.tools.logs.templates import mine, template_id, templates_by_cluster
from pipelines import log_templates
from pipelines.build_topology import build_edges
from pipelines.common import host_url

pytestmark = pytest.mark.unit


def test_train_groups_templates_and_saves_a_seedable_miner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(log_templates, "STATE_DIR", tmp_path)
    monkeypatch.setattr(templates, "STATE_DIR", tmp_path)
    lines = [f"order {i} placed in {i}ms" for i in range(30)] + ["disk full"] * 5
    group = pd.DataFrame(
        {
            "service": "checkout",
            # fractional epoch ms, as the otel mapping stores them
            "ts": [1_793_000_000_000.127650 + i * 1000 for i in range(35)],
            "body": lines,
        }
    )
    out = log_templates.train(group)
    assert set(out.columns) == {
        "service",
        "template_id",
        "template",
        "count",
        "first_seen",
        "last_seen",
    }
    assert sorted(out["count"]) == [5, 30]
    assert out["first_seen"].min() < out["last_seen"].max()
    # whole microseconds, so Spark/Arrow can take it without unsafe truncation
    assert all(ts.nanosecond == 0 for ts in out["first_seen"])
    # The logs server seeds from the saved miner, so online ids match offline ones.
    saved = pickle.loads((tmp_path / "checkout.pkl").read_bytes())  # noqa: S301 - written by this test
    seeded = templates.seeded_miner("checkout")
    assert len(seeded.drain.clusters) == len(saved.drain.clusters)
    cluster = mine(seeded, ["order 99 placed in 7ms"])[0]
    assert template_id(templates_by_cluster(seeded)[cluster]) in set(out["template_id"])


def test_host_url_rewrites_only_inside_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREBREAK_HOST", raising=False)
    assert host_url("http://127.0.0.1:19090") == "http://127.0.0.1:19090"
    monkeypatch.setenv("FIREBREAK_HOST", "host.docker.internal")
    assert host_url("http://127.0.0.1:19090") == "http://host.docker.internal:19090"


def test_build_edges_keeps_missing_stats_as_none() -> None:
    (edge,) = build_edges([{"parent": "a", "child": "b", "callCount": 60}], {}, 600, frozenset())
    assert (edge.rps, edge.error_ratio, edge.p95_ms) == (0.1, None, None)


def test_playground_resolves_relative_times() -> None:
    from datetime import UTC, datetime

    from scripts.tool_playground import resolve_times

    now = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)
    out = resolve_times({"start": "-30m", "end": "now", "service": "checkout", "depth": 2}, now)
    assert out == {
        "start": "2026-10-27T11:30:00+00:00",
        "end": "2026-10-27T12:00:00+00:00",
        "service": "checkout",
        "depth": 2,
    }
