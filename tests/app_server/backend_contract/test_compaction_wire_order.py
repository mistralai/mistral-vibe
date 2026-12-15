"""A compact reply covers a prefix of the live stream, not a second event sequence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from dataclasses import dataclass
from typing import Any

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
from vibe.app_server._session_backend_port import SessionBackendResult
from vibe.app_server._time import now_ms
from vibe.app_server._unified_harness_backend_adapter import _CompactPrefix
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import ClientProjection
from vibe.app_server.models import (
    PublicCheckpointEntry,
    PublicSessionState,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ArtifactCreatedParams,
    ClientCapabilities,
    ContextInjectParams,
    ContextInjectResponse,
    HistoryEntryAddedParams,
    HistoryEntryUpdatedParams,
    Notification,
    PublicSessionArtifact,
    SessionCompactParams,
    SessionCompactResponse,
    SessionOptions,
    SessionPinParams,
    SessionPinResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionUpdatedParams,
    TurnStartParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import MemoryJsonRpcTransport
from vibe.core.types import SessionMetadata

pytestmark = [pytest.mark.asyncio, pytest.mark.one_path]


@dataclass
class _Peer:
    client: AppServerClient
    baseline: PublicSessionState
    notifications: list[Notification]
    changed: asyncio.Event

    @property
    def session_id(self) -> str:
        return self.baseline.session.id

    async def compact(self) -> PublicSessionState:
        return SessionCompactResponse.model_validate(
            await self.client.request(
                "session/compact", SessionCompactParams(session_id=self.session_id)
            )
        ).state

    async def read(self) -> PublicSessionState:
        """The session's state, once the stream reached it."""
        state = (await read_session(self.client, self.session_id)).state
        await self.until_streamed(state.event_id)
        return state

    async def until_streamed(self, event_id: int) -> None:
        """Until the notifications up to ``event_id`` arrived: a read's reply may
        come before notifications its event ID covers, which clients then ignore.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5):
                while self.streamed < event_id:
                    await self.changed.wait()
                    self.changed.clear()
        assert self.streamed >= event_id

    @property
    def streamed(self) -> int:
        """The event ID of the last notification received."""
        if not self.notifications:
            return self.baseline.event_id
        last = self.notifications[-1].params["eventId"]
        assert isinstance(last, int)
        return last

    async def inject(self) -> str:
        reply = ContextInjectResponse.model_validate(
            await self.client.request(
                "session/context/inject",
                ContextInjectParams(
                    session_id=self.session_id,
                    input=[TextContentBlock(text="After compaction")],
                    as_message=True,
                ),
            )
        )
        (entry,) = reply.entries
        return entry.id

    async def pin(self, *, pinned: bool) -> SessionPinResponse:
        return SessionPinResponse.model_validate(
            await self.client.request(
                "session/pin",
                SessionPinParams(session_id=self.session_id, pinned=pinned),
            )
        )


@pytest_asyncio.fixture
async def peer(
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Peer]:
    # A raw peer records what was actually delivered; the SDK would resync on a gap.
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        backend_contract_mistral_api.mock(
            return_value=backend_contract_mistral_response("Answer")
        )
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        sid = started.state.session.id
        await client.request(
            "turn/start",
            TurnStartParams(session_id=sid, message=[TextContentBlock(text="Hello")]),
        )
        await until_idle(client, sid)
        baseline = (await read_session(client, sid)).state
        seen: list[Notification] = []
        changed = asyncio.Event()
        dispatch = client._dispatch

        async def record(message: dict[str, Any]) -> None:
            params = message.get("params")
            if (
                "id" not in message
                and isinstance(params, dict)
                and params.get("sessionId") == sid
                and "eventId" in params
            ):
                seen.append(Notification.model_validate(message))
                changed.set()
            await dispatch(message)

        monkeypatch.setattr(client, "_dispatch", record)
        backend_contract_mistral_api.mock(
            return_value=backend_contract_mistral_response("<summary>Summary</summary>")
        )
        yield _Peer(client, baseline, seen, changed)
    finally:
        await client.close()


def _checkpoints(state: PublicSessionState) -> list[PublicCheckpointEntry]:
    return [
        e
        for e in state.history or []
        if isinstance(e, PublicCheckpointEntry) and e.kind == "compaction"
    ]


def _check_stream(peer: _Peer, final: PublicSessionState) -> None:
    projection = ClientProjection(peer.baseline.model_copy(deep=True))
    for frame in peer.notifications:
        assert frame.params["eventId"] == projection.last_event_id + 1, (
            frame.method,
            frame.params,
        )
        projection.consume(frame)
    assert projection.last_event_id == final.event_id
    assert projection.history == final.history


async def test_next_compact_does_not_reopen_the_previous_checkpoint(
    peer: _Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first reply's completed checkpoint remains immutable across a second compact."""
    # Pipeline the next request right behind receipt of the first reply, not behind
    # delivery of notifications the reply's cursor already covers.
    first_delivered = False
    second_sent = asyncio.Event()
    send = MemoryJsonRpcTransport.send

    async def back_to_back(
        transport: MemoryJsonRpcTransport, message: dict[str, Any]
    ) -> None:
        nonlocal first_delivered
        await send(transport, message)
        if "summary" in (message.get("result") or {}) and not first_delivered:
            first_delivered = True
            await second_sent.wait()
        elif message.get("method") == "session/compact" and first_delivered:
            second_sent.set()

    monkeypatch.setattr(MemoryJsonRpcTransport, "send", back_to_back)
    async with asyncio.timeout(10):
        first = await peer.compact()
        second = await peer.compact()
    final = await peer.read()
    (old,) = _checkpoints(first)
    assert old.generation_status == "completed"
    previous, new = _checkpoints(second)
    assert previous == old
    assert new.id != old.id and new.generation_status == "completed"
    projection = ClientProjection(first.model_copy(deep=True))
    for frame in peer.notifications:
        projection.consume(frame)
    assert projection.history == final.history
    _check_stream(peer, final)


async def test_later_entry_follows_compaction_terminal_on_the_wire(
    peer: _Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later context message cannot overtake a compact's buffered terminal update."""
    ready = asyncio.Event()
    deliver = asyncio.Event()
    send = MemoryJsonRpcTransport.send

    async def slow_reply(
        transport: MemoryJsonRpcTransport, message: dict[str, Any]
    ) -> None:
        if "summary" in (message.get("result") or {}):
            ready.set()
            await deliver.wait()
        await send(transport, message)

    monkeypatch.setattr(MemoryJsonRpcTransport, "send", slow_reply)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        compact = tasks.create_task(peer.compact())
        try:
            await ready.wait()
            later = await peer.inject()
        finally:
            deliver.set()
    (checkpoint,) = _checkpoints(compact.result())

    # A read can already include the later entry. Wait for both *deliveries*,
    # not merely its read bookmark, before comparing their wire positions.
    def history_order() -> list[str]:
        order: list[str] = []
        for frame in peer.notifications:
            if frame.method == "history/entryAdded":
                entry = HistoryEntryAddedParams.model_validate(frame.params).entry
                if entry.id == later:
                    order.append("later entry")
            elif frame.method == "history/entryUpdated":
                update = HistoryEntryUpdatedParams.model_validate(frame.params)
                if update.entry_id == checkpoint.id and any(
                    op.path == "/generationStatus" and op.value == "completed"
                    for op in update.patch
                ):
                    order.append("compact terminal")
        return order

    async with asyncio.timeout(5):
        while len(set(history_order())) < 2:
            await peer.changed.wait()
            peer.changed.clear()
    assert history_order() == ["compact terminal", "later entry"]
    final = await peer.read()
    _check_stream(peer, final)


@pytest.mark.both_paths
@pytest.mark.parametrize(
    "mid_translation", [False, True], ids=["prepared", "translating"]
)
async def test_prepared_compact_replies_before_later_host_updates(
    peer: _Peer,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    mid_translation: bool,
) -> None:
    (adapter,) = opened_backends
    prepared, published = asyncio.Event(), asyncio.Event()
    publish_pin = adapter._publish_pinned_at
    marker = "warning behind prepared compact"

    if mid_translation and (path := adapter._api_path) is not None:
        update = path._root_update

        async def at_update(*args: Any) -> Any:
            if path._hold is not None and path._hold.reads_frozen:
                prepared.set()
                await published.wait()
            return await update(*args)

        monkeypatch.setattr(path, "_root_update", at_update)
    elif mid_translation:
        # The direct path numbers the held updates inside the compact request.
        translate = adapter._translate_direct_event

        async def at_event(*args: Any) -> Any:
            if adapter._direct_compaction_cursor is not None:
                prepared.set()
                await published.wait()
            return await translate(*args)

        monkeypatch.setattr(adapter, "_translate_direct_event", at_event)
    else:
        compact = adapter.compact

        async def at_preparation(
            params: SessionCompactParams,
        ) -> SessionBackendResult[SessionCompactResponse]:
            result = await compact(params)
            prepared.set()
            await published.wait()
            return result

        monkeypatch.setattr(adapter, "compact", at_preparation)

    def publish(metadata: SessionMetadata) -> None:
        if not mid_translation:
            adapter._publish_notice(marker)
        publish_pin(metadata)
        published.set()

    monkeypatch.setattr(adapter, "_publish_pinned_at", publish)
    phases: list[str] = []
    dispatch = peer.client._dispatch

    async def record(message: dict[str, Any]) -> None:
        match message:
            case {"result": {"summary": _}}:
                phases.append("compact reply")
            case {"method": "history/entryUpdated", "params": {"patch": ops}} if any(
                op.get("path") == "/generationStatus" and op.get("value") == "completed"
                for op in ops
            ):
                phases.append("terminal")
            case {"method": "warning", "params": {"warning": {"message": text}}} if (
                text == marker
            ):
                phases.append("warning")
            case {"method": "session/updated", "params": {"patch": ops}} if any(
                op.get("path") == "/pinnedAt" for op in ops
            ):
                phases.append("pin patch")
            case {"result": {"pinnedAt": _}}:
                phases.append("pin reply")
        await dispatch(message)

    monkeypatch.setattr(peer.client, "_dispatch", record)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        reply = tasks.create_task(peer.compact())
        try:
            await prepared.wait()
            pin = SessionPinResponse.model_validate(
                await peer.client.request(
                    "session/pin",
                    SessionPinParams(session_id=peer.session_id, pinned=True),
                )
            )
        finally:
            published.set()
    final = await peer.read()
    assert phases == [
        "compact reply",
        "terminal",
        *([] if mid_translation else ["warning"]),
        "pin patch",
        "pin reply",
    ]
    assert reply.result().session.pinned_at is None
    assert pin.pinned_at is not None and final.session.pinned_at == pin.pinned_at
    _check_stream(peer, final)


def _numbering_compaction(adapter: Any) -> bool:
    """Whether the compaction's held updates are being numbered for its reply."""
    path = adapter._api_path
    if path is not None:
        return path._hold is not None and path._hold.reads_frozen
    return adapter._direct_compaction_cursor is not None


def _artifact_created(session_id: str) -> ArtifactCreatedParams:
    return ArtifactCreatedParams(
        event_id=0,
        session_id=session_id,
        emitted_at=now_ms(),
        artifact=PublicSessionArtifact.model_validate({
            "id": "018f3a2b-1c2d-7e8f-9a0b-1c2d3e4f5a6b",
            "sessionId": session_id,
            "provider": "github",
            "externalKey": "github.com/mistralai/vibe/pull/7",
            "externalUrl": "https://github.com/mistralai/vibe/pull/7",
            "discoveredAt": "2026-10-18T10:00:00+00:00",
        }),
    )


async def _until_artifact(peer: _Peer) -> ArtifactCreatedParams:
    while True:
        for frame in peer.notifications:
            if frame.method == "artifacts/created":
                return ArtifactCreatedParams.model_validate(frame.params)
        await peer.changed.wait()
        peer.changed.clear()


@pytest.mark.both_paths
@pytest.mark.parametrize(
    "mid_translation", [False, True], ids=["prepared", "translating"]
)
async def test_an_artifact_announced_behind_a_compact_reply_follows_its_updates(
    peer: _Peer,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    mid_translation: bool,
) -> None:
    """An artifact announced while the compaction's updates are numbered for
    the reply, or wait for it, takes its ID after them, behind a pin made
    before it. Numbered among them, the reply would cover its ID.
    """
    (adapter,) = opened_backends
    prepared, published = asyncio.Event(), asyncio.Event()
    publish_pin = adapter._publish_pinned_at

    async def pin_then_announce() -> None:
        prepared.set()
        await published.wait()
        await adapter._services.notify(
            "artifacts/created", _artifact_created(peer.session_id)
        )

    if mid_translation:
        # Inside the held update's translation, as a PR its shell output
        # names would be announced.
        record_unseen = adapter._record_unseen_transition

        async def in_translation(previous: Any, current: Any) -> Any:
            if _numbering_compaction(adapter) and not prepared.is_set():
                await pin_then_announce()
            return await record_unseen(previous, current)

        monkeypatch.setattr(adapter, "_record_unseen_transition", in_translation)
    else:
        compact = adapter.compact

        async def at_preparation(
            params: SessionCompactParams,
        ) -> SessionBackendResult[SessionCompactResponse]:
            result = await compact(params)
            await pin_then_announce()
            return result

        monkeypatch.setattr(adapter, "compact", at_preparation)

    def publish(metadata: SessionMetadata) -> None:
        publish_pin(metadata)
        published.set()

    monkeypatch.setattr(adapter, "_publish_pinned_at", publish)
    phases: list[str] = []
    dispatch = peer.client._dispatch

    async def record(message: dict[str, Any]) -> None:
        match message:
            case {"result": {"summary": _}}:
                phases.append("compact reply")
            case {"method": "history/entryUpdated", "params": {"patch": ops}} if any(
                op.get("path") == "/generationStatus" and op.get("value") == "completed"
                for op in ops
            ):
                phases.append("terminal")
            case {"method": "session/updated", "params": {"patch": ops}} if any(
                op.get("path") == "/pinnedAt" for op in ops
            ):
                phases.append("pin patch")
            case {"method": "artifacts/created"}:
                phases.append("artifact")
        await dispatch(message)

    monkeypatch.setattr(peer.client, "_dispatch", record)
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            reply = tasks.create_task(peer.compact())
            try:
                await prepared.wait()
                await peer.pin(pinned=True)
            finally:
                published.set()
        artifact = await _until_artifact(peer)
    final = await peer.read()
    assert phases == ["compact reply", "terminal", "pin patch", "artifact"]
    assert artifact.event_id > reply.result().event_id
    _check_stream(peer, final)


@pytest.mark.both_paths
async def test_what_is_held_when_a_compact_numbers_its_updates_follows_them(
    peer: _Peer, opened_backends: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An announcement still held when the compaction's updates are numbered,
    as one an update that failed leaves held, follows them once they went out,
    numbered after the reply: not among them, and without waiting for the
    session's next update.
    """
    (adapter,) = opened_backends
    record_unseen = adapter._record_unseen_transition
    held: list[Any] = []

    async def in_translation(previous: Any, current: Any) -> Any:
        if _numbering_compaction(adapter) and not held:
            held.append(("artifacts/created", _artifact_created(peer.session_id)))
            adapter._held_announcements.extend(held)
        return await record_unseen(previous, current)

    monkeypatch.setattr(adapter, "_record_unseen_transition", in_translation)
    async with asyncio.timeout(5):
        reply = await peer.compact()
        artifact = await _until_artifact(peer)
    final = await peer.read()
    assert held
    assert adapter._held_announcements == []
    assert artifact.event_id > reply.event_id
    _check_stream(peer, final)


@pytest.mark.both_paths
async def test_a_compact_behind_an_undrained_prefix_keeps_its_held_writes(
    peer: _Peer, opened_backends: list[Any]
) -> None:
    (adapter,) = opened_backends
    # An earlier compact's prefix, which the stream has not drained yet.
    adapter._host_shell.compact_prefix = _CompactPrefix(adapter._metadata)
    async with asyncio.timeout(5):
        pin_request = asyncio.create_task(
            peer.client.request(
                "session/pin", SessionPinParams(session_id=peer.session_id, pinned=True)
            )
        )
        while not adapter._host_shell.compact_prefix.publications:
            await asyncio.sleep(0)
        await peer.compact()
        pin = SessionPinResponse.model_validate(await pin_request)
    final = await peer.read()
    assert adapter._host_shell.compact_prefix is None
    assert pin.pinned_at is not None and final.session.pinned_at == pin.pinned_at
    _check_stream(peer, final)


@pytest.mark.both_paths
async def test_read_behind_a_prepared_compact_reply_matches_the_wire(
    peer: _Peer, opened_backends: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin made while the reply waits follows its prefix; a read meanwhile lacks it."""
    (adapter,) = opened_backends
    prepared, send_reply, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    send = AppServer._send
    compact_id = f"client-{peer.client._next_request_id}"
    publish_pin = adapter._publish_pinned_at

    async def delay_reply(server: AppServer, message: dict[str, Any]) -> None:
        if message.get("id") == compact_id and "result" in message:
            prepared.set()
            await send_reply.wait()
        await send(server, message)

    def publish(metadata: SessionMetadata) -> None:
        publish_pin(metadata)
        published.set()

    monkeypatch.setattr(AppServer, "_send", delay_reply)
    monkeypatch.setattr(adapter, "_publish_pinned_at", publish)
    async with asyncio.timeout(10):
        compact = asyncio.create_task(peer.compact())
        await prepared.wait()
        pin = asyncio.create_task(peer.pin(pinned=True))
        await published.wait()
        read = await read_session(peer.client, peer.session_id)
        last_sent = peer.notifications[-1].params["eventId"]
        send_reply.set()
        reply = await compact
        pinned_at = (await pin).pinned_at
        assert (await peer.pin(pinned=False)).pinned_at is None
    final = await peer.read()
    # The read describes the stream sent so far: the pin is not in it yet.
    assert read.last_event_id == last_sent
    assert read.state.session.pinned_at is None
    updates = [
        SessionUpdatedParams.model_validate(frame.params)
        for frame in peer.notifications
        if frame.method == "session/updated"
    ]
    pin_patches = [
        (update.event_id, op.value)
        for update in updates
        for op in update.patch
        if op.path == "/pinnedAt"
    ]
    # The pin is numbered after the reply's prefix, and the live state keeps it,
    # so the unpin is announced as well.
    assert [value for _, value in pin_patches] == [pinned_at, None]
    assert pin_patches[0][0] > reply.event_id
    assert final.session.pinned_at is None
    _check_stream(peer, final)


async def test_refused_compact_keeps_previously_numbered_host_events_first(
    peer: _Peer, opened_backends: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    (adapter,) = opened_backends
    path = adapter._api_path
    entered, buffered = asyncio.Event(), asyncio.Event()
    start, release = path._compaction_start, path.release_events

    async def refuse(_instructions: str | None) -> None:
        entered.set()
        await buffered.wait()
        raise ValueError("compaction refused")

    def saw_batch(hold: Any, batch: Any) -> Any:
        result = start(hold, batch)
        if any(
            getattr(getattr(item, "payload", None), "entry", None) is not None
            for item in batch.batch.events
        ):
            buffered.set()
        return result

    def release_after_pin_updates() -> None:
        # Queue a pin and an unpin on the same loop tick as the refusal. Both
        # patches have numbers; the context entry buffered by the compact doesn't.
        metadata = adapter._metadata
        assert metadata is not None and metadata.pinned_at is None
        adapter._publish_pinned_at(
            metadata.model_copy(update={"pinned_at": "2025-01-01T00:00:00Z"})
        )
        adapter._publish_pinned_at(metadata)
        release()

    monkeypatch.setattr(path.commands, "compact", refuse)
    monkeypatch.setattr(path, "_compaction_start", saw_batch)
    monkeypatch.setattr(path, "release_events", release_after_pin_updates)
    async with asyncio.timeout(5):
        compact = asyncio.create_task(peer.compact())
        await entered.wait()
        injected = await peer.inject()
        with pytest.raises(AppServerResponseError, match="compaction refused"):
            await compact
    final = await peer.read()
    assert any(entry.id == injected for entry in final.history or [])
    assert not _checkpoints(final)
    pin_patches = [
        op.value
        for frame in peer.notifications
        if frame.method == "session/updated"
        for op in SessionUpdatedParams.model_validate(frame.params).patch
        if op.path == "/pinnedAt"
    ]
    assert (
        len(pin_patches) == 2 and pin_patches[0] is not None and pin_patches[1] is None
    )
    _check_stream(peer, final)
