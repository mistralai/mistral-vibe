"""Steering a running Turn, the same on a local and on a target Session.

The Rust CLI queues a prompt typed during a Turn, then steers it in with
``session/turn/queue/steer``; Vibe Desktop sends ``turn/steer``. On both
runtimes the app server passes the steer to the runtime's ``turn/steer``. Each
test runs once per runtime, with the same model script, and checks what the
client sees.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass
import json
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host import stored_runtime_type
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import PublicMessageEntry, TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    HistoryEntryAddedParams,
    Notification,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnQueueSteerParams,
    TurnQueueSteerResponse,
    TurnStartedParams,
    TurnSteerParams,
    TurnSteerResponse,
)

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"


@pytest.fixture(params=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The runtime the test's Session starts on."""
    if request.param == "target":
        monkeypatch.setenv(_OPT_IN, "true")
    else:
        monkeypatch.delenv(_OPT_IN, raising=False)
    return request.param


@pytest_asyncio.fixture
async def client(
    runtime: str, target_model: respx.Route, process_services: ProcessServices
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


@dataclass(frozen=True, slots=True)
class _RunningTurn:
    session_id: str
    turn_id: str
    runtime: str
    folder: Path
    events: AsyncGenerator[object]
    release: asyncio.Event


@pytest_asyncio.fixture
async def running_turn(
    client: AppServerClient,
    runtime: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> AsyncIterator[_RunningTurn]:
    """A Session whose Turn, started from the queue as the CLI starts it, waits
    for its first model reply; every later model call answers at once.
    """
    started, release = asyncio.Event(), asyncio.Event()
    first = backend_contract_gated_mistral_response(
        "Working on it.", started=started, release=release
    )
    replies = iter([first])
    target_model.mock(
        side_effect=lambda _request: (
            next(replies, None) or backend_contract_mistral_response("Noted.")
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    ).state.session
    events = client.incoming()
    try:
        await _enqueue(client, session.id, "start-1", "Start")
        turn = await _next_notification(events, "turn/started")
        await asyncio.wait_for(started.wait(), timeout=10)
        turn_id = TurnStartedParams.model_validate(turn.params).turn.id
        folder = tmp_path / "sessions" / "unified" / session.id
        yield _RunningTurn(session.id, turn_id, runtime, folder, events, release)
    finally:
        release.set()
        await events.aclose()


async def _enqueue(
    client: AppServerClient, session_id: str, entry_id: str, text: str
) -> TurnEnqueueResponse:
    """Queue a prompt as the Rust CLI does: its entry ID is its message's."""
    return TurnEnqueueResponse.model_validate(
        await client.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "idempotencyKey": entry_id,
                "entries": [
                    {
                        "role": "user",
                        "entryId": entry_id,
                        "content": [{"type": "text", "text": text}],
                    }
                ],
            }),
        )
    )


async def _next_notification(
    events: AsyncIterator[object], method: str
) -> Notification:
    while True:
        message = await asyncio.wait_for(anext(events), timeout=10)
        if isinstance(message, Notification) and message.method == method:
            return message


async def _entry_added(
    events: AsyncIterator[object], entry_id: str
) -> HistoryEntryAddedParams:
    """The ``history/entryAdded`` of ``entry_id``: the CLI's steer confirmation."""
    async with asyncio.timeout(5):
        while True:
            added = HistoryEntryAddedParams.model_validate(
                (await _next_notification(events, "history/entryAdded")).params
            )
            if added.entry.id == entry_id:
                return added


def _model_saw(model: respx.Route, text: str) -> bool:
    return any(
        text in json.dumps(json.loads(call.request.content)["messages"])
        for call in model.calls
        if call.request.url.path.endswith("/chat/completions")
    )


async def _assert_steered(
    client: AppServerClient,
    turn: _RunningTurn,
    target_model: respx.Route,
    *,
    entry_id: str,
    text: str,
) -> None:
    """The steer joined ``turn`` as the CLI and Desktop expect it to."""
    added = await _entry_added(turn.events, entry_id)
    assert isinstance(added.entry, PublicMessageEntry)
    assert (added.entry.source, added.entry.turn_id) == ("turn_steer", turn.turn_id)
    turn.release.set()
    await until_idle(client, turn.session_id)
    state = (await read_session(client, turn.session_id)).state
    users = [
        (entry.id, entry.text, entry.source, entry.turn_id)
        for entry in state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert users == [
        ("start-1", "Start", "turn_start", turn.turn_id),
        (entry_id, text, "turn_steer", turn.turn_id),
    ]
    assert [t.id for t in state.turns or []] == [turn.turn_id]
    assert state.turn_queue is not None
    assert state.turn_queue.items == []
    assert _model_saw(target_model, text)
    assert (turn.folder / "meta.json").is_file()
    assert await stored_runtime_type(turn.folder) == turn.runtime


@pytest.mark.asyncio
async def test_a_prompt_queued_during_a_turn_and_steered_joins_it(
    client: AppServerClient, running_turn: _RunningTurn, target_model: respx.Route
) -> None:
    """*Prepare*: A Session whose Turn waits for its model reply.
    *Do*: Queue a prompt, as the Rust CLI does for a prompt typed during a
        Turn, then steer it into the Turn with ``session/turn/queue/steer``.
    *Assert*: The prompt waits in the queue; the steer names it and the Turn;
        its message is added to the Turn's history as a ``turn_steer`` under
        the queued entry's ID, which is how the CLI confirms the steer; the
        Turn ends alone, with the queue empty, and the model read the prompt.
    """
    # Prepare
    turn = running_turn

    # Do
    queued = await _enqueue(client, turn.session_id, "steer-1", "Also this")
    steered = TurnQueueSteerResponse.model_validate(
        await client.request(
            "session/turn/queue/steer",
            TurnQueueSteerParams(
                session_id=turn.session_id,
                queue_item_id=queued.queue_item_id,
                expected_turn_id=turn.turn_id,
            ),
        )
    )

    # Assert
    assert queued.waits is True
    assert (steered.queue_item_id, steered.turn_id) == (
        queued.queue_item_id,
        turn.turn_id,
    )
    await _assert_steered(
        client, turn, target_model, entry_id="steer-1", text="Also this"
    )


@pytest.mark.asyncio
async def test_a_steer_joins_the_running_turn(
    client: AppServerClient, running_turn: _RunningTurn, target_model: respx.Route
) -> None:
    """*Prepare*: A Session whose Turn waits for its model reply.
    *Do*: Steer the Turn with ``turn/steer`` and a client message ID, as Vibe
        Desktop does.
    *Assert*: The steer is accepted; its message is added to the Turn's
        history as a ``turn_steer`` under the client's ID; the Turn ends alone
        and the model read the message.
    """
    # Prepare
    turn = running_turn

    # Do
    steered = TurnSteerResponse.model_validate(
        await client.request(
            "turn/steer",
            TurnSteerParams(
                session_id=turn.session_id,
                expected_turn_id=turn.turn_id,
                message=[TextContentBlock(text="Also this")],
                client_user_message_id="steer-1",
            ),
        )
    )

    # Assert
    assert steered.accepted is True
    await _assert_steered(
        client, turn, target_model, entry_id="steer-1", text="Also this"
    )
