"""Tests for target tool approval persistence and history projection."""

from __future__ import annotations

import pytest

from vibe.app_server._session_data_store import ToolCallRecord
from vibe.app_server._tool_approvals import (
    APPROVAL_FIELD,
    RecordedApproval,
    apply_tool_approvals,
    approval_record_value,
    recorded_approvals,
)
from vibe.app_server.approvals.gate import ApprovalLine
from vibe.app_server.models import (
    CancelledEffectState,
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    FailedEffectState,
    GenericEffectDetail,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicError,
    RunningEffectState,
    SkippedEffectState,
)


def _effect(
    state: (
        RunningEffectState
        | CompletedEffectState
        | FailedEffectState
        | CancelledEffectState
        | SkippedEffectState
    ),
    *,
    session_id: str = "sess-1",
    tool_call_id: str = "call-1",
) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=f"effect-{tool_call_id}",
        session_id=session_id,
        turn_id="turn-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        title="bash",
        tool_call_id=tool_call_id,
        detail=GenericEffectDetail(
            tool_name="bash",
            display=EffectCallDisplay(verb="Run", summary="echo ok", status_text="Run"),
        ),
        state=state,
    )


def test_approval_record_value_and_parsing() -> None:
    assert approval_record_value(
        ApprovalLine("sess-1", "call-1", "execute", "ask", "user")
    ) == {"decision": "execute", "type": "ask", "source": "user"}
    with_note = approval_record_value(
        ApprovalLine("sess-1", "call-2", "execute", "always", "smart", note="Safe")
    )
    assert with_note == {
        "decision": "execute",
        "type": "always",
        "source": "smart",
        "note": "Safe",
    }

    records = {
        ("sess-1", "ok"): ToolCallRecord(
            session_id="sess-1", tool_call_id="ok", data={APPROVAL_FIELD: with_note}
        ),
        ("sess-1", "bad-dec"): ToolCallRecord(
            session_id="sess-1",
            tool_call_id="bad-dec",
            data={APPROVAL_FIELD: {"decision": "bad", "type": "ask", "source": "user"}},
        ),
        ("sess-1", "bad-note"): ToolCallRecord(
            session_id="sess-1",
            tool_call_id="bad-note",
            data={
                APPROVAL_FIELD: {
                    "decision": "skip",
                    "type": "never",
                    "source": "never",
                    "note": 42,
                }
            },
        ),
        ("sess-1", "empty"): ToolCallRecord(
            session_id="sess-1", tool_call_id="empty", data={}
        ),
    }
    assert recorded_approvals(records) == {
        ("sess-1", "ok"): RecordedApproval("execute", "always", "smart", note="Safe")
    }


@pytest.mark.parametrize(
    "state",
    [
        CompletedEffectState(display=EffectResultDisplay(success=True, message="ok")),
        FailedEffectState(
            error=PublicError(code="tool_denied", message="denied"),
            display=EffectResultDisplay(success=False, message="denied"),
        ),
        SkippedEffectState(
            reason="denied",
            display=EffectResultDisplay(success=False, message="denied"),
        ),
        CancelledEffectState(reason="stopped", display=None),
    ],
)
def test_apply_attaches_approval_to_terminal_states(
    state: (
        CompletedEffectState
        | FailedEffectState
        | SkippedEffectState
        | CancelledEffectState
    ),
) -> None:
    approvals = {
        ("sess-1", "call-1"): RecordedApproval("skip", "never", "never", note="Blocked")
    }
    [updated] = apply_tool_approvals([_effect(state)], approvals)
    assert isinstance(updated, PublicEffectEntry)
    assert isinstance(updated.state, type(state))
    assert updated.state.decision == "skip"
    assert updated.state.approval_type == "never"
    assert updated.state.approval_source == "never"
    if state.display is not None:
        assert updated.state.display is not None
        assert updated.state.display.approval_note == "Blocked"
    else:
        assert updated.state.display is None


def test_apply_ignores_non_terminal_and_other_sessions() -> None:
    approvals = {("sess-1", "call-1"): RecordedApproval("execute", "ask", "user")}
    running = _effect(RunningEffectState())
    other = _effect(
        CompletedEffectState(display=EffectResultDisplay(success=True, message="ok")),
        session_id="sess-2",
    )
    assert apply_tool_approvals([running, other], approvals) == [running, other]
