"""A long session resumed through the app server keeps its older history on disk
across turns, reads and state updates.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.vibe._history import (
    HistoryEntries,
    counting_history_chunk_reads,
)
from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore
from tests.app_server._session_api_harness import api_host, use_answering_model
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import TurnCompleted
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    PageRequest,
    SessionCompactParams,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionOptions,
    SessionReadParams,
    SessionResumeParams,
    SessionStartParams,
    TurnStartParams,
)

OLD_ENTRIES = 10_000


def _options(tmp_path: Path) -> SessionOptions:
    return SessionOptions(cwd=str(tmp_path), auto_approve=True, trust_workspace=True)


def _old_entry(session_id: str, index: int) -> dict[str, Any]:
    return {
        "type": "message",
        "id": f"old-{index}",
        "sessionId": session_id,
        "createdAt": 1 + index,
        "updatedAt": 2 + index,
        "generationStatus": "completed",
        "role": "user",
        "content": [{"type": "text", "text": f"{index}:" + "x" * 100}],
    }


def _grow_history(
    storage_root: Path, session_id: str, count: int = OLD_ENTRIES
) -> None:
    store = UnifiedSessionStore(storage_root, session_id)
    stored = store.load_full_for_runtime()
    snapshot = stored.projection_state.snapshot
    old = [_old_entry(session_id, index) for index in range(count)]
    store.write_generation(
        checkpoint=stored.checkpoint,
        runtime_state=stored.runtime_state,
        projection_state=stored.projection_state.model_copy(
            update={
                "snapshot": snapshot.model_copy(
                    update={
                        "history": snapshot.history.model_copy(
                            update={"entries": old + list(snapshot.history.entries)}
                        )
                    }
                )
            }
        ),
    )


async def _turn(adapter: UnifiedHarnessBackendAdapter, text: str) -> None:
    subscription = await adapter.subscribe(
        SessionReadParams(session_id=adapter.session_id, history=PageRequest(limit=500))
    )
    events = cast(AsyncGenerator[Any], subscription.events)
    await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id, message=[TextContentBlock(text=text)]
        )
    )
    try:
        async with asyncio.timeout(15):
            async for backend_event in events:
                if isinstance(backend_event.event, TurnCompleted):
                    return
    finally:
        await events.aclose()


@pytest.mark.asyncio
async def test_paging_a_closed_session_does_not_reproject_the_tail_on_every_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """After paging deep into a session, revisit the same tail in smaller pages."""
    from vibe.app_server import _session_projection as projection

    use_answering_model(monkeypatch)
    options = _options(tmp_path)
    host = await api_host(tmp_path, options, process_services=process_services)
    try:
        started = await host.start(SessionStartParams(agent_config=options))
        session_id = started.backend.session_id
        await _turn(cast(UnifiedHarnessBackendAdapter, started.backend), "first")
    finally:
        await host.shutdown()
    _grow_history(tmp_path / "sessions", session_id, count=1200)

    host = await api_host(tmp_path, options, process_services=process_services)
    try:
        # The Harness's _host._snapshot returns the newest raw entries, not a
        # page at the cursor. Only the requested public rows need projecting.
        async def older(cursor: str) -> SessionHistoryListResponse:
            return await host.list_history(
                SessionHistoryListParams(
                    session_id=session_id, page=PageRequest(cursor=cursor, limit=40)
                )
            )

        assert (await older("old-100")).next_cursor == "old-60"
        project = projection.project_raw_history_entry
        visits = 0

        def count(*args: Any, **kwargs: Any) -> Any:
            nonlocal visits
            visits += 1
            return project(*args, **kwargs)

        monkeypatch.setattr(projection, "project_raw_history_entry", count)
        cursor = "old-1100"
        ids: list[str] = []
        for _ in range(4):
            page = await older(cursor)
            assert page.next_cursor is not None
            assert page.previous_cursor == page.items[-1].id
            ids = [entry.id for entry in page.items] + ids
            cursor = page.next_cursor
        assert ids == [f"old-{index}" for index in range(940, 1100)]
        assert visits <= 2 * len(ids)
    finally:
        await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_turns_after_a_lazy_resume_read_no_older_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A stored session with 10,000 older entries, resumed through
        the app server on a new Host, on the Session API path Desktop uses.
    *Do*: Read its latest page, then run three turns, each followed by a client.
    *Assert*: No older history chunk is read, and none stays held in memory.
    """
    # Prepare
    use_answering_model(monkeypatch)
    storage_root = tmp_path / "sessions"
    host = await api_host(
        tmp_path, _options(tmp_path), process_services=process_services
    )
    started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
    session_id = started.backend.session_id
    await _turn(cast(UnifiedHarnessBackendAdapter, started.backend), "first")
    await host.shutdown()
    _grow_history(storage_root, session_id)

    host = await api_host(
        tmp_path, _options(tmp_path), process_services=process_services
    )
    try:
        with counting_history_chunk_reads() as chunk_reads:
            resumed = await host.resume(
                SessionResumeParams(
                    session_id=session_id,
                    agent_config=_options(tmp_path),
                    history_limit=500,
                )
            )
            adapter = cast(UnifiedHarnessBackendAdapter, resumed.backend)

            # Do
            await adapter.read(
                SessionReadParams(session_id=session_id, history=PageRequest(limit=500))
            )
            for index in range(3):
                await _turn(adapter, f"turn {index}")

        # Assert
        assert adapter._api_path is not None
        assert chunk_reads == []
        stored = cast(Any, adapter._session)._runtime_for_host().stored_session()
        entries = stored.projection_state.snapshot.history.entries
        assert isinstance(entries, HistoryEntries)
        assert entries.prefix
        assert not any(chunk.loaded for chunk in entries.prefix)
    finally:
        await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_compaction_reply_after_a_lazy_resume_keeps_the_older_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A stored session with 10,000 older entries, resumed through
        the app server on a new Host, on the direct path.
    *Do*: Compact it.
    *Assert*: The reply's state still reaches the older history: either it
        holds every entry, or its page names the entry before it; no older
        history chunk is read.
    """
    # Prepare
    use_answering_model(monkeypatch)
    storage_root = tmp_path / "sessions"
    host = await api_host(
        tmp_path, _options(tmp_path), process_services=process_services
    )
    started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
    session_id = started.backend.session_id
    await _turn(cast(UnifiedHarnessBackendAdapter, started.backend), "first")
    await host.shutdown()
    _grow_history(storage_root, session_id)
    monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "false")
    host = await api_host(
        tmp_path, _options(tmp_path), process_services=process_services
    )
    try:
        resumed = await host.resume(
            SessionResumeParams(
                session_id=session_id,
                agent_config=_options(tmp_path),
                history_limit=500,
            )
        )
        adapter = cast(UnifiedHarnessBackendAdapter, resumed.backend)
        assert adapter._api_path is None

        # Do
        with counting_history_chunk_reads() as chunk_reads:
            result = await adapter.compact(SessionCompactParams(session_id=session_id))
        if result.after_response is not None:
            result.after_response()

        # Assert
        state = result.response.state
        ids = [entry.id for entry in state.history or []]
        assert chunk_reads == []
        assert "old-0" in ids or state.history_before_cursor is not None
        if "old-0" not in ids:
            first = int(ids[0].removeprefix("old-"))
            older = await host.list_history(
                SessionHistoryListParams(
                    session_id=session_id,
                    page=PageRequest(limit=1, cursor=state.history_before_cursor),
                )
            )
            assert [entry.id for entry in older.items] == [f"old-{first - 1}"]
    finally:
        await host.shutdown()
