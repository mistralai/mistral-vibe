"""Target-runtime adapter for foreign-command hooks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from mistralai.vibe.harness.app_server.session import HookDefinition
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from mistralai.vibe.harness.runtime.capabilities.registrations import (
    CallableRegistration,
)

from mistralai_vibe_local_harness.vibe._hook_config import CompiledHooks
from mistralai_vibe_local_harness.vibe._hook_core import (
    HOOK_CONTEXT_META_KEY,
    HOOK_ORIGINAL_TEXT_META_KEY,
    INJECTED_META_KEY,
    OMIT_FROM_CUT_META_KEY,
    HookRunContext,
    HookSpec,
    PostToolInput,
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
    selects_agent,
    selects_tool,
)
from mistralai_vibe_local_harness.vibe._local_actions import (
    HookNoticeData,
    HookNoticeEmitter,
)
from mistralai_vibe_local_harness.vibe._runtime_config import this_process_environment
from vibe.app_server._host_hooks import (
    SESSION_START_CONTEXT_BINDING_ID,
    SessionStartContexts,
)


def target_hook_definitions(hooks: CompiledHooks) -> list[HookDefinition]:
    spec_keys = {(s.point, s.id) for s in hooks.specs}
    return [
        HookDefinition(type=cast(Any, b.point), name=b.id)
        for b in sorted(hooks.bindings, key=lambda b: b.order)
        if b.id == SESSION_START_CONTEXT_BINDING_ID or (b.point, b.id) in spec_keys
    ]


def _text_block(
    text: str, meta: dict[str, Any] | None = None
) -> core_protocol.TextContentBlock:
    if meta:
        return core_protocol.TextContentBlock.model_validate({
            "type": "text",
            "text": text,
            "_meta": meta,
        })
    return core_protocol.TextContentBlock(text=text)


def _tool_result_text(result: core_protocol.ToolResult) -> str:
    return tool_result_text(result, core_protocol.TextContentBlock)


def _typed_text_index(user_content: list[core_protocol.ContentBlock]) -> int | None:
    return typed_text_index(user_content, core_protocol.TextContentBlock)


def _with_prompt(
    user_content: list[core_protocol.ContentBlock], prompt: str
) -> list[core_protocol.ContentBlock]:
    return with_prompt(
        user_content,
        prompt,
        text_block_type=core_protocol.TextContentBlock,
        make_rewritten=lambda text, original: _text_block(
            text, {HOOK_ORIGINAL_TEXT_META_KEY: original}
        ),
    )


@dataclass(frozen=True, slots=True)
class TargetHookEnv:
    session_id: str
    cwd: Path
    is_main: bool
    agent_name: str = "default"
    session_root: Path | None = None
    parent_session_id: str | None = None
    emit_notice: HookNoticeEmitter | None = None
    active_model: str | Callable[[], str | None] | None = None
    command_environment: str | None = None
    shell: str | None = None
    shell_env: Mapping[str, str] = field(default_factory=dict)
    # What a hook starts from, read at each run: the session's base
    # environment (``LocalRuntimeAdapterConfig.base_env``).
    base_env: Callable[[], Mapping[str, str]] = this_process_environment

    def run_context(self, turn_id: str) -> HookRunContext:
        active_model = (
            self.active_model() if callable(self.active_model) else self.active_model
        )
        return HookRunContext(
            session_id=self.session_id,
            turn_id=turn_id,
            cwd=self.cwd,
            agent_name=self.agent_name,
            is_main=self.is_main,
            session_root=self.session_root,
            parent_session_id=self.parent_session_id,
            active_model=active_model,
            command_environment=self.command_environment,
            shell=self.shell,
            shell_env=self.shell_env,
            base_env=self.base_env,
            emit_notice=wrap_notice_emitter(self.emit_notice),
        )


def _qname(call: Any) -> str:
    group = getattr(call, "group_name", None)
    return f"{group}.{call.tool_name}" if isinstance(group, str) else str(call.name)


def _wrap_pre_tool(
    spec: HookSpec, env: TargetHookEnv
) -> Callable[[caps.PreToolCallHookInvocation], Awaitable[Any]]:
    predicate = match_predicate(spec.match)

    async def run(inv: caps.PreToolCallHookInvocation) -> Any:
        qname = _qname(inv.tool_call.call)
        raw = inv.tool_call.call.arguments
        args = dict(raw) if isinstance(raw, dict) else {}
        if not selects_tool(predicate, qname):
            return caps.PreToolCallHookContinue(effective_arguments=args)
        d = await run_pre_tool_hook(
            spec,
            env.run_context(inv.turn_id),
            qualified_name=qname,
            call_id=inv.tool_call.call_id,
            arguments=args,
        )
        if d.kind == "skip":
            return caps.PreToolCallHookSkip(reason=[_text_block(d.reason)])
        return caps.PreToolCallHookContinue(
            effective_arguments=dict(d.effective_arguments)
        )

    return run


def _wrap_post_tool(
    spec: HookSpec, env: TargetHookEnv
) -> Callable[[caps.PostToolCallHookInvocation], Awaitable[Any]]:
    predicate = match_predicate(spec.match)

    async def run(inv: caps.PostToolCallHookInvocation) -> Any:
        qname = _qname(inv.tool_call.call)
        if not selects_tool(predicate, qname):
            return caps.PostToolCallHookContinue(tool_result=inv.tool_result)
        raw = inv.tool_call.call.arguments
        result = inv.tool_result
        is_failure = isinstance(result, core_protocol.ToolFailureResult)
        d = await run_post_tool_hook(
            spec,
            env.run_context(inv.turn_id),
            PostToolInput(
                qualified_name=qname,
                call_id=inv.tool_call.call_id,
                arguments=dict(raw) if isinstance(raw, dict) else {},
                is_failure=is_failure,
                structured_content=result.structured_content,
                output_text=result.error.message
                if is_failure
                else _tool_result_text(result),
                error_message=result.error.message if is_failure else None,
                duration_ms=getattr(inv, "duration_ms", None),
            ),
        )
        if d.kind == "clear":
            result = result.model_copy(
                update={"content": [], "structured_content": None}
            )
        elif d.kind == "replace":
            content: list[core_protocol.ContentBlock] = [_text_block(d.reason)]
            if d.additional_context:
                content.append(_text_block(d.additional_context))
            update: dict[str, Any] = {"content": content, "structured_content": None}
            if is_failure:
                update["error"] = result.error.model_copy(
                    update={"message": d.reason, "details": None}
                )
            result = result.model_copy(update=update)
        elif d.kind == "append" and d.additional_context:
            base = list(result.content)
            if not base and not is_failure and (mat := _tool_result_text(result)):
                base = [_text_block(mat)]
            result = result.model_copy(
                update={"content": [*base, _text_block(d.additional_context)]}
            )
        return caps.PostToolCallHookContinue(tool_result=result)

    return run


def _hook_context_block(text: str) -> core_protocol.TextContentBlock:
    return _text_block(
        text, {HOOK_CONTEXT_META_KEY: True, OMIT_FROM_CUT_META_KEY: True}
    )


def _wrap_pre_agent(
    spec: HookSpec, env: TargetHookEnv
) -> Callable[[caps.PreAgentTurnHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PreAgentTurnHookInvocation) -> Any:
        if not selects_agent(spec.match, env.agent_name, main=env.is_main):
            return caps.PreAgentTurnHookContinue(user_content=inv.user_content)
        content = list(inv.user_content)
        idx = _typed_text_index(content)
        input_kind = str(inv.input_kind)
        context_text = (
            "\n\n".join(
                b.text
                for m in inv.context_messages
                for b in m.content
                if isinstance(b, core_protocol.TextContentBlock)
            )
            if input_kind == "context"
            else ""
        )
        d = await run_pre_agent_hook(
            spec,
            env.run_context(inv.turn_id),
            input_kind=input_kind,
            has_typed_text=idx is not None,
            typed_text=cast(core_protocol.TextContentBlock, content[idx]).text
            if idx is not None
            else "",
            context_text=context_text,
        )
        if d.kind == "skip":
            return caps.PreAgentTurnHookSkip(reason=[_text_block(d.reason)])
        if d.rewritten_prompt is not None:
            content = _with_prompt(content, d.rewritten_prompt)
        if d.additional_context:
            content = [*content, _hook_context_block(d.additional_context)]
        return caps.PreAgentTurnHookContinue(user_content=content)

    return run


def _wrap_session_start_context(
    contexts: SessionStartContexts, env: TargetHookEnv
) -> Callable[[caps.PreAgentTurnHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PreAgentTurnHookInvocation) -> Any:
        content = list(inv.user_content)
        if not env.is_main:
            return caps.PreAgentTurnHookContinue(user_content=content)
        try:
            extra = await contexts.take(env.session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            extra = None
        if extra:
            content = [*content, _hook_context_block(extra)]
        return caps.PreAgentTurnHookContinue(user_content=content)

    return run


def _wrap_pre_llm(
    spec: HookSpec, env: TargetHookEnv
) -> Callable[[caps.PreLlmCallHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PreLlmCallHookInvocation) -> Any:
        if not selects_agent(spec.match, env.agent_name, main=env.is_main):
            return caps.PreLlmCallHookContinue()
        d = await run_pre_llm_hook(spec, env.run_context(inv.turn_id))
        if d.kind == "skip":
            return caps.PreLlmCallHookSkip(reason=[_text_block(d.reason)])
        return caps.PreLlmCallHookContinue()

    return run


def _wrap_post_llm(
    spec: HookSpec, env: TargetHookEnv
) -> Callable[[caps.PostLlmCallHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PostLlmCallHookInvocation) -> Any:
        if not selects_agent(spec.match, env.agent_name, main=env.is_main):
            return caps.PostLlmCallHookAccept()
        c = inv.candidate
        tool_calls = [
            tool_call_payload(
                p.name,
                p.id,
                p.arguments.value
                if isinstance(p.arguments, core_protocol.JsonToolArguments)
                and isinstance(p.arguments.value, dict)
                else None,
                raw_arguments=getattr(p.arguments, "raw", ""),
            )
            for p in c.message.content
            if isinstance(p, core_protocol.ModelToolCallPart)
        ]
        d = await run_post_llm_hook(
            spec,
            env.run_context(inv.turn_id),
            response_text="".join(
                p.text
                for p in c.message.content
                if isinstance(p, core_protocol.TextContentBlock)
            ),
            tool_calls=tool_calls,
            finish_reason=c.finish_reason,
            usage=c.usage.model_dump(mode="json") if c.usage is not None else None,
        )
        if d.kind == "retry":
            return caps.PostLlmCallHookRetry(
                feedback=[_text_block(d.feedback, {INJECTED_META_KEY: True})]
            )
        if d.kind == "reject":
            return caps.PostLlmCallHookReject(reason=[_text_block(d.reason)])
        return caps.PostLlmCallHookAccept()

    return run


def _wrap_post_agent(
    spec: HookSpec, env: TargetHookEnv
) -> Callable[[caps.PostAgentTurnHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PostAgentTurnHookInvocation) -> Any:
        if not selects_agent(spec.match, env.agent_name, main=env.is_main):
            return caps.PostAgentTurnHookAccept()
        d = await run_post_agent_hook(
            spec,
            env.run_context(inv.turn_id),
            response_text="".join(
                p.text
                for p in inv.candidate.message.content
                if isinstance(p, core_protocol.TextContentBlock)
            ),
        )
        if d.kind == "retry":
            return caps.PostAgentTurnHookRetry(
                feedback=[_text_block(d.feedback, {INJECTED_META_KEY: True})]
            )
        return caps.PostAgentTurnHookAccept()

    return run


_WRAPPERS: dict[
    str, Callable[[HookSpec, TargetHookEnv], Callable[[Any], Awaitable[Any]]]
] = {
    "pre_tool_call": _wrap_pre_tool,
    "post_tool_call": _wrap_post_tool,
    "pre_agent_turn": _wrap_pre_agent,
    "pre_llm_call": _wrap_pre_llm,
    "post_llm_call": _wrap_post_llm,
    "post_agent_turn": _wrap_post_agent,
}


def make_notice_emitter(
    push_notice: Callable[[dict[str, Any]], None],
) -> HookNoticeEmitter:
    async def emit(notice: HookNoticeData) -> None:
        details: dict[str, Any] = {"kind": notice.kind, "scope": notice.scope}
        if notice.turn_id is not None:
            details["turnId"] = notice.turn_id
        if notice.tool_name is not None:
            details["toolName"] = notice.tool_name
        if notice.tool_call_id is not None:
            details["toolCallId"] = notice.tool_call_id
        if notice.hook_name is not None:
            details["hookName"] = notice.hook_name
        if notice.status is not None:
            details["status"] = notice.status
        if notice.content is not None:
            details["content"] = notice.content
        level = (
            "warning"
            if notice.status == "warning"
            else "error"
            if notice.status == "error"
            else "info"
        )
        message = notice.content or (
            "Running hooks"
            if notice.kind == "hook_run_started"
            else notice.hook_name or notice.kind
        )
        payload: dict[str, Any] = {
            "level": level,
            "message": message,
            "details": details,
        }
        if notice.turn_id is not None:
            payload["turnId"] = notice.turn_id
        push_notice(payload)

    return emit


def target_hook_registrations(
    hooks: CompiledHooks,
    *,
    env: TargetHookEnv,
    session_start_contexts: SessionStartContexts,
) -> caps.CapabilityRegistrationRegistry:
    specs = {(s.point, s.id): s for s in hooks.specs}
    registrations: list[CallableRegistration] = []
    for defn in target_hook_definitions(hooks):
        if (
            defn.type == "pre_agent_turn"
            and defn.name == SESSION_START_CONTEXT_BINDING_ID
        ):
            fn: Callable[[Any], Awaitable[Any]] = _wrap_session_start_context(
                session_start_contexts, env
            )
        elif (wrapper := _WRAPPERS.get(defn.type)) and (
            spec := specs.get((defn.type, defn.name))
        ):
            fn = wrapper(spec, env)
        else:
            continue
        registrations.append(
            CallableRegistration(reference=defn.binding_reference, callable=fn)
        )
    return caps.CapabilityRegistrationRegistry(registrations)
