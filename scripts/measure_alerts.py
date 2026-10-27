"""P0 exit measurements (design §3.2, §11).

    uv run python scripts/measure_alerts.py warmup --minutes 20
    uv run python scripts/measure_alerts.py detect [--fault <id> ...]

`warmup` runs the alert rules over a clean window and reports false alerts.
`detect` injects each non-transient fault, records time to the first new alert
on any service (dependency failures alert upstream), clears it, and waits for
alerts to resolve. Results go to .firebreak/p0-<cmd>-<utc>.json.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from faults.catalog import FaultClass, load_catalog
from faults.ground_truth import GroundTruthRecorder, GroundTruthSettings
from faults.injector import Injector
from firebreak.alerts.poller import Poller
from firebreak.alerts.rules import Alert, load_alerts_config

OUT_DIR = Path(__file__).resolve().parents[1] / ".firebreak"
DETECT_DEADLINE_S = 180
QUIET_TIMEOUT_S = 600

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


async def _wait_quiet(poller: Poller, interval_s: float) -> bool:
    """Evaluate until nothing is firing; False on timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + QUIET_TIMEOUT_S
    while loop.time() < deadline:
        await poller.evaluate_once()
        if not poller.firing():
            return True
        await asyncio.sleep(interval_s)
    return False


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

        poller = Poller(cfg, sink)
        typer.echo(f"{fault.id}: waiting for a quiet baseline")
        quiet = await _wait_quiet(poller, cfg.interval_s)
        new_alerts.clear()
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
