"""Manual compaction and replacing or deleting the attached session exclude
each other.

Adopting a replacement, or deleting the session, shuts the attached session
down, which would cancel a compaction running on it. Whichever comes second is
refused with ``conflict``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    read_session,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import PublicCheckpointEntry, PublicMessageEntry
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    SessionCompactParams,
    SessionCompactResponse,
    SessionDeleteParams,
    SessionForkParams,
    SessionHistoryClearParams,
    SessionRewindParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.session import AppServerSession

pytestmark = pytest.mark.both_paths

type _Request = Callable[
    [AppServerClient, str, str], Coroutine[Any, Any, dict[str, Any]]
]


@dataclass(frozen=True)
class _Replacement:
    """A request replacing the attached session, and the Host call it awaits."""

    host_method: str
    request: _Request


_REPLACEMENTS = [
    pytest.param(
        _Replacement(
            "fork",
            lambda client, session_id, _entry_id: client.request(
                "session/fork",
                SessionForkParams(source_session_id=session_id, attach=True),
            ),
        ),
        id="fork",
    ),
    pytest.param(
        _Replacement(
            "start",
            lambda client, _session_id, _entry_id: client.request("session/start"),
        ),
        id="start",
    ),
    pytest.param(
        _Replacement(
            "clear_history",
            lambda client, session_id, _entry_id: client.request(
                "session/history/clear",
                SessionHistoryClearParams(session_id=session_id),
            ),
        ),
        id="history-clear",
    ),
    pytest.param(
        _Replacement(
            "rewind_fork",
            lambda client, session_id, entry_id: client.request(
                "session/rewind",
                SessionRewindParams(
                    session_id=session_id, entry_id=entry_id, inplace=False
                ),
            ),
        ),
        id="rewind-fork",
    ),
]

_DELETE = pytest.param(
    _Replacement(
        "delete",
        lambda client, session_id, _entry_id: client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        ),
    ),
    id="delete",
)


@dataclass(frozen=True)
class _Summarizer:
    started: asyncio.Event
    release: asyncio.Event


@pytest_asyncio.fixture
async def summarizer(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> AsyncIterator[_Summarizer]:
    """Two finished Turns, then a model that summarizes once released."""
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Answer")
    )
    for prompt in ("First", "Second"):
        _ = [event async for event in session.act(prompt, f"user-{prompt}")]
    summarizer = _Summarizer(asyncio.Event(), asyncio.Event())

    async def summarize(_request: httpx.Request) -> httpx.Response:
        summarizer.started.set()
        await summarizer.release.wait()
        return backend_contract_mistral_response("<summary>Ordered summary</summary>")

    backend_contract_mistral_api.mock(side_effect=summarize)
    try:
        yield summarizer
    finally:
        summarizer.release.set()


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every frame the server sends the test's clients."""
    messages: list[dict[str, Any]] = []
    dispatch = AppServerClient._dispatch

    async def record(client: AppServerClient, message: dict[str, Any]) -> None:
        messages.append(message)
        await dispatch(client, message)

    monkeypatch.setattr(AppServerClient, "_dispatch", record)
    return messages


def _second_prompt_id(session: AppServerSession) -> str:
    """Where a rewind to a fork cuts: the fork keeps the first Turn."""
    return next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.text == "Second"
    )


def _announced_checkpoints(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        message
        for message in messages
        if message.get("method") == "history/entryAdded"
        and message["params"]["entry"].get("kind") == "compaction"
    ]


def _outcome(task: asyncio.Task[dict[str, Any]]) -> str:
    if not task.done():
        return "pending"
    if task.cancelled():
        return "cancelled"
    if isinstance(error := task.exception(), AppServerResponseError):
        return f"{error.error.code.value}: {error.error.message}"
    return "ok" if error is None else repr(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", _REPLACEMENTS)
async def test_compaction_is_refused_while_the_session_is_being_replaced(
    replacement: _Replacement,
    summarizer: _Summarizer,
    monkeypatch: pytest.MonkeyPatch,
    wire: list[dict[str, Any]],
    opened_backends: list[Any],
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
) -> None:
    """*Prepare*: Hold a replacement after its Host call, before it is adopted.
    *Do*: Request a manual compaction of the attached session meanwhile.
    *Assert*: It is refused before the engine starts and the replacement wins.
    """
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client
    session_id = session.session_id
    entry_id = _second_prompt_id(session)
    root = opened_backends[0]
    assert root.session_id == session_id
    held, release = asyncio.Event(), asyncio.Event()
    host_call = getattr(UnifiedHarnessBackendHostAdapter, replacement.host_method)

    async def held_host_call(*args: Any, **kwargs: Any) -> Any:
        result = await host_call(*args, **kwargs)
        held.set()
        await release.wait()
        return result

    monkeypatch.setattr(
        UnifiedHarnessBackendHostAdapter, replacement.host_method, held_host_call
    )
    replace = asyncio.create_task(replacement.request(client, session_id, entry_id))
    compact: asyncio.Task[dict[str, Any]] | None = None
    waits: list[asyncio.Task[Any]] = []
    try:
        waits.append(held_wait := asyncio.create_task(held.wait()))
        await asyncio.wait(
            {held_wait, replace}, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        assert held.is_set(), f"replacement: {_outcome(replace)}"
        wire.clear()
        compact = asyncio.create_task(
            client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        waits.append(engine := asyncio.create_task(summarizer.started.wait()))
        await asyncio.wait(
            {compact, engine}, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        refused_first = compact.done() and not summarizer.started.is_set()
        release.set()
        replaced = await asyncio.wait_for(replace, timeout=5)
        summarizer.release.set()
        await asyncio.wait_for(asyncio.gather(compact, return_exceptions=True), 5)
        outcome = (
            f"compact: {_outcome(compact)}; engine started: "
            f"{summarizer.started.is_set()}; running checkpoints announced: "
            f"{len(_announced_checkpoints(wire))}"
        )

        assert refused_first, outcome
        assert isinstance(error := compact.exception(), AppServerResponseError)
        assert error.error.code is ProtocolErrorCode.CONFLICT, outcome
        assert _announced_checkpoints(wire) == [], outcome
        assert replaced["state"]["session"]["id"] != session_id
        assert not root.compacting
        stored = (await read_session(client, session_id)).state
        assert not any(
            isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
            for entry in stored.history or []
        )
    finally:
        release.set()
        summarizer.release.set()
        for task in waits:
            task.cancel()
        requests = [task for task in (replace, compact) if task is not None]
        for task in requests:
            if not task.done():
                task.cancel()
        await asyncio.gather(*waits, *requests, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after_host_delete", "request_cancelled"),
    [(False, False), (True, False), (True, True)],
    ids=["before-host-delete", "after-host-delete", "request-cancelled"],
)
async def test_compaction_is_refused_while_the_session_is_being_deleted(
    after_host_delete: bool,
    request_cancelled: bool,
    summarizer: _Summarizer,
    monkeypatch: pytest.MonkeyPatch,
    wire: list[dict[str, Any]],
    opened_backends: list[Any],
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
) -> None:
    """*Prepare*: Hold a delete of the attached session before or after its Host
        call removes the session, its request still waiting or cancelled.
    *Do*: Request a manual compaction of the session meanwhile.
    *Assert*: It is refused before the engine starts and the delete finishes.
    """
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client
    session_id = session.session_id
    root = opened_backends[0]
    assert root.session_id == session_id
    held, release = asyncio.Event(), asyncio.Event()
    servers: list[AppServer] = []
    requests: list[asyncio.Task[Any]] = []
    delete_now = AppServer._delete_session_now
    host_delete = UnifiedHarnessBackendHostAdapter.delete

    async def capturing_delete_now(
        server: AppServer, raw_params: dict[str, Any]
    ) -> Any:
        task = asyncio.current_task()
        assert task is not None
        servers.append(server)
        requests.append(task)
        return await delete_now(server, raw_params)

    async def held_host_delete(
        host: UnifiedHarnessBackendHostAdapter, params: SessionDeleteParams
    ) -> Any:
        if not after_host_delete:
            held.set()
            await release.wait()
        result = await host_delete(host, params)
        if after_host_delete:
            held.set()
            await release.wait()
        return result

    monkeypatch.setattr(AppServer, "_delete_session_now", capturing_delete_now)
    monkeypatch.setattr(UnifiedHarnessBackendHostAdapter, "delete", held_host_delete)
    delete = asyncio.create_task(
        client.request("session/delete", SessionDeleteParams(session_id=session_id))
    )
    compact: asyncio.Task[dict[str, Any]] | None = None
    waits: list[asyncio.Task[Any]] = []
    try:
        waits.append(held_wait := asyncio.create_task(held.wait()))
        await asyncio.wait(
            {held_wait, delete}, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        assert held.is_set(), f"delete: {_outcome(delete)}"
        [server] = servers
        if request_cancelled:
            # The delete goes on without its request, as when its client leaves.
            requests[0].cancel()
            await asyncio.wait(requests, timeout=5)
        wire.clear()
        compact = asyncio.create_task(
            client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        waits.append(engine := asyncio.create_task(summarizer.started.wait()))
        await asyncio.wait(
            {compact, engine}, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        refused_first = compact.done() and not summarizer.started.is_set()
        release.set()
        await asyncio.wait(tuple(server._backend_deletes), timeout=5)
        summarizer.release.set()
        await asyncio.wait_for(asyncio.gather(compact, return_exceptions=True), 5)
        outcome = (
            f"compact: {_outcome(compact)}; engine started: "
            f"{summarizer.started.is_set()}; running checkpoints announced: "
            f"{len(_announced_checkpoints(wire))}"
        )

        assert refused_first, outcome
        assert isinstance(error := compact.exception(), AppServerResponseError)
        assert error.error.code is ProtocolErrorCode.CONFLICT, outcome
        assert _announced_checkpoints(wire) == [], outcome
        assert not server._backend_deletes
        assert server._root is None
        assert not root.compacting
        if not request_cancelled:
            assert await asyncio.wait_for(delete, timeout=5) == {}
    finally:
        release.set()
        summarizer.release.set()
        for task in waits:
            task.cancel()
        pending = [task for task in (delete, compact) if task is not None]
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*waits, *pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [*_REPLACEMENTS, _DELETE])
async def test_the_session_cannot_be_replaced_while_compacting(
    replacement: _Replacement,
    summarizer: _Summarizer,
    backend_contract_persistent_session: AppServerSession,
    backend_contract_persistent_connection: BackendContractConnection,
) -> None:
    """*Prepare*: Start a manual compaction and hold its summary.
    *Do*: Request a replacement or a delete of the attached session meanwhile.
    *Assert*: It is refused and the compaction completes on the same session.
    """
    session = backend_contract_persistent_session
    client = backend_contract_persistent_connection.client
    session_id = session.session_id
    entry_id = _second_prompt_id(session)
    compact = asyncio.create_task(
        client.request("session/compact", SessionCompactParams(session_id=session_id))
    )
    try:
        await asyncio.wait_for(summarizer.started.wait(), timeout=5)

        with pytest.raises(AppServerResponseError) as refused:
            await asyncio.wait_for(
                replacement.request(client, session_id, entry_id), timeout=5
            )

        assert refused.value.error.code is ProtocolErrorCode.CONFLICT
        summarizer.release.set()
        compacted = SessionCompactResponse.model_validate(
            await asyncio.wait_for(compact, timeout=5)
        )
        assert compacted.summary == "Ordered summary"
        assert compacted.state.session.id == session_id
    finally:
        summarizer.release.set()
        await asyncio.wait_for(asyncio.gather(compact, return_exceptions=True), 5)
