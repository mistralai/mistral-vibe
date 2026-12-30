"""The source of each public message, worked out from Session API history alone.

The entries are shaped as the target runtime writes them: no ``vibe.source``
annotation, user messages with the entry ID the app server asked for, steers
in the running Turn, a subagent's result as a context entry that starts a Turn
of its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentContextMessageHistoryEntry,
    AgentMessageRecipient,
    AgentMessageSource,
    AgentResultContextMessageHistoryEntry,
    CheckpointHistoryEntry,
    CompletedTermination,
    HistoryEntry,
    HistoryEntryAddedEvent,
    InputContextMessageHistoryEntry,
    MessageHistoryEntry,
    NoticeHistoryEntry,
    TextContentBlock,
)
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server.models import PublicMessageEntry

SESSION_ID = "session-1"
PARENT = UUID("00000000-0000-0000-0000-000000000001")
CHILD = UUID("00000000-0000-0000-0000-000000000002")


def _base(entry_id: str, index: int, turn_id: str | None) -> dict[str, Any]:
    return {
        "id": entry_id,
        "index": index,
        "turn_id": turn_id,
        "generation_status": "complete",
        "created_at": 10 + index,
        "updated_at": 10 + index,
    }


def _user(entry_id: str, index: int, turn_id: str | None) -> MessageHistoryEntry:
    return MessageHistoryEntry(
        **_base(entry_id, index, turn_id),
        role="user",
        content=[TextContentBlock(text=entry_id)],
    )


def _assistant(entry_id: str, index: int, turn_id: str) -> MessageHistoryEntry:
    return MessageHistoryEntry(
        **_base(entry_id, index, turn_id),
        role="assistant",
        content=[TextContentBlock(text=entry_id)],
    )


def _input_context(entry_id: str, index: int, turn_id: str) -> HistoryEntry:
    return InputContextMessageHistoryEntry(
        **_base(entry_id, index, turn_id),
        content=[TextContentBlock(text="context the client sent")],
    )


def _subagent_result(entry_id: str, index: int, turn_id: str) -> HistoryEntry:
    return AgentResultContextMessageHistoryEntry(
        **_base(entry_id, index, turn_id),
        message_id=UUID(int=index + 100),
        source=AgentMessageSource(session_id=CHILD, agent_path="/root/explore"),
        recipient=AgentMessageRecipient(session_id=PARENT, agent_path="/root"),
        source_turn_id="child-turn",
        termination=CompletedTermination(output=[{"type": "text", "text": "done"}]),
    )


def _subagent_task(entry_id: str, index: int, turn_id: str) -> HistoryEntry:
    return AgentContextMessageHistoryEntry(
        **_base(entry_id, index, turn_id),
        message_id=UUID(int=index + 200),
        kind="task",
        source=AgentMessageSource(session_id=PARENT, agent_path="/root"),
        recipient=AgentMessageRecipient(session_id=CHILD, agent_path="/root/explore"),
        content=[TextContentBlock(text="Explore the docs")],
    )


def _sources(entries: Sequence[HistoryEntry]) -> dict[str, str | None]:
    """The source of each public message a read of ``entries`` shows."""
    history = ApiHistoryProjection(SESSION_ID, [Path("/work")]).reset(entries)
    return {
        entry.id: entry.source
        for entry in history
        if isinstance(entry, PublicMessageEntry)
    }


def _sources_from_events(entries: Sequence[HistoryEntry]) -> dict[str, str | None]:
    """The same, with the entries added one event at a time in the given order."""
    projection = ApiHistoryProjection(SESSION_ID, [Path("/work")])
    for entry in entries:
        projection.apply(HistoryEntryAddedEvent(entry=entry))
    return {
        entry.id: entry.source
        for entry in projection.history
        if isinstance(entry, PublicMessageEntry)
    }


def test_the_first_user_message_of_a_turn_starts_it_and_later_ones_steer_it() -> None:
    """*Prepare*: A Turn started by a user message, then steered twice, with
        context the client sent written after each user message.
    *Do*: Read the history, and also add the entries one event at a time.
    *Assert*: The first user message is the Turn's start, both later ones are
        steers and the model's answer is the runtime's, either way.
    """
    # Prepare
    entries = [
        _user("start", 0, "turn-1"),
        _input_context("context-1", 1, "turn-1"),
        _assistant("answer-1", 2, "turn-1"),
        _user("steer-1", 3, "turn-1"),
        _input_context("context-2", 4, "turn-1"),
        _user("steer-2", 5, "turn-1"),
        _assistant("answer-2", 6, "turn-1"),
    ]
    expected = {
        "start": "turn_start",
        "answer-1": "harness",
        "steer-1": "turn_steer",
        "steer-2": "turn_steer",
        "answer-2": "harness",
    }

    # Do
    read = _sources(entries)
    streamed = _sources_from_events(entries)

    # Assert
    assert read == expected
    assert streamed == expected


def test_each_turn_has_its_own_start() -> None:
    """*Prepare*: Two Turns, each started by a user message.
    *Do*: Read the history.
    *Assert*: Each Turn's first user message is a start.
    """
    # Prepare
    entries = [
        _user("first", 0, "turn-1"),
        _assistant("answer-1", 1, "turn-1"),
        _user("second", 2, "turn-2"),
        _assistant("answer-2", 3, "turn-2"),
    ]

    # Do
    sources = _sources(entries)

    # Assert
    assert sources["first"] == "turn_start"
    assert sources["second"] == "turn_start"


def test_a_turn_a_subagent_result_started_has_only_steers() -> None:
    """*Prepare*: A Turn started by a subagent's result, then a user message
        sent while that Turn runs.
    *Do*: Read the history.
    *Assert*: The subagent result projects as an agent result (not a message),
        the user message is a steer and the model's answer is the runtime's.
    """
    # Prepare
    entries = [
        _user("ask", 0, "turn-1"),
        _assistant("spawned", 1, "turn-1"),
        _subagent_result("result", 2, "turn-2"),
        _user("meanwhile", 3, "turn-2"),
        _assistant("summary", 4, "turn-2"),
    ]

    # Do
    sources = _sources(entries)

    # Assert
    assert sources == {
        "ask": "turn_start",
        "spawned": "harness",
        "meanwhile": "turn_steer",
        "summary": "harness",
    }


def test_a_subagent_task_is_the_first_user_message_of_its_session() -> None:
    """*Prepare*: A subagent Session whose Turn the parent's task started,
        then a message the parent sent while it runs.
    *Do*: Read the history.
    *Assert*: The task shows as the Turn's start, with its text; the later
        message is a steer.
    """
    # Prepare
    entries = [
        _subagent_task("task", 0, "turn-1"),
        _assistant("working", 1, "turn-1"),
        _user("also", 2, "turn-1"),
    ]

    # Do
    history = ApiHistoryProjection(SESSION_ID, [Path("/work")]).reset(entries)

    # Assert
    messages = [entry for entry in history if isinstance(entry, PublicMessageEntry)]
    assert [(m.id, m.role, m.source) for m in messages] == [
        ("task", "user", "turn_start"),
        ("working", "assistant", "harness"),
        ("also", "user", "turn_steer"),
    ]
    assert messages[0].text == "Explore the docs"


def test_a_user_message_outside_any_turn_has_no_source() -> None:
    """*Prepare*: A user message with no Turn.
    *Do*: Read the history.
    *Assert*: It shows with no source.
    """
    # Prepare
    entries = [_user("between-turns", 0, None)]

    # Do
    sources = _sources(entries)

    # Assert
    assert sources == {"between-turns": None}


def test_a_turn_start_that_arrives_after_its_steer_fixes_the_steer() -> None:
    """*Prepare*: A Turn's start and steer.
    *Do*: Add the steer first, then the start, one event each.
    *Assert*: The sources end as a read in order gives them, and the start's
        event also reports the steer it changed.
    """
    # Prepare
    start = _user("start", 0, "turn-1")
    steer = _user("steer", 1, "turn-1")
    projection = ApiHistoryProjection(SESSION_ID, [Path("/work")])
    projection.apply(HistoryEntryAddedEvent(entry=steer))

    # Do
    changes = projection.apply(HistoryEntryAddedEvent(entry=start))

    # Assert
    sources = {
        entry.id: entry.source
        for entry in projection.history
        if isinstance(entry, PublicMessageEntry)
    }
    assert sources == _sources([start, steer])
    assert sources == {"start": "turn_start", "steer": "turn_steer"}
    assert sorted(str(change.raw["id"]) for change in changes if change.raw) == [
        "start",
        "steer",
    ]


def test_a_reread_gives_the_same_sources_as_the_live_history() -> None:
    """*Prepare*: A projection that followed a steered Turn event by event,
        as a client attached to the Session sees it.
    *Do*: Reset a new projection from the same entries, as a reopen reads them.
    *Assert*: Both give the same history, sources included.
    """
    # Prepare
    entries = [
        _user("start", 0, "turn-1"),
        _assistant("answer", 1, "turn-1"),
        _user("steer", 2, "turn-1"),
    ]
    live = ApiHistoryProjection(SESSION_ID, [Path("/work")])
    for entry in entries:
        live.apply(HistoryEntryAddedEvent(entry=entry))

    # Do
    reopened = ApiHistoryProjection(SESSION_ID, [Path("/work")]).reset(entries)

    # Assert
    assert reopened == live.history


def test_the_local_runtimes_own_source_wins() -> None:
    """*Prepare*: A user message the local runtime marked ``harness`` (as it
        marks every message of a forked Session), first in its Turn.
    *Do*: Read the history.
    *Assert*: It keeps the local runtime's source.
    """
    # Prepare
    forked = MessageHistoryEntry(
        **_base("forked", 0, "turn-1"),
        role="user",
        content=[TextContentBlock(text="typed before the fork")],
        annotations={"vibe.source": "harness"},
    )

    # Do
    sources = _sources([forked])

    # Assert
    assert sources == {"forked": "harness"}


def test_a_subagent_result_that_arrives_after_a_user_message_makes_it_a_steer() -> None:
    """*Prepare*: A projection that has seen a user message of a Turn, and an
        earlier Turn, but not yet the subagent result that started that Turn.
    *Do*: Add the subagent result, which sits before the user message.
    *Assert*: The user message turns from a start into a steer, as a read in
        order gives it, the event reports that change, and the history before
        the Turn is reported unchanged.
    """
    # Prepare
    earlier = [_user("ask", 0, "turn-1"), _assistant("spawned", 1, "turn-1")]
    result = _subagent_result("result", 2, "turn-2")
    meanwhile = _user("meanwhile", 3, "turn-2")
    projection = ApiHistoryProjection(SESSION_ID, [Path("/work")])
    projection.reset([*earlier, meanwhile])
    projection.take_history()
    before = {
        entry.id: entry.source
        for entry in projection.history
        if isinstance(entry, PublicMessageEntry)
    }

    # Do
    changes = projection.apply(HistoryEntryAddedEvent(entry=result))

    # Assert
    history, unchanged = projection.take_history()
    after = {
        entry.id: entry.source
        for entry in history
        if isinstance(entry, PublicMessageEntry)
    }
    assert before["meanwhile"] == "turn_start"
    assert after == _sources([*earlier, result, meanwhile])
    assert after["meanwhile"] == "turn_steer"
    assert [str(change.raw["id"]) for change in changes if change.raw] == [
        "result",
        "meanwhile",
    ]
    assert unchanged == len(earlier)


def test_a_steer_in_a_page_that_starts_mid_turn_is_still_a_steer() -> None:
    """*Prepare*: A page loaded mid-Turn, after the Turn's start, beginning
        with the model's answer.
    *Do*: Reset from that page, then apply a live steer for the same Turn;
        also read a page holding both together.
    *Assert*: The steer is projected as ``turn_steer`` both live and on a
        reset, not as ``turn_start``.
    """
    # Prepare
    answer = _assistant("a1", 5, "turn-1")
    steer = _user("steer-1", 6, "turn-1")
    projection = ApiHistoryProjection(SESSION_ID, [Path("/work")])
    projection.reset([answer])

    # Do
    projection.apply(HistoryEntryAddedEvent(entry=steer))
    live = [
        (entry.id, entry.source)
        for entry in projection.history
        if isinstance(entry, PublicMessageEntry)
    ]
    from_reset = [
        (entry.id, entry.source)
        for entry in ApiHistoryProjection(SESSION_ID, [Path("/work")]).reset([
            answer,
            steer,
        ])
        if isinstance(entry, PublicMessageEntry)
    ]

    # Assert
    expected = [("a1", "harness"), ("steer-1", "turn_steer")]
    assert live == expected
    assert from_reset == expected


def test_a_turn_start_that_arrives_before_a_mid_turn_page_still_becomes_the_start() -> (
    None
):
    """*Prepare*: A projection reset from a page starting mid-Turn with an
        assistant answer and a steer.
    *Do*: Apply the Turn's opening user message at an earlier index.
    *Assert*: The opening user message is ``turn_start`` and the later user
        message remains ``turn_steer``.
    """
    # Prepare
    start = _user("start", 4, "turn-1")
    answer = _assistant("a1", 5, "turn-1")
    steer = _user("steer-1", 6, "turn-1")
    projection = ApiHistoryProjection(SESSION_ID, [Path("/work")])
    projection.reset([answer, steer])

    # Do
    changes = projection.apply(HistoryEntryAddedEvent(entry=start))

    # Assert
    sources = {
        entry.id: entry.source
        for entry in projection.history
        if isinstance(entry, PublicMessageEntry)
    }
    assert sources == {"start": "turn_start", "a1": "harness", "steer-1": "turn_steer"}
    assert [str(change.raw["id"]) for change in changes if change.raw] == ["start"]


def test_a_live_turn_whose_first_event_is_not_an_opener_matches_a_reset() -> None:
    """*Prepare*: A Turn whose first observed entry is an assistant reply, then
        a steer (both arriving as live events, and the same two in reverse
        arrival order).
    *Do*: Apply the entries one event at a time, and also reset a fresh
        projection from them.
    *Assert*: Live ``apply`` and ``reset`` both project the user message as
        ``turn_steer`` regardless of arrival order.
    """
    # Prepare
    answer = _assistant("a1", 5, "turn-1")
    steer = _user("steer-1", 6, "turn-1")

    # Do
    in_order = _sources_from_events([answer, steer])
    out_of_order = _sources_from_events([steer, answer])
    from_reset = _sources([answer, steer])

    # Assert
    expected = {"a1": "harness", "steer-1": "turn_steer"}
    assert in_order == expected
    assert out_of_order == expected
    assert from_reset == expected


def _hook_notice(
    entry_id: str, index: int, turn_id: str, scope: str
) -> NoticeHistoryEntry:
    return NoticeHistoryEntry(
        **_base(entry_id, index, turn_id),
        level="info",
        message="hook",
        details={"kind": "hook_run_started", "scope": scope},
    )


def _hook_checkpoint(
    entry_id: str, index: int, turn_id: str, point: str
) -> CheckpointHistoryEntry:
    return CheckpointHistoryEntry(
        **_base(entry_id, index, turn_id),
        checkpoint_kind="hook_run",
        message="Hook ran",
        details={"hook": "check", "point": point, "outcome": "continue"},
    )


def test_pre_agent_hook_entries_before_a_turn_opener_do_not_make_it_a_steer() -> None:
    """Pre-turn ``pre_agent`` notices and checkpoints keep the opening prompt as ``turn_start``."""
    h1 = _hook_notice("n1", 0, "turn-1", "pre_agent")
    start = _user("start", 1, "turn-1")
    steer_hook = _hook_notice("n2", 2, "turn-1", "pre_agent")
    steer = _user("steer", 3, "turn-1")
    h2 = _hook_checkpoint("cp2", 4, "turn-2", "pre_agent_turn")
    t2_start = _user("t2-start", 5, "turn-2")
    entries = [h1, start, steer_hook, steer, h2, t2_start]
    expected = {"start": "turn_start", "steer": "turn_steer", "t2-start": "turn_start"}

    assert _sources(entries) == expected
    assert _sources_from_events(entries) == expected
    assert _sources_from_events([start, h1, steer, t2_start, h2]) == expected

    projection = ApiHistoryProjection(
        SESSION_ID, [Path("/work")], inputs_from_history=True
    )
    projection.reset([h1, start, h2, t2_start])
    assert projection.turn_input("turn-1") == "start"
    assert projection.turn_input("turn-2") == "t2-start"


def test_a_page_starting_on_a_non_pre_agent_entry_still_marks_steers() -> None:
    """Mid-turn hooks and ordinary notices/checkpoints still mark a Turn as already started."""
    non_pre_agent: list[HistoryEntry] = [
        _hook_notice("n-tool", 5, "turn-1", "pre_tool"),
        _hook_checkpoint("cp-tool", 5, "turn-1", "pre_tool_call"),
        NoticeHistoryEntry(
            **_base("n-plain", 5, "turn-1"), level="info", message="notice"
        ),
        CheckpointHistoryEntry(
            **_base("cp-compact", 5, "turn-1"),
            checkpoint_kind="compaction",
            message="Compacted",
        ),
    ]
    for first in non_pre_agent:
        entries = [first, _user("steer", 6, "turn-1")]
        assert _sources(entries) == {"steer": "turn_steer"}
        assert _sources_from_events(entries) == {"steer": "turn_steer"}
