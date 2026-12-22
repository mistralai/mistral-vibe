"""Local-harness handler compilation for client-callback hooks."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import mistralai_vibe_local_harness.protocol as hp
import mistralai_vibe_local_harness.vibe._hook_matcher as hm
import mistralai_vibe_local_harness.vibe._local_actions as la
from mistralai_vibe_local_harness.vibe._projection import HOOK_HIDE_MESSAGE_META_KEY
from vibe.app_server._client_hooks import (
    CLEARED_POST_TOOL_ERROR,
    ClientHookOutcomeRecorder,
    ClientHookRunner,
    ClientHooks,
    ClientHookSpec,
    run_client_post_agent_hook,
    run_client_post_llm_hook,
    run_client_post_tool_hook,
    run_client_pre_agent_hook,
    run_client_pre_llm_hook,
    run_client_pre_tool_hook,
    tool_call_params_from_payload,
)
from vibe.app_server._hook_runner import (
    HOOK_CONTEXT_META_KEY,
    HOOK_ORIGINAL_TEXT_META_KEY,
    INJECTED_META_KEY,
    OMIT_FROM_CUT_META_KEY,
    HookNoticeEmitter,
    HookNoticeEvent,
    HookRunContext,
    PostToolInput,
    tool_call_payload,
    tool_result_text,
    typed_text_index,
    with_prompt,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._hook_config import CompiledHooks
    from mistralai_vibe_local_harness.vibe._local_actions import (
        HookContext,
        PostAgentTurnHookHandler,
        PostLlmCallHookHandler,
        PostToolCallHookHandler,
        PreAgentTurnHookHandler,
        PreLlmCallHookHandler,
        PreToolCallHookHandler,
    )


def _wrap_local_notice_emitter(
    emitter: la.HookNoticeEmitter | None,
) -> HookNoticeEmitter | None:
    if emitter is None:
        return None

    async def emit(event: HookNoticeEvent) -> None:
        await emitter(
            la.HookNoticeData(
                kind=event.kind,
                scope=event.scope,
                turn_id=event.turn_id,
                tool_call_id=event.tool_call_id,
                hook_name=event.hook_name,
                status=event.status,
                content=event.content,
            )
        )

    return emit


def _local_run_context(context: HookContext) -> HookRunContext:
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
        emit_notice=_wrap_local_notice_emitter(context.emit_hook_notice),
    )


def _local_text_blocks(text: str, meta: dict[str, Any] | None = None) -> list[Any]:
    if meta:
        return [
            hp.RustTextContentBlock.model_validate({
                "type": "text",
                "text": text,
                "_meta": meta,
            })
        ]
    return [hp.RustTextContentBlock(text=text)]


def _build_local_pre_tool(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    on_outcome: ClientHookOutcomeRecorder | None,
) -> PreToolCallHookHandler:
    pred = hm.match_predicate(spec.match)

    async def handler(
        hook_input: hp.RustPreToolCallHookInput, context: HookContext
    ) -> hp.RustPreToolCallHookResult:
        d = await run_client_pre_tool_hook(
            spec,
            runner,
            _local_run_context(context),
            qualified_name=hm.qualified_tool_name(hook_input.tool_call.call),
            call_id=hook_input.tool_call.call_id,
            arguments=hook_input.tool_call.call.arguments,
            on_outcome=on_outcome,
        )
        if d.kind == "skip":
            return hp.RustPreToolCallHookResult(
                output=hp.RustHookSkip(reason=_local_text_blocks(d.reason))
            )
        return hp.RustPreToolCallHookResult(
            output=hp.RustPreToolCallContinue(
                effective_arguments=dict(d.effective_arguments)
            )
        )

    return la.ToolScopedHook(run=handler, selects=lambda n: hm.selects_tool(pred, n))


def _build_local_post_tool(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    on_outcome: ClientHookOutcomeRecorder | None,
) -> PostToolCallHookHandler:
    pred = hm.match_predicate(spec.match)

    async def handler(
        hook_input: hp.RustPostToolCallHookInput, context: HookContext
    ) -> hp.RustPostToolCallHookResult:
        res = hook_input.tool_result
        is_fail = isinstance(res, hp.RustToolFailureResult)
        text = (
            res.error.message
            if is_fail
            else tool_result_text(res, hp.RustTextContentBlock)
        )
        d = await run_client_post_tool_hook(
            spec,
            runner,
            _local_run_context(context),
            PostToolInput(
                qualified_name=hm.qualified_tool_name(hook_input.tool_call.call),
                call_id=hook_input.tool_call.call_id,
                arguments=hook_input.tool_call.call.arguments,
                is_failure=is_fail,
                structured_content=res.structured_content,
                output_text=text,
                error_message=res.error.message if is_fail else None,
                duration_ms=hook_input.duration_ms,
            ),
            on_outcome=on_outcome,
        )
        if d.kind == "clear":
            upd: dict[str, Any] = {"content": [], "structured_content": None}
            if is_fail:
                upd["error"] = res.error.model_copy(
                    update={
                        "code": "hook_cleared",
                        "message": CLEARED_POST_TOOL_ERROR,
                        "retryable": False,
                        "details": None,
                    }
                )
            res = res.model_copy(update=upd)
        elif d.kind == "replace":
            blocks = _local_text_blocks(d.reason)
            if d.additional_context:
                blocks.append(hp.RustTextContentBlock(text=d.additional_context))
            upd: dict[str, Any] = {"content": blocks, "structured_content": None}
            if is_fail:
                upd["error"] = res.error.model_copy(
                    update={"message": d.reason, "details": None}
                )
            res = res.model_copy(update=upd)
        elif d.kind == "append" and d.additional_context:
            base = list(res.content)
            if not base and not is_fail and text:
                base = [hp.RustTextContentBlock(text=text)]
            res = res.model_copy(
                update={
                    "content": [
                        *base,
                        hp.RustTextContentBlock(text=d.additional_context),
                    ]
                }
            )
        return hp.RustPostToolCallHookResult(
            output=hp.RustPostToolCallOutput(tool_result=res)
        )

    return la.ToolScopedHook(run=handler, selects=lambda n: hm.selects_tool(pred, n))


def _build_local_pre_agent(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    on_outcome: ClientHookOutcomeRecorder | None,
) -> PreAgentTurnHookHandler:
    async def handler(
        hook_input: hp.RustPreAgentTurnHookInput, context: HookContext
    ) -> hp.RustPreAgentTurnHookResult:
        content = list(hook_input.user_content)
        idx = typed_text_index(content, hp.RustTextContentBlock)
        typed = (
            cast(hp.RustTextContentBlock, content[idx]).text if idx is not None else ""
        )
        ctx_text = (
            "\n\n".join(
                b.text
                for m in hook_input.context_messages
                for b in m.content
                if isinstance(b, hp.RustTextContentBlock)
            )
            if hook_input.input_kind == "context"
            else ""
        )
        d = await run_client_pre_agent_hook(
            spec,
            runner,
            _local_run_context(context),
            input_kind=hook_input.input_kind,
            has_typed_text=idx is not None,
            typed_text=typed,
            context_text=ctx_text,
            can_hide_message=True,
            on_outcome=on_outcome,
        )
        if d.kind == "skip":
            meta = {HOOK_HIDE_MESSAGE_META_KEY: spec.name} if d.hide_message else None
            return hp.RustPreAgentTurnHookResult(
                output=hp.RustHookSkip(reason=_local_text_blocks(d.reason, meta))
            )
        if d.rewritten_prompt is not None:
            content = with_prompt(
                content,
                d.rewritten_prompt,
                text_block_type=hp.RustTextContentBlock,
                make_rewritten=lambda t, orig: hp.RustTextContentBlock.model_validate({
                    "type": "text",
                    "text": t,
                    "_meta": {HOOK_ORIGINAL_TEXT_META_KEY: orig},
                }),
            )
        if d.additional_context:
            content = [
                *content,
                *_local_text_blocks(
                    d.additional_context,
                    {HOOK_CONTEXT_META_KEY: True, OMIT_FROM_CUT_META_KEY: True},
                ),
            ]
        return hp.RustPreAgentTurnHookResult(
            output=hp.RustPreAgentTurnContinue(user_content=content)
        )

    return la.AgentScopedHook(
        run=handler, selects=lambda a: hm.selects_agent(spec.match, a.name, main=a.main)
    )


def _build_local_pre_llm(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    on_outcome: ClientHookOutcomeRecorder | None,
) -> PreLlmCallHookHandler:
    async def handler(context: HookContext) -> hp.RustPreLlmCallHookResult:
        d = await run_client_pre_llm_hook(
            spec, runner, _local_run_context(context), on_outcome=on_outcome
        )
        if d.kind == "skip":
            return hp.RustPreLlmCallHookResult(
                output=hp.RustHookSkip(reason=_local_text_blocks(d.reason))
            )
        return hp.RustPreLlmCallHookResult(output=hp.RustHookContinue())

    return la.AgentScopedPreLlmHook(
        handler, selects=lambda a: hm.selects_agent(spec.match, a.name, main=a.main)
    )


def _build_local_post_llm(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    on_outcome: ClientHookOutcomeRecorder | None,
) -> PostLlmCallHookHandler:
    async def handler(
        hook_input: hp.RustCompletionHookInput, context: HookContext
    ) -> hp.RustPostLlmCallHookResult:
        c = hook_input.candidate
        tool_calls = [
            tool_call_params_from_payload(
                tool_call_payload(
                    p.name,
                    p.id,
                    p.arguments.value
                    if isinstance(p.arguments, hp.RustJsonToolArguments)
                    and isinstance(p.arguments.value, dict)
                    else None,
                    raw_arguments=getattr(p.arguments, "raw", ""),
                )
            )
            for p in c.message.content
            if isinstance(p, hp.RustModelToolCallPart)
        ]
        d = await run_client_post_llm_hook(
            spec,
            runner,
            _local_run_context(context),
            response_text="".join(
                p.text
                for p in c.message.content
                if isinstance(p, hp.RustTextContentBlock)
            ),
            tool_calls=tool_calls,
            finish_reason=c.finish_reason,
            usage=c.usage.model_dump(mode="json") if c.usage is not None else None,
            on_outcome=on_outcome,
        )
        if d.kind == "retry":
            return hp.RustPostLlmCallHookResult(
                output=hp.RustCompletionHookRetry(
                    feedback=_local_text_blocks(d.feedback, {INJECTED_META_KEY: True})
                )
            )
        if d.kind == "reject":
            return hp.RustPostLlmCallHookResult(
                output=hp.RustCompletionHookReject(reason=_local_text_blocks(d.reason))
            )
        return hp.RustPostLlmCallHookResult(
            output=hp.RustCompletionHookAccept(acceptance=hp.RustAcceptCandidate())
        )

    return la.AcceptOrRetryPostLlmHandler(
        handler,
        selects=lambda a: hm.selects_agent(spec.match, a.name, main=a.main),
        name=spec.name,
    )


def _build_local_post_agent(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    on_outcome: ClientHookOutcomeRecorder | None,
) -> PostAgentTurnHookHandler:
    async def handler(
        hook_input: hp.RustCompletionHookInput, context: HookContext
    ) -> hp.RustPostAgentTurnHookResult:
        d = await run_client_post_agent_hook(
            spec,
            runner,
            _local_run_context(context),
            response_text="".join(
                p.text
                for p in hook_input.candidate.message.content
                if isinstance(p, hp.RustTextContentBlock)
            ),
            on_outcome=on_outcome,
        )
        if d.kind == "retry":
            return hp.RustPostAgentTurnHookResult(
                output=hp.RustCompletionHookRetry(
                    feedback=_local_text_blocks(d.feedback, {INJECTED_META_KEY: True})
                )
            )
        return hp.RustPostAgentTurnHookResult(
            output=hp.RustCompletionHookAccept(acceptance=hp.RustAcceptCandidate())
        )

    return la.AcceptOrRetryPostAgentHandler(
        handler,
        selects=lambda a: hm.selects_agent(spec.match, a.name, main=a.main),
        name=spec.name,
    )


def merge_client_hooks(
    hooks: CompiledHooks, client_hooks: ClientHooks | None
) -> CompiledHooks:
    """Merge client-callback hook bindings and local-runtime handlers into ``hooks``.

    Client hooks run after user/plugin hooks and before ``builtin:*`` hooks
    (such as ``builtin:agents_md`` and ``builtin:session_start_context``),
    matching initial session-context compilation. Any prior ``client:*``
    bindings and handlers in ``hooks`` are replaced in place.
    """
    if client_hooks is None or not client_hooks.specs:
        return hooks

    remaining = [b for b in hooks.bindings if not b.id.startswith("client:")]
    non_builtin = [b for b in remaining if not b.id.startswith("builtin:")]
    builtin = [b for b in remaining if b.id.startswith("builtin:")]
    base_order = max((b.order for b in non_builtin), default=-1) + 1
    new_bindings: list[hp.RustHarnessHookBinding] = []
    pre_tool = {
        k: v
        for k, v in hooks.handlers.pre_tool_call.items()
        if not k.startswith("client:")
    }
    post_tool = {
        k: v
        for k, v in hooks.handlers.post_tool_call.items()
        if not k.startswith("client:")
    }
    pre_agent = {
        k: v
        for k, v in hooks.handlers.pre_agent_turn.items()
        if not k.startswith("client:")
    }
    pre_llm = {
        k: v
        for k, v in hooks.handlers.pre_llm_call.items()
        if not k.startswith("client:")
    }
    post_llm = {
        k: v
        for k, v in hooks.handlers.post_llm_call.items()
        if not k.startswith("client:")
    }
    post_agent = {
        k: v
        for k, v in hooks.handlers.post_agent_turn.items()
        if not k.startswith("client:")
    }

    for index, spec in enumerate(client_hooks.specs):
        new_bindings.append(
            hp.RustHarnessHookBinding(
                id=spec.binding_id,
                point=spec.point,
                order=base_order + index,
                selector=hm.compile_selector(spec.point, spec.match),
            )
        )
        match spec.point:
            case "pre_tool_call":
                pre_tool[spec.binding_id] = _build_local_pre_tool(
                    spec, client_hooks.runner, client_hooks.on_outcome
                )
            case "post_tool_call":
                post_tool[spec.binding_id] = _build_local_post_tool(
                    spec, client_hooks.runner, client_hooks.on_outcome
                )
            case "pre_agent_turn":
                pre_agent[spec.binding_id] = _build_local_pre_agent(
                    spec, client_hooks.runner, client_hooks.on_outcome
                )
            case "pre_llm_call":
                pre_llm[spec.binding_id] = _build_local_pre_llm(
                    spec, client_hooks.runner, client_hooks.on_outcome
                )
            case "post_llm_call":
                post_llm[spec.binding_id] = _build_local_post_llm(
                    spec, client_hooks.runner, client_hooks.on_outcome
                )
            case "post_agent_turn":
                post_agent[spec.binding_id] = _build_local_post_agent(
                    spec, client_hooks.runner, client_hooks.on_outcome
                )

    builtin_base = base_order + len(new_bindings)
    reordered_builtin = [
        b.model_copy(update={"order": builtin_base + index})
        for index, b in enumerate(builtin)
    ]

    return replace(
        hooks,
        bindings=(*non_builtin, *new_bindings, *reordered_builtin),
        handlers=la.HookHandlers(
            pre_tool_call=pre_tool,
            post_tool_call=post_tool,
            pre_agent_turn=pre_agent,
            pre_llm_call=pre_llm,
            post_llm_call=post_llm,
            post_agent_turn=post_agent,
        ),
    )
