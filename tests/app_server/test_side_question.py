from __future__ import annotations

import asyncio
from itertools import count
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import RustTextContentBlock
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from vibe.app_server import _side_question
from vibe.app_server._side_question import (
    MAX_MESSAGE_CHARS,
    MAX_TRANSCRIPT_CHARS,
    OMITTED,
    SYSTEM_PROMPT,
    SideQuestionAnswerer,
    side_question_request,
)
from vibe.app_server._utility_call_context import UtilityCallContext
from vibe.app_server.models import (
    CommittedGenerationOutcome,
    DiscardedGenerationOutcome,
    EffectCallDisplay,
    EffectResultDisplay,
    FailedEffectState,
    GenericEffectDetail,
    PublicAgentResultEntry,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicError,
    PublicHistoryEntry,
    PublicMessageEntry,
    RunningEffectState,
    TextContentBlock,
)

_IDS = count()


def _message(
    role: str,
    text: str,
    *,
    status: PublicEntryGenerationStatus = PublicEntryGenerationStatus.COMPLETED,
    discarded: bool = False,
) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=f"{role}-{next(_IDS)}",
        session_id="s1",
        turn_id="t1",
        created_at=0,
        updated_at=0,
        generation_status=status,
        role=role,  # type: ignore[arg-type]
        content=[TextContentBlock(text=text)],
        outcome=DiscardedGenerationOutcome(cause="cancelled")
        if discarded
        else CommittedGenerationOutcome(),
    )


def _tool(title: str, state: object) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=f"effect-{next(_IDS)}",
        session_id="s1",
        turn_id="t1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title=title,
        detail=GenericEffectDetail(
            tool_name="bash",
            input={"command": "make test"},
            display=EffectCallDisplay(summary=title, status_text=title),
        ),
        state=state,  # type: ignore[arg-type]
    )


def _answerer() -> SideQuestionAnswerer:
    return SideQuestionAnswerer(
        lambda: UtilityCallContext(
            config=build_test_vibe_config(),
            session_id="s1",
            launch_context=None,
            telemetry=None,
            credentials=None,
        )
    )


def _sent(completion: FakeUtilityCompletion) -> list[tuple[str, str]]:
    return [
        (
            message.role,
            "".join(
                part.text
                for part in message.content
                if isinstance(part, RustTextContentBlock)
            ),
        )
        for message in completion.requests[0].messages
    ]


@pytest.mark.asyncio
async def test_answer_sees_the_live_turn_and_returns_the_model_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    completion = FakeUtilityCompletion("  It is running the tests.  ").install(
        monkeypatch
    )
    entries: list[PublicHistoryEntry] = [
        _message("user", "fix the parser"),
        _message("assistant", "draft reply", discarded=True),
        _tool("make test", RunningEffectState(output_text="12 passed")),
        _message(
            "assistant",
            "Running the suite",
            status=PublicEntryGenerationStatus.IN_PROGRESS,
        ),
    ]

    # Do
    answer = await _answerer().answer(
        entries, "what is it doing?", from_session_start=True
    )

    # Assert
    assert answer == "It is running the tests."
    (system, user) = _sent(completion)
    assert system == ("system", SYSTEM_PROMPT)
    assert user == (
        "user",
        "<transcript>\n"
        "<user>\nfix the parser\n</user>\n\n"
        '<tool title="make test" status="running">\n12 passed\n</tool>\n\n'
        '<assistant status="still writing">\nRunning the suite\n</assistant>\n'
        "</transcript>\n\n"
        "<side_question>\nwhat is it doing?\n</side_question>",
    )
    assert completion.requests[0].metadata is not None
    assert completion.requests[0].metadata["session_id"] == "s1"


@pytest.mark.asyncio
async def test_a_side_question_samples_as_the_session_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Greedy sampling sends top_p 1, which Claude refuses.
    completion = FakeUtilityCompletion("ok").install(monkeypatch)
    model = build_test_vibe_config().get_active_model()

    await _answerer().answer([], "what is it doing?", from_session_start=True)

    [request] = completion.requests
    assert request.route.temperature == model.temperature
    assert request.route.top_p == model.top_p


@pytest.mark.asyncio
async def test_long_transcript_keeps_the_task_and_the_latest_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    completion = FakeUtilityCompletion("ok").install(monkeypatch)
    filler = "x" * 3_000
    entries: list[PublicHistoryEntry] = [
        _message("assistant", "Hi, how can I help?"),
        _message("user", "the original task"),
        *(_message("assistant", f"old {index} {filler}") for index in range(40)),
        _message("user", "the latest request"),
    ]

    # Do
    await _answerer().answer(entries, "why?", from_session_start=True)

    # Assert
    request = _sent(completion)[1][1]
    assert len(request) < MAX_TRANSCRIPT_CHARS + 500
    assert "the original task" in request
    assert request.index("the original task") < request.index(OMITTED)
    assert "Hi, how can I help?" not in request
    assert "old 0 " not in request
    assert "old 39 " in request
    assert "the latest request" in request


@pytest.mark.asyncio
async def test_empty_reply_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Prepare
    FakeUtilityCompletion("").install(monkeypatch)

    # Do
    answer = await _answerer().answer([], "anything?", from_session_start=True)

    # Assert
    assert answer is None


def test_failed_tool_output_and_subagent_results_reach_the_model() -> None:
    # Prepare
    failed = FailedEffectState(
        error=PublicError(message="exit code 1"),
        output_text="FAILED test_parser.py::test_empty",
        display=EffectResultDisplay(success=False, message="failed"),
    )
    subagent = PublicAgentResultEntry(
        id="agent-1",
        session_id="s1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        agent_path="/root/explorer",
        outcome="completed",
        output="The parser lives in src/parse.rs",
    )

    # Do
    request = side_question_request(
        [_tool("make test", failed), subagent], "why?", from_session_start=True
    )

    # Assert
    assert "exit code 1\nFAILED test_parser.py::test_empty" in request
    assert '<subagent path="/root/explorer" outcome="completed">' in request
    assert "The parser lives in src/parse.rs" in request


def test_a_page_that_starts_mid_session_says_older_messages_are_left_out() -> None:
    # Do
    request = side_question_request(
        [_message("assistant", "still going")], "status?", from_session_start=False
    )

    # Assert
    assert request.startswith(f"<transcript>\n{OMITTED}\n\n<assistant>")


def test_a_follow_up_sees_the_earlier_side_questions() -> None:
    # Do
    request = side_question_request(
        [_message("user", "fix the parser")],
        "and why that file?",
        previous=[("which file?", "src/parse.rs")],
        from_session_start=True,
    )

    # Assert
    assert request.endswith(
        "<earlier_side_questions>\n"
        "<question>\nwhich file?\n</question>\n"
        "<answer>\nsrc/parse.rs\n</answer>\n"
        "</earlier_side_questions>\n\n"
        "<side_question>\nand why that file?\n</side_question>"
    )


def test_long_pasted_questions_are_shortened_in_every_follow_up() -> None:
    # Prepare
    log = "line\n" * 5_000

    # Do
    request = side_question_request(
        [],
        f"and this? {log}",
        previous=[(f"what's this? {log}", "A build log.")],
        from_session_start=True,
    )

    # Assert
    assert len(request) < 3 * MAX_MESSAGE_CHARS
    assert request.count("[…]") == 2


@pytest.mark.asyncio
async def test_a_model_without_off_answers_at_its_lowest_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    captured: list[object] = []

    async def fake_completion(**kwargs: object) -> str:
        captured.append(kwargs["thinking"])
        return "ok"

    monkeypatch.setattr(_side_question, "run_utility_completion", fake_completion)
    config = build_test_vibe_config()
    model = config.get_active_model().model_copy(
        update={"thinking_levels": ["high", "low", "medium"]}
    )
    monkeypatch.setattr(type(config), "get_active_model", lambda _self: model)

    # Do
    answer = await SideQuestionAnswerer(
        lambda: UtilityCallContext(
            config=config,
            session_id="s1",
            launch_context=None,
            telemetry=None,
            credentials=None,
        )
    ).answer([], "why?", from_session_start=True)

    # Assert
    assert answer == "ok"
    assert captured == ["low"]


@pytest.mark.asyncio
async def test_a_stalled_stream_still_shows_the_text_written_before_the_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    told: list[str] = []
    caught_up = asyncio.Event()

    async def on_text(text: str) -> None:
        told.append(text)
        if text == "It is fixing":
            caught_up.set()

    async def stalling_completion(**kwargs: Any) -> str:
        await kwargs["on_text"]("It ")
        await kwargs["on_text"]("It is fixing")
        await asyncio.wait_for(caught_up.wait(), timeout=5)
        return "It is fixing the parser."

    monkeypatch.setattr(_side_question, "run_utility_completion", stalling_completion)

    # Do
    answer = await _answerer().answer(
        [], "what now?", from_session_start=True, on_text=on_text
    )

    # Assert
    assert answer == "It is fixing the parser."
    assert told == ["It ", "It is fixing"]


def test_a_summary_of_earlier_messages_reaches_the_model() -> None:
    # Prepare
    summary = PublicCheckpointEntry(
        id="checkpoint-summary-1",
        session_id="s1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        kind="summary",
        details={
            "entryId": "user-1",
            "summary": "Set up the repo.",
            "scope": "up_to_here",
        },
    )

    # Do
    request = side_question_request(
        [summary, _message("user", "fix the parser")],
        "what was done before?",
        from_session_start=True,
    )

    # Assert
    assert "Set up the repo." in request


def test_a_long_summarized_session_keeps_its_summary() -> None:
    # Prepare
    summary = PublicCheckpointEntry(
        id="checkpoint-summary-2",
        session_id="s1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        kind="summary",
        details={
            "entryId": "user-1",
            "summary": "Set up the repo.",
            "scope": "up_to_here",
        },
    )
    filler = "x" * 3_900
    entries: list[PublicHistoryEntry] = [
        summary,
        _message("user", "fix the parser"),
        *(_message("assistant", f"step {index} {filler}") for index in range(20)),
    ]

    # Do
    request = side_question_request(entries, "why?", from_session_start=True)

    # Assert
    assert len(request) < MAX_TRANSCRIPT_CHARS + 500
    assert request.index("Set up the repo.") < request.index("fix the parser")
    assert request.index("fix the parser") < request.index(OMITTED)
    assert "step 19 " in request


def test_a_summary_mid_session_keeps_the_work_just_before_it() -> None:
    # Prepare
    summary = PublicCheckpointEntry(
        id="checkpoint-summary-3",
        session_id="s1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        kind="summary",
        details={
            "entryId": "user-2",
            "summary": "Rewrote the lexer.",
            "scope": "from_here",
        },
    )
    filler = "x" * 3_900
    entries: list[PublicHistoryEntry] = [
        _message("user", "fix the parser"),
        *(_message("assistant", f"step {index} {filler}") for index in range(20)),
        summary,
        _message("user", "now the tests"),
    ]

    # Do
    request = side_question_request(entries, "why?", from_session_start=True)

    # Assert
    assert len(request) < MAX_TRANSCRIPT_CHARS + 500
    assert "step 19 " in request
    assert "step 0 " not in request
    assert request.index(OMITTED) < request.index("step 19 ")
    assert request.index("Rewrote the lexer.") < request.index("now the tests")


def test_many_summaries_never_push_the_latest_messages_out() -> None:
    # Prepare
    def summary(index: int) -> PublicCheckpointEntry:
        return PublicCheckpointEntry(
            id=f"checkpoint-summary-many-{index}",
            session_id="s1",
            created_at=0,
            updated_at=0,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            kind="summary",
            details={
                "entryId": f"user-{index}",
                "summary": f"summary {index} " + "y" * 3_900,
                "scope": "up_to_here",
            },
        )

    entries: list[PublicHistoryEntry] = [
        _message("user", "fix the parser"),
        *(summary(index) for index in range(30)),
        _message("assistant", "the running turn"),
    ]

    # Do
    request = side_question_request(entries, "why?", from_session_start=True)

    # Assert
    assert len(request) < MAX_TRANSCRIPT_CHARS + 500
    assert "summary 29 " in request
    assert "the running turn" in request
