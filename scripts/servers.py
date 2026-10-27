"""`make servers`: mint short-lived read credentials and run the MCP tool servers.

Credentials are minted here, by the harness, and handed to server processes
only; agent processes never see them.
- k8s: a 12h token for ServiceAccount `firebreak-reader`.
- Elasticsearch: an API key minted *as* `sandbox-logs-reader`, limited to read
  on `sandbox-logs-*` (hard rules 2 and 7).

    uv run python -m scripts.servers run [--only logs,metrics]
"""

from __future__ import annotations

import base64
import os
import signal
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated

import httpx
import typer

from firebreak.common.config import servers_config
from firebreak.common.kube import kubectl_cmd

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".firebreak"
ES_CA = STATE / "es-ca.crt"
TOKEN_TTL = "12h"  # noqa: S105 - a duration, not a secret
SERVER_MODULES = {
    "k8s_read": "firebreak.tools.k8s_read.server",
    "metrics": "firebreak.tools.metrics.server",
    "logs": "firebreak.tools.logs.server",
    "topology": "firebreak.tools.topology.server",
    "knowledge": "firebreak.tools.knowledge.server",
}

app = typer.Typer(no_args_is_help=True)


@app.callback()
def _servers() -> None:
    """MCP tool servers. (A callback keeps `run` a real subcommand: a one-command
    Typer app otherwise treats it as the main command and rejects `run`.)"""


def _kubectl(*args: str) -> str:
    return subprocess.run(
        kubectl_cmd(*args), capture_output=True, text=True, encoding="utf-8", check=True, timeout=60
    ).stdout.strip()


def _env_file() -> dict[str, str]:
    pairs = (ln.split("=", 1) for ln in (ROOT / ".env").read_text().splitlines() if "=" in ln)
    return {k.strip(): v.strip() for k, v in pairs}


def reader_token() -> str:
    return _kubectl(
        "-n", "firebreak", "create", "token", "firebreak-reader", f"--duration={TOKEN_TTL}"
    )


def es_ca() -> Path:
    STATE.mkdir(exist_ok=True)
    raw = _kubectl("-n", "elastic", "get", "secret", "firebreak-es-http-certs-public",
                   "-o", "jsonpath={.data.ca\\.crt}")  # fmt: skip
    ES_CA.write_bytes(base64.b64decode(raw))
    return ES_CA


def es_api_key(ca: Path) -> str:
    """Mint a read-only key as sandbox-logs-reader; the key can't exceed that user's rights."""
    cfg = servers_config()
    ctx = ssl.create_default_context(cafile=str(ca))
    ctx.check_hostname = False  # host port 127.0.0.1 isn't in ECK's cert SANs
    resp = httpx.post(
        f"{cfg.backends.elasticsearch_url}/_security/api_key",
        auth=("sandbox-logs-reader", _env_file()["ES_READER_PASSWORD"]),
        json={
            "name": "firebreak-logs-server",
            "expiration": "12h",
            "role_descriptors": {
                "sandbox_logs_read": {
                    "indices": [
                        {"names": ["sandbox-logs-*"], "privileges": ["read", "view_index_metadata"]}
                    ]
                }
            },
        },
        verify=ctx,
        timeout=15,
    )
    resp.raise_for_status()
    encoded: str = resp.json()["encoded"]
    return encoded


def server_env() -> dict[str, str]:
    ca = es_ca()
    return {
        "FIREBREAK_READER_TOKEN": reader_token(),
        "FIREBREAK_ES_CA": str(ca),
        "FIREBREAK_ES_API_KEY": es_api_key(ca),
    }


@app.command()
def run(
    only: Annotated[str | None, typer.Option(help="comma-separated server names")] = None,
) -> None:
    """Start the tool servers; Ctrl+C stops them all."""
    names = only.split(",") if only else list(SERVER_MODULES)
    env = {**os.environ, **server_env()}
    ports = servers_config().servers
    procs: dict[str, subprocess.Popen[bytes]] = {}
    for name in names:
        procs[name] = subprocess.Popen(
            [sys.executable, "-m", SERVER_MODULES[name]], env=env, cwd=ROOT
        )
        typer.echo(f"{name:<9} http://127.0.0.1:{ports[name].port}/mcp  (pid {procs[name].pid})")
    try:
        while all(p.poll() is None for p in procs.values()):
            time.sleep(1)
        dead = [n for n, p in procs.items() if p.poll() is not None]
        typer.echo(f"server(s) exited: {', '.join(dead)}", err=True)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
                p.terminate()


if __name__ == "__main__":
    app()
