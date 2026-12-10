from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import JsonValue
import pytest

from vibe.app_server._goal_notice_store import goal_notice_entry
from vibe.app_server._host_effect_rows import HostEffectRows, HostRow, kept_by_fork
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server._session_projection import with_app_server_entries
from vibe.app_server._unified_history_projection import project_raw_history_entry
from vibe.app_server.models import (
    GoalNoticeDetail,
    GoalStatus,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    TextContentBlock,
)


def _row(
    entry_id: str, *, created_at: int, title: str = "cron", turn_id: str | None = None
) -> dict[str, Any]:
    """A loop-creation row, as ``TargetRuntimeSession.record_host_effect`` keeps it."""
    return {
        "id": entry_id,
        "title": title,
        "turnId": turn_id,
        "createdAt": created_at,
        "updatedAt": created_at,
        "detail": {
            "kind": "tool",
            "toolName": "vibe.cron",
            "input": {},
            "display": {"summary": "Scheduled loop", "statusText": "Scheduled"},
        },
        "state": {
            "status": "completed",
            "display": {"success": True, "message": "Scheduled loop"},
        },
        "type": "effect",
        "sessionId": "s1",
        "generationStatus": "completed",
        "relatedEntryId": None,
    }


@pytest.mark.asyncio
async def test_rows_recorded_before_the_save_are_written_by_it(tmp_path: Path) -> None:
    saved = False
    store = SessionDataStore(tmp_path)
    rows = HostEffectRows(store, persistent=lambda: saved, display_roots=tuple)
    await rows.record(_row("loop-1", created_at=100))
    await rows.record(_row("loop-2", created_at=300))
    await rows.keep_before(200, kept_turns=set(), removed_turns=set())
    before_save = store.read_host_effects()

    saved = True
    await rows.persist()
    reopened = HostEffectRows(store, persistent=lambda: True, display_roots=tuple)
    await reopened.restore()

    assert before_save == []
    assert [entry.id for entry in rows.entries] == ["loop-1"]
    assert [entry.id for entry in reopened.entries] == ["loop-1"]


@pytest.mark.asyncio
async def test_a_row_recorded_again_replaces_it_in_place(tmp_path: Path) -> None:
    store = SessionDataStore(tmp_path)
    rows = HostEffectRows(store, persistent=lambda: True, display_roots=tuple)
    await rows.record(_row("loop-1", created_at=100))
    await rows.record(_row("loop-2", created_at=200))
    await rows.record(_row("loop-1", created_at=100, title="again"))
    reopened = HostEffectRows(store, persistent=lambda: True, display_roots=tuple)
    await reopened.restore()

    assert _effects(rows.entries) == [("loop-1", "again"), ("loop-2", "cron")]
    assert _effects(reopened.entries) == [("loop-1", "again"), ("loop-2", "cron")]


def _effects(entries: Sequence[HostRow]) -> list[tuple[str, str | None]]:
    """The effect rows by id and title: a message row has no title."""
    return [(e.id, e.title) for e in entries if isinstance(e, PublicEffectEntry)]


def _entry(raw: dict[str, Any]) -> PublicEffectEntry:
    (entry,) = project_raw_history_entry(raw, (), session_id="session-1")
    assert isinstance(entry, PublicEffectEntry)
    return entry


def _message(entry_id: str, turn_id: str, created_at: int) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="s1",
        turn_id=turn_id,
        created_at=created_at,
        updated_at=created_at,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="user" if entry_id.startswith("u") else "assistant",
        content=[TextContentBlock(text=entry_id)],
    )


def _goal_notice(
    notice_id: str, turn_id: str | None, created_at: int
) -> PublicNoticeEntry:
    return goal_notice_entry(
        notice_id=notice_id,
        session_id="s1",
        turn_id=turn_id,
        created_at=created_at,
        level="info",
        message="continued",
        detail=GoalNoticeDetail(
            event="continued", goal_id="g", status=GoalStatus.ACTIVE
        ),
    )


def _merged(
    history: list[PublicHistoryEntry],
    goal_notices: list[PublicNoticeEntry],
    host_effects: list[PublicEffectEntry],
) -> list[str]:
    merged = with_app_server_entries(
        history,
        has_older=False,
        goal_notices=goal_notices,
        mcp_apps=None,
        plugin_owners=None,
        host_effects=host_effects,
    )
    return [entry.id for entry in merged]


def test_rows_and_notices_before_any_turn_go_where_their_times_put_them() -> None:
    """*Prepare*: A Session with no history yet, a row and notices around it.
    *Do*: Join them to the empty history.
    *Assert*: They come in the order they were recorded.
    """
    # Prepare
    notices = [_goal_notice("n1", None, 100), _goal_notice("n2", None, 300)]
    rows = [_entry(_row("shell", created_at=200))]

    # Do
    merged = _merged([], notices, rows)

    # Assert
    assert merged == ["n1", "shell", "n2"]


def test_a_continuation_notice_heads_the_turn_before_its_worktree_row() -> None:
    """*Prepare*: A Turn with a continuation notice and a row of the same Turn.
    *Do*: Join them to the Turn's history.
    *Assert*: The notice comes before the row, as a local Session shows them.
    """
    # Prepare
    history: list[PublicHistoryEntry] = [
        _message("u1", "t1", 10),
        _message("a1", "t1", 30),
    ]
    notices = [_goal_notice("n", "t1", 25)]
    rows = [_entry(_row("worktree-t1", created_at=10, turn_id="t1"))]

    # Do
    merged = _merged(history, notices, rows)

    # Assert
    assert merged == ["u1", "n", "worktree-t1", "a1"]


@pytest.mark.parametrize(
    ("row", "cut_at", "kept"),
    [
        pytest.param(
            {"turnId": "t1", "createdAt": 50}, 10, True, id="its turn is copied"
        ),
        pytest.param(
            {"turnId": "running", "createdAt": 5}, 10, False, id="its turn is not"
        ),
    ],
)
def test_a_fork_keeps_the_rows_of_the_history_it_copies(
    row: dict[str, JsonValue], cut_at: int, kept: bool
) -> None:
    # Do
    keep = kept_by_fork({"t1"}, cut_at)

    # Assert
    assert keep({"id": "row", **row}) is kept
