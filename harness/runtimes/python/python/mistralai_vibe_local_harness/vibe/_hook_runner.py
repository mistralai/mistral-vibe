"""Runtime-agnostic foreign-command hook runner and shared block helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Literal, cast

from mistralai_vibe_local_harness.vibe._hook_matcher import model_called_tool_name
from mistralai_vibe_local_harness.vibe._hook_process import (
    DEFAULT_HOOK_TIMEOUT_S,
    SESSION_HOOK_PROCESS,
    HookProcess,
    HookProcessResolver,
    execution_reason,
    resolve_process,
    run_hook_command,
)
from mistralai_vibe_local_harness.vibe._local_actions import (
    HookNoticeData,
    HookNoticeEmitter,
)
from mistralai_vibe_local_harness.vibe._runtime_config import this_process_environment

type HookPoint = Literal[
    "pre_tool_call",
    "post_tool_call",
    "pre_agent_turn",
    "pre_llm_call",
    "post_llm_call",
    "post_agent_turn",
]
type JsonObject = dict[str, Any]

# Content-block ``_meta`` keys shared by both runtimes.
HOOK_CONTEXT_META_KEY = "vibe.hookContext"
HOOK_ORIGINAL_TEXT_META_KEY = "vibe.hookOriginalText"
INJECTED_META_KEY = "vibe.injected"
OMIT_FROM_CUT_META_KEY = "core.omitFromCut"

_HOOK_EVENT_NAME = "pre_tool"
_POST_TOOL_EVENT_NAME = "post_tool"
_POST_AGENT_EVENT_NAME = "post_agent"
_PRE_AGENT_EVENT_NAME = "pre_agent"
_PRE_LLM_EVENT_NAME = "pre_llm"
_POST_LLM_EVENT_NAME = "post_llm"

_DEFAULT_DENY_REASON = "Blocked by a pre_tool hook."
_PRE_AGENT_DENY_REASON = "Blocked by a pre_agent hook."
_PRE_AGENT_STRICT_FAILURE_REASON = (
    "A strict pre_agent hook failed and blocked the message."
)
_STRICT_FAILURE_REASON = "A strict pre_tool hook failed and denied the call."
_POST_TOOL_DENY_REASON = "The tool result was blocked by a post_tool hook."
_POST_AGENT_DENY_REASON = "A post_agent hook asked the agent to revise its response."
_POST_LLM_DENY_REASON = "A post_llm hook asked the model to try again."
_POST_LLM_STRICT_FAILURE_REASON = (
    "A strict post_llm hook failed and rejected the response."
)
_PRE_LLM_STRICT_FAILURE_REASON = "A strict pre_llm hook failed and stopped the turn."

_PREVIEW_CHARS = 80
_DESCRIBED_IMAGE_PREFIX = "<image alias="
_DESCRIBED_IMAGE_SUFFIX = "</image>"

__all__ = [
    "HOOK_CONTEXT_META_KEY",
    "HOOK_ORIGINAL_TEXT_META_KEY",
    "INJECTED_META_KEY",
    "OMIT_FROM_CUT_META_KEY",
    "HookNoticeEvent",
    "HookPoint",
    "HookRunContext",
    "HookSpec",
    "JsonObject",
    "PostAgentDecision",
    "PostLlmDecision",
    "PostToolDecision",
    "PostToolInput",
    "PreAgentDecision",
    "PreLlmDecision",
    "PreToolDecision",
    "author_tool_input",
    "is_described_image",
    "preview",
    "run_post_agent_hook",
    "run_post_llm_hook",
    "run_post_tool_hook",
    "run_pre_agent_hook",
    "run_pre_llm_hook",
    "run_pre_tool_hook",
    "runtime_tool_input",
    "tool_call_payload",
    "tool_result_text",
    "typed_text_index",
    "with_prompt",
    "wrap_notice_emitter",
]


@dataclass(frozen=True, slots=True)
class HookNoticeEvent:
    """Runtime-agnostic completion notice emitted by a hook."""

    kind: str
    scope: str
    turn_id: str | None
    tool_call_id: str | None
    hook_name: str
    status: str
    content: str


@dataclass(frozen=True, slots=True)
class HookRunContext:
    """Runtime-agnostic session/turn context passed to hook runners."""

    session_id: str
    turn_id: str | None
    cwd: Path
    agent_name: str | None = None
    is_main: bool = True
    session_root: Path | None = None
    parent_session_id: str | None = None
    active_model: str | None = None
    command_environment: str | None = None
    shell: str | None = None
    shell_env: Mapping[str, str] = field(default_factory=dict[str, str])
    # The environment a hook starts from, read at each run.
    base_env: Callable[[], Mapping[str, str]] = this_process_environment
    emit_notice: Callable[[HookNoticeEvent], Awaitable[None]] | None = None


@dataclass(frozen=True, slots=True)
class HookSpec:
    """Runtime-agnostic compiled specification of a single foreign hook."""

    id: str
    point: HookPoint
    order: int
    name: str
    command: str
    match: str | None = None
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S
    strict: bool = False
    process: HookProcess | HookProcessResolver = SESSION_HOOK_PROCESS


@dataclass(frozen=True, slots=True)
class _HookNotice:
    content: str
    status: str


@dataclass(frozen=True, slots=True)
class PreToolDecision:
    kind: Literal["continue", "skip"]
    effective_arguments: JsonObject = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PostToolInput:
    """Runtime-agnostic post-tool hook input."""

    qualified_name: str
    call_id: str
    arguments: Mapping[str, Any]
    is_failure: bool
    structured_content: Any
    output_text: str
    error_message: str | None = None
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class PostToolDecision:
    kind: Literal["passthrough", "clear", "replace", "append"]
    reason: str = ""
    additional_context: str | None = None


@dataclass(frozen=True, slots=True)
class PreAgentDecision:
    kind: Literal["continue", "skip"]
    rewritten_prompt: str | None = None
    additional_context: str | None = None
    reason: str = ""
    # A skip that also hides the user's message (``hide_message``).
    hide_message: bool = False


@dataclass(frozen=True, slots=True)
class PreLlmDecision:
    kind: Literal["continue", "skip"]
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PostLlmDecision:
    kind: Literal["accept", "retry", "reject"]
    feedback: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PostAgentDecision:
    kind: Literal["accept", "retry"]
    feedback: str = ""


# --- shared content-block & notice helpers -----------------------------------


def wrap_notice_emitter(
    emit: HookNoticeEmitter | None,
) -> Callable[[HookNoticeEvent], Awaitable[None]] | None:
    if emit is None:
        return None

    async def _emit(event: HookNoticeEvent) -> None:
        await emit(
            HookNoticeData(
                kind=event.kind,
                scope=event.scope,
                turn_id=event.turn_id,
                tool_call_id=event.tool_call_id,
                hook_name=event.hook_name,
                status=event.status,
                content=event.content,
            )
        )

    return _emit


def tool_result_text(result: Any, text_block_type: type[Any]) -> str:
    text = "".join(
        block.text for block in result.content if isinstance(block, text_block_type)
    )
    if text:
        return text
    structured = result.structured_content
    if isinstance(structured, dict):
        return "\n".join(f"{key}: {value}" for key, value in structured.items())
    return "" if structured is None else str(structured)


def typed_text_index(
    user_content: Sequence[Any], text_block_type: type[Any]
) -> int | None:
    return next(
        (
            index
            for index, block in enumerate(user_content)
            if isinstance(block, text_block_type)
            and not (block.meta or {}).get(HOOK_CONTEXT_META_KEY)
            and not is_described_image(block.text)
        ),
        None,
    )


def with_prompt[BlockT](
    user_content: list[BlockT],
    prompt: str,
    *,
    text_block_type: type[Any],
    make_rewritten: Callable[[str, str], BlockT],
) -> list[BlockT]:
    idx = typed_text_index(user_content, text_block_type)
    if idx is None:
        return [make_rewritten(prompt, ""), *user_content] if prompt else user_content
    block: Any = user_content[idx]
    if block.text == prompt:
        return user_content
    meta = dict(block.meta or {})
    meta.setdefault(HOOK_ORIGINAL_TEXT_META_KEY, block.text)
    rewritten: BlockT = block.model_copy(update={"text": prompt, "meta": meta})
    return [*user_content[:idx], rewritten, *user_content[idx + 1 :]]


# --- payload & argument helpers ----------------------------------------------


async def _emit_completed(
    context: HookRunContext,
    *,
    name: str,
    scope: str,
    tool_call_id: str | None,
    notice: _HookNotice | None,
) -> None:
    if notice is None or context.emit_notice is None:
        return
    await context.emit_notice(
        HookNoticeEvent(
            kind="hook_completed",
            scope=scope,
            turn_id=context.turn_id,
            tool_call_id=tool_call_id,
            hook_name=name,
            status=notice.status,
            content=notice.content,
        )
    )


def _renamed(arguments: JsonObject, source: str, target: str) -> JsonObject:
    if source not in arguments:
        return arguments
    return {
        target: arguments[source],
        **{key: value for key, value in arguments.items() if key != source},
    }


_AUTHOR_ARGUMENTS: Mapping[str, Callable[[JsonObject], JsonObject]] = {
    "file_system.read_file": lambda arguments: _renamed(arguments, "path", "file_path"),
    "file_system.write_file": lambda arguments: _renamed(
        arguments, "path", "file_path"
    ),
    "file_system.bash": lambda arguments: _renamed(
        arguments, "timeout_seconds", "timeout"
    ),
}


def _read_file_runtime_arguments(arguments: JsonObject) -> JsonObject | None:
    if "file_path" not in arguments or "path" in arguments:
        return None
    return _renamed(arguments, "file_path", "path")


def _write_file_runtime_arguments(arguments: JsonObject) -> JsonObject | None:
    if "file_path" not in arguments or "path" in arguments:
        return None
    return _renamed(arguments, "file_path", "path")


def _bash_runtime_arguments(arguments: JsonObject) -> JsonObject | None:
    if "timeout" not in arguments or "timeout_seconds" in arguments:
        return None
    return _renamed(arguments, "timeout", "timeout_seconds")


_RUNTIME_ARGUMENTS: Mapping[str, Callable[[JsonObject], JsonObject | None]] = {
    "file_system.read_file": _read_file_runtime_arguments,
    "file_system.write_file": _write_file_runtime_arguments,
    "file_system.bash": _bash_runtime_arguments,
}


def author_tool_input(qualified_name: str, arguments: Mapping[str, Any]) -> JsonObject:
    translate = _AUTHOR_ARGUMENTS.get(qualified_name)
    copied = dict(arguments)
    return translate(copied) if translate is not None else copied


def runtime_tool_input(qualified_name: str, rewritten: Mapping[str, Any]) -> JsonObject:
    translate = _RUNTIME_ARGUMENTS.get(qualified_name)
    copied = dict(rewritten)
    if translate is None:
        return copied
    return translate(copied) or copied


def tool_call_payload(
    name: str,
    call_id: str,
    arguments: Mapping[str, Any] | None,
    raw_arguments: str | None = None,
) -> dict[str, Any]:
    tool_name = model_called_tool_name(name)
    entry: dict[str, Any] = {"tool_name": tool_name, "tool_call_id": call_id}
    if arguments is not None:
        entry["tool_input"] = author_tool_input(tool_name, arguments)
    else:
        entry["tool_input"] = None
        entry["tool_input_raw"] = raw_arguments
    return entry


def is_described_image(text: str) -> bool:
    return text.startswith(_DESCRIBED_IMAGE_PREFIX) and text.endswith(
        _DESCRIBED_IMAGE_SUFFIX
    )


def preview(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) > _PREVIEW_CHARS:
        flat = flat[: _PREVIEW_CHARS - 1].rstrip() + "…"
    return f'"{flat}"'


def _base_payload(context: HookRunContext) -> dict[str, Any]:
    return {
        "session_id": context.session_id,
        "transcript_path": str(context.session_root) if context.session_root else "",
        "cwd": str(context.cwd),
        "parent_session_id": context.parent_session_id,
    }


def _turn_payload(context: HookRunContext, event: str) -> dict[str, Any]:
    return {
        **_base_payload(context),
        "hook_event_name": event,
        "agent_name": context.agent_name,
        "turn_id": context.turn_id,
    }


def _system_message(parsed: dict[str, Any]) -> str | None:
    message = parsed.get("system_message")
    if isinstance(message, str) and message:
        return message
    return None


def _additional_context(parsed: dict[str, Any]) -> str | None:
    hook_output = parsed.get("hook_specific_output")
    if isinstance(hook_output, dict):
        extra = hook_output.get("additional_context")
        if isinstance(extra, str) and extra:
            return extra
    return None


def _parsed_stdout(stdout: str) -> dict[str, Any] | str | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        return f"stdout did not match the hook response schema: {error}"
    if not isinstance(parsed, dict):
        return "stdout did not match the hook response schema: not an object"
    return cast(dict[str, Any], parsed)


async def _run_spec_command(
    spec: HookSpec,
    context: HookRunContext,
    payload: Mapping[str, Any],
    *,
    resolver_context: Any | None = None,
) -> str:
    stdin = json.dumps(dict(payload)).encode("utf-8")
    hook_process = resolve_process(
        spec.process, context if resolver_context is None else resolver_context
    )
    return await run_hook_command(
        spec.command,
        default_cwd=context.cwd,
        timeout_s=spec.timeout_s,
        stdin=stdin,
        hook_process=hook_process,
        command_environment=context.command_environment,
        shell=context.shell,
        shell_env=context.shell_env,
        base_env=context.base_env,
    )


async def _execute_hook[DecisionT](
    spec: HookSpec,
    context: HookRunContext,
    *,
    scope: str,
    payload: Mapping[str, Any],
    on_stdout: Callable[[str], tuple[DecisionT, _HookNotice | None]],
    on_failure: Callable[[str], tuple[DecisionT, _HookNotice | None]],
    tool_call_id: str | None = None,
    resolver_context: Any | None = None,
) -> DecisionT:
    try:
        stdout = await _run_spec_command(
            spec, context, payload, resolver_context=resolver_context
        )
    except Exception as error:
        decision, notice = on_failure(execution_reason(error))
    else:
        decision, notice = on_stdout(stdout)
    await _emit_completed(
        context, name=spec.name, scope=scope, tool_call_id=tool_call_id, notice=notice
    )
    return decision


# --- pre_tool ----------------------------------------------------------------


def _pre_tool_fail(
    strict: bool,
    original_arguments: JsonObject,
    *,
    tool_name: str,
    failure_reason: str | None = None,
) -> tuple[PreToolDecision, _HookNotice]:
    if strict:
        return (
            PreToolDecision(
                kind="skip", reason=failure_reason or _STRICT_FAILURE_REASON
            ),
            _HookNotice(f"Denied tool {tool_name!r} (strict)", "error"),
        )
    return (
        PreToolDecision(kind="continue", effective_arguments=dict(original_arguments)),
        _HookNotice(failure_reason or "hook failed", "warning"),
    )


def _interpret_pre_tool(
    stdout: str,
    original_arguments: JsonObject,
    *,
    strict: bool,
    qualified_name: str,
    display_name: str,
) -> tuple[PreToolDecision, _HookNotice | None]:
    parsed = _parsed_stdout(stdout)
    if parsed is None:
        return (
            PreToolDecision(
                kind="continue", effective_arguments=dict(original_arguments)
            ),
            None,
        )
    if isinstance(parsed, str):
        return _pre_tool_fail(
            strict, original_arguments, tool_name=display_name, failure_reason=parsed
        )
    if parsed.get("decision") == "deny":
        reason = parsed.get("reason")
        return (
            PreToolDecision(
                kind="skip", reason=str(reason) if reason else _DEFAULT_DENY_REASON
            ),
            _HookNotice(f"Denied tool {display_name!r}", "error"),
        )
    system_message = _system_message(parsed)
    hook_output = parsed.get("hook_specific_output")
    if isinstance(hook_output, dict):
        rewritten = hook_output.get("tool_input")
        if isinstance(rewritten, dict):
            return (
                PreToolDecision(
                    kind="continue",
                    effective_arguments=runtime_tool_input(qualified_name, rewritten),
                ),
                _HookNotice(
                    system_message or f"Rewrote tool_input for {display_name!r}",
                    "warning",
                ),
            )
    if system_message:
        return (
            PreToolDecision(
                kind="continue", effective_arguments=dict(original_arguments)
            ),
            _HookNotice(system_message, "ok"),
        )
    return (
        PreToolDecision(kind="continue", effective_arguments=dict(original_arguments)),
        None,
    )


async def run_pre_tool_hook(
    spec: HookSpec,
    context: HookRunContext,
    *,
    qualified_name: str,
    call_id: str,
    arguments: Mapping[str, Any],
    resolver_context: Any | None = None,
) -> PreToolDecision:
    original_arguments = dict(arguments)
    display_name = qualified_name.rsplit(".", 1)[-1]
    return await _execute_hook(
        spec,
        context,
        scope="pre_tool",
        tool_call_id=call_id,
        resolver_context=resolver_context,
        payload={
            **_base_payload(context),
            "hook_event_name": _HOOK_EVENT_NAME,
            "tool_name": qualified_name,
            "tool_call_id": call_id,
            "tool_input": author_tool_input(qualified_name, original_arguments),
        },
        on_stdout=lambda stdout: _interpret_pre_tool(
            stdout,
            original_arguments,
            strict=spec.strict,
            qualified_name=qualified_name,
            display_name=display_name,
        ),
        on_failure=lambda reason: _pre_tool_fail(
            spec.strict,
            original_arguments,
            tool_name=display_name,
            failure_reason=reason,
        ),
    )


# --- post_tool ---------------------------------------------------------------


def _post_tool_fail(
    strict: bool, *, failure_reason: str | None = None
) -> tuple[PostToolDecision, _HookNotice]:
    if strict:
        return (
            PostToolDecision(kind="clear"),
            _HookNotice("Cleared tool result (strict)", "error"),
        )
    return (
        PostToolDecision(kind="passthrough"),
        _HookNotice(failure_reason or "hook failed", "warning"),
    )


def _interpret_post_tool(
    stdout: str, *, strict: bool
) -> tuple[PostToolDecision, _HookNotice | None]:
    parsed = _parsed_stdout(stdout)
    if parsed is None:
        return PostToolDecision(kind="passthrough"), None
    if isinstance(parsed, str):
        return _post_tool_fail(strict, failure_reason=parsed)
    extra = _additional_context(parsed)
    system_message = _system_message(parsed)
    if parsed.get("decision") == "deny":
        reason = parsed.get("reason")
        reason_text = str(reason) if reason else _POST_TOOL_DENY_REASON
        replaced_chars = len(reason_text) + (len(extra) if extra else 0)
        return (
            PostToolDecision(
                kind="replace", reason=reason_text, additional_context=extra
            ),
            _HookNotice(
                system_message or f"Replaced tool result ({replaced_chars} chars)",
                "warning",
            ),
        )
    if extra:
        return (
            PostToolDecision(kind="append", additional_context=extra),
            _HookNotice(
                system_message or f"Appended {len(extra)} chars to tool result",
                "warning",
            ),
        )
    if system_message:
        return PostToolDecision(kind="passthrough"), _HookNotice(system_message, "ok")
    return PostToolDecision(kind="passthrough"), None


async def run_post_tool_hook(
    spec: HookSpec,
    context: HookRunContext,
    tool_input: PostToolInput,
    *,
    resolver_context: Any | None = None,
) -> PostToolDecision:
    return await _execute_hook(
        spec,
        context,
        scope="post_tool",
        tool_call_id=tool_input.call_id,
        resolver_context=resolver_context,
        payload={
            **_base_payload(context),
            "hook_event_name": _POST_TOOL_EVENT_NAME,
            "tool_name": tool_input.qualified_name,
            "tool_call_id": tool_input.call_id,
            "tool_input": author_tool_input(
                tool_input.qualified_name, tool_input.arguments
            ),
            "tool_status": "failure" if tool_input.is_failure else "success",
            "tool_output": None
            if tool_input.is_failure
            else tool_input.structured_content,
            "tool_output_text": (
                tool_input.error_message
                if tool_input.is_failure
                else tool_input.output_text
            ),
            "tool_error": tool_input.error_message if tool_input.is_failure else None,
            "duration_ms": tool_input.duration_ms,
        },
        on_stdout=lambda stdout: _interpret_post_tool(stdout, strict=spec.strict),
        on_failure=lambda reason: _post_tool_fail(spec.strict, failure_reason=reason),
    )


# --- pre_agent ---------------------------------------------------------------


def _pre_agent_fail(
    strict: bool, *, failure_reason: str
) -> tuple[PreAgentDecision, _HookNotice]:
    if strict:
        return (
            PreAgentDecision(kind="skip", reason=_PRE_AGENT_STRICT_FAILURE_REASON),
            _HookNotice(f"Blocked the message (strict): {failure_reason}", "error"),
        )
    return PreAgentDecision(kind="continue"), _HookNotice(failure_reason, "warning")


def _interpret_pre_agent(  # noqa: PLR0911 - one early return per stdout shape
    stdout: str,
    *,
    strict: bool,
    rewrites_prompt: bool,
    has_typed_text: bool,
    typed_text: str,
    can_hide_message: bool = False,
) -> tuple[PreAgentDecision, _HookNotice | None]:
    """Map exit-0 stdout to a decision + notice. Empty stdout lets the message through.

    A turn that context started has no prompt, so a ``prompt`` rewrite and
    ``hide_message`` are ignored there; a deny or added context still applies.
    Only a runtime whose public history drops a hidden message (the local one)
    passes ``can_hide_message``; elsewhere ``hide_message`` is a plain deny.
    """
    parsed = _parsed_stdout(stdout)
    if parsed is None:
        return PreAgentDecision(kind="continue"), None
    if isinstance(parsed, str):
        return _pre_agent_fail(strict, failure_reason=parsed)
    system_message = _system_message(parsed)
    hook_output = parsed.get("hook_specific_output")
    if parsed.get("decision") == "deny":
        reason = parsed.get("reason")
        reason_text = str(reason) if reason else None
        if (
            can_hide_message
            and rewrites_prompt
            and isinstance(hook_output, dict)
            and hook_output.get("hide_message") is True
        ):
            # A hidden message leaves no line, not even a ``system_message``: the
            # skipped Turn's reason still records why.
            return PreAgentDecision(
                kind="skip",
                reason=reason_text or _PRE_AGENT_DENY_REASON,
                hide_message=True,
            ), None
        return (
            PreAgentDecision(kind="skip", reason=reason_text or _PRE_AGENT_DENY_REASON),
            _HookNotice(
                system_message
                or (
                    f"Blocked the message: {reason_text}"
                    if reason_text
                    else "Blocked the message"
                ),
                "error",
            ),
        )
    changes: list[str] = []
    rewritten_prompt: str | None = None
    prompt = hook_output.get("prompt") if isinstance(hook_output, dict) else None
    if isinstance(prompt, str) and rewrites_prompt:
        changed = (prompt != typed_text) if has_typed_text else bool(prompt)
        if changed:
            rewritten_prompt = prompt
            changes.append(
                f"Rewrote your message to: {preview(prompt)}"
                if prompt
                else "Removed the text of your message"
            )
    extra = _additional_context(parsed)
    if extra:
        label = "added context" if changes else "Added context for the model"
        changes.append(f"{label}: {preview(extra)}")
    decision = PreAgentDecision(
        kind="continue", rewritten_prompt=rewritten_prompt, additional_context=extra
    )
    if changes:
        return decision, _HookNotice(system_message or "; ".join(changes), "warning")
    if system_message:
        return decision, _HookNotice(system_message, "ok")
    return decision, None


async def run_pre_agent_hook(
    spec: HookSpec,
    context: HookRunContext,
    *,
    input_kind: str,
    has_typed_text: bool,
    typed_text: str,
    context_text: str = "",
    resolver_context: Any | None = None,
    can_hide_message: bool = False,
) -> PreAgentDecision:
    payload: dict[str, Any] = {
        **_turn_payload(context, _PRE_AGENT_EVENT_NAME),
        "input_kind": input_kind,
    }
    if input_kind == "context":
        payload["prompt"] = ""
        payload["context"] = context_text
    else:
        payload["prompt"] = typed_text
    return await _execute_hook(
        spec,
        context,
        scope="pre_agent",
        resolver_context=resolver_context,
        payload=payload,
        on_stdout=lambda stdout: _interpret_pre_agent(
            stdout,
            strict=spec.strict,
            rewrites_prompt=input_kind == "user",
            has_typed_text=has_typed_text,
            typed_text=typed_text,
            can_hide_message=can_hide_message,
        ),
        on_failure=lambda reason: _pre_agent_fail(spec.strict, failure_reason=reason),
    )


# --- pre_llm -----------------------------------------------------------------


def _interpret_pre_llm(
    stdout: str | None, failure: str | None, *, strict: bool
) -> tuple[PreLlmDecision, _HookNotice | None]:
    if failure is None and stdout is not None:
        parsed = _parsed_stdout(stdout)
        if parsed is None:
            return PreLlmDecision(kind="continue"), None
        if isinstance(parsed, str):
            failure = parsed
        else:
            system_message = _system_message(parsed)
            if parsed.get("decision") == "deny":
                reason = parsed.get("reason")
                text = str(reason) if reason else "Blocked by a pre_llm hook."
                return (
                    PreLlmDecision(kind="skip", reason=text),
                    _HookNotice(system_message or f"Stopped the turn: {text}", "error"),
                )
            if system_message:
                return PreLlmDecision(kind="continue"), _HookNotice(
                    system_message, "ok"
                )
            return PreLlmDecision(kind="continue"), None
    reason = failure or "hook failed"
    if strict:
        return (
            PreLlmDecision(
                kind="skip", reason=f"{_PRE_LLM_STRICT_FAILURE_REASON} {reason}"
            ),
            _HookNotice(f"Stopped the turn (strict): {reason}", "error"),
        )
    return PreLlmDecision(kind="continue"), _HookNotice(reason, "warning")


async def run_pre_llm_hook(
    spec: HookSpec, context: HookRunContext, *, resolver_context: Any | None = None
) -> PreLlmDecision:
    return await _execute_hook(
        spec,
        context,
        scope="pre_llm",
        resolver_context=resolver_context,
        payload={
            **_turn_payload(context, _PRE_LLM_EVENT_NAME),
            "model": context.active_model,
        },
        on_stdout=lambda stdout: _interpret_pre_llm(stdout, None, strict=spec.strict),
        on_failure=lambda reason: _interpret_pre_llm(None, reason, strict=spec.strict),
    )


# --- post_llm ----------------------------------------------------------------


def _interpret_post_llm(
    stdout: str | None, failure: str | None, *, strict: bool
) -> tuple[PostLlmDecision, _HookNotice | None]:
    if failure is None and stdout is not None:
        parsed = _parsed_stdout(stdout)
        if parsed is None:
            return PostLlmDecision(kind="accept"), None
        if isinstance(parsed, str):
            failure = parsed
        else:
            system_message = _system_message(parsed)
            if parsed.get("decision") == "deny":
                reason = parsed.get("reason")
                return (
                    PostLlmDecision(
                        kind="retry",
                        feedback=str(reason) if reason else _POST_LLM_DENY_REASON,
                    ),
                    _HookNotice(
                        system_message or "Asked the model to try again", "warning"
                    ),
                )
            if system_message:
                return PostLlmDecision(kind="accept"), _HookNotice(system_message, "ok")
            return PostLlmDecision(kind="accept"), None
    reason = failure or "hook failed"
    if strict:
        return (
            PostLlmDecision(
                kind="reject", reason=f"{_POST_LLM_STRICT_FAILURE_REASON} {reason}"
            ),
            _HookNotice(f"Rejected the response (strict): {reason}", "error"),
        )
    return PostLlmDecision(kind="accept"), _HookNotice(reason, "warning")


async def run_post_llm_hook(
    spec: HookSpec,
    context: HookRunContext,
    *,
    response_text: str,
    tool_calls: list[dict[str, Any]],
    finish_reason: str | None,
    usage: dict[str, Any] | None,
    resolver_context: Any | None = None,
) -> PostLlmDecision:
    return await _execute_hook(
        spec,
        context,
        scope="post_llm",
        resolver_context=resolver_context,
        payload={
            **_turn_payload(context, _POST_LLM_EVENT_NAME),
            "response_text": response_text,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "usage": usage,
        },
        on_stdout=lambda stdout: _interpret_post_llm(stdout, None, strict=spec.strict),
        on_failure=lambda reason: _interpret_post_llm(None, reason, strict=spec.strict),
    )


# --- post_agent --------------------------------------------------------------


def _interpret_post_agent(stdout: str) -> tuple[PostAgentDecision, _HookNotice | None]:
    parsed = _parsed_stdout(stdout)
    if parsed is None:
        return PostAgentDecision(kind="accept"), None
    if isinstance(parsed, str):
        return PostAgentDecision(kind="accept"), _HookNotice(parsed, "warning")
    system_message = _system_message(parsed)
    if parsed.get("decision") == "deny":
        reason = parsed.get("reason")
        return (
            PostAgentDecision(
                kind="retry",
                feedback=str(reason) if reason else _POST_AGENT_DENY_REASON,
            ),
            _HookNotice(system_message or "Requested turn revision", "warning"),
        )
    if system_message:
        return PostAgentDecision(kind="accept"), _HookNotice(system_message, "ok")
    return PostAgentDecision(kind="accept"), None


async def run_post_agent_hook(
    spec: HookSpec,
    context: HookRunContext,
    *,
    response_text: str,
    resolver_context: Any | None = None,
) -> PostAgentDecision:
    return await _execute_hook(
        spec,
        context,
        scope="post_agent",
        resolver_context=resolver_context,
        payload={
            **_turn_payload(context, _POST_AGENT_EVENT_NAME),
            "response_text": response_text,
        },
        on_stdout=_interpret_post_agent,
        on_failure=lambda reason: (
            PostAgentDecision(kind="accept"),
            _HookNotice(reason, "warning"),
        ),
    )
