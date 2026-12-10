"""Local-runtime adapter for foreign-command hooks.

Translates between the local Rust harness protocol types / :class:`HookContext` and
the runtime-agnostic runner in :mod:`._hook_core`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from mistralai_vibe_local_harness.protocol import (
    RustAcceptCandidate,
    RustCompletionHookAccept,
    RustCompletionHookInput,
    RustCompletionHookReject,
    RustCompletionHookRetry,
    RustContentBlock,
    RustHookContinue,
    RustHookSkip,
    RustJsonToolArguments,
    RustModelToolCallPart,
    RustPostAgentTurnHookResult,
    RustPostLlmCallHookResult,
    RustPostToolCallHookInput,
    RustPostToolCallHookResult,
    RustPostToolCallOutput,
    RustPreAgentTurnContinue,
    RustPreAgentTurnHookInput,
    RustPreAgentTurnHookResult,
    RustPreLlmCallHookResult,
    RustPreToolCallContinue,
    RustPreToolCallHookInput,
    RustPreToolCallHookResult,
    RustTextContentBlock,
    RustToolFailureResult,
    RustToolResult,
)
from mistralai_vibe_local_harness.vibe._hook_core import (
    DEFAULT_HOOK_TIMEOUT_S,
    HOOK_CONTEXT_META_KEY,
    HOOK_ORIGINAL_TEXT_META_KEY,
    INJECTED_META_KEY,
    OMIT_FROM_CUT_META_KEY,
    SESSION_HOOK_PROCESS,
    HookProcess,
    HookProcessResolver,
    HookRunContext,
    HookSpec,
    HostHookResult,
    PostToolInput,
    run_host_hook_command,
    run_post_agent_hook,
    run_post_llm_hook,
    run_post_tool_hook,
    run_pre_agent_hook,
    run_pre_llm_hook,
    run_pre_tool_hook,
    tool_call_payload,
    tool_result_text,
    typed_text_index,
    with_prompt,
    wrap_notice_emitter,
)
from mistralai_vibe_local_harness.vibe._hook_matcher import (
    match_predicate,
    qualified_tool_name,
    selects_agent,
    selects_tool,
)
from mistralai_vibe_local_harness.vibe._local_actions import (
    AcceptOrRetryPostAgentHandler,
    AcceptOrRetryPostLlmHandler,
    AgentScopedHook,
    AgentScopedPreLlmHook,
    HookAgentIdentity,
    HookContext,
    ToolScopedHook,
)

# Local-runtime only, unlike the keys ``_hook_core`` shares: the projection that
# reads it owns it.
from mistralai_vibe_local_harness.vibe._projection import HOOK_HIDE_MESSAGE_META_KEY
from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig

__all__ = [
    "HookProcess",
    "HookProcessResolver",
    "HostHookResult",
    "build_post_agent_turn_handler",
    "build_post_llm_call_handler",
    "build_post_tool_call_handler",
    "build_pre_agent_turn_handler",
    "build_pre_llm_call_handler",
    "build_pre_tool_call_handler",
    "run_host_hook",
]


def _run_context(context: HookContext) -> HookRunContext:
    config = context.config
    return HookRunContext(
        session_id=context.session_id,
        turn_id=context.turn_id,
        cwd=config.workspace.cwd,
        agent_name=context.agent.name if context.agent is not None else None,
        is_main=context.agent.main if context.agent is not None else True,
        session_root=context.session_root,
        parent_session_id=context.parent_session_id,
        active_model=config.active_model_alias or config.active_model.model,
        command_environment=config.command_environment,
        shell=config.shell,
        shell_env=config.env,
        base_env=config.base_env,
        emit_notice=wrap_notice_emitter(context.emit_hook_notice),
    )


def _tool_scoped[I, R](
    handler: Callable[[I, HookContext], Awaitable[R]], match: str | None
) -> ToolScopedHook[I, R]:
    predicate = match_predicate(match)
    return ToolScopedHook(
        run=handler, selects=lambda name: selects_tool(predicate, name)
    )


def _agent_selector(match: str | None) -> Callable[[HookAgentIdentity], bool]:
    return lambda agent: selects_agent(match, agent.name, main=agent.main)


def _text_reason(text: str) -> list[RustContentBlock]:
    block: RustContentBlock = RustTextContentBlock(text=text)
    return [block]


def _pre_agent_skip(
    reason: str, *, hiding_hook: str | None = None
) -> RustPreAgentTurnHookResult:
    if hiding_hook is None:
        return RustPreAgentTurnHookResult(
            output=RustHookSkip(reason=_text_reason(reason))
        )
    # The Core hands the reason back unchanged on the skipped Turn, so its _meta
    # tells public history to drop the message rather than keep it as skipped.
    block: RustContentBlock = RustTextContentBlock.model_validate({
        "type": "text",
        "text": reason,
        "_meta": {HOOK_HIDE_MESSAGE_META_KEY: hiding_hook},
    })
    return RustPreAgentTurnHookResult(output=RustHookSkip(reason=[block]))


def _retry_feedback(text: str) -> list[RustContentBlock]:
    block: RustContentBlock = RustTextContentBlock(text=text).model_copy(
        update={"meta": {INJECTED_META_KEY: True}}
    )
    return [block]


def _retry(feedback: str) -> RustPostAgentTurnHookResult:
    return RustPostAgentTurnHookResult(
        output=RustCompletionHookRetry(feedback=_retry_feedback(feedback))
    )


def _rewritten_text_block(text: str, *, original: str) -> RustTextContentBlock:
    return RustTextContentBlock.model_validate({
        "type": "text",
        "text": text,
        "_meta": {HOOK_ORIGINAL_TEXT_META_KEY: original},
    })


def _hook_text_block(text: str) -> RustTextContentBlock:
    return RustTextContentBlock.model_validate({
        "type": "text",
        "text": text,
        "_meta": {HOOK_CONTEXT_META_KEY: True, OMIT_FROM_CUT_META_KEY: True},
    })


def _tool_result_text(result: RustToolResult) -> str:
    return tool_result_text(result, RustTextContentBlock)


def _response_text(hook_input: RustCompletionHookInput) -> str:
    return "".join(
        part.text
        for part in hook_input.candidate.message.content
        if isinstance(part, RustTextContentBlock)
    )


def _typed_text_index(user_content: list[RustContentBlock]) -> int | None:
    return typed_text_index(user_content, RustTextContentBlock)


def _with_prompt(
    user_content: list[RustContentBlock], prompt: str
) -> list[RustContentBlock]:
    return with_prompt(
        user_content,
        prompt,
        text_block_type=RustTextContentBlock,
        make_rewritten=lambda text, original: _rewritten_text_block(
            text, original=original
        ),
    )


async def run_host_hook(
    command: str,
    config: LocalRuntimeAdapterConfig,
    payload: Mapping[str, Any],
    *,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    process: HookProcess = SESSION_HOOK_PROCESS,
) -> HostHookResult:
    """Run a hook the Host fires outside a turn, such as ``notification``."""
    return await run_host_hook_command(
        command,
        default_cwd=config.workspace.cwd,
        payload=payload,
        timeout_s=timeout_s,
        process=process,
        command_environment=config.command_environment,
        shell=config.shell,
        shell_env=config.env,
        base_env=config.base_env,
    )


def build_pre_tool_call_handler(
    *,
    name: str,
    command: str,
    match: str | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    strict: bool = False,
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS,
) -> ToolScopedHook[RustPreToolCallHookInput, RustPreToolCallHookResult]:
    spec = HookSpec(
        id=name,
        point="pre_tool_call",
        order=0,
        name=name,
        command=command,
        match=match,
        timeout_s=timeout_s,
        strict=strict,
        process=process,
    )

    async def handler(
        hook_input: RustPreToolCallHookInput, context: HookContext
    ) -> RustPreToolCallHookResult:
        decision = await run_pre_tool_hook(
            spec,
            _run_context(context),
            qualified_name=qualified_tool_name(hook_input.tool_call.call),
            call_id=hook_input.tool_call.call_id,
            arguments=hook_input.tool_call.call.arguments,
            resolver_context=context,
        )
        if decision.kind == "skip":
            return RustPreToolCallHookResult(
                output=RustHookSkip(reason=_text_reason(decision.reason))
            )
        return RustPreToolCallHookResult(
            output=RustPreToolCallContinue(
                effective_arguments=dict(decision.effective_arguments)
            )
        )

    return _tool_scoped(handler, match)


def build_post_tool_call_handler(
    *,
    name: str,
    command: str,
    match: str | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    strict: bool = False,
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS,
) -> ToolScopedHook[RustPostToolCallHookInput, RustPostToolCallHookResult]:
    spec = HookSpec(
        id=name,
        point="post_tool_call",
        order=0,
        name=name,
        command=command,
        match=match,
        timeout_s=timeout_s,
        strict=strict,
        process=process,
    )

    async def handler(
        hook_input: RustPostToolCallHookInput, context: HookContext
    ) -> RustPostToolCallHookResult:
        result = hook_input.tool_result
        is_failure = isinstance(result, RustToolFailureResult)
        output_text = result.error.message if is_failure else _tool_result_text(result)
        decision = await run_post_tool_hook(
            spec,
            _run_context(context),
            PostToolInput(
                qualified_name=qualified_tool_name(hook_input.tool_call.call),
                call_id=hook_input.tool_call.call_id,
                arguments=hook_input.tool_call.call.arguments,
                is_failure=is_failure,
                structured_content=result.structured_content,
                output_text=output_text,
                error_message=result.error.message if is_failure else None,
                duration_ms=hook_input.duration_ms,
            ),
            resolver_context=context,
        )
        new_result = result
        if decision.kind == "clear":
            new_result = result.model_copy(
                update={"content": [], "structured_content": None}
            )
        elif decision.kind == "replace":
            content = _text_reason(decision.reason)
            if decision.additional_context:
                content = [
                    *content,
                    RustTextContentBlock(text=decision.additional_context),
                ]
            update: dict[str, Any] = {"content": content, "structured_content": None}
            if isinstance(result, RustToolFailureResult):
                update["error"] = result.error.model_copy(
                    update={"message": decision.reason, "details": None}
                )
            new_result = result.model_copy(update=update)
        elif decision.kind == "append" and decision.additional_context:
            base = list(result.content)
            if not base and not isinstance(result, RustToolFailureResult):
                materialized = _tool_result_text(result)
                if materialized:
                    base = [RustTextContentBlock(text=materialized)]
            appended: list[RustContentBlock] = [
                *base,
                RustTextContentBlock(text=decision.additional_context),
            ]
            new_result = result.model_copy(update={"content": appended})
        return RustPostToolCallHookResult(
            output=RustPostToolCallOutput(tool_result=new_result)
        )

    return _tool_scoped(handler, match)


def build_post_agent_turn_handler(
    *,
    name: str,
    command: str,
    match: str | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    strict: bool = False,
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS,
) -> AcceptOrRetryPostAgentHandler:
    spec = HookSpec(
        id=name,
        point="post_agent_turn",
        order=0,
        name=name,
        command=command,
        match=match,
        timeout_s=timeout_s,
        strict=strict,
        process=process,
    )

    async def handler(
        hook_input: RustCompletionHookInput, context: HookContext
    ) -> RustPostAgentTurnHookResult:
        decision = await run_post_agent_hook(
            spec,
            _run_context(context),
            response_text=_response_text(hook_input),
            resolver_context=context,
        )
        if decision.kind == "retry":
            return _retry(decision.feedback)
        return RustPostAgentTurnHookResult(
            output=RustCompletionHookAccept(acceptance=RustAcceptCandidate())
        )

    return AcceptOrRetryPostAgentHandler(
        handler, selects=_agent_selector(match), name=name
    )


def build_pre_agent_turn_handler(
    *,
    name: str,
    command: str,
    match: str | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    strict: bool = False,
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS,
) -> AgentScopedHook[RustPreAgentTurnHookInput, RustPreAgentTurnHookResult]:
    spec = HookSpec(
        id=name,
        point="pre_agent_turn",
        order=0,
        name=name,
        command=command,
        match=match,
        timeout_s=timeout_s,
        strict=strict,
        process=process,
    )

    async def handler(
        hook_input: RustPreAgentTurnHookInput, context: HookContext
    ) -> RustPreAgentTurnHookResult:
        user_content = list(hook_input.user_content)
        typed_index = _typed_text_index(user_content)
        typed_text = (
            cast(RustTextContentBlock, user_content[typed_index]).text
            if typed_index is not None
            else ""
        )
        context_text = (
            "\n\n".join(
                block.text
                for message in hook_input.context_messages
                for block in message.content
                if isinstance(block, RustTextContentBlock)
            )
            if hook_input.input_kind == "context"
            else ""
        )
        decision = await run_pre_agent_hook(
            spec,
            _run_context(context),
            input_kind=hook_input.input_kind,
            has_typed_text=typed_index is not None,
            typed_text=typed_text,
            context_text=context_text,
            resolver_context=context,
            can_hide_message=True,
        )
        if decision.kind == "skip":
            return _pre_agent_skip(
                decision.reason, hiding_hook=name if decision.hide_message else None
            )
        content = user_content
        if decision.rewritten_prompt is not None:
            content = _with_prompt(content, decision.rewritten_prompt)
        if decision.additional_context:
            content = [*content, _hook_text_block(decision.additional_context)]
        return RustPreAgentTurnHookResult(
            output=RustPreAgentTurnContinue(user_content=content)
        )

    return AgentScopedHook(run=handler, selects=_agent_selector(match))


def build_pre_llm_call_handler(
    *,
    name: str,
    command: str,
    match: str | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    strict: bool = False,
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS,
) -> AgentScopedPreLlmHook:
    spec = HookSpec(
        id=name,
        point="pre_llm_call",
        order=0,
        name=name,
        command=command,
        match=match,
        timeout_s=timeout_s,
        strict=strict,
        process=process,
    )

    async def handler(context: HookContext) -> RustPreLlmCallHookResult:
        decision = await run_pre_llm_hook(
            spec, _run_context(context), resolver_context=context
        )
        if decision.kind == "skip":
            return RustPreLlmCallHookResult(
                output=RustHookSkip(reason=_text_reason(decision.reason))
            )
        return RustPreLlmCallHookResult(output=RustHookContinue())

    return AgentScopedPreLlmHook(handler, selects=_agent_selector(match))


def _rust_tool_call_payload(part: RustModelToolCallPart) -> dict[str, Any]:
    arguments = part.arguments
    if isinstance(arguments, RustJsonToolArguments) and isinstance(
        arguments.value, dict
    ):
        return tool_call_payload(part.name, part.id, arguments.value)
    return tool_call_payload(part.name, part.id, None, raw_arguments=arguments.raw)


def build_post_llm_call_handler(
    *,
    name: str,
    command: str,
    match: str | None = None,
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S,
    strict: bool = False,
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS,
) -> AcceptOrRetryPostLlmHandler:
    spec = HookSpec(
        id=name,
        point="post_llm_call",
        order=0,
        name=name,
        command=command,
        match=match,
        timeout_s=timeout_s,
        strict=strict,
        process=process,
    )

    async def handler(
        hook_input: RustCompletionHookInput, context: HookContext
    ) -> RustPostLlmCallHookResult:
        candidate = hook_input.candidate
        usage = candidate.usage
        decision = await run_post_llm_hook(
            spec,
            _run_context(context),
            response_text=_response_text(hook_input),
            tool_calls=[
                _rust_tool_call_payload(part)
                for part in candidate.message.content
                if isinstance(part, RustModelToolCallPart)
            ],
            finish_reason=candidate.finish_reason,
            usage=usage.model_dump(mode="json") if usage is not None else None,
            resolver_context=context,
        )
        if decision.kind == "retry":
            return RustPostLlmCallHookResult(
                output=RustCompletionHookRetry(
                    feedback=_retry_feedback(decision.feedback)
                )
            )
        if decision.kind == "reject":
            return RustPostLlmCallHookResult(
                output=RustCompletionHookReject(reason=_text_reason(decision.reason))
            )
        return RustPostLlmCallHookResult(
            output=RustCompletionHookAccept(acceptance=RustAcceptCandidate())
        )

    return AcceptOrRetryPostLlmHandler(
        handler, selects=_agent_selector(match), name=name
    )
