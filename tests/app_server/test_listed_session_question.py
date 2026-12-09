from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustProvidedToolCall,
    RustProvidedToolCallAction,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server._session_api_harness import api_adapter, until
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import (
    BlockedSessionStatus,
    RunningSessionStatus,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    SessionListParams,
    SessionReadParams,
    TurnStartParams,
)


async def _listed_and_read_status(harness: Any) -> tuple[Any, Any]:
    adapter = harness.adapter
    listed = await harness.host.list(SessionListParams())
    [row] = [session for session in listed.items if session.id == adapter.session_id]
    read = await adapter.read(
        SessionReadParams(session_id=adapter.session_id, history=None, turns=None)
    )
    return row.status, read.state.session.status


def _ask(session: Any, turn_id: str, call_id: str) -> asyncio.Task[Any]:
    """The turn asks the user a question, as a client tool."""
    return asyncio.create_task(
        session.client_tools.call(
            RustProvidedToolCallAction(
                action_id=f"{call_id}-action",
                turn_id=turn_id,
                call_id=call_id,
                call=RustProvidedToolCall(
                    group_name="ui",
                    tool_name="ask_user_question",
                    arguments={
                        "questions": [
                            {
                                "question": "Ship it?",
                                "options": [{"label": "Yes"}, {"label": "No"}],
                            }
                        ]
                    },
                ),
            )
        )
    )


@pytest.mark.asyncio
async def test_a_session_waiting_on_a_question_is_listed_as_a_read_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: a turn on the Session API path, its model call held.
    async def execute_completion(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        session = harness.runtime_session
        turn_id = session.active_turn_id
        assert turn_id is not None
        running = await _listed_and_read_status(harness)

        # Do: the turn asks the user a question, as a client tool.
        question = _ask(session, turn_id, "question-call")
        await until(lambda: len(session.client_tools.open_callbacks()) == 1)
        waiting = await _listed_and_read_status(harness)
        question.cancel()
        await until(lambda: not session.client_tools.open_callbacks())
        answered = await _listed_and_read_status(harness)

    # Assert: the listing tells the wait apart as the read does.
    assert running == (RunningSessionStatus(active_turn_id=turn_id),) * 2
    listed, read = waiting
    assert listed == read
    assert listed == BlockedSessionStatus(
        active_turn_id=turn_id,
        callback_id=f"user-input-{turn_id}-question-call",
        reason="user_input",
    )
    assert answered == running


@pytest.mark.asyncio
async def test_two_open_questions_are_listed_under_the_one_a_read_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: a turn on the Session API path, its model call held.
    async def execute_completion(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        session = harness.runtime_session
        turn_id = session.active_turn_id
        assert turn_id is not None

        # Do: the turn asks two questions.
        questions = [_ask(session, turn_id, "first-call")]
        await until(lambda: len(session.client_tools.open_callbacks()) == 1)
        questions.append(_ask(session, turn_id, "second-call"))
        await until(lambda: len(session.client_tools.open_callbacks()) == 2)
        listed, read = await _listed_and_read_status(harness)
        for question in questions:
            question.cancel()

    # Assert: list and read both report the latest one.
    assert listed == read
    assert listed == BlockedSessionStatus(
        active_turn_id=turn_id,
        callback_id=f"user-input-{turn_id}-second-call",
        reason="user_input",
    )


@pytest.mark.asyncio
async def test_a_status_stays_as_listed_unless_a_live_root_runs_on_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: a turn on the Session API path waiting on a question.
    async def execute_completion(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    async with api_adapter(tmp_path, process_services=process_services) as harness:
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        session = harness.runtime_session
        turn_id = session.active_turn_id
        assert turn_id is not None
        question = _ask(session, turn_id, "question-call")
        await until(lambda: len(session.client_tools.open_callbacks()) == 1)
        listed = await harness.host.list(SessionListParams())
        [row] = [item for item in listed.items if item.id == adapter.session_id]
        running = RunningSessionStatus(active_turn_id=turn_id)
        on_approval = BlockedSessionStatus(
            active_turn_id=turn_id, callback_id="approval-1", reason="approval"
        )
        subagent = row.model_copy(
            update={"status": running, "parent_session_id": "parent"}
        )
        [callback] = session.client_tools.open_callbacks()
        nameless = {
            key: value for key, value in callback.items() if key != "toolCallId"
        }

        # Do: each case the listing leaves as it is.
        kept_subagent = harness.host._with_live_question(subagent)
        kept_approval = adapter.status_as_read(on_approval)
        kept_other_turn = adapter.status_as_read(
            RunningSessionStatus(active_turn_id="other-turn")
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                type(session.client_tools), "open_callbacks", lambda _: [nameless]
            )
            kept_without_call_id = adapter.status_as_read(running)
        with monkeypatch.context() as patch:
            patch.setattr(adapter, "_closed", True)
            kept_closed = adapter.status_as_read(running)
            # A closed adapter is no live root, wherever the host finds it.
            patch.setattr(
                harness.host._open_sessions,
                "channels",
                lambda: [SimpleNamespace(held_root=lambda: adapter)],
            )
            closed_root = harness.host._live_root(adapter.session_id)
        question.cancel()

    # Assert: none of them is rewritten.
    assert kept_subagent is subagent
    assert kept_approval is on_approval
    assert kept_other_turn == RunningSessionStatus(active_turn_id="other-turn")
    assert kept_without_call_id is running
    assert kept_closed is running
    assert closed_root is None
