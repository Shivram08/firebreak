"""P0 exit measurements (design §3.2, §11).

    uv run python -m scripts.measure_alerts warmup --minutes 20
    uv run python -m scripts.measure_alerts tune
    uv run python -m scripts.measure_alerts detect [--fault <id> ...]

`warmup` runs the alert rules over a clean window and reports false alerts.
`tune` derives per-service thresholds from the latest warmup window (never from
fault labels) and writes config/alert_thresholds.yaml.
`detect` injects each non-transient fault, records time to the first new alert
on any service (dependency failures alert upstream), clears it, and waits for
alerts to resolve. Results go to .firebreak/p0-<cmd>-<utc>.json.
"""

from __future__ import annotations

import asyncio
import glob
import json
import math
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml

from faults.catalog import FaultClass, load_catalog
from faults.ground_truth import GroundTruthRecorder, GroundTruthSettings
from faults.injector import Injector
from firebreak.alerts.poller import Poller
from firebreak.alerts.rules import (
    THRESHOLDS_FILE,
    Alert,
    AlertsConfig,
    error_ratio_query,
    load_alerts_config,
    p95_query,
)

OUT_DIR = Path(__file__).resolve().parents[1] / ".firebreak"
DETECT_DEADLINE_S = 180
QUIET_TIMEOUT_S = 600

# Tuning rule: a service alerts on latency above max(1.5x, +50 ms) of its worst
# warmup p95, and on errors above max(default, 2x) of its worst warmup ratio.
# (3x was too blunt: at low traffic the worst 2m p95 is one slow request, and 3x
# of that hid a 16x saturation slowdown. Held-out warmups check false alerts.)
LATENCY_FACTOR = 1.5
LATENCY_FLOOR_MS = 50.0
ERROR_FACTOR = 2.0
ERROR_CAP = 0.5

app = typer.Typer(no_args_is_help=True)


def _write(kind: str, payload: dict[str, Any]) -> Path:
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"p0-{kind}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path


def _alert_row(a: Alert) -> dict[str, Any]:
    return {
        "service": a.service,
        "rule": a.rule.value,
        "value": round(a.value, 4),
        "threshold": a.threshold,
        "started_at": a.started_at.isoformat(),
        "fired_at": a.fired_at.isoformat(),
    }


async def _warmup(minutes: float) -> dict[str, Any]:
    cfg = load_alerts_config()
    fired: list[Alert] = []

    async def sink(alert: Alert) -> None:
        fired.append(alert)
        typer.echo(f"  ALERT {alert.service} {alert.rule} {alert.value:.4f} > {alert.threshold}")

    poller = Poller(cfg, sink)
    start = datetime.now(UTC)
    evaluations = 0
    while (datetime.now(UTC) - start).total_seconds() < minutes * 60:
        await poller.evaluate_once()
        evaluations += 1
        await asyncio.sleep(cfg.interval_s)
    hours = (datetime.now(UTC) - start).total_seconds() / 3600
    return {
        "start": start.isoformat(),
        "minutes": minutes,
        "evaluations": evaluations,
        "false_alerts": len(fired),
        "false_alerts_per_hour": round(len(fired) / hours, 2) if hours else None,
        "alerts": [_alert_row(a) for a in fired],
    }


async def _wait_quiet(cfg: AlertsConfig) -> bool:
    """Wait until no service breaches any threshold for one full alert window.

    A fresh tracker alone proves nothing: the rate windows can still hold the
    previous fault's data. False on timeout.
    """

    async def discard(_: Alert) -> None:
        return None

    poller = Poller(cfg, discard)
    needed = math.ceil(_window_s(cfg.window) / cfg.interval_s)
    clean = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + QUIET_TIMEOUT_S
    while loop.time() < deadline:
        await poller.evaluate_once()
        clean = 0 if poller.breaching() else clean + 1
        if clean >= needed:
            return True
        await asyncio.sleep(cfg.interval_s)
    return False


def _window_s(window: str) -> float:
    units = {"s": 1, "m": 60, "h": 3600}
    return float(window[:-1]) * units[window[-1]]


async def _detect(fault_ids: list[str]) -> dict[str, Any]:
    cfg = load_alerts_config()
    catalog = load_catalog()
    injector = Injector(GroundTruthRecorder(GroundTruthSettings().conninfo()))  # type: ignore[call-arg]
    run_id = f"p0-detect-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    faults = (
        [catalog.get(i) for i in fault_ids]
        if fault_ids
        else [f for f in catalog.faults if f.fault_class is not FaultClass.transient_crash]
    )
    results: list[dict[str, Any]] = []
    for fault in faults:
        new_alerts: list[Alert] = []

        async def sink(alert: Alert, bucket: list[Alert] = new_alerts) -> None:
            bucket.append(alert)

        typer.echo(f"{fault.id}: waiting for a quiet baseline")
        quiet = await _wait_quiet(cfg)
        poller = Poller(cfg, sink)  # fresh tracker: no breach carried over
        entry = injector.inject(fault, run_id)
        injected_at = datetime.fromisoformat(entry.injected_at)
        typer.echo(f"{fault.id}: injected at {injected_at:%H:%M:%S}")
        first: Alert | None = None
        try:
            while (datetime.now(UTC) - injected_at).total_seconds() < DETECT_DEADLINE_S:
                await poller.evaluate_once()
                if new_alerts:
                    first = new_alerts[0]
                    break
                await asyncio.sleep(cfg.interval_s)
        finally:
            injector.clear(run_id)
        latency = (first.fired_at - injected_at).total_seconds() if first else None
        typer.echo(
            f"{fault.id}: "
            + (
                f"DETECTED in {latency:.0f}s via {first.service}/{first.rule}"
                if first
                else "UNDETECTED"
            )
        )
        results.append(
            {
                "fault_id": fault.id,
                "target": fault.target,
                "baseline_quiet": quiet,
                "injected_at": injected_at.isoformat(),
                "detected": first is not None,
                "latency_s": latency,
                "first_alert": _alert_row(first) if first else None,
                "alerts": [_alert_row(a) for a in new_alerts],
            }
        )
    detected = sum(r["detected"] for r in results)
    return {
        "run_id": run_id,
        "deadline_s": DETECT_DEADLINE_S,
        "detected": detected,
        "total": len(results),
        "detection_rate": round(detected / len(results), 3) if results else None,
        "results": results,
    }


@app.command()
def warmup(minutes: float = 20) -> None:
    """Clean window: count alerts that fire with no fault injected."""
    result = asyncio.run(_warmup(minutes))
    path = _write("warmup", result)
    typer.echo(
        f"false alerts: {result['false_alerts']} ({result['false_alerts_per_hour']}/h) -> {path}"
    )


def _query_at(cfg: AlertsConfig, expr: str, at: datetime) -> dict[str, float]:
    params = urllib.parse.urlencode({"query": expr, "time": at.timestamp()})
    url = f"{cfg.prometheus_url}/api/v1/query?{params}"
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - local Prometheus
        result = json.loads(resp.read())["data"]["result"]
    return {
        r["metric"]["service_name"]: float(r["value"][1])
        for r in result
        if "service_name" in r["metric"] and math.isfinite(float(r["value"][1]))
    }


@app.command()
def tune() -> None:
    """Write per-service thresholds from the latest clean warmup window."""
    cfg = load_alerts_config(thresholds=None)
    warmups = sorted(glob.glob(str(OUT_DIR / "p0-warmup-*.json")))
    if not warmups:
        raise typer.BadParameter("no warmup result; run `warmup` first")
    w = json.loads(Path(warmups[-1]).read_text(encoding="utf-8"))
    start = datetime.fromisoformat(w["start"])
    end = start + timedelta(minutes=w["minutes"])
    window = f"{int(w['minutes'])}m:15s"
    p95 = _query_at(cfg, f"max_over_time(({p95_query(cfg)})[{window}])", end)
    err = _query_at(cfg, f"max_over_time(({error_ratio_query(cfg)})[{window}])", end)
    latency = {
        s: float(math.ceil(max(v * LATENCY_FACTOR, v + LATENCY_FLOOR_MS) / 10) * 10)
        for s, v in sorted(p95.items())
    }
    default_err = cfg.error_ratio.default_threshold
    errors = {
        s: round(min(ERROR_CAP, max(default_err, v * ERROR_FACTOR)), 4)
        for s, v in sorted(err.items())
    }
    header = "\n".join(
        [
            "# GENERATED by `python -m scripts.measure_alerts tune`; do not edit by hand.",
            f"# Source: clean warmup {start:%Y-%m-%dT%H:%M}Z + {w['minutes']} min "
            f"({Path(warmups[-1]).name}).",
            f"# Latency: max({LATENCY_FACTOR}x, +{LATENCY_FLOOR_MS:.0f} ms) of worst warmup p95."
            f" Errors: max({default_err}, {ERROR_FACTOR}x worst warmup ratio), cap {ERROR_CAP}.",
            "",
        ]
    )
    body = yaml.safe_dump({"p95_latency_ms": latency, "error_ratio": errors}, sort_keys=True)
    THRESHOLDS_FILE.write_text(header + body, encoding="utf-8")
    for s in latency:
        typer.echo(
            f"{s:<16} p95 {p95[s]:7.1f} -> {latency[s]:6.0f} ms | "
            f"err {err.get(s, 0):.4f} -> {errors.get(s, default_err)}"
        )
    typer.echo(f"wrote {THRESHOLDS_FILE}")


@app.command()
def detect(
    fault: Annotated[
        list[str] | None, typer.Option(help="fault ids; default: all non-transient")
    ] = None,
) -> None:
    """Inject each fault and time the first alert (deadline 3 minutes)."""
    result = asyncio.run(_detect(fault or []))
    path = _write("detect", result)
    typer.echo(f"detected {result['detected']}/{result['total']} -> {path}")


if __name__ == "__main__":
    app()
