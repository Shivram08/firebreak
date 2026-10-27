from datetime import UTC, datetime, timedelta
from typing import Annotated

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from firebreak.tools.common.errors import ErrorCode, ToolCallError, ToolError, fail
from firebreak.tools.common.guard import MAX_RESULT_BYTES, tool_guard
from firebreak.tools.common.retry import with_retry
from firebreak.tools.common.services import ServiceRegistry
from firebreak.tools.common.timerange import parse_range

pytestmark = pytest.mark.unit

NOW = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


class Out(BaseModel):
    text: str


# --- time ranges -----------------------------------------------------------


def test_parse_range_accepts_z_and_offsets() -> None:
    r = parse_range(
        "2026-10-27T10:00:00Z", "2026-10-27T12:00:00+01:00", timedelta(hours=1), now=NOW
    )
    assert r.start.tzinfo is UTC
    assert r.end == datetime(2026, 10, 27, 11, 0, tzinfo=UTC)  # 12:00+01:00 is 11:00Z
    assert r.seconds == 3600


@pytest.mark.parametrize(
    ("start", "end", "fragment"),
    [
        ("2026-10-27T10:00:00", "2026-10-27T11:00:00Z", "no timezone"),
        ("yesterday", "2026-10-27T11:00:00Z", "not ISO-8601"),
        ("2026-10-27T11:00:00Z", "2026-10-27T10:00:00Z", "after start"),
        ("2026-10-27T05:00:00Z", "2026-10-27T11:00:00Z", "exceeds"),
        ("2026-10-27T11:59:00Z", "2026-10-27T13:00:00Z", "future"),
    ],
)
def test_parse_range_rejects_with_hint(start: str, end: str, fragment: str) -> None:
    with pytest.raises(ToolCallError) as exc:
        parse_range(start, end, timedelta(hours=2), now=NOW)
    assert exc.value.error.code is ErrorCode.invalid_time_range
    assert fragment in exc.value.error.message
    assert exc.value.error.hint


# --- service registry --------------------------------------------------------


async def _deployments() -> list[str]:
    return ["checkout", "cart", "flagd", "load-generator", "payment"]


async def test_registry_excludes_harness_services() -> None:
    reg = ServiceRegistry(_deployments, frozenset({"flagd", "load-generator"}))
    assert await reg.names() == {"checkout", "cart", "payment"}
    with pytest.raises(ToolCallError) as exc:
        await reg.validate("flagd")
    assert exc.value.error.code is ErrorCode.unknown_service


async def test_registry_suggests_close_matches() -> None:
    reg = ServiceRegistry(_deployments, frozenset())
    with pytest.raises(ToolCallError) as exc:
        await reg.validate("chekout")
    assert "checkout" in exc.value.error.hint
    assert await reg.validate("cart") == "cart"


# --- guard ----------------------------------------------------------------------


async def test_guard_passes_results_and_converts_failures() -> None:
    @tool_guard
    async def ok() -> Out:
        return Out(text="x")

    @tool_guard
    async def bad() -> Out:
        raise fail(ErrorCode.not_found, "nope", "try another")

    @tool_guard
    async def down() -> Out:
        raise httpx.ConnectError("refused")

    @tool_guard
    async def crash() -> Out:
        raise RuntimeError("secret internals")

    assert await ok() == Out(text="x")
    assert await bad() == ToolError(code=ErrorCode.not_found, message="nope", hint="try another")
    unavailable = await down()
    assert isinstance(unavailable, ToolError)
    assert unavailable.retryable
    internal = await crash()
    assert isinstance(internal, ToolError)
    assert internal.code is ErrorCode.internal_error
    assert "secret" not in internal.message


async def test_guard_enforces_result_budget() -> None:
    @tool_guard
    async def huge() -> Out:
        return Out(text="x" * (MAX_RESULT_BYTES + 1))

    result = await huge()
    assert isinstance(result, ToolError)
    assert result.code is ErrorCode.result_too_large


async def test_guarded_tool_keeps_its_signature_in_mcp() -> None:
    server = MCPServer("t")

    @server.tool()
    @tool_guard
    async def echo(
        text: Annotated[str, Field(description="what to echo", max_length=10)],
        times: int = 1,
    ) -> Out | ToolError:
        """Echo text."""
        return Out(text=text * times)

    async with Client(server) as client:
        (tool,) = (await client.list_tools()).tools
        assert tool.description == "Echo text."
        assert set(tool.input_schema["properties"]) == {"text", "times"}
        assert tool.input_schema["properties"]["text"]["description"] == "what to echo"
        result = await client.call_tool("echo", {"text": "ab", "times": 2})
        assert result.structured_content == {"result": {"text": "abab"}}


# --- retry ------------------------------------------------------------------------


async def test_retry_retries_transport_errors_then_succeeds() -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ConnectError("refused")
        return "ok"

    assert await with_retry(flaky) == "ok"
    assert calls == 3


async def test_retry_does_not_retry_client_errors() -> None:
    calls = 0
    request = httpx.Request("GET", "http://x")

    async def bad_request() -> str:
        nonlocal calls
        calls += 1
        raise httpx.HTTPStatusError(
            "400", request=request, response=httpx.Response(400, request=request)
        )

    with pytest.raises(httpx.HTTPStatusError):
        await with_retry(bad_request)
    assert calls == 1


async def test_guard_survives_a_broken_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """A logger that raises (e.g. UnicodeEncodeError on a cp1252 console) must not escape."""
    from firebreak.tools.common import guard

    class ExplodingLog:
        def __getattr__(self, name: str) -> object:
            def boom(*_: object, **__: object) -> None:
                raise UnicodeEncodeError("charmap", "x", 0, 1, "nope")

            return boom

    monkeypatch.setattr(guard, "log", ExplodingLog())

    @tool_guard
    async def crash() -> Out:
        raise RuntimeError("x")

    result = await crash()
    assert isinstance(result, ToolError)
    assert result.code is ErrorCode.internal_error
