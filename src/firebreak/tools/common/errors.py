"""Tool errors are observations returned to the model, never raised into it."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class ErrorCode(StrEnum):
    invalid_args = "invalid_args"
    invalid_time_range = "invalid_time_range"
    unknown_service = "unknown_service"
    forbidden_query = "forbidden_query"
    too_many_series = "too_many_series"
    result_too_large = "result_too_large"
    not_found = "not_found"
    backend_unavailable = "backend_unavailable"
    backend_error = "backend_error"
    replay_miss = "replay_miss"
    internal_error = "internal_error"


class ToolError(BaseModel):
    """A failed tool call. `hint` says what to try next; retry only if `retryable`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: ErrorCode
    message: str = Field(max_length=500)
    retryable: bool = False
    hint: str = Field(default="", max_length=300)


class ToolCallError(Exception):
    """Raised inside tool code; `tool_guard` turns it into a `ToolError` result."""

    def __init__(self, error: ToolError) -> None:
        super().__init__(error.message)
        self.error = error


def fail(
    code: ErrorCode, message: str, hint: str = "", *, retryable: bool = False
) -> ToolCallError:
    return ToolCallError(
        ToolError(code=code, message=message[:500], hint=hint[:300], retryable=retryable)
    )
