"""What another session's message and a handed task look like to the model,
and how public history shows them.

The model reads who sent a message from the ``<session_message>`` block
opening it and where it ends from the ``</session_message>`` block closing it,
so a prompt the user types next is not read as part of it; clients read the
sender from a ``vibe.session_message`` display marker, and public history drops
both blocks. A task one session hands another carries a
``<started_by_session>`` block telling the model its final reply goes back to
the session that started it; public history and the session preview drop it.
The adapter marks a handed task as a message from the session that started it,
unless a session host started it or the task has display content of its own.
"""

from __future__ import annotations

from html import escape
import re
from typing import Final, Literal

from pydantic import JsonValue

from vibe.app_server.models import (
    ContentBlock,
    PublicHistoryEntry,
    PublicMessageEntry,
    SessionContentBlock,
    SessionTextContentBlock,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    ContextInjectParams,
    SessionMessageSender,
    SessionWaitingForUser,
)
from vibe.user_content import UserDisplayContent

SESSION_MESSAGE_DISPLAY_BLOCK: Final = "vibe.session_message"
SESSION_REPLY_DROPPED_DISPLAY_BLOCK: Final = "vibe.session_reply_dropped"

type ReplyDropReason = Literal["archived", "gone", "refused"]

_SESSION_MESSAGE_HEADER = re.compile(
    r'<session_message from_session_id="[^"]*"(?: from_title="[^"]*")?'
    r'(?: awaiting_answer="true")?(?: report="true")?/?>'
)
SESSION_MESSAGE_END: Final = "</session_message>"
_HANDED_TASK = re.compile(
    r'<started_by_session session_id="[^"]*">\n.*\n</started_by_session>', re.DOTALL
)
_SESSION_TITLE = re.compile(
    r'<session_title title="[^"]*">\n.*\n</session_title>', re.DOTALL
)
_HANDED_TASK_PREVIEW_PREFIX: Final = "<started_by_session "
_SESSION_TITLE_PREVIEW_PREFIX: Final = "<session_title "
_HIDDEN_PREVIEW_PREFIXES: Final = (
    _HANDED_TASK_PREVIEW_PREFIX,
    _SESSION_TITLE_PREVIEW_PREFIX,
)
_SESSION_MESSAGE_HEADER_START: Final = "<session_message from_session_id="
# Leaves the message itself in a session preview the Harness cuts short.
_MAX_HEADER_TITLE_CHARS: Final = 80


def session_message_header(
    sender: SessionMessageSender, *, awaiting_answer: bool = False, report: bool = False
) -> str:
    title = (
        f' from_title="{escape(_shortened(sender.title))}"'
        if sender.title is not None
        else ""
    )
    question = ' awaiting_answer="true"' if awaiting_answer else ""
    reported = ' report="true"' if report else ""
    return (
        f'<session_message from_session_id="{escape(sender.session_id)}"'
        f"{title}{question}{reported}>"
    )


def _shortened(title: str) -> str:
    if len(title) <= _MAX_HEADER_TITLE_CHARS:
        return title
    return title[: _MAX_HEADER_TITLE_CHARS - 1].rstrip() + "…"


type SessionMessageKind = Literal["reply", "question", "report"]


def session_message_display(
    sender: SessionMessageSender, *, kind: SessionMessageKind | None = None
) -> UserDisplayContent:
    marker: dict[str, JsonValue] = {
        "type": SESSION_MESSAGE_DISPLAY_BLOCK,
        "sessionId": sender.session_id,
    }
    if sender.title is not None:
        marker["title"] = sender.title
    if kind is not None:
        marker["kind"] = kind
    return UserDisplayContent(version="1", host="vibe", content=[marker])


def session_reply_dropped_text(
    to_session_id: str, title: str | None, reason: ReplyDropReason
) -> str:
    match reason:
        case "archived":
            why = "that session is archived"
        case "gone":
            why = "that session no longer exists"
        case "refused":
            why = "it was refused for good"
    named = f'"{_shortened(title)}" ' if title else ""
    return (
        "Your reply to the session that started your turn, "
        f"{named}({to_session_id}), was not sent and will not be: {why}."
    )


def session_reply_dropped_display(
    to_session_id: str, reason: ReplyDropReason
) -> UserDisplayContent:
    return UserDisplayContent(
        version="1",
        host="vibe",
        content=[
            {
                "type": SESSION_REPLY_DROPPED_DISPLAY_BLOCK,
                "sessionId": to_session_id,
                "reason": reason,
            }
        ],
    )


def handed_task_text(
    started_by_session_id: str, *, asks_with_request_answer: bool
) -> str:
    ask = (
        " Do not message it with `send_to_session` while this turn runs. To "
        "ask it something you need answered before you can go on, call "
        "`request_answer`, then end your turn: its answer starts your next one."
        if asks_with_request_answer
        else ""
    )
    return (
        f'<started_by_session session_id="{escape(started_by_session_id)}">\n'
        "Another session started this one and handed it the task above. Your "
        "final reply when the turn ends goes back to it on its own, so end "
        "with a short, self-contained summary of the outcome, not a "
        f"transcript.{ask}"
        "\n</started_by_session>"
    )


def session_title_text(title: str) -> str:
    return (
        f'<session_title title="{escape(title)}">\n'
        "This session was started with this title on purpose. Keep it "
        "unless the user, a skill, or the task asks to change it."
        "\n</session_title>"
    )


def project_session_message(entry: PublicHistoryEntry) -> PublicHistoryEntry:
    if not isinstance(entry, PublicMessageEntry) or entry.role != "user":
        return entry
    content = public_session_message_content(
        entry.content, is_session_message(entry.user_display_content)
    )
    if content is entry.content:
        return entry
    return entry.model_copy(update={"content": content})


def is_session_message(display: UserDisplayContent | None) -> bool:
    return display is not None and any(
        block.get("type") == SESSION_MESSAGE_DISPLAY_BLOCK for block in display.content
    )


def strip_session_context_blocks[BlockT: ContentBlock | SessionContentBlock](
    content: list[BlockT],
) -> list[BlockT]:
    if len(content) <= 1:
        return content
    kept = [
        block
        for block in content
        if not (_is_text(block, _HANDED_TASK) or _is_text(block, _SESSION_TITLE))
    ]
    return content if not kept or len(kept) == len(content) else kept


def public_session_message_content[BlockT: ContentBlock | SessionContentBlock](
    content: list[BlockT], from_session: bool
) -> list[BlockT]:
    """A message another session sent shows as it was sent: without the block
    naming its sender, nor the file and skill blocks prompt preparation
    appends. A handed task or titled start drops the context blocks the
    adapter adds.
    """
    if (
        from_session
        and len(content) > 1
        and _is_text(content[0], _SESSION_MESSAGE_HEADER)
    ):
        return content[1:2]
    return strip_session_context_blocks(content)


def _is_text(
    block: ContentBlock | SessionContentBlock, pattern: re.Pattern[str]
) -> bool:
    return isinstance(block, TextContentBlock | SessionTextContentBlock) and bool(
        pattern.fullmatch(block.text)
    )


def project_session_message_preview(preview: str) -> str:
    """The Harness flattens a message's blocks into one line, then cuts it.

    The preview carries no display marker, so a user who typed the header sees
    it stripped here, though history keeps it.
    """
    if header := _SESSION_MESSAGE_HEADER.match(preview):
        preview = preview[header.end() :].lstrip()
        if not header.group().endswith("/>"):
            preview = _without_message_end(preview)
    elif preview.startswith(_SESSION_MESSAGE_HEADER_START):
        return ""
    for prefix in _HIDDEN_PREVIEW_PREFIXES:
        if preview.startswith(prefix):
            return ""
        start = preview.find(f" {prefix}")
        if start != -1:
            preview = preview[:start].rstrip()
    if preview.endswith("…"):
        tail_start = preview.rfind(" <")
        if tail_start != -1:
            tail = preview[tail_start + 1 : -1]
            if len(tail) > 1 and any(
                prefix.startswith(tail) for prefix in _HIDDEN_PREVIEW_PREFIXES
            ):
                preview = preview[:tail_start].rstrip()
    return preview


def _without_message_end(preview: str) -> str:
    """The message without the closing block ending it, or the start of that
    block a cut preview ends on. Text the sender wrote before it stays.
    """
    if preview.endswith(f" {SESSION_MESSAGE_END}"):
        return preview[: -len(SESSION_MESSAGE_END)].rstrip()
    if preview.endswith("…"):
        tail_start = preview.rfind(" <")
        tail = preview[tail_start + 1 : -1]
        if tail_start != -1 and len(tail) > 1 and SESSION_MESSAGE_END.startswith(tail):
            return preview[:tail_start].rstrip() + "…"
    return preview


def waiting_text(waiting: SessionWaitingForUser) -> str:
    """What a session reads when a turn it is owed a reply for waits on the user."""
    what = "a question" if waiting.kind == "question" else "an approval"
    return (
        f"This session's turn waits for the user to answer {what}: "
        f"{waiting.summary}\n\nOnly the user can answer it, in this session. Its "
        "reply comes once its turn ends; this message needs no answer."
    )


class SessionMessageInjectParams(ContextInjectParams):
    """Not a client's: only the app server's own messages carry a marker."""

    user_display_content: UserDisplayContent | None = None
