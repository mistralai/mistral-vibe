"""Persistence and history projection for target tool approval decisions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import JsonValue

from vibe.app_server._session_data_store import effect_tool_call_id
from vibe.app_server.models import (
    CancelledEffectState,
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
    PublicHistoryEntry,
    SkippedEffectState,
)

if TYPE_CHECKING:
    from vibe.app_server._session_data_store import ToolCallRecord
    from vibe.app_server.approvals.gate import ApprovalLine

APPROVAL_FIELD: Final = "approval"

type ApprovalDecisionValue = Literal["execute", "skip"]
type ApprovalTypeValue = Literal["always", "ask", "never"]
type ApprovalSourceValue = Literal["config", "user", "bypass", "smart", "never"]

_DECISIONS: Final = frozenset({"execute", "skip"})
_TYPES: Final = frozenset({"always", "ask", "never"})
_SOURCES: Final = frozenset({"config", "user", "bypass", "smart", "never"})
_TERMINAL_STATES = (
    CompletedEffectState,
    FailedEffectState,
    CancelledEffectState,
    SkippedEffectState,
)


@dataclass(frozen=True, slots=True)
class RecordedApproval:
    decision: ApprovalDecisionValue
    type: ApprovalTypeValue
    source: ApprovalSourceValue
    note: str | None = None


def approval_record_value(line: ApprovalLine) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {
        "decision": line.decision,
        "type": line.type,
        "source": line.source,
    }
    if line.note is not None:
        value["note"] = line.note
    return value


def recorded_approvals(
    records: Mapping[tuple[str, str], ToolCallRecord],
) -> dict[tuple[str, str], RecordedApproval]:
    out: dict[tuple[str, str], RecordedApproval] = {}
    for key, record in records.items():
        raw = record.data.get(APPROVAL_FIELD)
        if not isinstance(raw, dict):
            continue
        decision, approval_type, source, note = (
            raw.get("decision"),
            raw.get("type"),
            raw.get("source"),
            raw.get("note"),
        )
        if not (
            isinstance(decision, str)
            and isinstance(approval_type, str)
            and isinstance(source, str)
        ):
            continue
        if (
            decision in _DECISIONS
            and approval_type in _TYPES
            and source in _SOURCES
            and (note is None or isinstance(note, str))
        ):
            out[key] = RecordedApproval(
                decision=cast(ApprovalDecisionValue, decision),
                type=cast(ApprovalTypeValue, approval_type),
                source=cast(ApprovalSourceValue, source),
                note=note,
            )
    return out


def apply_tool_approvals(
    history: Sequence[PublicHistoryEntry],
    approvals: Mapping[tuple[str, str], RecordedApproval] | None,
) -> list[PublicHistoryEntry]:
    if not approvals:
        return list(history)
    return [_with_approval(entry, approvals) for entry in history]


def _with_approval(
    entry: PublicHistoryEntry, approvals: Mapping[tuple[str, str], RecordedApproval]
) -> PublicHistoryEntry:
    if not isinstance(entry, PublicEffectEntry) or not isinstance(
        entry.state, _TERMINAL_STATES
    ):
        return entry
    approval = approvals.get((entry.session_id, effect_tool_call_id(entry)))
    if approval is None:
        return entry
    state = entry.state
    display = state.display
    new_display = (
        display.model_copy(update={"approval_note": approval.note})
        if approval.note is not None
        and display is not None
        and display.approval_note != approval.note
        else display
    )
    if (
        state.decision == approval.decision
        and state.approval_type == approval.type
        and state.approval_source == approval.source
        and new_display is display
    ):
        return entry
    update: dict[str, Any] = {
        "decision": approval.decision,
        "approval_type": approval.type,
        "approval_source": approval.source,
    }
    if new_display is not display:
        update["display"] = new_display
    return entry.model_copy(update={"state": state.model_copy(update=update)})
