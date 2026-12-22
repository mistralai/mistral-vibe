from __future__ import annotations

import asyncio

import pytest

from vibe.app_server._approval_prompts import ApprovalPrompts
from vibe.app_server.approvals import OpenApproval, RuleAnswer, UserAnswer
from vibe.app_server.approvals._tools import GatedTool, ToolGate
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
)


@pytest.mark.asyncio
async def test_approval_prompts_answer_forwards_feedback_to_user_answer() -> None:
    shown_ids: list[tuple[str, str]] = []
    prompts = ApprovalPrompts(lambda sid, cid: shown_ids.append((sid, cid)))
    pending = OpenApproval(
        callback_id="callback-1",
        session_id="root-session",
        turn_id="turn-1",
        tool_call_id="call-1",
        tool_id="file_system.bash",
        arguments={"command": "npm test"},
        builtin=True,
    )
    ask_task = asyncio.create_task(
        prompts.ask(
            pending,
            GatedTool(ToolGate.BUILTIN, "file_system.bash"),
            RuleAnswer("ask"),
            None,
        )
    )
    await asyncio.sleep(0)
    assert shown_ids == [("root-session", "callback-1")]

    accepted = prompts.answer(
        "callback-1",
        ApprovalCallbackOutput(
            decision=ApprovalDecision(type=ApprovalDecisionType.DENY),
            feedback="QA_CUSTOM_DENY_NOTE_7788",
        ),
    )

    assert accepted is True
    assert await ask_task == UserAnswer("deny", None, "QA_CUSTOM_DENY_NOTE_7788")


@pytest.mark.asyncio
async def test_a_held_prompt_is_a_guard_that_offers_no_answer_outliving_the_call() -> (
    None
):
    prompts = ApprovalPrompts(lambda sid, cid: None)
    reason = "This writes /work/.vibe/hooks.toml, which decides what runs later."
    pending = OpenApproval(
        callback_id="callback-1",
        session_id="root-session",
        turn_id="turn-1",
        tool_call_id="call-1",
        tool_id="file_system.write_file",
        arguments={"path": "/work/.vibe/hooks.toml", "content": "x"},
        builtin=True,
    )
    ask_task = asyncio.create_task(
        prompts.ask(
            pending,
            GatedTool(ToolGate.BUILTIN, "file_system.write_file"),
            RuleAnswer("allow", held_reason=reason),
            reason,
        )
    )
    await asyncio.sleep(0)

    shown = prompts.shown("callback-1")
    assert shown is not None
    assert (shown.gate, shown.choices, shown.reason) == (
        "guard",
        ["approve", "deny", "cancel_turn"],
        reason,
    )
    prompts.answer(
        "callback-1",
        ApprovalCallbackOutput(
            decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
        ),
    )
    assert await ask_task == UserAnswer("approve")
