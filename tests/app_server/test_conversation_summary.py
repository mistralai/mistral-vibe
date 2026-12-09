from __future__ import annotations

from typing import NoReturn

import pytest

from mistralai_vibe_local_harness.protocol import RustTextContentBlock
from mistralai_vibe_local_harness.vibe import UtilityCompletionError
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from vibe.app_server import _conversation_summary
from vibe.app_server._conversation_summary import (
    ConversationSummaryError,
    fit_transcript,
    read_summary,
    render_transcript,
    summarized_entries,
    summary_message,
    summary_request,
    user_messages,
    write_summary,
)
from vibe.app_server.models import (
    CompletedEffectState,
    DiscardedGenerationOutcome,
    EffectCallDisplay,
    EffectResultDisplay,
    GenericEffectDetail,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    TextContentBlock,
)


def _message(
    entry_id: str, turn_id: str, role: str, text: str, *, discarded: bool = False
) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="session-1",
        turn_id=turn_id,
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role=role,  # pyright: ignore[reportArgumentType]
        content=[TextContentBlock(text=text)],
        outcome=(
            DiscardedGenerationOutcome(cause="hook_blocked") if discarded else None
        ),
    )


def _history() -> list[PublicHistoryEntry]:
    return [
        PublicCheckpointEntry(
            id="checkpoint-summary-user-1-5",
            session_id="session-1",
            created_at=0,
            updated_at=5,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            kind="summary",
            details={
                "entryId": "user-1",
                "summary": "Set up the repo.",
                "scope": "up_to_here",
            },
        ),
        _message("user-1", "turn-1", "user", "Fix the parser"),
        PublicEffectEntry(
            id="effect-1",
            session_id="session-1",
            turn_id="turn-1",
            created_at=2,
            updated_at=2,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            title="Read src/parser.rs",
            detail=GenericEffectDetail(
                tool_name="read_file",
                display=EffectCallDisplay(summary="read", status_text="reading"),
            ),
            state=CompletedEffectState(
                output_text="fn parse() {}",
                display=EffectResultDisplay(success=True, message="done"),
            ),
        ),
        _message("assistant-1", "turn-1", "assistant", "The parser is fixed."),
        _message("user-2", "turn-2", "user", "blocked", discarded=True),
        _message("user-3", "turn-3", "user", "Add tests"),
        _message("assistant-3", "turn-3", "assistant", "Tests added."),
    ]


def test_a_summary_from_a_message_covers_it_and_what_follows() -> None:
    entries = summarized_entries(_history(), "user-3", "from_here")

    assert [entry.id for entry in entries] == ["user-3", "assistant-3"]


def test_a_summary_up_to_a_message_covers_what_precedes_its_turn() -> None:
    entries = summarized_entries(_history(), "user-3", "up_to_here")

    assert [entry.id for entry in entries] == [
        "checkpoint-summary-user-1-5",
        "user-1",
        "effect-1",
        "assistant-1",
        "user-2",
    ]


def test_the_transcript_renders_messages_tools_and_summaries_but_no_discarded_message() -> (
    None
):
    transcript = render_transcript(
        summarized_entries(_history(), "user-3", "up_to_here")
    )

    assert transcript.splitlines() == [
        "Summary of the earlier conversation: Set up the repo.",
        "UserMessage: Fix the parser",
        "ToolCall: Read src/parser.rs",
        "<OK> fn parse() {}",
        "AssistantMessage: The parser is fixed.",
    ]


def test_the_model_context_the_history_does_not_show_comes_first() -> None:
    transcript = render_transcript(
        summarized_entries(_history(), "user-3", "from_here"),
        ["<compaction_summary>\nThe tokenizer is lazy.\n</compaction_summary>"],
    )

    assert transcript.splitlines() == [
        "UserMessage: <compaction_summary>",
        "The tokenizer is lazy.",
        "</compaction_summary>",
        "UserMessage: Add tests",
        "AssistantMessage: Tests added.",
    ]


def test_the_user_messages_leave_out_a_discarded_one() -> None:
    assert user_messages(_history()) == ["Fix the parser", "Add tests"]


def test_a_long_transcript_keeps_its_head_and_tail() -> None:
    transcript = "a" * 100 + "b" * 100

    fitted = fit_transcript(transcript, 120)

    assert len(fitted) <= 120
    assert fitted.startswith("a")
    assert fitted.endswith("b")
    assert "80 characters truncated here for size" in fitted


def test_the_request_holds_the_transcript_and_the_extra_instructions() -> None:
    system, user = summary_request("UserMessage: hi", "  Keep file paths.  ")

    assert "dedicated conversation summarizer" in str(system.content)
    assert str(user.content).startswith(
        "<conversation_transcript>\nUserMessage: hi\n</conversation_transcript>"
    )
    assert str(user.content).endswith(
        "<extra_compaction_instructions>\nKeep file paths.\n"
        "</extra_compaction_instructions>"
    )


def test_the_request_without_extra_instructions_has_no_instructions_block() -> None:
    _, user = summary_request("UserMessage: hi", " ")

    assert "extra_compaction_instructions" not in str(user.content)


@pytest.mark.parametrize(
    ("reply", "cut_off", "summary"),
    [
        ("<summary>\nThe parser is lazy.\n</summary>", False, "The parser is lazy."),
        ("<summary>The parser is lazy.</summary>", True, "The parser is lazy."),
        ("The parser is lazy.", False, "The parser is lazy."),
    ],
)
def test_the_summary_is_read_from_its_tags_or_a_whole_reply(
    reply: str, cut_off: bool, summary: str
) -> None:
    assert read_summary(reply, cut_off=cut_off) == summary


@pytest.mark.parametrize(
    ("reply", "cut_off", "reason"),
    [
        ("  ", False, "empty"),
        ("<summary>unclosed", False, "malformed"),
        ("stray</summary>", False, "malformed"),
        ("The parser is", True, "cut off"),
        ("<summary>The parser is", True, "cut off"),
        ("", True, "cut off"),
    ],
)
def test_a_reply_without_a_complete_summary_is_refused(
    reply: str, cut_off: bool, reason: str
) -> None:
    with pytest.raises(ConversationSummaryError, match=reason):
        read_summary(reply, cut_off=cut_off)


def test_a_summary_up_to_a_message_carries_the_user_messages_then_the_summary() -> None:
    message = summary_message(
        "  The parser is lazy.  ", "up_to_here", ["Fix the parser", "Add tests"]
    )

    assert message.startswith(
        "You are continuing a trajectory after a context compaction."
    )
    assert message.endswith(
        "<previous_user_messages>\nFix the parser\n\nAdd tests\n"
        "</previous_user_messages>\n\n"
        "Here is a summary of what has happened so far:\n\n"
        "<compaction_summary>\nThe parser is lazy.\n</compaction_summary>"
    )


def test_a_summary_from_a_message_holds_only_what_followed_the_kept_messages() -> None:
    message = summary_message(
        "  The parser is lazy.  ", "from_here", ["Fix the parser", "Add tests"]
    )

    assert message == (
        "The rest of this conversation was compacted. "
        "Here is a summary of what happened after the messages above:\n\n"
        "<compaction_summary>\nThe parser is lazy.\n</compaction_summary>"
    )


@pytest.mark.asyncio
async def test_the_compaction_model_writes_the_summary_of_the_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    completion = FakeUtilityCompletion(
        "<summary>The parser is fixed.</summary>"
    ).install(monkeypatch)
    config = build_test_vibe_config()

    summary = await write_summary(
        config,
        summarized_entries(_history(), "user-3", "up_to_here"),
        extra_instructions="Keep file paths.",
        metadata={},
        credentials=None,
    )

    assert summary == "The parser is fixed."
    [request] = completion.requests
    assert request.route.model == config.get_compaction_model().name
    user = request.messages[-1].content[0]
    assert isinstance(user, RustTextContentBlock)
    assert "UserMessage: Fix the parser" in user.text
    assert "Add tests" not in user.text
    assert "Keep file paths." in user.text


@pytest.mark.asyncio
async def test_a_failed_model_call_says_what_the_provider_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(**_kwargs: object) -> NoReturn:
        raise UtilityCompletionError(
            "HTTP 400", status=400, rejection=None, explanation="Context too long."
        )

    monkeypatch.setattr(_conversation_summary, "complete_once", refuse)

    with pytest.raises(ConversationSummaryError, match="^Context too long.$"):
        await write_summary(
            build_test_vibe_config(),
            _history(),
            extra_instructions="",
            metadata={},
            credentials=None,
        )
