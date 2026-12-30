"""Project the local runtime's history entries into Vibe's public entries.

Both the adapter and the Session API history projection build public history
from the runtime's raw entries, so the projection lives here, outside both.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, cast, get_args

from mistralai_vibe_local_harness.vibe._projection import effect_output_text
from vibe.app_server._approval_permissions import with_grant_scope
from vibe.app_server._effect_output_cap import capped_effect_entry
from vibe.app_server._loop_prompt import project_loop_message
from vibe.app_server._plugin_mention import plugin_hint_indices
from vibe.app_server._pr_auto_fix import (
    SET_PR_AUTO_FIX_APPROVAL_REASON,
    SET_PR_AUTO_FIX_TOOL_NAME,
)
from vibe.app_server._pr_auto_merge import (
    SET_PR_AUTO_MERGE_TOOL_NAME,
    set_pr_auto_merge_approval_reason,
)
from vibe.app_server._provided_tools import WEB_FETCH_TOOL_NAME
from vibe.app_server._session_message import project_session_message
from vibe.app_server._skill_invocation import (
    invoked_skill_payloads,
    selected_skill_display_names,
    skill_invocation_display_names,
    without_skill_invocation_display,
)
from vibe.app_server._tool_projection import project_effect_output_value
from vibe.app_server._unified_tool_observability import add_unified_tool_projection
from vibe.app_server._unified_tool_projection import (
    is_large_output_receipt,
    project_unified_history_entry,
    shell_approval_display,
    unified_tool_category,
)
from vibe.app_server.models import (
    AgentResultOutcome,
    ApprovalCallbackDetail,
    ApprovalDecisionType,
    CompletedEffectState,
    GenericEffectDetail,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    SkillEffectDetail,
    SkillEffectInput,
    TextContentBlock,
    UnreadableEntryNoticeDetail,
    validate_history_entry,
)
from vibe.core.tools.builtins.web_fetch import (
    parse_and_validate_url,
    suspicious_query_warning,
)
from vibe.observability.sentry import capture_cli_exception
from vibe.permissions import PermissionScope
from vibe.utils.tool_presentation import EffectCallDisplay, EffectResultDisplay

logger = logging.getLogger(__name__)

_AGENT_RESULT_OUTCOMES = frozenset(get_args(AgentResultOutcome.__value__))

_UNREADABLE_ENTRY_MESSAGE = "This entry could not be shown."

_REPORTED_UNREADABLE_KEPT = 1000
_REPORTED_UNREADABLE: set[tuple[str, str, str]] = set()


def project_raw_history_entry(
    raw_entry: Mapping[str, Any],
    display_roots: Sequence[Path],
    *,
    # Required on purpose: an unreadable entry that names no Session is shown
    # in this one, and a caller that forgets it would show it in none.
    session_id: str,
) -> list[PublicHistoryEntry]:
    """The public entries of one raw history entry.

    Every history entry clients read passes here, and no entry can fail the
    read of a whole Session: one this build cannot project, whatever the model
    or an older build put in it, shows as an unreadable notice under its ID,
    in ``session_id`` when the entry names none.
    """
    try:
        return _project_raw_history_entry(raw_entry, display_roots)
    except Exception as exc:
        _report_unreadable(exc, raw_entry, "history_entry")
        return [_unreadable_entry(raw_entry, session_id)]


def project_callback_entry(
    raw_callback: object, display_roots: Sequence[Path]
) -> PublicCallbackEntry | None:
    """The public callback of a callback in the runtime's entry format, projected
    as a history entry is, or None when it cannot be read as one: no client could
    answer it, and it must not fail the read it is part of.

    For callbacks that come with the runtime's own events and reads (the direct
    path's read responses, callback events and held callbacks).
    """
    return _readable_callback(
        raw_callback, lambda: project_history_entry(raw_callback, display_roots)
    )


def validate_callback_entry(raw_callback: object) -> PublicCallbackEntry | None:
    """``raw_callback`` checked as a public callback, with its approval and path
    displays, or None when it cannot be read as one.

    For open callbacks a client gets again when it attaches (the Session API
    path's, built by the app server, and the local Host's), which are shown
    without the tool projections history entries get.
    """
    return _readable_callback(
        raw_callback,
        lambda: with_available_path_scopes(
            with_approval_display(validate_history_entry(raw_callback))
        ),
    )


def _readable_callback(
    raw_callback: object, project: Callable[[], PublicHistoryEntry]
) -> PublicCallbackEntry | None:
    try:
        callback = project()
    except Exception as exc:
        _report_unreadable(
            exc, raw_callback if isinstance(raw_callback, Mapping) else {}, "callback"
        )
        return None
    return callback if isinstance(callback, PublicCallbackEntry) else None


def _report_unreadable(exc: Exception, raw_entry: Mapping[str, Any], kind: str) -> None:
    """Report an unreadable entry once per process: every read projects it again."""
    entry_id = raw_entry.get("id")
    session_id = raw_entry.get("sessionId")
    key = (
        kind,
        session_id if isinstance(session_id, str) else "",
        entry_id if isinstance(entry_id, str) else _content_id(raw_entry),
    )
    if key in _REPORTED_UNREADABLE:
        return
    if len(_REPORTED_UNREADABLE) >= _REPORTED_UNREADABLE_KEPT:
        _REPORTED_UNREADABLE.clear()
    _REPORTED_UNREADABLE.add(key)
    raw_type = raw_entry.get("type")
    entry_type = raw_type if isinstance(raw_type, str) else "unknown"
    logger.warning("Could not project %s %s", kind, entry_id, exc_info=True)
    capture_cli_exception(
        exc,
        tags={"vibe_boundary": f"history.unreadable_{kind}", "entry_type": entry_type},
        fingerprint=["history.unreadable", kind, entry_type, type(exc).__name__],
    )


def _unreadable_entry(
    raw_entry: Mapping[str, Any], session_id: str
) -> PublicNoticeEntry:
    def text(key: str) -> str | None:
        value = raw_entry.get(key)
        return value if isinstance(value, str) else None

    def time(key: str) -> int:
        value = raw_entry.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    # Kept from the entry, so a later update of a generating one still applies.
    generating = raw_entry.get("generationStatus") == "in_progress"
    return PublicNoticeEntry(
        id=text("id") or _content_id(raw_entry),
        session_id=text("sessionId") or session_id,
        turn_id=text("turnId"),
        input_entry_id=text("inputEntryId"),
        created_at=time("createdAt"),
        updated_at=time("updatedAt"),
        generation_status=(
            PublicEntryGenerationStatus.IN_PROGRESS
            if generating
            else PublicEntryGenerationStatus.COMPLETED
        ),
        related_entry_id=text("relatedEntryId"),
        level="warning",
        message=_UNREADABLE_ENTRY_MESSAGE,
        detail=UnreadableEntryNoticeDetail(entry_type=text("type")),
    )


def _content_id(raw_entry: Mapping[str, Any]) -> str:
    content = json.dumps(raw_entry, sort_keys=True, default=repr).encode()
    return f"unreadable-{hashlib.sha256(content).hexdigest()[:16]}"


def _project_raw_history_entry(
    raw_entry: Mapping[str, Any], display_roots: Sequence[Path]
) -> list[PublicHistoryEntry]:
    normalized = dict(raw_entry)
    if normalized.get("type") == "message" and normalized.get("role") == "context":
        # Context sent alone that starts a turn, as both runtimes record it
        # (ADR 0042): clients see the one a host gave display content, such as
        # an auto-fix event, as a message the user did not type.
        if normalized.get("userDisplayContent") is None:
            return []
        normalized.pop("kind", None)
        normalized.update(role="user", source="harness")
    if (
        normalized.get("type") == "agent_result"
        and normalized.get("outcome") not in _AGENT_RESULT_OUTCOMES
    ):
        # A subagent outcome added after this build has nothing to show.
        return []
    details = normalized.get("details")
    if (
        normalized.get("type") == "notice"
        and "detail" not in normalized
        and isinstance(details, dict)
        and details.get("kind") == "scheduled_loop_fired"
    ):
        normalized["detail"] = normalized.pop("details")
    return project_history_entries(normalized, display_roots)


def project_history_entry(
    value: object, display_roots: Sequence[Path]
) -> PublicHistoryEntry:
    source = with_approval_display(validate_history_entry(_with_output_text(value)))
    category = unified_tool_category(source)
    projected = project_unified_history_entry(source, display_roots)
    if category is not None:
        add_unified_tool_projection(
            category=category,
            # A large-output receipt keeps its header but loses its result.
            outcome=(
                "degraded"
                if projected == source or is_large_output_receipt(source)
                else "projected"
            ),
        )
    return capped_effect_entry(
        with_available_path_scopes(
            project_session_message(
                project_loop_message(normalize_effect_output(projected))
            )
        )
    )


def _with_output_text(value: object) -> object:
    # A settled entry may keep its text only in output.content; clients render
    # outputText.
    if not isinstance(value, Mapping) or value.get("type") != "effect":
        return value
    state = value.get("state")
    if (
        not isinstance(state, Mapping)
        or state.get("status") not in {"completed", "failed"}
        or "outputText" in state
    ):
        return value
    return {**value, "state": {**state, "outputText": effect_output_text(state)}}


def _browser_approval_origin(required_permissions: Sequence[Any]) -> str | None:
    for permission in required_permissions:
        if getattr(permission, "scope", None) is PermissionScope.URL_PATTERN:
            pattern = getattr(permission, "invocation_pattern", None)
            if isinstance(pattern, str) and (
                pattern.startswith("http://") or pattern.startswith("https://")
            ):
                return pattern
    return None


def approval_call_display(
    tool_name: str, *, browser_origin: str | None = None
) -> EffectCallDisplay:
    """How Vibe asks to run a tool, whatever wording the Runtime sent.

    A tool with a projection of its own replaces this with its own wording;
    `process.start` keeps this one when its projection cannot apply.
    """
    if tool_name == "process.start":
        return EffectCallDisplay(
            summary=tool_name,
            verb="Run",
            message=(
                "Start an interactive process. Vibe may send it further input "
                "until it exits or is stopped."
            ),
            settled_verb="Ran",
            settled_message=tool_name,
            status_text="Waiting for approval to start an interactive process",
        )
    if tool_name.startswith("browser."):
        summary = (
            f"Use Browser on {browser_origin}" if browser_origin else "Use Browser"
        )
        return EffectCallDisplay(
            summary=summary,
            verb="Use Browser",
            message=summary,
            settled_verb="Used Browser",
            settled_message=summary,
            status_text=(
                f"Waiting for approval to use Browser on {browser_origin}"
                if browser_origin
                else "Waiting for approval to use Browser"
            ),
        )
    return EffectCallDisplay(
        summary=tool_name,
        verb="Run",
        message=tool_name,
        settled_verb="Ran",
        settled_message=tool_name,
        status_text=f"Waiting for approval to run {tool_name}",
    )


# The permission resolver remembers no answer for these tools, so their card
# offers none that claims to.
_NEVER_REMEMBERED = frozenset({
    f"vibe.{SET_PR_AUTO_FIX_TOOL_NAME}",
    f"vibe.{SET_PR_AUTO_MERGE_TOOL_NAME}",
})


def _web_fetch_approval_reason(
    raw_input: object, required_permissions: Sequence[Any] = ()
) -> str | None:
    parts: list[str] = []
    url = raw_input.get("url") if isinstance(raw_input, Mapping) else None
    validated = None
    if isinstance(url, str):
        try:
            validated = parse_and_validate_url(url)
        except ValueError:
            validated = None
    if any(
        "(internal host)" in getattr(permission, "label", "")
        for permission in required_permissions
    ):
        parts.append(
            f"Internal host ({validated.host})."
            if validated is not None
            else "Internal host."
        )
    if validated is not None:
        query_warning = suspicious_query_warning(validated.query)
        if query_warning is not None:
            parts.append(query_warning)
    return " ".join(parts) if parts else None


# Why a tool's card asks, from its arguments, for a card the Runtime sent
# without a reason.
_APPROVAL_REASONS: dict[str, Callable[[object], str | None]] = {
    f"vibe.{SET_PR_AUTO_FIX_TOOL_NAME}": lambda _: SET_PR_AUTO_FIX_APPROVAL_REASON,
    f"vibe.{SET_PR_AUTO_MERGE_TOOL_NAME}": set_pr_auto_merge_approval_reason,
}
_ONE_CALL_CHOICES = frozenset({
    ApprovalDecisionType.APPROVE,
    ApprovalDecisionType.DENY,
    ApprovalDecisionType.CANCEL_TURN,
})


def with_approval_display[HistoryEntryT: PublicHistoryEntry](
    entry: HistoryEntryT,
) -> HistoryEntryT:
    if not isinstance(entry, PublicCallbackEntry) or not isinstance(
        entry.detail, ApprovalCallbackDetail
    ):
        return entry
    effect = entry.detail.effect
    if not isinstance(effect, GenericEffectDetail):
        return entry
    browser_origin = (
        _browser_approval_origin(entry.detail.required_permissions)
        if effect.tool_name.startswith("browser.")
        else None
    )
    display = shell_approval_display(effect) or approval_call_display(
        effect.tool_name, browser_origin=browser_origin
    )
    choices = (
        [choice for choice in entry.detail.choices if choice in _ONE_CALL_CHOICES]
        if effect.tool_name in _NEVER_REMEMBERED
        else entry.detail.choices
    )
    if entry.detail.reason:
        reason: str | None = entry.detail.reason
    elif effect.tool_name in {f"vibe.{WEB_FETCH_TOOL_NAME}", WEB_FETCH_TOOL_NAME}:
        reason = _web_fetch_approval_reason(
            effect.input, entry.detail.required_permissions
        )
    else:
        approval_reason = _APPROVAL_REASONS.get(effect.tool_name)
        reason = None if approval_reason is None else approval_reason(effect.input)
    if (
        effect.display == display
        and choices == entry.detail.choices
        and reason == entry.detail.reason
    ):
        return entry
    return entry.model_copy(
        update={
            "detail": entry.detail.model_copy(
                update={
                    "effect": effect.model_copy(update={"display": display}),
                    "choices": choices,
                    "reason": reason,
                }
            )
        }
    )


def with_available_path_scopes[HistoryEntryT: PublicHistoryEntry](
    entry: HistoryEntryT,
) -> HistoryEntryT:
    if not isinstance(entry, PublicCallbackEntry) or not isinstance(
        entry.detail, ApprovalCallbackDetail
    ):
        return entry
    detail = with_grant_scope(entry.detail, home=Path.home())
    if detail is entry.detail:
        return entry
    return entry.model_copy(update={"detail": detail})


def project_history_entries(
    value: object, display_roots: Sequence[Path]
) -> list[PublicHistoryEntry]:
    """Project one Harness entry and expand user-invoked skills for clients.

    Unified Core must receive each skill body as user content because it has no
    API for inserting a synthetic tool exchange. The public transcript need not
    expose that transport detail: present the literal prompt followed by the
    same settled skill effect that a model-initiated load produces, one per
    invoked skill.
    """
    entry = project_history_entry(value, display_roots)
    if not isinstance(entry, PublicMessageEntry):
        return [entry]
    public_display = without_skill_invocation_display(entry.user_display_content)
    payloads = _invoked_skill_message_payloads(entry)
    indices = {index for index, _name in payloads} | _plugin_hint_message_indices(entry)
    message = entry.model_copy(
        update={
            "content": [
                block
                for index, block in enumerate(entry.content)
                if index not in indices
            ],
            "user_display_content": public_display,
        }
    )
    return [
        message,
        *(
            capped_effect_entry(
                _invoked_skill_effect(
                    message, name, cast(TextContentBlock, entry.content[index]).text
                )
            )
            for index, name in payloads
        ),
    ]


def _invoked_skill_message_payloads(entry: PublicMessageEntry) -> list[tuple[int, str]]:
    if entry.role != "user" or not entry.content:
        return []
    return invoked_skill_payloads(
        [
            block.text if isinstance(block, TextContentBlock) else None
            for block in entry.content
        ],
        skill_invocation_display_names(entry.user_display_content),
        selected_skill_display_names(entry.user_display_content),
    )


def _plugin_hint_message_indices(entry: PublicMessageEntry) -> set[int]:
    if entry.role != "user":
        return set()
    return plugin_hint_indices(
        [
            block.text if isinstance(block, TextContentBlock) else None
            for block in entry.content
        ],
        entry.user_display_content,
    )


def _invoked_skill_effect(
    message: PublicMessageEntry, name: str, output_text: str
) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=f"{message.id}:invoked-skill:{name}",
        session_id=message.session_id,
        turn_id=message.turn_id,
        created_at=message.created_at,
        updated_at=message.updated_at,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        related_entry_id=message.id,
        title="skill",
        detail=SkillEffectDetail(
            tool_name="skill",
            input=SkillEffectInput(name=name),
            display=EffectCallDisplay(
                summary=f"Loading skill: {name}",
                verb="Loading",
                message=f"skill: {name}",
                settled_verb="Loaded",
                settled_message=f"skill: {name}",
                status_text="Loading skill",
            ),
        ),
        state=CompletedEffectState(
            output_text=output_text,
            display=EffectResultDisplay(
                success=True, verb="Loaded", message=f"skill: {name}"
            ),
        ),
    )


def normalize_effect_output(entry: PublicHistoryEntry) -> PublicHistoryEntry:
    """Re-project a completed effect's output through the shared effect projection.

    A post_tool hook can leave a tool effect's ``output`` as the raw RustToolResult wire
    shape, which fits no client's output model. Routing it through
    ``project_effect_output_value`` degrades such a result to None; valid native outputs
    are unchanged (the projection is idempotent for them).
    """
    if not isinstance(entry, PublicEffectEntry):
        return entry
    state = entry.state
    if not isinstance(state, CompletedEffectState) or state.output is None:
        return entry
    reprojected = project_effect_output_value(entry.detail.kind, state.output)
    if reprojected == state.output:
        return entry
    return entry.model_copy(
        update={"state": state.model_copy(update={"output": reprojected})}
    )


__all__ = [
    "approval_call_display",
    "normalize_effect_output",
    "project_callback_entry",
    "project_history_entries",
    "project_history_entry",
    "project_raw_history_entry",
    "validate_callback_entry",
    "with_approval_display",
    "with_available_path_scopes",
]
