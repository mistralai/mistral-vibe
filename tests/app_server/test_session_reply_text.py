from __future__ import annotations

from types import SimpleNamespace

from pydantic_core import to_json
import pytest

from vibe.app_server._effect_models import (
    GenericEffectDetail,
    ShellEffectDetail,
    ShellEffectInput,
)
from vibe.app_server._session_peers import MAX_MESSAGE_CHARS, MAX_SEND_MESSAGE_BYTES
from vibe.app_server._session_projection import interrupted_by_user
from vibe.app_server._session_reply import (
    MAX_REPLY_CHARS,
    REPLY_CUT_MARK,
    reply_outcome,
    turn_reply_text,
    waiting_for_user,
)
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    OpenCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicError,
    PublicTurn,
    PublicTurnStatus,
    PublicTurnStopReason,
    UserInputCallbackDetail,
)
from vibe.app_server.protocol import SessionWaitingForUser
from vibe.questions import QuestionChoice, UserQuestion, UserQuestionRequest
from vibe.utils.tool_presentation import EffectCallDisplay


def _turn(
    status: PublicTurnStatus,
    *,
    error: str | None = None,
    stop_reason: PublicTurnStopReason | None = None,
) -> PublicTurn:
    return PublicTurn(
        id="turn-1",
        session_id="child-1",
        status=status,
        started_at=0,
        completed_at=1,
        error=PublicError(message=error) if error is not None else None,
        stop_reason=stop_reason,
    )


def test_a_reply_gives_the_outcome_then_the_final_message() -> None:
    replies = [
        turn_reply_text(_turn(PublicTurnStatus.COMPLETED), "Fixed the flaky test."),
        turn_reply_text(
            _turn(PublicTurnStatus.FAILED, error="Rate limited"), "Halfway there."
        ),
        turn_reply_text(
            _turn(PublicTurnStatus.INTERRUPTED), None, stopped_by_user=True
        ),
        turn_reply_text(_turn(PublicTurnStatus.COMPLETED), "   "),
        turn_reply_text(
            _turn(PublicTurnStatus.COMPLETED, stop_reason=PublicTurnStopReason.LIMIT),
            "Ran out of steps.",
        ),
    ]

    assert replies == [
        "Fixed the flaky test.",
        "Its turn failed: Rate limited\n\nHalfway there.",
        "The user stopped its turn before it replied.",
        "Finished its turn without a reply.",
        "Stopped at its step limit.\n\nRan out of steps.",
    ]


def test_a_reply_longer_than_a_read_view_goes_back_whole() -> None:
    report = "x" * (MAX_MESSAGE_CHARS * 4)

    assert turn_reply_text(_turn(PublicTurnStatus.COMPLETED), report) == report


def test_a_runaway_reply_is_cut_to_what_a_session_message_holds() -> None:
    reply = turn_reply_text(
        _turn(PublicTurnStatus.FAILED, error="Rate limited"),
        "\x00" * (MAX_REPLY_CHARS * 2),
    )

    assert len(reply) == MAX_REPLY_CHARS
    assert reply.endswith(REPLY_CUT_MARK)
    assert len(to_json(reply)) <= MAX_SEND_MESSAGE_BYTES


def test_a_turn_the_user_did_not_stop_never_says_the_user_stopped_it() -> None:
    replies = [
        turn_reply_text(_turn(PublicTurnStatus.INTERRUPTED), "Halfway there."),
        turn_reply_text(_turn(PublicTurnStatus.INTERRUPTED), None),
    ]

    assert replies == [
        "Its turn was stopped.\n\nHalfway there.",
        "Its turn was stopped before it replied.",
    ]


def test_a_reply_says_how_its_turn_ended() -> None:
    assert [
        reply_outcome(_turn(status))
        for status in (
            PublicTurnStatus.COMPLETED,
            PublicTurnStatus.FAILED,
            PublicTurnStatus.INTERRUPTED,
        )
    ] == ["completed", "failed", "interrupted"]


def test_only_a_stop_the_user_asked_for_counts_as_the_users() -> None:
    def stopped(status: str, reason: str | None) -> bool:
        return interrupted_by_user(SimpleNamespace(status=status, reason=reason))

    assert [
        stopped("interrupted", "client interrupt"),
        stopped("interrupted", "approval cancel_turn"),
        stopped("interrupted", "runtime shutdown"),
        stopped("interrupted", None),
        stopped("failed", "client interrupt"),
    ] == [True, True, False, False, False]


def test_a_turn_with_no_known_end_reads_as_completed_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert reply_outcome(_turn(PublicTurnStatus.IN_PROGRESS)) == "completed"
    assert any(
        "Replied for a turn with no known end" in record.getMessage()
        for record in caplog.records
    )


def _callback(
    detail: ApprovalCallbackDetail | UserInputCallbackDetail,
) -> PublicCallbackEntry:
    return PublicCallbackEntry(
        id="cb-1",
        session_id="child-1",
        turn_id="turn-1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        callback_id="cb-1",
        title="Approve",
        detail=detail,
        state=OpenCallbackState(),
    )


def _display(message: str) -> EffectCallDisplay:
    return EffectCallDisplay(summary=message, message=message, status_text="Waiting")


def test_a_wait_on_a_command_names_the_command_and_why_it_asks() -> None:
    effect = ShellEffectDetail(
        tool_name="bash",
        display=_display("Run a command"),
        input=ShellEffectInput(command="rm -rf build"),
    )

    waiting = waiting_for_user(
        _callback(ApprovalCallbackDetail(effect=effect, reason="deletes files"))
    )

    assert waiting == SessionWaitingForUser(
        kind="approval", summary="bash: rm -rf build (deletes files)", tool="bash"
    )


def test_a_wait_on_another_tool_reads_as_the_approval_words_it() -> None:
    effect = GenericEffectDetail(
        tool_name="connector_gmail.send_email",
        display=_display("Send an email to ada@example.com"),
        input={"to": "ada@example.com"},
    )

    waiting = waiting_for_user(_callback(ApprovalCallbackDetail(effect=effect)))

    assert waiting == SessionWaitingForUser(
        kind="approval",
        summary="Send an email to ada@example.com",
        tool="connector_gmail.send_email",
    )


@pytest.mark.parametrize(
    ("length", "cut"),
    [(100, False), (MAX_MESSAGE_CHARS * 2, True)],
    ids=["whole", "cut"],
)
def test_a_wait_on_questions_lists_them_on_one_line_cut_to_a_messages_size(
    length: int, cut: bool
) -> None:
    """A host may cut it further to what it takes."""
    long = "x" * length
    request = UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Which\nbase?",
                options=[QuestionChoice(label="main"), QuestionChoice(label="dev")],
            ),
            UserQuestion(
                question=long,
                options=[QuestionChoice(label="a"), QuestionChoice(label="b")],
            ),
        ]
    )

    waiting = waiting_for_user(_callback(UserInputCallbackDetail(request=request)))

    assert waiting is not None and waiting.kind == "question"
    whole = f"Which base? / {long}"
    expected = whole[: MAX_MESSAGE_CHARS - 1] + "…" if cut else whole
    assert waiting.summary == expected
