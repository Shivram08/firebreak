"""`tool_guard`: the wrapper every tool goes through.

- `ToolCallError` raised by tool code becomes its `ToolError`.
- Transport failures become a retryable `backend_unavailable`.
- Anything else becomes `internal_error` (logged; never shown as a traceback).
- Results over the 12 KB budget become `result_too_large`, so an unbounded
  result can never reach the model even if a tool forgets to aggregate.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Awaitable, Callable

import httpx
import structlog
from pydantic import BaseModel

from firebreak.tools.common.errors import ErrorCode, ToolCallError, ToolError

MAX_RESULT_BYTES = 12 * 1024
GUARDED_ATTR = "__firebreak_guarded__"

log = structlog.get_logger(__name__)


def result_size(result: BaseModel) -> int:
    return len(result.model_dump_json().encode("utf-8"))


def _safe_log(method: str, event: str, **kw: object) -> None:
    """Logging must never break the no-exceptions-into-the-model guarantee."""
    with contextlib.suppress(Exception):
        getattr(log, method)(event, **kw)


def tool_guard[**P, R: BaseModel](
    fn: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R | ToolError]]:
    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R | ToolError:
        try:
            result = await fn(*args, **kwargs)
        except ToolCallError as failure:
            return failure.error
        except (httpx.TransportError, TimeoutError) as err:
            _safe_log("warning", "tool_backend_unavailable", tool=fn.__name__, error=str(err))
            return ToolError(
                code=ErrorCode.backend_unavailable,
                message=f"backend unreachable: {type(err).__name__}",
                retryable=True,
                hint="retry once; if it persists, use another signal",
            )
        except Exception:
            _safe_log("exception", "tool_internal_error", tool=fn.__name__)
            return ToolError(
                code=ErrorCode.internal_error,
                message="the tool failed internally",
                hint="try different arguments or another tool",
            )
        size = result_size(result)
        if size > MAX_RESULT_BYTES:
            _safe_log("error", "tool_result_too_large", tool=fn.__name__, bytes=size)
            return ToolError(
                code=ErrorCode.result_too_large,
                message=f"result was {size} bytes (limit {MAX_RESULT_BYTES})",
                hint="narrow the time window or lower the limit",
            )
        return result

    setattr(wrapper, GUARDED_ATTR, True)
    return wrapper


def is_guarded(fn: object) -> bool:
    return bool(getattr(fn, GUARDED_ATTR, False))
