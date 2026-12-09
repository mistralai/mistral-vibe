"""Project the local runtime's history entries into Vibe's public entries.

Both the adapter and the Session API history projection build public history
from the runtime's raw entries, so the projection lives here, outside both.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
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
    SkillEffectDetail,
    SkillEffectInput,
    TextContentBlock,
    validate_history_entry,
)
from vibe.utils.tool_presentation import EffectCallDisplay, EffectResultDisplay

_AGENT_RESULT_OUTCOMES = frozenset(get_args(AgentResultOutcome.__value__))


def project_raw_history_entry(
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


def approval_call_display(tool_name: str) -> EffectCallDisplay:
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
# Why a tool's card asks, from its arguments, for a card the Runtime sent
# without a reason.
_APPROVAL_REASONS: dict[str, Callable[[object], str]] = {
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
    display = approval_call_display(effect.tool_name)
    choices = (
        [choice for choice in entry.detail.choices if choice in _ONE_CALL_CHOICES]
        if effect.tool_name in _NEVER_REMEMBERED
        else entry.detail.choices
    )
    approval_reason = _APPROVAL_REASONS.get(effect.tool_name)
    reason = entry.detail.reason or (
        None if approval_reason is None else approval_reason(effect.input)
    )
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
    "project_history_entries",
    "project_history_entry",
    "project_raw_history_entry",
    "with_approval_display",
    "with_available_path_scopes",
]
