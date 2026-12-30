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
message never decides. A user message outside any Turn has no source. Entries
from a ``pre_agent`` hook (notices and ``hook_run`` checkpoints) can come before
the Turn's first input and never mark the Turn as started. The rows the app
server keeps beside a target Session (``HostEffectRows``), such as a context
message sent between Turns, are never input to the rule, so the prompt after one
is still its Turn's start.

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
    CheckpointHistoryEntry,
    HistoryEntry,
    MessageHistoryEntry,
    NoticeHistoryEntry,
)
from vibe.app_server.models import PublicMessageSource


@dataclass(frozen=True, slots=True)
class TurnOpener:
    """The first input of a Turn, and whether it is the message that started it."""

    entry_id: str | None
    index: int
    is_start_message: bool


def _precedes_turn_opener(entry: HistoryEntry) -> bool:
    if isinstance(entry, NoticeHistoryEntry) and isinstance(entry.details, dict):
        kind = entry.details.get("kind")
        return (
            isinstance(kind, str)
            and kind.startswith("hook_")
            and entry.details.get("scope") == "pre_agent"
        )
    if isinstance(entry, CheckpointHistoryEntry) and isinstance(entry.details, dict):
        return (
            entry.checkpoint_kind == "hook_run"
            and entry.details.get("point") == "pre_agent_turn"
        )
    return False


def turn_opener(entry: HistoryEntry) -> TurnOpener | None:
    """``entry`` as its Turn's opening input, a mid-Turn placeholder, or None.

    A Turn starts on a user message, a subagent's task, a message from another
    agent, or a subagent's result. ``pre_agent`` hook notices and ``hook_run``
    checkpoints can precede that input and return None. Any other in-Turn entry
    comes after that input, so it returns a placeholder just below ``index``
    that a real earlier opener still replaces.
    """
    if entry.turn_id is None or _precedes_turn_opener(entry):
        return None
    if is_user_message(entry):
        return TurnOpener(entry_id=entry.id, index=entry.index, is_start_message=True)
    if isinstance(
        entry, AgentContextMessageHistoryEntry | AgentResultContextMessageHistoryEntry
    ):
        return TurnOpener(entry_id=entry.id, index=entry.index, is_start_message=False)
    return TurnOpener(entry_id=None, index=entry.index - 1, is_start_message=False)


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


__all__ = ["TurnOpener", "is_user_message", "message_source", "turn_opener"]
