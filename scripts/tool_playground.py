"""Call any tool on the running MCP servers by hand (design §11, P1).

Start the servers first (`make servers`), then:

    uv run python -m scripts.tool_playground list [--server logs]
    uv run python -m scripts.tool_playground call metrics get_red \
        '{"service": "checkout", "start": "-30m", "end": "now"}'

Times may be absolute UTC ISO-8601, `now`, or relative like `-30m` / `-2h`.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import typer
from mcp import Client

from firebreak.common.config import servers_config

app = typer.Typer(no_args_is_help=True)
RELATIVE = re.compile(r"^-(\d+)([smhd])$")
UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def _url(server: str) -> str:
    ports = servers_config().servers
    if server not in ports:
        raise typer.BadParameter(f"unknown server {server!r}; one of {sorted(ports)}")
    return f"http://127.0.0.1:{ports[server].port}/mcp"


def resolve_times(args: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Expand `now` and `-30m`-style values into absolute UTC ISO strings."""
    now = now or datetime.now(UTC)
    out: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, str) and value == "now":
            out[key] = now.isoformat()
        elif isinstance(value, str) and (m := RELATIVE.match(value)):
            out[key] = (now - timedelta(**{UNITS[m.group(2)]: int(m.group(1))})).isoformat()
        else:
            out[key] = value
    return out


async def _list(servers: list[str]) -> None:
    for name in servers:
        try:
            async with Client(_url(name)) as client:
                tools = (await client.list_tools()).tools
        except Exception as err:
            print(f"{name}: not reachable ({type(err).__name__}); is `make servers` running?")
            continue
        print(f"{name}:")
        for tool in tools:
            params = ", ".join(tool.input_schema.get("properties", {}))
            first_line = (tool.description or "").strip().splitlines()[0]
            print(f"  {tool.name}({params})\n      {first_line}")


async def _call(server: str, tool: str, args: dict[str, Any]) -> None:
    async with Client(_url(server)) as client:
        result = await client.call_tool(tool, resolve_times(args))
    payload = result.structured_content or {"content": [c.model_dump() for c in result.content]}
    print(json.dumps(payload, indent=2, default=str))
    # Same measure as the 12 KB budget in tool_guard: compact JSON of the result.
    compact = json.dumps(payload.get("result", payload), separators=(",", ":"), default=str)
    print(f"\n-- {len(compact.encode())} bytes (compact), is_error={result.is_error}")


@app.command("list")
def list_tools(server: Annotated[str | None, typer.Option(help="one server only")] = None) -> None:
    """List servers and their tools."""
    asyncio.run(_list([server] if server else sorted(servers_config().servers)))


@app.command()
def call(
    server: str, tool: str, args: Annotated[str, typer.Argument(help="JSON object")] = "{}"
) -> None:
    """Call one tool and print its structured result."""
    try:
        parsed = json.loads(args)
    except json.JSONDecodeError as err:
        raise typer.BadParameter(f"args must be a JSON object: {err}") from None
    asyncio.run(_call(server, tool, parsed))


if __name__ == "__main__":
    app()
