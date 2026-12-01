"""The tools the app server runs, as the local runtime's provided-tool executors.

The direct path registers Vibe's own tools and the client's tools on the local
runtime's Host with ``configure_provided_tool_executor``. This turns the
runtime's provided-tool Action into a ``ToolCall`` and the ``ToolOutcome`` into
the runtime's tool event, so the tools themselves stay runtime-neutral.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mistralai_vibe_local_harness.protocol import (  # pyright: ignore[reportMissingImports]
    RustProtocolError,
    RustProvidedToolCallAction,
    RustTextContentBlock,
    RustToolFailedEvent,
    RustToolFailureResult,
    RustToolSucceededEvent,
    RustToolSuccessResult,
)
from vibe.app_server._tool_calls import (
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolRunnerFactory,
    ToolSucceeded,
)

if TYPE_CHECKING:
    # Deferred: this subpackage pulls in `mcp` and `mistralai`, which the CLI's
    # startup path does not import.
    from mistralai_vibe_local_harness.vibe import (  # pyright: ignore[reportMissingImports]
        ProvidedToolExecutor,
        ProvidedToolExecutorFactory,
    )


def provided_tool_executor_factory(
    runners: ToolRunnerFactory,
) -> ProvidedToolExecutorFactory:
    """The executor factory of a Session runner factory."""

    def build(session_id: str) -> ProvidedToolExecutor:
        run = runners(session_id)

        async def execute(
            action: RustProvidedToolCallAction,
        ) -> RustToolSucceededEvent | RustToolFailedEvent:
            return tool_event(action, await run(tool_call(action)))

        return execute

    return build


def tool_call(action: RustProvidedToolCallAction) -> ToolCall:
    return ToolCall(
        invocation_id=action.action_id,
        tool_call_id=action.call_id,
        turn_id=action.turn_id,
        group=action.call.group_name,
        tool=action.call.tool_name,
        arguments=dict(action.call.arguments),
    )


def tool_event(
    action: RustProvidedToolCallAction, outcome: ToolOutcome
) -> RustToolSucceededEvent | RustToolFailedEvent:
    match outcome:
        case ToolSucceeded():
            return RustToolSucceededEvent(
                action_id=action.action_id,
                call_id=action.call_id,
                result=RustToolSuccessResult.model_validate({
                    "content": [RustTextContentBlock(text=outcome.text)],
                    "structured_content": outcome.output,
                    **(
                        {}
                        if outcome.meta is None
                        else {"_meta": dict(outcome.meta) or None}
                    ),
                }),
            )
        case ToolFailed():
            return RustToolFailedEvent(
                action_id=action.action_id,
                call_id=action.call_id,
                result=RustToolFailureResult(
                    error=RustProtocolError(
                        code=outcome.code,
                        message=outcome.message,
                        retryable=False,
                        details=outcome.details,
                    )
                ),
            )


__all__ = ["provided_tool_executor_factory", "tool_call", "tool_event"]
