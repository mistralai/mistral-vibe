"""What a ``session/read`` on the Session API path costs the event loop."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

import pytest

from tests.app_server._session_api_harness import (
    ApiAdapter,
    api_adapter,
    api_host,
    forwarding,
    until,
    use_answering_model,
)
from vibe.app_server import _session_api_projection, _session_projection
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import TurnCompleted
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import SessionReadParams, TurnStartParams


async def _answered_session(harness: ApiAdapter, forwarded: list[Any]) -> None:
    adapter = harness.adapter
    for prompt in ("first", "second"):
        done = sum(isinstance(e.event, TurnCompleted) for e in forwarded)
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text=prompt)]
            )
        )
        await until(
            lambda done=done: (
                sum(isinstance(e.event, TurnCompleted) for e in forwarded) > done
            )
        )
    await adapter.flush_events()


def _recording_projection(
    monkeypatch: pytest.MonkeyPatch, module: Any = _session_api_projection
) -> list[threading.Thread]:
    threads: list[threading.Thread] = []
    project = module.project_raw_history_entry

    def recording(raw: Any, display_roots: Any, *, session_id: str) -> Any:
        threads.append(threading.current_thread())
        return project(raw, display_roots, session_id=session_id)

    monkeypatch.setattr(module, "project_raw_history_entry", recording)
    return threads


@pytest.mark.asyncio
async def test_a_read_projects_the_history_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A session on the Session API path with two answered Turns.
    *Do*: Read it with a history projection that records its thread.
    *Assert*: The read projected its entries, none on the event loop's thread.
    """
    # Prepare
    use_answering_model(monkeypatch)
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness) as forwarded,
    ):
        await _answered_session(harness, forwarded)
        threads = _recording_projection(monkeypatch)

        # Do
        read = await harness.adapter.read(
            SessionReadParams(session_id=harness.adapter.session_id)
        )

    # Assert
    assert read.state.history
    assert threads
    assert threading.main_thread() not in threads


@pytest.mark.asyncio
async def test_a_second_read_reuses_the_projection_of_unchanged_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A session on the Session API path with two answered Turns,
        read once.
    *Do*: Read it again, counting history projections.
    *Assert*: The second read projected nothing again and returned the same
        history.
    """
    # Prepare
    use_answering_model(monkeypatch)
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness) as forwarded,
    ):
        await _answered_session(harness, forwarded)
        params = SessionReadParams(session_id=harness.adapter.session_id)
        first = await harness.adapter.read(params)
        threads = _recording_projection(monkeypatch)

        # Do
        second = await harness.adapter.read(params)

    # Assert
    assert threads == []
    assert second.state.history == first.state.history


@pytest.mark.asyncio
async def test_a_read_of_a_closed_session_projects_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A stored session with two answered Turns, no longer open.
    *Do*: Read it from a new Host with a history projection that records its
        thread.
    *Assert*: The read projected its entries, none on the event loop's thread.
    """
    # Prepare
    use_answering_model(monkeypatch)
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness) as forwarded,
    ):
        await _answered_session(harness, forwarded)
        session_id = harness.adapter.session_id
    host = await api_host(tmp_path, process_services=process_services)
    threads = _recording_projection(monkeypatch, _session_projection)

    # Do
    try:
        read = await host.read(SessionReadParams(session_id=session_id))
    finally:
        await host.shutdown()

    # Assert
    assert read.state.history
    assert threads
    assert threading.main_thread() not in threads
