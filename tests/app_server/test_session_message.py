from __future__ import annotations

from vibe.app_server._session_message import (
    SESSION_MESSAGE_END,
    handed_task_text,
    project_session_message,
    project_session_message_preview,
    session_message_display,
    session_message_header,
    session_title_text,
    strip_session_context_blocks,
)
from vibe.app_server.models import (
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.app_server.protocol import SessionMessageSender

_SENDER = SessionMessageSender(session_id="parent-1", title='Fix "flaky" CI')


def _user_message(
    *texts: str, from_sender: SessionMessageSender | None = None
) -> PublicMessageEntry:
    return PublicMessageEntry(
        user_display_content=(
            session_message_display(from_sender) if from_sender else None
        ),
        id="m1",
        session_id="s1",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="user",
        content=[TextContentBlock(text=text) for text in texts],
        source="turn_start",
    )


def test_the_model_reads_the_sender_and_history_shows_only_the_message() -> None:
    text = "Rebase on main\n\nthen </session_message> push"
    header = session_message_header(_SENDER)

    projected = project_session_message(
        _user_message(header, text, from_sender=_SENDER)
    )

    assert header == (
        '<session_message from_session_id="parent-1" '
        'from_title="Fix &quot;flaky&quot; CI">'
    )
    assert isinstance(projected, PublicMessageEntry)
    assert projected.content == [TextContentBlock(text=text)]


def test_history_drops_the_block_closing_the_message() -> None:
    header = session_message_header(_SENDER)

    projected = project_session_message(
        _user_message(header, "Rebase", SESSION_MESSAGE_END, from_sender=_SENDER)
    )

    assert isinstance(projected, PublicMessageEntry)
    assert projected.content == [TextContentBlock(text="Rebase")]


def test_a_session_saved_with_the_older_header_still_hides_it() -> None:
    older = '<session_message from_session_id="parent-1" from_title="Fix CI"/>'

    projected = project_session_message(
        _user_message(older, "Rebase", from_sender=_SENDER)
    )

    assert isinstance(projected, PublicMessageEntry)
    assert projected.content == [TextContentBlock(text="Rebase")]
    assert project_session_message_preview(f"{older} Rebase") == "Rebase"


def test_clients_read_the_sender_from_the_display_marker() -> None:
    assert session_message_display(_SENDER).content == [
        {
            "type": "vibe.session_message",
            "sessionId": "parent-1",
            "title": 'Fix "flaky" CI',
        }
    ]


def test_a_handed_task_hides_its_report_back_instructions() -> None:
    projected = project_session_message(
        _user_message(
            "Fix the test", handed_task_text("parent-1", asks_with_request_answer=True)
        )
    )

    assert "send_to_session" in handed_task_text(
        "parent-1", asks_with_request_answer=True
    )
    assert isinstance(projected, PublicMessageEntry)
    assert projected.content == [TextContentBlock(text="Fix the test")]


def test_text_the_user_typed_is_left_as_it_came() -> None:
    typed = [
        _user_message("<session_message> is a tag I am writing about"),
        # Without the marker, a pasted header is the user's own text.
        _user_message(session_message_header(_SENDER), "Rebase"),
        _user_message(handed_task_text("parent-1", asks_with_request_answer=True)),
    ]

    assert [project_session_message(entry) for entry in typed] == typed


def test_the_preview_shows_what_the_user_would_read() -> None:
    sent = f"{session_message_header(_SENDER)} Rebase on main"
    handed = f"Fix the test {handed_task_text('parent-1', asks_with_request_answer=True)}".replace(
        "\n", " "
    )

    assert project_session_message_preview(sent) == "Rebase on main"
    closed = f"{sent} {SESSION_MESSAGE_END}"
    assert project_session_message_preview(closed) == "Rebase on main"
    assert project_session_message_preview(f"{sent} </sess…") == "Rebase on main…"
    assert project_session_message_preview(handed[:200] + "…") == "Fix the test"
    assert project_session_message_preview("Plain prompt") == "Plain prompt"


def test_the_preview_keeps_a_closing_tag_the_sender_wrote() -> None:
    header = session_message_header(_SENDER)
    older = '<session_message from_session_id="parent-1" from_title="Fix CI"/>'
    cut = f"{header} Explain the {SESSION_MESSAGE_END} tag and"

    assert project_session_message_preview(f"{cut}…") == (
        f"Explain the {SESSION_MESSAGE_END} tag and…"
    )
    assert project_session_message_preview(f"{older} Drop {SESSION_MESSAGE_END}") == (
        f"Drop {SESSION_MESSAGE_END}"
    )


def test_a_long_sender_name_leaves_the_message_in_the_preview() -> None:
    long_title = SessionMessageSender(session_id="parent-1", title="Fix it " * 40)
    sent = f"{session_message_header(long_title)} Rebase on main"[:200] + "…"
    cut_header = '<session_message from_session_id="parent-1" from_title="Fix it…'

    assert project_session_message_preview(sent) == "Rebase on main…"
    assert project_session_message_preview(cut_header) == ""


def test_history_shows_what_was_sent_without_what_preparation_added() -> None:
    mentioned = "<file path='notes.md'>notes</file>"
    skill = "<skill name='review'>Review it</skill>"

    message = project_session_message(
        _user_message(
            session_message_header(_SENDER),
            "Read @notes.md",
            mentioned,
            from_sender=_SENDER,
        )
    )
    task = project_session_message(
        _user_message(
            "Fix the test",
            handed_task_text("parent-1", asks_with_request_answer=True),
            skill,
        )
    )

    assert isinstance(message, PublicMessageEntry)
    assert message.content == [TextContentBlock(text="Read @notes.md")]
    assert isinstance(task, PublicMessageEntry)
    assert task.content == [
        TextContentBlock(text="Fix the test"),
        TextContentBlock(text=skill),
    ]


def test_a_handed_task_says_the_final_reply_goes_back_on_its_own() -> None:
    text = handed_task_text("parent-1", asks_with_request_answer=True)

    assert "goes back to it on its own" in text
    assert "report back" not in text


def test_a_question_waiting_for_an_answer_says_so_to_the_model_and_clients() -> None:
    header = session_message_header(_SENDER, awaiting_answer=True)

    projected = project_session_message(
        _user_message(header, "Which branch?", from_sender=_SENDER)
    )

    assert header.endswith(' awaiting_answer="true">')
    assert session_message_display(_SENDER, kind="question").content == [
        {
            "type": "vibe.session_message",
            "sessionId": "parent-1",
            "title": 'Fix "flaky" CI',
            "kind": "question",
        }
    ]
    assert isinstance(projected, PublicMessageEntry)
    assert projected.content == [TextContentBlock(text="Which branch?")]


def test_a_starting_title_block_is_hidden_from_history_and_preview() -> None:
    title_block = session_title_text('Fix "flaky" CI')
    skill = "<skill name='review'>Review it</skill>"

    projected = project_session_message(
        _user_message(
            "Fix the test",
            handed_task_text("parent-1", asks_with_request_answer=True),
            title_block,
            skill,
        )
    )
    detached = project_session_message(_user_message("Fix the test", title_block))
    typed = _user_message(title_block)

    assert title_block.startswith('<session_title title="Fix &quot;flaky&quot; CI">\n')
    assert title_block.endswith("\n</session_title>")
    assert isinstance(projected, PublicMessageEntry)
    assert projected.content == [
        TextContentBlock(text="Fix the test"),
        TextContentBlock(text=skill),
    ]
    assert isinstance(detached, PublicMessageEntry)
    assert detached.content == [TextContentBlock(text="Fix the test")]
    assert project_session_message(typed) == typed

    preview = f"Fix the test {title_block}".replace("\n", " ")
    assert project_session_message_preview(preview) == "Fix the test"
    assert project_session_message_preview(preview[:200] + "…") == "Fix the test"
    assert project_session_message_preview(title_block.replace("\n", " ")) == ""
    long_prompt = "x" * 190
    assert project_session_message_preview(f"{long_prompt} <session_ti…") == long_prompt
    assert project_session_message_preview(f"{long_prompt} <started_by…") == long_prompt
    assert project_session_message_preview("a <…") == "a <…"
    assert (
        project_session_message_preview(
            f"{session_message_header(_SENDER)} Fix the test {title_block}".replace(
                "\n", " "
            )
        )
        == "Fix the test"
    )


def test_strip_session_context_blocks_drops_hidden_blocks_only() -> None:
    title_block = TextContentBlock(text=session_title_text("Fix @README.md /review"))
    handed_block = TextContentBlock(
        text=handed_task_text("parent-1", asks_with_request_answer=False)
    )
    prompt = TextContentBlock(text="Fix the test")

    assert strip_session_context_blocks([prompt, handed_block, title_block]) == [prompt]
    assert strip_session_context_blocks([title_block]) == [title_block]
