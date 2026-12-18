"""Client-registered lifecycle hooks executed over JSON-RPC ``hooks/invoke``.

Mirrors :mod:`._client_provided_tools` for hooks: an attached client declares
``capabilities.clientHooks: ["hooks/invoke"]`` and
``capabilities.clientHookDefinitions`` at ``initialize`` on a dedicated host.
Each hook compiles into a Core binding (``client:<id>:<hash>``) and runs on
both the local harness and target runtime with the same matcher, payload,
decision, notice, and strict/fail-open semantics as ``hooks.toml`` hooks.

This module intentionally has no imports from ``mistralai_vibe_local_harness``
so target Sessions can run client hooks without loading the local runtime
(local-runtime binding compilation lives in :mod:`._local_client_hooks`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import hashlib
import json
import os
from typing import Any, Literal, Protocol, cast

from pydantic import JsonValue

from vibe.app_server._connection_protocol import (
    DEFAULT_CLIENT_HOOK_TIMEOUT_SECONDS,
    ClientHookDefinitionParams,
    ClientHookInputParams,
    ClientHookInvokeParams,
    ClientHookInvokeResponse,
    ClientHookType,
    HookToolCallParams,
    PostAgentHookInputParams,
    PostLlmHookInputParams,
    PostToolHookInputParams,
    PreAgentHookInputParams,
    PreLlmHookInputParams,
    PreToolHookInputParams,
)
from vibe.app_server._hook_runner import (
    HookNoticeEvent,
    HookRunContext,
    PostAgentDecision,
    PostLlmDecision,
    PostToolDecision,
    PostToolInput,
    PreLlmDecision,
    PreToolDecision,
    author_tool_input,
    preview,
    runtime_tool_input,
)

CLIENT_HOOK_SOURCE = "client"
DISABLE_CLIENT_HOOKS_ENV_VAR = "VIBE_DISABLE_CLIENT_HOOKS"

type HookPoint = Literal[
    "pre_tool_call",
    "post_tool_call",
    "pre_agent_turn",
    "post_agent_turn",
    "pre_llm_call",
    "post_llm_call",
]
type ClientHookOutcome = Literal[
    "allow", "deny", "rewrite", "timeout", "malformed", "error"
]
type ClientHookErrorPolicy = Literal["allow", "block"]
type ClientHookOutcomeRecorder = Callable[
    [ClientHookType, ClientHookOutcome, ClientHookErrorPolicy], None
]

_CLIENT_HOOK_POINTS: dict[ClientHookType, HookPoint] = {
    "pre_tool": "pre_tool_call",
    "post_tool": "post_tool_call",
    "pre_agent": "pre_agent_turn",
    "post_agent": "post_agent_turn",
    "pre_llm": "pre_llm_call",
    "post_llm": "post_llm_call",
}

_MAX_FAILURE_REASON_CHARS = 500
_DEFAULT_PRE_TOOL_DENY = "Blocked by a pre_tool hook."
_STRICT_PRE_TOOL_FAIL = "A strict pre_tool hook failed and denied the call."
_DEFAULT_POST_TOOL_DENY = "The tool result was blocked by a post_tool hook."
CLEARED_POST_TOOL_ERROR = "Tool result cleared by a strict client hook."
_DEFAULT_PRE_AGENT_DENY = "Blocked by a pre_agent hook."
_STRICT_PRE_AGENT_FAIL = "A strict pre_agent hook failed and blocked the message."
_DEFAULT_PRE_LLM_DENY = "Blocked by a pre_llm hook."
_STRICT_PRE_LLM_FAIL = "A strict pre_llm hook failed and stopped the turn."
_DEFAULT_POST_LLM_DENY = "A post_llm hook asked the model to try again."
_STRICT_POST_LLM_FAIL = "A strict post_llm hook failed and rejected the response."
_DEFAULT_POST_AGENT_DENY = "A post_agent hook asked the agent to revise its response."


def client_hooks_disabled() -> bool:
    """Whether ``VIBE_DISABLE_CLIENT_HOOKS`` turns off client hook registration."""
    return os.environ.get(DISABLE_CLIENT_HOOKS_ENV_VAR, "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


class ClientHookExecutionError(RuntimeError):
    """A client hook invocation failed, timed out, or returned an invalid answer."""


class ClientHookMalformedResponseError(ClientHookExecutionError):
    """The client replied with a payload that did not match the hook response schema."""


class ClientHookRunner(Protocol):
    async def invoke_hook(
        self, params: ClientHookInvokeParams
    ) -> ClientHookInvokeResponse: ...


class ClientHookOutcomeSink:
    """Per-session holder forwarding low-cardinality ``hooks/invoke`` outcomes to telemetry."""

    __slots__ = ("_recorder",)

    def __init__(self) -> None:
        self._recorder: ClientHookOutcomeRecorder | None = None

    def bind(self, recorder: ClientHookOutcomeRecorder | None) -> None:
        self._recorder = recorder

    def record(
        self,
        hook_type: ClientHookType,
        outcome: ClientHookOutcome,
        on_error: ClientHookErrorPolicy,
    ) -> None:
        recorder = self._recorder
        if recorder is not None:
            recorder(hook_type, outcome, on_error)


@dataclass(frozen=True, slots=True)
class ClientPreAgentDecision:
    kind: Literal["continue", "skip"]
    rewritten_prompt: str | None = None
    additional_context: str | None = None
    reason: str = ""
    hide_message: bool = False


@dataclass(frozen=True, slots=True)
class ClientHookSpec:
    id: str
    binding_id: str
    point: HookPoint
    hook_type: ClientHookType
    order: int
    name: str
    match: str | None = None
    timeout_s: float = DEFAULT_CLIENT_HOOK_TIMEOUT_SECONDS
    strict: bool = False


@dataclass(frozen=True, slots=True)
class ClientHooks:
    specs: tuple[ClientHookSpec, ...]
    runner: ClientHookRunner
    on_outcome: ClientHookOutcomeRecorder | None = None


def with_outcome_recorder(
    client_hooks: ClientHooks | None, recorder: ClientHookOutcomeRecorder | None
) -> ClientHooks | None:
    if client_hooks is None or recorder is None:
        return client_hooks
    return replace(client_hooks, on_outcome=recorder)


@dataclass(frozen=True, slots=True)
class _HookNotice:
    content: str
    status: str


def validate_client_hook_definitions(
    definitions: Sequence[ClientHookDefinitionParams],
) -> None:
    seen: set[str] = set()
    for defn in definitions:
        if defn.id in seen:
            raise ValueError(f"Duplicate client hook id: {defn.id!r}")
        seen.add(defn.id)


_BINDING_DIGEST_LEN = 12
_BINDING_PARTS = 3


def _client_hook_binding_id(defn: ClientHookDefinitionParams) -> str:
    """Build a Core binding id scoped to the hook's id, type, matcher, and error policy."""
    fingerprint_payload = json.dumps(
        [defn.type, defn.match, defn.on_error], separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    digest = hashlib.sha256(fingerprint_payload).hexdigest()[:_BINDING_DIGEST_LEN]
    return f"{CLIENT_HOOK_SOURCE}:{defn.id}:{defn.on_error}:{digest}"


def parse_client_hook_error_policy(
    binding_or_reference_id: str,
) -> ClientHookErrorPolicy:
    """Extract the encoded ``onError`` policy from a ``client:*`` hook ID.

    Expects ``client:<id>:<allow|block>:<12-hex-digest>`` (optionally prefixed
    with ``hook:`` from a Core ``CapabilityBindingReference``). Any unknown,
    legacy, or unparseable ID falls back conservatively to ``"block"``.
    """
    raw = binding_or_reference_id.removeprefix("hook:")
    parts = raw.rsplit(":", 2)
    if len(parts) == _BINDING_PARTS:
        prefix, policy, digest = parts
        if (
            prefix.startswith(f"{CLIENT_HOOK_SOURCE}:")
            and len(prefix) > len(CLIENT_HOOK_SOURCE) + 1
            and len(digest) == _BINDING_DIGEST_LEN
            and all(ch in "0123456789abcdef" for ch in digest)
            and policy == "allow"
        ):
            return "allow"
    return "block"


def compile_client_hooks(
    definitions: Sequence[ClientHookDefinitionParams],
    runner: ClientHookRunner,
    *,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> ClientHooks:
    validate_client_hook_definitions(definitions)
    specs = tuple(
        ClientHookSpec(
            id=defn.id,
            binding_id=_client_hook_binding_id(defn),
            point=_CLIENT_HOOK_POINTS[defn.type],
            hook_type=defn.type,
            order=index,
            name=defn.name or defn.id,
            match=defn.match,
            timeout_s=(
                defn.timeout_seconds
                if defn.timeout_seconds is not None
                else DEFAULT_CLIENT_HOOK_TIMEOUT_SECONDS
            ),
            strict=defn.on_error == "block",
        )
        for index, defn in enumerate(definitions)
    )
    return ClientHooks(specs=specs, runner=runner, on_outcome=on_outcome)


def _format_failure(error: Exception) -> str:
    text = str(error).strip() or type(error).__name__
    if len(text) > _MAX_FAILURE_REASON_CHARS:
        return text[: _MAX_FAILURE_REASON_CHARS - 3].rstrip() + "..."
    return text


def _validate_response_for_point(
    hook_type: ClientHookType, response: ClientHookInvokeResponse
) -> str | None:
    provided = response.model_fields_set
    if "tool_input" in provided and hook_type != "pre_tool":
        return 'Response field "toolInput" is only valid for pre_tool hooks'
    if "additional_context" in provided and hook_type not in {"post_tool", "pre_agent"}:
        return (
            'Response field "additionalContext" is only valid for '
            "post_tool and pre_agent hooks"
        )
    if "prompt" in provided and hook_type != "pre_agent":
        return 'Response field "prompt" is only valid for pre_agent hooks'
    if "hide_message" in provided and hook_type != "pre_agent":
        return 'Response field "hideMessage" is only valid for pre_agent hooks'
    if response.hide_message and response.decision != "deny":
        return 'Response field "hideMessage" requires decision="deny"'
    return None


def _non_empty(value: str | None) -> str | None:
    return value if value else None


async def _invoke_hook[DecisionT](
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    *,
    hook_input: ClientHookInputParams,
    on_response: Callable[
        [ClientHookInvokeResponse],
        tuple[DecisionT, _HookNotice | None, ClientHookOutcome],
    ],
    on_failure: Callable[[str], tuple[DecisionT, _HookNotice | None]],
    tool_call_id: str | None = None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> DecisionT:
    params = ClientHookInvokeParams(
        hook_id=spec.id,
        hook_type=spec.hook_type,
        session_id=context.session_id,
        turn_id=context.turn_id,
        parent_session_id=context.parent_session_id,
        cwd=str(context.cwd),
        agent_name=context.agent_name,
        input=hook_input,
    )
    failure: str | None = None
    failure_outcome: ClientHookOutcome = "error"
    response: ClientHookInvokeResponse | None = None
    try:
        response = await asyncio.wait_for(
            runner.invoke_hook(params), timeout=spec.timeout_s
        )
    except TimeoutError:
        failure = f"Client hook {spec.name!r} timed out after {spec.timeout_s:g}s"
        failure_outcome = "timeout"
    except ClientHookMalformedResponseError as error:
        failure = _format_failure(error)
        failure_outcome = "malformed"
    except Exception as error:
        failure = _format_failure(error)
        failure_outcome = "error"
    else:
        failure = _validate_response_for_point(spec.hook_type, response)
        if failure is not None:
            failure_outcome = "malformed"

    if failure is not None or response is None:
        decision, notice = on_failure(failure or "Client hook failed")
        outcome: ClientHookOutcome = failure_outcome
    else:
        decision, notice, outcome = on_response(response)
    if on_outcome is not None:
        on_outcome(spec.hook_type, outcome, "block" if spec.strict else "allow")
    if notice is not None and context.emit_notice is not None:
        await context.emit_notice(
            HookNoticeEvent(
                kind="hook_completed",
                scope=spec.hook_type,
                turn_id=context.turn_id,
                tool_call_id=tool_call_id,
                hook_name=spec.name,
                status=notice.status,
                content=notice.content,
            )
        )
    return decision


def tool_call_params_from_payload(entry: Mapping[str, Any]) -> HookToolCallParams:
    tool_input = entry.get("tool_input")
    raw = entry.get("tool_input_raw")
    return HookToolCallParams(
        tool_name=str(entry["tool_name"]),
        tool_call_id=str(entry["tool_call_id"]),
        tool_input=cast(dict[str, JsonValue], tool_input)
        if isinstance(tool_input, dict)
        else None,
        tool_input_raw=str(raw) if raw is not None else None,
    )


# --- Runtime-agnostic decision runners ---------------------------------------


async def run_client_pre_tool_hook(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    *,
    qualified_name: str,
    call_id: str,
    arguments: Mapping[str, Any],
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> PreToolDecision:
    orig = dict(arguments)
    display = qualified_name.rsplit(".", 1)[-1]

    def on_failure(reason: str) -> tuple[PreToolDecision, _HookNotice]:
        if spec.strict:
            return (
                PreToolDecision(kind="skip", reason=reason or _STRICT_PRE_TOOL_FAIL),
                _HookNotice(f"Denied tool {display!r} (strict)", "error"),
            )
        return (
            PreToolDecision(kind="continue", effective_arguments=dict(orig)),
            _HookNotice(reason or "hook failed", "warning"),
        )

    def on_response(
        resp: ClientHookInvokeResponse,
    ) -> tuple[PreToolDecision, _HookNotice | None, ClientHookOutcome]:
        msg = _non_empty(resp.system_message)
        if resp.decision == "deny":
            return (
                PreToolDecision(
                    kind="skip",
                    reason=_non_empty(resp.reason) or _DEFAULT_PRE_TOOL_DENY,
                ),
                _HookNotice(msg or f"Denied tool {display!r}", "error"),
                "deny",
            )
        if resp.tool_input is not None:
            return (
                PreToolDecision(
                    kind="continue",
                    effective_arguments=runtime_tool_input(
                        qualified_name, resp.tool_input
                    ),
                ),
                _HookNotice(msg or f"Rewrote tool_input for {display!r}", "warning"),
                "rewrite",
            )
        return (
            PreToolDecision(kind="continue", effective_arguments=dict(orig)),
            _HookNotice(msg, "ok") if msg else None,
            "allow",
        )

    return await _invoke_hook(
        spec,
        runner,
        context,
        tool_call_id=call_id,
        hook_input=PreToolHookInputParams(
            tool_name=qualified_name,
            tool_call_id=call_id,
            tool_input=cast(
                dict[str, JsonValue], author_tool_input(qualified_name, orig)
            ),
        ),
        on_response=on_response,
        on_failure=on_failure,
        on_outcome=on_outcome,
    )


async def run_client_post_tool_hook(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    tool_input: PostToolInput,
    *,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> PostToolDecision:
    def on_failure(reason: str) -> tuple[PostToolDecision, _HookNotice]:
        if spec.strict:
            return (
                PostToolDecision(kind="clear"),
                _HookNotice("Cleared tool result (strict)", "error"),
            )
        return (
            PostToolDecision(kind="passthrough"),
            _HookNotice(reason or "hook failed", "warning"),
        )

    def on_response(
        resp: ClientHookInvokeResponse,
    ) -> tuple[PostToolDecision, _HookNotice | None, ClientHookOutcome]:
        extra = _non_empty(resp.additional_context)
        msg = _non_empty(resp.system_message)
        if resp.decision == "deny":
            reason = _non_empty(resp.reason) or _DEFAULT_POST_TOOL_DENY
            chars = len(reason) + (len(extra) if extra else 0)
            return (
                PostToolDecision(
                    kind="replace", reason=reason, additional_context=extra
                ),
                _HookNotice(msg or f"Replaced tool result ({chars} chars)", "warning"),
                "deny",
            )
        if extra:
            return (
                PostToolDecision(kind="append", additional_context=extra),
                _HookNotice(
                    msg or f"Appended {len(extra)} chars to tool result", "warning"
                ),
                "rewrite",
            )
        return (
            PostToolDecision(kind="passthrough"),
            _HookNotice(msg, "ok") if msg else None,
            "allow",
        )

    return await _invoke_hook(
        spec,
        runner,
        context,
        tool_call_id=tool_input.call_id,
        hook_input=PostToolHookInputParams(
            tool_name=tool_input.qualified_name,
            tool_call_id=tool_input.call_id,
            tool_input=cast(
                dict[str, JsonValue],
                author_tool_input(tool_input.qualified_name, tool_input.arguments),
            ),
            tool_status="failure" if tool_input.is_failure else "success",
            tool_output=None
            if tool_input.is_failure
            else cast(JsonValue, tool_input.structured_content),
            tool_output_text=(
                tool_input.error_message or ""
                if tool_input.is_failure
                else tool_input.output_text
            ),
            tool_error=tool_input.error_message if tool_input.is_failure else None,
            duration_ms=tool_input.duration_ms,
        ),
        on_response=on_response,
        on_failure=on_failure,
        on_outcome=on_outcome,
    )


async def run_client_pre_agent_hook(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    *,
    input_kind: str,
    has_typed_text: bool,
    typed_text: str,
    context_text: str = "",
    can_hide_message: bool = False,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> ClientPreAgentDecision:
    rewrites_prompt = input_kind == "user"

    def on_failure(reason: str) -> tuple[ClientPreAgentDecision, _HookNotice]:
        if spec.strict:
            return (
                ClientPreAgentDecision(kind="skip", reason=_STRICT_PRE_AGENT_FAIL),
                _HookNotice(f"Blocked the message (strict): {reason}", "error"),
            )
        return (ClientPreAgentDecision(kind="continue"), _HookNotice(reason, "warning"))

    def on_response(
        resp: ClientHookInvokeResponse,
    ) -> tuple[ClientPreAgentDecision, _HookNotice | None, ClientHookOutcome]:
        msg = _non_empty(resp.system_message)
        if resp.decision == "deny":
            reason = _non_empty(resp.reason)
            if can_hide_message and rewrites_prompt and resp.hide_message:
                return (
                    ClientPreAgentDecision(
                        kind="skip",
                        reason=reason or _DEFAULT_PRE_AGENT_DENY,
                        hide_message=True,
                    ),
                    None,
                    "deny",
                )
            default_notice = (
                f"Blocked the message: {reason}" if reason else "Blocked the message"
            )
            return (
                ClientPreAgentDecision(
                    kind="skip", reason=reason or _DEFAULT_PRE_AGENT_DENY
                ),
                _HookNotice(msg or default_notice, "error"),
                "deny",
            )
        changes: list[str] = []
        rewritten: str | None = None
        if resp.prompt is not None and rewrites_prompt:
            changed = (
                (resp.prompt != typed_text) if has_typed_text else bool(resp.prompt)
            )
            if changed:
                rewritten = resp.prompt
                changes.append(
                    f"Rewrote your message to: {preview(resp.prompt)}"
                    if resp.prompt
                    else "Removed the text of your message"
                )
        extra = _non_empty(resp.additional_context)
        if extra:
            label = "added context" if changes else "Added context for the model"
            changes.append(f"{label}: {preview(extra)}")
        decision = ClientPreAgentDecision(
            kind="continue", rewritten_prompt=rewritten, additional_context=extra
        )
        if changes:
            return (
                decision,
                _HookNotice(msg or "; ".join(changes), "warning"),
                "rewrite",
            )
        return decision, _HookNotice(msg, "ok") if msg else None, "allow"

    hook_input = (
        PreAgentHookInputParams(input_kind=input_kind, prompt="", context=context_text)
        if input_kind == "context"
        else PreAgentHookInputParams(input_kind=input_kind, prompt=typed_text)
    )
    return await _invoke_hook(
        spec,
        runner,
        context,
        hook_input=hook_input,
        on_response=on_response,
        on_failure=on_failure,
        on_outcome=on_outcome,
    )


async def run_client_pre_llm_hook(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    *,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> PreLlmDecision:
    def on_failure(reason: str) -> tuple[PreLlmDecision, _HookNotice]:
        if spec.strict:
            return (
                PreLlmDecision(kind="skip", reason=f"{_STRICT_PRE_LLM_FAIL} {reason}"),
                _HookNotice(f"Stopped the turn (strict): {reason}", "error"),
            )
        return PreLlmDecision(kind="continue"), _HookNotice(reason, "warning")

    def on_response(
        resp: ClientHookInvokeResponse,
    ) -> tuple[PreLlmDecision, _HookNotice | None, ClientHookOutcome]:
        msg = _non_empty(resp.system_message)
        if resp.decision == "deny":
            text = _non_empty(resp.reason) or _DEFAULT_PRE_LLM_DENY
            return (
                PreLlmDecision(kind="skip", reason=text),
                _HookNotice(msg or f"Stopped the turn: {text}", "error"),
                "deny",
            )
        return (
            PreLlmDecision(kind="continue"),
            _HookNotice(msg, "ok") if msg else None,
            "allow",
        )

    return await _invoke_hook(
        spec,
        runner,
        context,
        hook_input=PreLlmHookInputParams(model=context.active_model),
        on_response=on_response,
        on_failure=on_failure,
        on_outcome=on_outcome,
    )


async def run_client_post_llm_hook(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    *,
    response_text: str,
    tool_calls: Sequence[HookToolCallParams],
    finish_reason: str | None,
    usage: Mapping[str, Any] | None,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> PostLlmDecision:
    def on_failure(reason: str) -> tuple[PostLlmDecision, _HookNotice]:
        if spec.strict:
            return (
                PostLlmDecision(
                    kind="reject", reason=f"{_STRICT_POST_LLM_FAIL} {reason}"
                ),
                _HookNotice(f"Rejected the response (strict): {reason}", "error"),
            )
        return PostLlmDecision(kind="accept"), _HookNotice(reason, "warning")

    def on_response(
        resp: ClientHookInvokeResponse,
    ) -> tuple[PostLlmDecision, _HookNotice | None, ClientHookOutcome]:
        msg = _non_empty(resp.system_message)
        if resp.decision == "deny":
            return (
                PostLlmDecision(
                    kind="retry",
                    feedback=_non_empty(resp.reason) or _DEFAULT_POST_LLM_DENY,
                ),
                _HookNotice(msg or "Asked the model to try again", "warning"),
                "deny",
            )
        return (
            PostLlmDecision(kind="accept"),
            _HookNotice(msg, "ok") if msg else None,
            "allow",
        )

    return await _invoke_hook(
        spec,
        runner,
        context,
        hook_input=PostLlmHookInputParams(
            response_text=response_text,
            tool_calls=list(tool_calls),
            finish_reason=finish_reason,
            usage=cast(dict[str, JsonValue], dict(usage))
            if usage is not None
            else None,
        ),
        on_response=on_response,
        on_failure=on_failure,
        on_outcome=on_outcome,
    )


async def run_client_post_agent_hook(
    spec: ClientHookSpec,
    runner: ClientHookRunner,
    context: HookRunContext,
    *,
    response_text: str,
    on_outcome: ClientHookOutcomeRecorder | None = None,
) -> PostAgentDecision:
    def on_response(
        resp: ClientHookInvokeResponse,
    ) -> tuple[PostAgentDecision, _HookNotice | None, ClientHookOutcome]:
        msg = _non_empty(resp.system_message)
        if resp.decision == "deny":
            return (
                PostAgentDecision(
                    kind="retry",
                    feedback=_non_empty(resp.reason) or _DEFAULT_POST_AGENT_DENY,
                ),
                _HookNotice(msg or "Requested turn revision", "warning"),
                "deny",
            )
        return (
            PostAgentDecision(kind="accept"),
            _HookNotice(msg, "ok") if msg else None,
            "allow",
        )

    return await _invoke_hook(
        spec,
        runner,
        context,
        hook_input=PostAgentHookInputParams(response_text=response_text),
        on_response=on_response,
        on_failure=lambda reason: (
            PostAgentDecision(kind="accept"),
            _HookNotice(reason, "warning"),
        ),
        on_outcome=on_outcome,
    )
