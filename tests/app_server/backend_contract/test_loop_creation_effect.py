from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import HistoryEntryAdded
from vibe.app_server.models import (
    CompletedEffectState,
    GenericEffectDetail,
    PublicEffectEntry,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    SessionOptions,
)
from vibe.app_server.session import AppServerSession


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [None, "0 9 * * 1-5"])
async def test_widget_loop_creation_records_one_host_effect_and_survives_resume(
    backend_contract_persistent_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    process_services: ProcessServices,
    cron: str | None,
) -> None:
    session = await backend_contract_persistent_connection.host.open_session()
    added: list[PublicEffectEntry] = []

    async def consume() -> None:
        async for event in session.events():
            if isinstance(event, HistoryEntryAdded) and isinstance(
                event.entry, PublicEffectEntry
            ):
                added.append(event.entry)

    watching = asyncio.create_task(consume())
    try:
        loop = await session.resources.loops.create(
            "30d" if cron is None else None, "Review CI\nCheck the build.", cron=cron
        )
        async with asyncio.timeout(3):
            while not added:
                await asyncio.sleep(0.01)
        assert len(added) == 1
        entry = added[0]
        assert entry.turn_id is None
        assert entry.tool_call_id is None
        assert isinstance(entry.detail, GenericEffectDetail)
        assert entry.detail.tool_name == "vibe.cron"
        assert entry.detail.input == (
            {"action": "schedule", "interval_seconds": 2592000, "prompt": loop.prompt}
            if cron is None
            else {"action": "schedule_cron", "cron": cron, "prompt": loop.prompt}
        )
        assert isinstance(entry.state, CompletedEffectState)
        assert entry.state.display.verb == "Scheduled"
        assert "Review CI" in entry.state.display.message
        assert loop.id in entry.state.output_text
        assert session.state.latest_turn is None
        assert backend_contract_mistral_api.call_count == 0
        assert session.history == [entry]
        session_id = session.session_id
    finally:
        watching.cancel()
        await asyncio.gather(watching, return_exceptions=True)
        await session.close()

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await connection.host.resume_session(session_id)
    try:
        assert await resumed.resources.loops.list() == [loop]
        assert resumed.history == [entry]
        assert backend_contract_mistral_api.call_count == 0
    finally:
        await resumed.close()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_widget_creation_records_effect_without_interrupting_busy_turn(
    backend_contract_session: AppServerSession,
    backend_contract_mistral_api: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    session = backend_contract_session
    started, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "finished", started=started, release=release
        )
    )

    async def act() -> None:
        _ = [event async for event in session.act("Hold this turn")]

    running = asyncio.create_task(act())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        async with asyncio.timeout(3):
            while session.state.latest_turn is None:
                await asyncio.sleep(0.01)
        turn = session.state.latest_turn
        assert turn is not None
        loop = await session.resources.loops.create("30d", "Busy watch\nCheck CI.")
        async with asyncio.timeout(3):
            while not any(
                isinstance(e, PublicEffectEntry) and e.detail.tool_name == "vibe.cron"
                for e in session.history
            ):
                await asyncio.sleep(0.01)
        current_turn = session.state.latest_turn
        assert current_turn is not None
        assert current_turn.id == turn.id
        assert current_turn.status == "in_progress"
        assert await session.resources.loops.list() == [loop]
        assert backend_contract_mistral_api.call_count == 1
    finally:
        release.set()
        await running


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["record", "metadata"])
async def test_recording_failure_does_not_report_created_loop_as_failed(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    backend = opened_backends[0]
    notices: list[str] = []
    monkeypatch.setattr(
        backend, "_publish_notice", lambda message: notices.append(message)
    )

    async def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk unavailable")

    if failure == "record":
        monkeypatch.setattr(backend._session, "record_host_effect", fail)
    else:
        monkeypatch.setattr(backend, "_after_server_activity", fail)
    loop = await backend_contract_session.resources.loops.create(
        "30d", "Watch\nCheck CI."
    )
    assert await backend_contract_session.resources.loops.list() == [loop]
    if failure == "record":
        assert len(notices) == 1
        assert notices[0].startswith("The loop was created, but")
    else:
        # Session saving owns metadata failures; the already-created loop and
        # its healthy transcript append still succeed without a card warning.
        assert not notices
        async with asyncio.timeout(3):
            while not any(
                isinstance(entry, PublicEffectEntry)
                and entry.detail.tool_name == "vibe.cron"
                for entry in backend_contract_session.history
            ):
                await asyncio.sleep(0.01)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_invalid_loop_creation_records_no_effect(
    backend_contract_session: AppServerSession,
) -> None:
    session = backend_contract_session
    with pytest.raises(AppServerResponseError):
        await session.resources.loops.create("bad", "Watch\nCheck CI.")
    assert session.history == []
    assert await session.resources.loops.list() == []
