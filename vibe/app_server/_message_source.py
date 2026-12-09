"""Where a Session API message came from, worked out from the history alone.

Vibe's public message entries carry a ``source``: ``turn_start`` for the user
message that started its Turn, ``turn_steer`` for a later user message of the
same Turn, and ``harness`` for what the runtime wrote, such as the model's
answers. The Session API has no such field, so the app server derives it from
the entries of each Turn, in history order. The rule reads nothing but the
history, so a reopened Session gets the same sources.

A Turn's first input decides. A user message first is the Turn's start, and
every later user message of the Turn is a steer. A subagent's task is the user
message that starts its Turn. A Turn that another input started, such as a
subagent's result or a message from another agent, has no start message, so
each of its user messages is a steer. Context that a client sent with a user
message never decides. A user message outside any Turn has no source. The rows
the app server keeps beside a target Session (``HostEffectRows``), such as a
context message sent between Turns, are never input to the rule, so the prompt
after one is still its Turn's start.

Two cases the history cannot tell apart:

- A page of history that begins right on a steer shows that steer as its
  Turn's start (a page that begins on a later entry of a running Turn, such as
  the model's answer, already marks the Turn as started so later user messages
  read as steers).
- A user message that the runtime copied, as into a forked Session, reads as
  typed. The local runtime marks those ``harness`` itself, and its
  ``vibe.source`` annotation wins over this rule.
"""

from __future__ import annotations

from dataclasses import dataclass

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentContextMessageHistoryEntry,
    AgentResultContextMessageHistoryEntry,
    HistoryEntry,
    MessageHistoryEntry,
)
from vibe.app_server.models import PublicMessageSource


@dataclass(frozen=True, slots=True)
class TurnOpener:
    """The first input of a Turn, and whether it is the message that started it."""

    entry_id: str | None
    index: int
    is_start_message: bool


def already_started_before(index: int) -> TurnOpener:
    """Placeholder opener for a Turn whose first entry in a page is not an opener.

    Sits just below ``index`` so every user message at or after ``index`` reads
    as a steer, while a real opener that arrives later at an earlier index
    still replaces it.
    """
    return TurnOpener(entry_id=None, index=index - 1, is_start_message=False)


def turn_opener(entry: HistoryEntry) -> TurnOpener | None:
    """``entry`` as the input that started its Turn; None when it cannot be one.

    A Turn starts on a user message, a subagent's task, a message from another
    agent, or a subagent's result. Any other entry, such as the model's answer,
    a notice or context sent with a user message, comes after that input.
    """
    if entry.turn_id is None:
        return None
    if is_user_message(entry):
        return TurnOpener(entry_id=entry.id, index=entry.index, is_start_message=True)
    if isinstance(
        entry, AgentContextMessageHistoryEntry | AgentResultContextMessageHistoryEntry
    ):
        return TurnOpener(entry_id=entry.id, index=entry.index, is_start_message=False)
    return None


def is_user_message(entry: HistoryEntry) -> bool:
    """Whether Vibe shows ``entry`` as a user message: a subagent's task included."""
    if isinstance(entry, MessageHistoryEntry):
        return entry.role == "user"
    return isinstance(entry, AgentContextMessageHistoryEntry) and entry.kind == "task"


def message_source(
    entry: HistoryEntry, opener: TurnOpener | None
) -> PublicMessageSource | None:
    """The source of a message entry, given the input that started its Turn.

    ``opener`` is None for a message outside any Turn.
    """
    if not is_user_message(entry):
        return "harness"
    if opener is None:
        return None
    if opener.is_start_message and opener.entry_id == entry.id:
        return "turn_start"
    return "turn_steer"


__all__ = [
    "TurnOpener",
    "already_started_before",
    "is_user_message",
    "message_source",
    "turn_opener",
]
