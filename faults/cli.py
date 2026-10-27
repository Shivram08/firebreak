"""`make faults`, `make inject FAULT=<id>`, `make clear`."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

import typer

from faults.catalog import load_catalog
from faults.ground_truth import GroundTruthRecorder, GroundTruthSettings
from faults.injector import Injector

app = typer.Typer(no_args_is_help=True)


def _injector() -> Injector:
    return Injector(GroundTruthRecorder(GroundTruthSettings().conninfo()))  # type: ignore[call-arg]


@app.command("list")
def list_faults() -> None:
    """List the fault catalog."""
    for f in load_catalog().faults:
        typer.echo(f"{f.id:<40} {f.mechanism:<14} {','.join(f.slices):<10} {f.description}")


@app.command()
def inject(
    fault_id: str,
    run_id: Annotated[str | None, typer.Option(help="defaults to manual-<utc>")] = None,
) -> None:
    """Inject one fault by hand and record its ground truth."""
    fault = load_catalog().get(fault_id)
    rid = run_id or f"manual-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    entry = _injector().inject(fault, rid)
    typer.echo(f"injected {fault.id} run={rid} at {entry.injected_at}")


@app.command()
def clear(
    run_id: Annotated[str | None, typer.Option(help="only clear this run")] = None,
) -> None:
    """Clear all active faults (or one run's) and stamp cleared_at."""
    cleared = _injector().clear(run_id)
    typer.echo(f"cleared: {', '.join(cleared) or 'nothing active'}")


if __name__ == "__main__":
    app()
