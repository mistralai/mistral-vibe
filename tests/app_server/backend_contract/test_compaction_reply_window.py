from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import connect_backend_contract_client
from vibe.app_server import _session_api_path
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import PublicMessageEntry, TextContentBlock
from vibe.app_server.protocol import (
    ClientCapabilities,
    ContextInjectParams,
    PageRequest,
    SessionCompactParams,
    SessionCompactResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

# The direct path windows by the client's limit, the Session API path by its
# own; shorter windows than 500 entries keep the Session small.
_WINDOW = 20
_NOTES = 2 * _WINDOW


async def _older(
    client: AppServerClient, session_id: str, cursor: str | None
) -> list[object]:
    entries: list[object] = []
    while cursor is not None:
        page = SessionHistoryListResponse.model_validate(
            await client.request(
                "session/history/list",
                SessionHistoryListParams(
                    session_id=session_id, page=PageRequest(cursor=cursor, limit=100)
                ),
            )
        )
        entries = [*page.items, *entries]
        cursor = page.next_cursor
    return entries


def _notes(entries: list[object]) -> list[str]:
    return [
        block.text
        for entry in entries
        if isinstance(entry, PublicMessageEntry)
        for block in entry.content or []
        if isinstance(block, TextContentBlock) and block.text.startswith("note ")
    ]


@pytest.mark.both_paths
async def test_a_compact_reply_on_a_long_session_holds_one_history_window(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    monkeypatch.setattr(_session_api_path, "HISTORY_PAGE_WINDOW", _WINDOW)
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("<summary>Summary</summary>")
    )
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start", SessionStartParams(history_limit=_WINDOW)
            )
        )
        session_id = started.state.session.id
        for index in range(_NOTES):
            await client.request(
                "session/context/inject",
                ContextInjectParams(
                    session_id=session_id,
                    input=[TextContentBlock(text=f"note {index}")],
                    as_message=True,
                ),
            )

        reply = SessionCompactResponse.model_validate(
            await client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        assert reply.state is not None
        window = reply.state.history or []
        older = await _older(client, session_id, reply.state.history_before_cursor)
    finally:
        await client.close()

    assert len(window) <= _WINDOW
    assert reply.state.history_before_cursor is not None
    assert _notes([*older, *window]) == [f"note {i}" for i in range(_NOTES)]
