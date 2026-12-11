"""A target Session's first prompt, read from its Session API history."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CompletedTermination,
    HistoryEntry,
    InputContextMessageHistoryEntry,
    MessageHistoryEntry,
    Page,
    TextContentBlock,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    TurnState,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionTurnsListParams,
    SessionTurnsListResponse,
)
from vibe.app_server._target_runtime_session import read_first_prompt_preview
from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT
from vibe.user_content import UserDisplayContent

SESSION_ID = "session-1"
TURN_ID = "turn-1"
LEADING_ENTRIES = 60


def _base(entry_id: str, index: int, turn_id: str | None) -> dict[str, Any]:
    return {
        "id": entry_id,
        "index": index,
        "turn_id": turn_id,
        "generation_status": "complete",
        "created_at": 10 + index,
        "updated_at": 10 + index,
    }


class _Transport:
    """A Session API whose history opens with context entries no Turn owns.

    What it assumes of the runtime, as a real Desktop Session showed (160 plugin
    and skill context entries before the first prompt): those entries carry no
    Turn, and the first Turn's own entries hold the prompt.
    """

    def __init__(self, *, turns: int = 1) -> None:
        self._turns = turns
        self.requests: list[Any] = []
        self.history: list[HistoryEntry] = [
            InputContextMessageHistoryEntry(
                **_base(f"context-{index}", index, None),
                content=[TextContentBlock(text="context the runtime sent")],
            )
            for index in range(LEADING_ENTRIES)
        ]
        self.history.append(
            MessageHistoryEntry(
                **_base("user-1", LEADING_ENTRIES, TURN_ID),
                role="user",
                content=[TextContentBlock(text="persist me")],
            )
        )

    async def request(self, method: str, params: Any, response: type) -> Any:
        self.requests.append(params)
        if isinstance(params, SessionTurnsListParams):
            turns = [
                TurnState(
                    id=TURN_ID,
                    status="terminated",
                    started_at=1,
                    history_entry_ids=["user-1"],
                    termination=CompletedTermination(output=[]),
                )
            ][: self._turns]
            return SessionTurnsListResponse(page=Page(items=turns))
        assert isinstance(params, SessionHistoryListParams)
        owned = [
            entry for entry in self.history if params.turn_id in (None, entry.turn_id)
        ]
        start = int(params.page.cursor or 0)
        entries = owned[start : start + params.page.limit]
        more = start + len(entries) < len(owned)
        return SessionHistoryListResponse(
            page=Page(
                items=entries, next_cursor=str(start + len(entries)) if more else None
            )
        )


@pytest.mark.asyncio
async def test_the_first_prompt_follows_the_entries_no_turn_owns(
    tmp_path: Path,
) -> None:
    """*Prepare*: A history of 60 context entries, then the first Turn's prompt.
    *Do*: Read the first prompt.
    *Assert*: It is that prompt: the context entries do not hide it.
    """
    # Prepare
    transport = _Transport()

    # Do
    preview = await read_first_prompt_preview(transport, SESSION_ID, tmp_path)  # type: ignore[arg-type]

    # Assert
    assert preview == "persist me"


@pytest.mark.asyncio
async def test_a_session_without_a_turn_has_no_first_prompt_yet(tmp_path: Path) -> None:
    """*Prepare*: A history of context entries only, before any Turn.
    *Do*: Read the first prompt.
    *Assert*: There is none, so a later save reads it again.
    """
    # Prepare
    transport = _Transport(turns=0)
    transport.history.pop()

    # Do
    preview = await read_first_prompt_preview(transport, SESSION_ID, tmp_path)  # type: ignore[arg-type]

    # Assert
    assert preview is None


def _tool_entries() -> list[HistoryEntry]:
    return [
        ToolCallHistoryEntry(
            **_base("call-1", LEADING_ENTRIES + 1, TURN_ID),
            tool_call_id="call-1",
            tool_kind="builtin",
            name="bash",
            arguments={"command": "echo done"},
        ),
        ToolResultHistoryEntry(
            **_base("result-1", LEADING_ENTRIES + 2, TURN_ID),
            tool_call_id="call-1",
            name="bash",
            result={"output": "done"},
        ),
    ]


@pytest.mark.asyncio
async def test_the_first_prompt_projects_no_tool_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A first Turn that called a tool, after its prompt.
    *Do*: Read the first prompt.
    *Assert*: The tool entries are not projected, so the read counts none.
    """
    # Prepare
    from vibe.app_server import _unified_history_projection

    projected: list[str] = []
    monkeypatch.setattr(
        _unified_history_projection,
        "add_unified_tool_projection",
        lambda **counts: projected.append(counts["category"]),
    )
    transport = _Transport()
    transport.history.extend(_tool_entries())

    # Do
    preview = await read_first_prompt_preview(transport, SESSION_ID, tmp_path)  # type: ignore[arg-type]

    # Assert
    assert preview == "persist me"
    assert projected == []


@pytest.mark.asyncio
async def test_a_context_message_the_user_was_shown_is_still_read(
    tmp_path: Path,
) -> None:
    """*Prepare*: A first Turn started by a context message the user was shown,
    which the history shows as a user message.
    *Do*: Read the first prompt.
    *Assert*: It is that message's own text.
    """
    # Prepare
    transport = _Transport()
    transport.history.pop()
    transport.history.append(
        InputContextMessageHistoryEntry(
            **_base("context-shown", LEADING_ENTRIES, TURN_ID),
            content=[TextContentBlock(text="what the model was told")],
            annotations={
                USER_DISPLAY_CONTENT: UserDisplayContent(
                    version="1",
                    host="vibe",
                    content=[{"type": "text", "text": "what the user saw"}],
                ).model_dump(mode="json")
            },
        )
    )

    # Do
    preview = await read_first_prompt_preview(transport, SESSION_ID, tmp_path)  # type: ignore[arg-type]

    # Assert
    assert preview == "what the model was told"


@pytest.mark.asyncio
async def test_the_first_prompt_read_stops_before_the_tool_outputs_after_it(
    tmp_path: Path,
) -> None:
    """*Prepare*: A first Turn whose prompt is followed by tool entries.
    *Do*: Read the first prompt.
    *Assert*: One entry was read, so no tool output after the prompt was loaded.
    """
    # Prepare
    transport = _Transport()
    transport.history.extend(_tool_entries())

    # Do
    preview = await read_first_prompt_preview(transport, SESSION_ID, tmp_path)  # type: ignore[arg-type]

    # Assert
    assert preview == "persist me"
    assert [
        request.page.limit
        for request in transport.requests
        if isinstance(request, SessionHistoryListParams)
    ] == [1]
