"""Target-runtime adapter for foreign-command hooks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
from pathlib import Path
import secrets
from typing import Any, Protocol, cast

from mistralai.vibe.harness.app_server.session import HookDefinition
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from mistralai.vibe.harness.runtime.capabilities.registrations import (
    CallableRegistration,
)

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
from vibe.app_server._hook_matcher import match_predicate, selects_agent, selects_tool
from vibe.app_server._hook_runner import (
    HOOK_CONTEXT_META_KEY,
    HOOK_ORIGINAL_TEXT_META_KEY,
    INJECTED_META_KEY,
    OMIT_FROM_CUT_META_KEY,
    HookNoticeEmitter,
    HookNoticeEvent,
    HookRunContext,
    HookSpec,
    PostToolInput,
    run_post_agent_hook,
    run_post_llm_hook,
    run_post_tool_hook,
    run_pre_agent_hook,
    run_pre_llm_hook,
    run_pre_tool_hook,
    this_process_environment,
    tool_call_payload,
    tool_result_text,
    typed_text_index,
    with_prompt,
)
from vibe.app_server._host_hooks import (
    SESSION_START_CONTEXT_BINDING_ID,
    SessionStartContexts,
)

logger = logging.getLogger(__name__)


class _HookBinding(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def point(self) -> str: ...

    @property
    def order(self) -> int: ...


class CompiledHooks(Protocol):
    """A Session context's compiled hooks: their Core bindings, in any order, and
    the spec of each command hook.
    """

    @property
    def bindings(self) -> Sequence[_HookBinding]: ...

    @property
    def specs(self) -> Sequence[HookSpec]: ...


def target_hook_definitions(
    hooks: CompiledHooks, *, client_hooks: ClientHooks | None = None
) -> list[HookDefinition]:
    spec_keys = {(s.point, s.id) for s in hooks.specs}
    if client_hooks is not None:
        spec_keys.update((s.point, s.binding_id) for s in client_hooks.specs)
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
    agent_name: str | Callable[[], str] = "default"
    turn_agent_name: Callable[[str | None], str] | None = None
    session_root: Path | None = None
    parent_session_id: str | None = None
    emit_notice: HookNoticeEmitter | None = None
    active_model: str | Callable[[], str | None] | None = None
    command_environment: str | None = None
    shell: str | None = None
    shell_env: Mapping[str, str] = field(default_factory=dict)
    # What a hook starts from, read at each run: the session's base
    # environment.
    base_env: Callable[[], Mapping[str, str]] = this_process_environment

    def resolved_agent_name(self, turn_id: str | None = None) -> str:
        if self.turn_agent_name is not None:
            return self.turn_agent_name(turn_id or None)
        return self.agent_name() if callable(self.agent_name) else self.agent_name

    def run_context(
        self, turn_id: str | None, *, agent_name: str | None = None
    ) -> HookRunContext:
        active_model = (
            self.active_model() if callable(self.active_model) else self.active_model
        )
        normalized_turn_id = turn_id or None
        resolved_agent = (
            self.resolved_agent_name(normalized_turn_id)
            if agent_name is None
            else agent_name
        )
        return HookRunContext(
            session_id=self.session_id,
            turn_id=normalized_turn_id,
            cwd=self.cwd,
            agent_name=resolved_agent,
            is_main=self.is_main,
            session_root=self.session_root,
            parent_session_id=self.parent_session_id,
            active_model=active_model,
            command_environment=self.command_environment,
            shell=self.shell,
            shell_env=self.shell_env,
            base_env=self.base_env,
            emit_notice=None if normalized_turn_id is None else self.emit_notice,
        )


def _qname(call: Any) -> str:
    group = getattr(call, "group_name", None)
    return f"{group}.{call.tool_name}" if isinstance(group, str) else str(call.name)


def _wrap_pre_tool(
    spec: HookSpec | ClientHookSpec,
    env: TargetHookEnv,
    client_runner: ClientHookRunner | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> Callable[[caps.PreToolCallHookInvocation], Awaitable[Any]]:
    predicate = match_predicate(spec.match)

    async def run(inv: caps.PreToolCallHookInvocation) -> Any:
        qname = _qname(inv.tool_call.call)
        raw = inv.tool_call.call.arguments
        args = dict(raw) if isinstance(raw, dict) else {}
        if not selects_tool(predicate, qname):
            return caps.PreToolCallHookContinue(effective_arguments=args)
        ctx = env.run_context(inv.turn_id)
        call_id = inv.tool_call.call_id
        async with _hook_run(ctx, "pre_tool", call_id):
            if isinstance(spec, ClientHookSpec):
                assert client_runner is not None
                d = await run_client_pre_tool_hook(
                    spec,
                    client_runner,
                    ctx,
                    qualified_name=qname,
                    call_id=call_id,
                    arguments=args,
                    on_outcome=on_outcome,
                )
            else:
                d = await run_pre_tool_hook(
                    spec, ctx, qualified_name=qname, call_id=call_id, arguments=args
                )
        if d.kind == "skip":
            return caps.PreToolCallHookSkip(reason=[_text_block(d.reason)])
        return caps.PreToolCallHookContinue(
            effective_arguments=dict(d.effective_arguments)
        )

    return run


def _wrap_post_tool(
    spec: HookSpec | ClientHookSpec,
    env: TargetHookEnv,
    client_runner: ClientHookRunner | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> Callable[[caps.PostToolCallHookInvocation], Awaitable[Any]]:
    predicate = match_predicate(spec.match)

    async def run(inv: caps.PostToolCallHookInvocation) -> Any:
        qname = _qname(inv.tool_call.call)
        if not selects_tool(predicate, qname):
            return caps.PostToolCallHookContinue(tool_result=inv.tool_result)
        raw = inv.tool_call.call.arguments
        result = inv.tool_result
        is_failure = isinstance(result, core_protocol.ToolFailureResult)
        post_input = PostToolInput(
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
        )
        ctx = env.run_context(inv.turn_id)
        async with _hook_run(ctx, "post_tool", inv.tool_call.call_id):
            if isinstance(spec, ClientHookSpec):
                assert client_runner is not None
                d = await run_client_post_tool_hook(
                    spec, client_runner, ctx, post_input, on_outcome=on_outcome
                )
            else:
                d = await run_post_tool_hook(spec, ctx, post_input)
        if d.kind == "clear":
            update: dict[str, Any] = {"content": [], "structured_content": None}
            if isinstance(spec, ClientHookSpec) and is_failure:
                update["error"] = result.error.model_copy(
                    update={
                        "code": "hook_cleared",
                        "message": CLEARED_POST_TOOL_ERROR,
                        "retryable": False,
                        "details": None,
                    }
                )
            result = result.model_copy(update=update)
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
    spec: HookSpec | ClientHookSpec,
    env: TargetHookEnv,
    client_runner: ClientHookRunner | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> Callable[[caps.PreAgentTurnHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PreAgentTurnHookInvocation) -> Any:
        agent_name = env.resolved_agent_name(inv.turn_id)
        if not selects_agent(spec.match, agent_name, main=env.is_main):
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
        typed_text = (
            cast(core_protocol.TextContentBlock, content[idx]).text
            if idx is not None
            else ""
        )
        ctx = env.run_context(inv.turn_id, agent_name=agent_name)
        async with _hook_run(ctx, "pre_agent"):
            if isinstance(spec, ClientHookSpec):
                assert client_runner is not None
                d = await run_client_pre_agent_hook(
                    spec,
                    client_runner,
                    ctx,
                    input_kind=input_kind,
                    has_typed_text=idx is not None,
                    typed_text=typed_text,
                    context_text=context_text,
                    on_outcome=on_outcome,
                )
            else:
                d = await run_pre_agent_hook(
                    spec,
                    ctx,
                    input_kind=input_kind,
                    has_typed_text=idx is not None,
                    typed_text=typed_text,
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
    spec: HookSpec | ClientHookSpec,
    env: TargetHookEnv,
    client_runner: ClientHookRunner | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> Callable[[caps.PreLlmCallHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PreLlmCallHookInvocation) -> Any:
        agent_name = env.resolved_agent_name(inv.turn_id)
        if not selects_agent(spec.match, agent_name, main=env.is_main):
            return caps.PreLlmCallHookContinue()
        ctx = env.run_context(inv.turn_id, agent_name=agent_name)
        async with _hook_run(ctx, "pre_llm"):
            if isinstance(spec, ClientHookSpec):
                assert client_runner is not None
                d = await run_client_pre_llm_hook(
                    spec, client_runner, ctx, on_outcome=on_outcome
                )
            else:
                d = await run_pre_llm_hook(spec, ctx)
        if d.kind == "skip":
            return caps.PreLlmCallHookSkip(reason=[_text_block(d.reason)])
        return caps.PreLlmCallHookContinue()

    return run


def _wrap_post_llm(
    spec: HookSpec | ClientHookSpec,
    env: TargetHookEnv,
    client_runner: ClientHookRunner | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> Callable[[caps.PostLlmCallHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PostLlmCallHookInvocation) -> Any:
        agent_name = env.resolved_agent_name(inv.turn_id)
        if not selects_agent(spec.match, agent_name, main=env.is_main):
            return caps.PostLlmCallHookAccept()
        c = inv.candidate
        response_text = "".join(
            p.text
            for p in c.message.content
            if isinstance(p, core_protocol.TextContentBlock)
        )
        usage = c.usage.model_dump(mode="json") if c.usage is not None else None
        ctx = env.run_context(inv.turn_id, agent_name=agent_name)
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
        async with _hook_run(ctx, "post_llm"):
            if isinstance(spec, ClientHookSpec):
                assert client_runner is not None
                d = await run_client_post_llm_hook(
                    spec,
                    client_runner,
                    ctx,
                    response_text=response_text,
                    tool_calls=[tool_call_params_from_payload(tc) for tc in tool_calls],
                    finish_reason=c.finish_reason,
                    usage=usage,
                    on_outcome=on_outcome,
                )
            else:
                d = await run_post_llm_hook(
                    spec,
                    ctx,
                    response_text=response_text,
                    tool_calls=tool_calls,
                    finish_reason=c.finish_reason,
                    usage=usage,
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
    spec: HookSpec | ClientHookSpec,
    env: TargetHookEnv,
    client_runner: ClientHookRunner | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> Callable[[caps.PostAgentTurnHookInvocation], Awaitable[Any]]:
    async def run(inv: caps.PostAgentTurnHookInvocation) -> Any:
        agent_name = env.resolved_agent_name(inv.turn_id)
        if not selects_agent(spec.match, agent_name, main=env.is_main):
            return caps.PostAgentTurnHookAccept()
        response_text = "".join(
            p.text
            for p in inv.candidate.message.content
            if isinstance(p, core_protocol.TextContentBlock)
        )
        ctx = env.run_context(inv.turn_id, agent_name=agent_name)
        async with _hook_run(ctx, "post_agent"):
            if isinstance(spec, ClientHookSpec):
                assert client_runner is not None
                d = await run_client_post_agent_hook(
                    spec,
                    client_runner,
                    ctx,
                    response_text=response_text,
                    on_outcome=on_outcome,
                )
            else:
                d = await run_post_agent_hook(spec, ctx, response_text=response_text)
        if d.kind == "retry":
            return caps.PostAgentTurnHookRetry(
                feedback=[_text_block(d.feedback, {INJECTED_META_KEY: True})]
            )
        return caps.PostAgentTurnHookAccept()

    return run


_WRAPPERS: dict[
    str,
    Callable[
        [
            HookSpec | ClientHookSpec,
            TargetHookEnv,
            ClientHookRunner | None,
            ClientHookOutcomeRecorder | None,
        ],
        Callable[[Any], Awaitable[Any]],
    ],
] = {
    "pre_tool_call": _wrap_pre_tool,
    "post_tool_call": _wrap_post_tool,
    "pre_agent_turn": _wrap_pre_agent,
    "pre_llm_call": _wrap_pre_llm,
    "post_llm_call": _wrap_post_llm,
    "post_agent_turn": _wrap_post_agent,
}


def _notice_message(notice: HookNoticeEvent) -> str:
    if notice.kind == "hook_run_started":
        return "Running hooks"
    if notice.kind == "hook_run_completed":
        return "Hooks completed"
    return notice.content or f"Hook {notice.hook_name} completed"


async def persist_hook_notice(notice: HookNoticeEvent) -> None:
    """Save a hook notice in the history of the Turn whose hook runs now.

    The target runtime streams the saved entry to the Session's clients and
    gives it the Turn of the hook's action. Outside a hook call it does nothing.
    The entry has the shape a local Session saves.
    """
    details: dict[str, Any] = {"kind": notice.kind, "scope": notice.scope}
    if notice.tool_call_id is not None:
        details["toolCallId"] = notice.tool_call_id
    if notice.kind == "hook_completed":
        details["hookName"] = notice.hook_name
        details["status"] = notice.status
        details["content"] = notice.content
    level = (
        "warning"
        if notice.status == "warning"
        else "error"
        if notice.status == "error"
        else "info"
    )
    await caps.emit_hook_notice(
        caps.HookNotice(level=level, message=_notice_message(notice), details=details)
    )


@asynccontextmanager
async def _hook_run(
    context: HookRunContext, scope: str, tool_call_id: str | None = None
) -> AsyncIterator[None]:
    """Bracket one hook's run with the run notices a client groups its line in."""
    emit = context.emit_notice
    if emit is None:
        yield
        return

    def run_notice(kind: str) -> HookNoticeEvent:
        return HookNoticeEvent(
            kind=kind,
            scope=scope,
            turn_id=context.turn_id,
            tool_call_id=tool_call_id,
            hook_name="",
            status="",
            content="",
        )

    await emit(run_notice("hook_run_started"))
    try:
        yield
    finally:
        await emit(run_notice("hook_run_completed"))


def target_hook_registrations(
    hooks: CompiledHooks,
    *,
    env: TargetHookEnv,
    session_start_contexts: SessionStartContexts,
    client_hooks: ClientHooks | None = None,
) -> caps.CapabilityRegistrationRegistry:
    specs: dict[tuple[str, str], HookSpec | ClientHookSpec] = {
        (s.point, s.id): s for s in hooks.specs
    }
    client_runner: ClientHookRunner | None = None
    on_outcome: ClientHookOutcomeRecorder | None = None
    if client_hooks is not None:
        client_runner = client_hooks.runner
        on_outcome = client_hooks.on_outcome
        for cs in client_hooks.specs:
            specs[(cs.point, cs.binding_id)] = cs
    registrations: list[CallableRegistration] = []
    for defn in target_hook_definitions(hooks, client_hooks=client_hooks):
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
            fn = wrapper(spec, env, client_runner, on_outcome)
        else:
            continue
        registrations.append(
            CallableRegistration(reference=defn.binding_reference, callable=fn)
        )
    return caps.CapabilityRegistrationRegistry(registrations)


_INVOCATION_POINTS: dict[type[Any], str] = {
    caps.PreToolCallHookInvocation: "pre_tool_call",
    caps.PostToolCallHookInvocation: "post_tool_call",
    caps.PreAgentTurnHookInvocation: "pre_agent_turn",
    caps.PreLlmCallHookInvocation: "pre_llm_call",
    caps.PostLlmCallHookInvocation: "post_llm_call",
    caps.PostAgentTurnHookInvocation: "post_agent_turn",
}


def resolve_target_hook_callable(
    invocation: Any,
    name: str,
    *,
    hooks: CompiledHooks,
    env: TargetHookEnv,
    session_start_contexts: SessionStartContexts,
    client_hooks: ClientHooks | None = None,
) -> Callable[[Any], Awaitable[Any]] | None:
    point = _INVOCATION_POINTS.get(type(invocation))
    if point is None or not any(
        b.point == point and b.id == name for b in hooks.bindings
    ):
        return None
    if point == "pre_agent_turn" and name == SESSION_START_CONTEXT_BINDING_ID:
        return _wrap_session_start_context(session_start_contexts, env)
    wrapper = _WRAPPERS.get(point)
    if wrapper is None:
        return None
    client_specs = () if client_hooks is None else client_hooks.specs
    spec: HookSpec | ClientHookSpec | None = next(
        (s for s in client_specs if s.point == point and s.binding_id == name), None
    ) or next((s for s in hooks.specs if s.point == point and s.id == name), None)
    if spec is None:
        return None
    return wrapper(
        spec,
        env,
        None if client_hooks is None else client_hooks.runner,
        None if client_hooks is None else client_hooks.on_outcome,
    )


async def gate_target_mcp_app_tool_call(
    hooks: CompiledHooks,
    *,
    env: TargetHookEnv,
    qualified_name: str,
    arguments: dict[str, Any],
    client_hooks: ClientHooks | None = None,
) -> dict[str, Any]:
    """Run matching ``pre_tool_call`` hooks for an MCP App call on a target Session.

    Mirrors the local runtime's ``gate_app_tool_call``: matching command and
    client hooks run in binding order outside any turn, each sees the arguments
    returned by the previous one, a skip raises ``MCPAppToolDenied``, and an
    unexpected hook failure fails closed with ``MCPAppToolDenied``.
    """
    specs: dict[tuple[str, str], HookSpec | ClientHookSpec] = {
        (s.point, s.id): s for s in hooks.specs
    }
    if client_hooks is not None:
        for cs in client_hooks.specs:
            specs[(cs.point, cs.binding_id)] = cs
    selected: list[HookSpec | ClientHookSpec] = []
    for binding in sorted(hooks.bindings, key=lambda b: b.order):
        if binding.point != "pre_tool_call":
            continue
        spec = specs.get(("pre_tool_call", binding.id))
        if spec is None:
            continue
        if selects_tool(match_predicate(spec.match), qualified_name):
            selected.append(spec)
    if not selected:
        return arguments

    from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied

    call_id = f"mcp-app-{secrets.token_hex(8)}"
    run_ctx = env.run_context(None)
    current = dict(arguments)
    try:
        for spec in selected:
            if isinstance(spec, ClientHookSpec):
                assert client_hooks is not None
                decision = await run_client_pre_tool_hook(
                    spec,
                    client_hooks.runner,
                    run_ctx,
                    qualified_name=qualified_name,
                    call_id=call_id,
                    arguments=current,
                    on_outcome=client_hooks.on_outcome,
                )
            else:
                decision = await run_pre_tool_hook(
                    spec,
                    run_ctx,
                    qualified_name=qualified_name,
                    call_id=call_id,
                    arguments=current,
                )
            if decision.kind == "skip":
                raise MCPAppToolDenied(decision.reason)
            current = dict(decision.effective_arguments)
    except MCPAppToolDenied:
        raise
    except Exception as error:
        logger.warning(
            "pre_tool_call hook failed on an MCP App call to %s",
            qualified_name,
            exc_info=True,
        )
        raise MCPAppToolDenied("A pre_tool_call hook failed") from error
    return current
