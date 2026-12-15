"""What precedes a manual compaction's start reaches clients before its checkpoint.

A client appends each added entry, and a failed compaction's reply carries no
state to repair the order, so the client keeps whatever order the wire had.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from mistralai_vibe_local_harness.protocol import RustTextContentBlock
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CheckpointHistoryEntry,
    Event,
    HistoryEntryAddedEvent,
)
from mistralai_vibe_local_harness.session_protocol import (
    SessionReadParams as HarnessSessionReadParams,
)
from mistralai_vibe_local_harness.vibe._projection import public_message_entry
from mistralai_vibe_local_harness.vibe._session_api_extensions import StreamBatch
from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_streams import SessionApiStreams, SessionBatch
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import ClientProjection
from vibe.app_server.models import PublicSessionState, TextContentBlock
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ContextInjectParams,
    ContextInjectResponse,
    Notification,
    SessionCompactParams,
    SessionCompactResponse,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [pytest.mark.asyncio]

EARLIER = "Committed before the compaction"

OUTCOMES = pytest.mark.parametrize("fails", [True, False], ids=["failed", "succeeded"])


@dataclass
class _Gate:
    """Delays or merges the Session API stream's batches; never reorders them."""

    release: asyncio.Event | None = None
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    merge: bool = False
    merged: bool = False


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> _Gate:
    """Installed before the session subscribes, so its stream goes through it."""
    state = _Gate()
    original = SessionApiStreams.__aiter__

    async def gated(self: SessionApiStreams) -> AsyncIterator[SessionBatch]:
        merged: list[SessionBatch] = []
        started = False
        async for item in original(self):
            earlier = EARLIER in repr(item.batch.events)
            if earlier and state.release is not None:
                state.arrived.set()
                await state.release.wait()
            # One Runtime update that adds the entry, then starts the compaction.
            if state.merge and not started and (merged or earlier):
                merged.append(item)
                if not _starts_compaction(item):
                    continue
                item = SessionBatch(
                    item.session_id,
                    StreamBatch(
                        events=tuple(e for batch in merged for e in batch.batch.events),
                        dropped_event_ids=tuple(
                            i for batch in merged for i in batch.batch.dropped_event_ids
                        ),
                    ),
                )
                merged.clear()
                state.merged = True
            started = started or _starts_compaction(item)
            yield item

    monkeypatch.setattr(SessionApiStreams, "__aiter__", gated)
    return state


def _starts_compaction(batch: SessionBatch) -> bool:
    return any(
        isinstance(item, Event)
        and isinstance(item.payload, HistoryEntryAddedEvent)
        and isinstance(item.payload.entry, CheckpointHistoryEntry)
        and item.payload.entry.generation_status == "generating"
        for item in batch.batch.events
    )


@dataclass
class _Peer:
    client: AppServerClient
    baseline: PublicSessionState
    notifications: list[Notification]
    changed: asyncio.Event

    @property
    def session_id(self) -> str:
        return self.baseline.session.id

    async def compact(self, *, fails: bool) -> PublicSessionState | None:
        request = self.client.request(
            "session/compact", SessionCompactParams(session_id=self.session_id)
        )
        if fails:
            with pytest.raises(AppServerResponseError):
                await request
            return None
        return SessionCompactResponse.model_validate(await request).state

    async def inject(self) -> str:
        reply = ContextInjectResponse.model_validate(
            await self.client.request(
                "session/context/inject",
                ContextInjectParams(
                    session_id=self.session_id,
                    input=[TextContentBlock(text=EARLIER)],
                    as_message=True,
                ),
            )
        )
        (entry,) = reply.entries
        return entry.id

    async def settled(self) -> PublicSessionState:
        """The state once the checkpoint's terminal update, which follows the reply,
        landed, and the stream reached it.
        """
        while True:
            state = (await read_session(self.client, self.session_id)).state
            if all(
                getattr(entry, "generation_status", None) != "in_progress"
                for entry in state.history or []
            ):
                await self.until_streamed(state.event_id)
                return state
            await asyncio.sleep(0.02)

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

    def check_stream(self, final: PublicSessionState) -> None:
        """A client following the stream ends with the server's history, in order."""
        projection = ClientProjection(self.baseline.model_copy(deep=True))
        for frame in self.notifications:
            assert frame.params["eventId"] == projection.last_event_id + 1, (
                frame.method,
                frame.params,
            )
            projection.consume(frame)
        assert projection.last_event_id == final.event_id
        assert projection.history == final.history


@pytest_asyncio.fixture
async def peer(
    gate: _Gate,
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
        yield _Peer(client, baseline, seen, changed)
    finally:
        await client.close()


@pytest.fixture
def summary(
    peer: _Peer,
    fails: bool,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    """The summarizer's answer, after the peer's first Turn: a refusal fails
    the compaction after its start.
    """
    del peer
    backend_contract_mistral_api.mock(
        return_value=httpx.Response(400, json={"message": "provider rejected summary"})
        if fails
        else backend_contract_mistral_response("<summary>Summary</summary>")
    )


def _entry_lands_before_the_start(
    adapter: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commit a context entry once the compact command holds the Runtime's
    events, before the Runtime starts the summary.
    """
    session = adapter._session
    runtime = session._runtime
    assert runtime is not None
    compact_context = runtime.compact_context

    async def entry_first(**kwargs: Any) -> Any:
        assert session._compaction is not None
        await runtime.append_public_history_entries([
            public_message_entry(
                session.session_id,
                None,
                "context-before-the-compaction",
                "user",
                [RustTextContentBlock(text=EARLIER)],
                1,
                "harness",
            )
        ])
        return await compact_context(**kwargs)

    monkeypatch.setattr(runtime, "compact_context", entry_first)


@pytest.mark.both_paths
@OUTCOMES
async def test_a_pipelined_entry_reaches_clients_before_the_checkpoint(
    peer: _Peer, summary: None, fails: bool
) -> None:
    """A context message sent right before /compact keeps its place on the client."""
    async with asyncio.timeout(15):
        injected, reply = await asyncio.gather(peer.inject(), peer.compact(fails=fails))
        final = await peer.settled()
    assert injected in [entry.id for entry in final.history or []]
    if reply is not None:
        assert reply.history == final.history
    peer.check_stream(final)


@pytest.mark.one_path
@OUTCOMES
async def test_an_entry_committed_before_compact_but_not_yet_streamed_comes_first(
    gate: _Gate, peer: _Peer, summary: None, fails: bool, opened_backends: list[Any]
) -> None:
    """The compact baseline already holds the entry; the stream has not sent it yet."""
    (adapter,) = opened_backends
    path = adapter._api_path
    hold_raised = asyncio.Event()
    take_baseline = path._compact_baseline

    async def baseline_taken(baseline: Any) -> Any:
        # The hold goes up right after this, before the stream can run again.
        hold_raised.set()
        return await take_baseline(baseline)

    path._compact_baseline = baseline_taken
    gate.release = hold_raised
    async with asyncio.timeout(15):
        inject = asyncio.create_task(peer.inject())
        await gate.arrived.wait()
        read = await adapter._session.read(
            HarnessSessionReadParams(session_id=peer.session_id, history_limit=50)
        )
        assert any(EARLIER in repr(e) for e in read.snapshot.state.history.entries)
        reply = await peer.compact(fails=fails)
        injected = await inject
        final = await peer.settled()
    assert injected in [entry.id for entry in final.history or []]
    if reply is not None:
        assert reply.history == final.history
    peer.check_stream(final)


@pytest.mark.both_paths
@OUTCOMES
async def test_an_entry_the_runtime_holds_before_the_start_comes_first(
    peer: _Peer,
    summary: None,
    fails: bool,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Runtime's own hold sends what preceded the start before the start."""
    (adapter,) = opened_backends
    _entry_lands_before_the_start(adapter, monkeypatch)
    async with asyncio.timeout(15):
        reply = await peer.compact(fails=fails)
        final = await peer.settled()
    assert EARLIER in repr(final.history)
    if reply is not None:
        assert reply.history == final.history
    peer.check_stream(final)


@pytest.mark.one_path
@OUTCOMES
async def test_an_entry_in_the_batch_that_starts_the_compaction_comes_first(
    gate: _Gate,
    peer: _Peer,
    summary: None,
    fails: bool,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the start and what follows it in a mixed batch wait for the reply."""
    (adapter,) = opened_backends
    _entry_lands_before_the_start(adapter, monkeypatch)
    gate.merge = True
    async with asyncio.timeout(15):
        reply = await peer.compact(fails=fails)
        final = await peer.settled()
    assert gate.merged
    assert EARLIER in repr(final.history)
    if reply is not None:
        assert reply.history == final.history
    peer.check_stream(final)
