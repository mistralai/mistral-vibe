"""A page of older history advances the resource's cursor only once it is applied."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest

from vibe.app_server._session_resources import SessionResource
from vibe.app_server.events import ClientProjection
from vibe.app_server.models import (
    IdleSessionStatus,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    PublicSession,
    PublicSessionState,
    TextContentBlock,
)
from vibe.app_server.protocol import SessionHistoryListResponse


def _message(entry_id: str, text: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="session-1",
        role="user",
        content=[TextContentBlock(text=text)],
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        created_at=1,
        updated_at=1,
    )


def _resource(page: Sequence[PublicMessageEntry]) -> tuple[Any, ClientProjection]:
    state = PublicSessionState(
        event_id=0,
        session=PublicSession(
            id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
        ),
        history=[],
        turns=[],
        active_callbacks=[],
        history_before_cursor="c0",
    )
    projection = ClientProjection(state)
    projection.prepend_history_page([_message("user-2", "held")])

    async def fetch(**_: Any) -> SessionHistoryListResponse:
        return SessionHistoryListResponse(items=list(page), next_cursor="c1")

    resource = cast(Any, object.__new__(SessionResource))
    resource._state = SimpleNamespace(state=state, projection=projection)
    resource._fetch_history_page = fetch
    return resource, projection


@pytest.mark.asyncio
async def test_the_cursor_moves_back_with_the_page_it_answers() -> None:
    resource, projection = _resource([_message("user-1", "older")])

    await resource.load_before("c0")

    assert [entry.id for entry in projection.history] == ["user-1", "user-2"]
    assert resource._state.state.history_before_cursor == "c1"


@pytest.mark.asyncio
async def test_a_page_that_cannot_be_applied_leaves_the_cursor_where_it_was() -> None:
    resource, projection = _resource([_message("user-2", "different")])

    with pytest.raises(ValueError, match="Conflicting paged history entry"):
        await resource.load_before("c0")

    assert resource._state.state.history_before_cursor == "c0"
    assert [entry.id for entry in projection.history] == ["user-2"]
