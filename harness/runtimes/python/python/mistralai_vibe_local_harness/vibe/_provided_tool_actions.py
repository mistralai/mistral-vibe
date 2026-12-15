"""Generic provided-tool result mapping shared by Runtime integrations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import JsonValue, TypeAdapter, ValidationError

from mistralai_vibe_local_harness.protocol import (
    RustContentBlock,
    RustProtocolError,
    RustProvidedToolCallAction,
    RustTextContentBlock,
    RustToolFailedEvent,
    RustToolFailureResult,
    RustToolSucceededEvent,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe._connector_models import (
    ConnectorNormalizedResult,
)
from mistralai_vibe_local_harness.vibe._mcp_before_call import (
    BeforeCallStep,
    before_call_note,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPCommandNotFound,
    MCPHTTPStatusFailure,
    MCPNormalizedResult,
)

_CONTENT_BLOCKS = TypeAdapter(list[RustContentBlock])


type ProvidedToolCall = Callable[
    [str, str, dict[str, JsonValue]],
    Awaitable[MCPNormalizedResult | ConnectorNormalizedResult],
]


async def execute_provided_tool_action(
    action: RustProvidedToolCallAction,
    call: ProvidedToolCall,
    *,
    failure_type: type[Exception],
    invalid_result_code: str,
    tool_error_code: str,
    tool_error_message: str,
) -> RustToolSucceededEvent | RustToolFailedEvent:
    try:
        result = await call(
            action.call.group_name, action.call.tool_name, action.call.arguments
        )
        # Servers may speak a newer MCP; fields we do not know are not an error.
        content = _CONTENT_BLOCKS.validate_python(list(result.content), extra="ignore")
    except failure_type as exc:
        retry_after_s = getattr(exc, "retry_after_s", None)
        # The model reads the details: without the wait it retries at once.
        details: dict[str, JsonValue] = {}
        if isinstance(retry_after_s, int):
            details["retry_after_s"] = retry_after_s
        return _failed(
            action,
            code=str(getattr(exc, "code", invalid_result_code)),
            retryable=bool(getattr(exc, "retryable", False)),
            details=details or None,
            message=format_before_call_failure(exc, _FAILED),
        )
    except (ValidationError, ValueError, TypeError):
        return _failed(action, code=invalid_result_code, retryable=False)
    if result.is_error:
        return RustToolFailedEvent(
            action_id=action.action_id,
            call_id=action.call_id,
            result=RustToolFailureResult(
                content=content,
                structured_content=result.structured_content,
                _meta=result.meta,
                error=RustProtocolError(
                    code=tool_error_code,
                    # The server's own text is what explains the failure; callers
                    # that only read the error, like run_typescript, need it here.
                    message=_error_text(content) or tool_error_message,
                    retryable=False,
                    details=None,
                ),
            ),
        )
    return RustToolSucceededEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolSuccessResult(
            content=content,
            structured_content=result.structured_content,
            _meta=result.meta,
        ),
    )


def _error_text(content: list[RustContentBlock]) -> str:
    return "".join(
        block.text for block in content if isinstance(block, RustTextContentBlock)
    )


_FAILED = "The provided tool call failed"
# These fail the same way on every call until the user acts: a credential the
# server refuses, or a server or connector that is not there.
_UNCHANGING_STATUSES = frozenset({403, 404})
_UNCHANGING_CODES = frozenset({"connector_not_found"})


def format_before_call_failure(exc: Exception, message: str | None = None) -> str:
    """Append a before-call note when *exc* failed before `tools/call` ran."""
    text = str(exc) if message is None else message
    # A stdio server's command its search path does not find, or cannot run:
    # its message names the command and what to fix, and only the user can.
    explained = isinstance(exc, MCPCommandNotFound)
    if explained and message is not None:
        text = f"{message}: {exc}"
    step: BeforeCallStep | None = getattr(exc, "before_call_step", None)
    if step is None:
        return text
    retry_cannot_help = (
        (
            isinstance(exc, MCPHTTPStatusFailure)
            and exc.status_code in _UNCHANGING_STATUSES
        )
        or explained
        or getattr(exc, "code", None) in _UNCHANGING_CODES
    )
    note = before_call_note(step, retry_cannot_help=retry_cannot_help)
    base = text.rstrip(". ")
    return f"{base}. {note}" if base else note


def _failed(
    action: RustProvidedToolCallAction,
    *,
    code: str,
    retryable: bool,
    details: JsonValue = None,
    message: str = _FAILED,
) -> RustToolFailedEvent:
    return RustToolFailedEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolFailureResult(
            error=RustProtocolError(
                code=code, message=message, retryable=retryable, details=details
            )
        ),
    )


__all__ = [
    "ProvidedToolCall",
    "execute_provided_tool_action",
    "format_before_call_failure",
]
