"""One Session's state kept from Session API reads and stream batches."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CancelledTermination,
    CheckpointHistoryEntry,
    CompletedTermination,
    HistoryEntryAddedEvent,
    MessageHistoryEntry,
    Outcome,
    PageRequest,
    ReasoningHistoryEntry,
    RetryState,
    SessionRetryUpdatedEvent,
    SessionTokenUsage,
    SessionUsageUpdatedEvent,
    TextContentBlock,
    ToolCallHistoryEntry,
    TurnStartedEvent,
    TurnState,
    TurnTerminatedEvent,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    EventsReadParams,
    SessionReadParams,
    TurnStartParams,
    TurnStartResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    CompletedPublicTurn,
    SessionReadParams as RuntimeReadParams,
    SessionStartParams,
)
from mistralai_vibe_local_harness.vibe import UnifiedHarnessSessionBackendHost
from mistralai_vibe_local_harness.vibe._host import _core_config
from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig
from mistralai_vibe_local_harness.vibe._session_api_transport import (
    LocalSessionApiTransport,
    session_api_view_of,
)
from tests.app_server._session_api_harness import (
    StreamBatches,
    use_model_calling_one_tool,
)
from vibe.app_server._session_api_session import (
    ApiSessionState,
    _commits_reply,
    context_reading,
    final_answer,
    runtime_turn,
)
from vibe.app_server._unified_history_projection import project_raw_history_entry

_ALL = PageRequest(limit=1_000, direction="forward")


@pytest.fixture
def model_using_one_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    use_model_calling_one_tool(monkeypatch)


@pytest.mark.asyncio
async def test_batches_give_the_state_the_runtime_publishes(
    tmp_path: Path, model_using_one_tool: None
) -> None:
    """*Prepare*: A Session read through the Session API before any Turn.
    *Do*: Run a Turn that calls a tool and answers, applying each stream
        batch to the state until the Turn ends.
    *Assert*: The Session, usage, latest Turn, queue and history equal the
        Runtime's own public state, projected the same way. The context size
        matches in total only: the API does not split it into input and output.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    state = ApiSessionState(session.session_id, (tmp_path,))
    state.reset(read, extensions)

    # Do
    await transport.request(
        "app_server/session/turn/start",
        TurnStartParams(
            session_id=session.session_id, message=[TextContentBlock(text="Read a")]
        ),
        TurnStartResponse,
    )
    stream = transport.read_stream(
        EventsReadParams(
            session_id=session.session_id, after_event_id=read.last_event_id
        )
    )
    async with asyncio.timeout(5):
        async for batch in stream:
            state.apply(batch)
            if any(
                isinstance(getattr(item, "payload", None), TurnTerminatedEvent)
                for item in batch.events
            ):
                break
    await stream.aclose()  # type: ignore[attr-defined]
    await session._wait_for_pending_turns()
    runtime = (
        await session.read(
            RuntimeReadParams(session_id=session.session_id, history_limit=50)
        )
    ).snapshot.state

    # Assert
    rebuilt = state.runtime_state()
    assert rebuilt.session.model_copy(update={"context_usage": None}) == (
        runtime.session.model_copy(update={"context_usage": None})
    )
    assert rebuilt.session.context_usage is not None
    assert runtime.session.context_usage is not None
    assert rebuilt.session.context_usage.total_tokens == (
        runtime.session.context_usage.total_tokens
    )
    assert rebuilt.latest_turn == runtime.latest_turn
    assert rebuilt.turn_queue == runtime.turn_queue
    assert rebuilt.active_callbacks == runtime.active_callbacks
    assert state.history == [
        entry
        for raw in runtime.history.entries
        for entry in project_raw_history_entry(raw, (tmp_path,), session_id="session-1")
    ]
    await transport.close()
    await host.shutdown()


_POLICY_REASON_BLOCKS: JsonValue = [
    {"type": "text", "text": "policy "},
    {"type": "image", "data": "aGk=", "mimeType": "image/png"},
    {"type": "text", "text": "says no"},
]
"""A reason as the target runtime reports it: content blocks, not a string."""


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["policy says no", _POLICY_REASON_BLOCKS])
@pytest.mark.parametrize(
    ("stop_reason", "skip_reason", "reject_reason"),
    [("skipped", "policy says no", None), ("rejected", None, "policy says no")],
)
async def test_a_hook_ended_turn_keeps_its_reason_in_the_latest_turn(
    tmp_path: Path,
    output: JsonValue,
    stop_reason: Literal["skipped", "rejected"],
    skip_reason: str | None,
    reject_reason: str | None,
) -> None:
    """*Prepare*: A Session read through the Session API.
    *Do*: Apply a batch where a hook skips or rejects a Turn, with its reason
        as the local runtime (a string) or the target runtime (blocks) gives it.
    *Assert*: The latest Turn keeps the reason's text as ``skipReason`` or
        ``rejectReason``, as the Runtime's own public Turn does.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    state = ApiSessionState(session.session_id, (tmp_path,))
    state.reset(read, extensions)
    batches = StreamBatches(session.session_id)

    # Do
    state.apply(
        batches.batch(
            TurnStartedEvent(
                turn=TurnState(id="turn-1", status="running", started_at=1)
            ),
            TurnTerminatedEvent(
                turn=TurnState(
                    id="turn-1",
                    status="terminated",
                    started_at=1,
                    completed_at=2,
                    termination=CompletedTermination(
                        stop_reason=stop_reason, output=output
                    ),
                )
            ),
        )
    )

    # Assert
    turn = state.runtime_state().latest_turn
    assert isinstance(turn, CompletedPublicTurn)
    assert (turn.skip_reason, turn.reject_reason) == (skip_reason, reject_reason)
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "public_stop_reason"),
    [("iteration_limit", "limit"), ("output_limit", "length")],
)
async def test_a_turn_ended_at_a_limit_keeps_the_public_stop_reason(
    tmp_path: Path,
    stop_reason: Literal["iteration_limit", "output_limit"],
    public_stop_reason: str,
) -> None:
    """*Prepare*: A Session read through the Session API.
    *Do*: Apply a batch where a Turn ends at its iteration limit or at the output
        limit, with no Vibe turn details.
    *Assert*: The latest Turn's stop reason is ``limit`` or ``length``, as the
        Runtime's own public Turn says.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    state = ApiSessionState(session.session_id, (tmp_path,))
    state.reset(read, extensions)
    batches = StreamBatches(session.session_id)

    # Do
    state.apply(
        batches.batch(
            TurnStartedEvent(
                turn=TurnState(id="turn-1", status="running", started_at=1)
            ),
            TurnTerminatedEvent(
                turn=TurnState(
                    id="turn-1",
                    status="terminated",
                    started_at=1,
                    completed_at=2,
                    termination=CompletedTermination(
                        stop_reason=stop_reason, output="The rep"
                    ),
                )
            ),
        )
    )

    # Assert
    turn = state.runtime_state().latest_turn
    assert isinstance(turn, CompletedPublicTurn)
    assert turn.stop_reason == public_stop_reason
    await transport.close()
    await host.shutdown()


def _usage(context_tokens: int | None) -> SessionUsageUpdatedEvent:
    return SessionUsageUpdatedEvent(
        usage=SessionTokenUsage(
            input_tokens=100, output_tokens=50, cached_input_tokens=0
        ),
        context_tokens=context_tokens,
    )


def _checkpoint(kind: str, index: int) -> HistoryEntryAddedEvent:
    """A checkpoint as the local runtime sends it: a rewind is a ``custom``
    one that names its kind in an annotation, and a ``compaction_started``
    one is a compaction still generating, before its outcome is known. A
    ``failed_target_compaction`` is a failure as the target runtime records it.
    """
    annotations: dict[str, JsonValue] = {}
    details: JsonValue = None
    generation_status: Literal["generating", "complete"] = "complete"
    match kind:
        case "compaction" | "model_change":
            api_kind = kind
        case "compaction_started":
            api_kind = "compaction"
            generation_status = "generating"
        case "failed_compaction":
            api_kind = "compaction"
            details = {"error": {"code": "model_stream_failed"}}
        case "failed_target_compaction":
            api_kind = "compaction"
            details = {"outcome": "failed", "code": "model_stream_failed"}
        case _:
            api_kind = "custom"
            annotations["vibe.checkpointKind"] = kind
    return HistoryEntryAddedEvent(
        entry=CheckpointHistoryEntry(
            id=f"checkpoint-{kind}-{index}",
            index=index,
            generation_status=generation_status,
            created_at=1,
            updated_at=1,
            annotations=annotations,
            checkpoint_kind=api_kind,
            details=details,
        )
    )


def _history_entry(kind: str, index: int) -> HistoryEntryAddedEvent:
    """An entry added at ``index``: a checkpoint of ``kind``, a committed
    ``reply`` message, a ``model_call`` (a tool call of the model's), or a
    ``host_call`` (a tool entry the Host made, such as a manual shell command).
    """
    match kind:
        case "reply":
            return HistoryEntryAddedEvent(
                entry=MessageHistoryEntry(
                    id=f"assistant-{index}",
                    index=index,
                    generation_status="complete",
                    created_at=1,
                    updated_at=1,
                    role="assistant",
                    content=[TextContentBlock(text="Done")],
                )
            )
        case "model_call" | "host_call":
            action = f"action-{index}"
            return HistoryEntryAddedEvent(
                entry=ToolCallHistoryEntry(
                    id=f"effect-{action}:call",
                    index=index,
                    generation_status="complete",
                    created_at=1,
                    updated_at=1,
                    tool_call_id=f"call-{index}" if kind == "model_call" else action,
                    tool_kind="local",
                    name="bash",
                    arguments={},
                )
            )
        case _:
            return _checkpoint(kind, index)


def _context_tokens(state: ApiSessionState) -> int | None:
    usage = state.runtime_state().session.context_usage
    return None if usage is None else usage.input_tokens + usage.output_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checkpoint", "context_tokens"),
    [
        # A reply without usage, or a change of model facts or image delivery:
        # the Runtime's own state keeps its reading.
        (None, 150),
        ("rewind", 150),
        ("model_change", 150),
        ("failed_compaction", 150),
        ("failed_target_compaction", 150),
        # A compaction resets it to the all-zero reading.
        ("compaction", 0),
    ],
)
async def test_a_null_context_size_keeps_the_reading_unless_a_compaction_resets_it(
    tmp_path: Path, checkpoint: str | None, context_tokens: int
) -> None:
    """*Prepare*: A Session state that holds a reading of 150 tokens.
    *Do*: Apply a batch whose usage has no context size, with a checkpoint
        or without one.
    *Assert*: The reading is kept unless the checkpoint is a successful
        compaction, which reads zero, as the Runtime's own state does.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    state = ApiSessionState(session.session_id, (tmp_path,))
    state.reset(read, extensions)
    batches = StreamBatches(session.session_id)
    state.apply(batches.batch(_usage(150)))
    assert _context_tokens(state) == 150

    # Do
    items = [_checkpoint(checkpoint, 0)] if checkpoint is not None else []
    state.apply(batches.batch(*items, _usage(None)))

    # Assert
    assert _context_tokens(state) == context_tokens
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_kinds", "kept"),
    [
        (["rewind"], True),
        (["model_change"], True),
        ([], True),
        (["model_change", "compaction"], False),
        (["model_change", "failed_compaction"], True),
        # A compaction after the given reading replaces it with zero, which a
        # later rewind or model change keeps.
        (["compaction", "rewind"], False),
        (["compaction", "model_change"], False),
    ],
)
async def test_a_read_keeps_the_reading_it_was_given_unless_a_compaction_reset_it(
    tmp_path: Path, model_using_one_tool: None, last_kinds: list[str], kept: bool
) -> None:
    """*Prepare*: A Session with one measured Turn, and the read of it the API
        gives after a later rewind or model change, after one followed by a
        compaction, or after neither: no context size, with the checkpoints
        last in history.
    *Do*: Read it into a state given the reading shown before and the history
        position it accounts for.
    *Assert*: The state keeps that reading unless a successful compaction
        came after it, as the Runtime's own state does, and reads zero then.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    await transport.request(
        "app_server/session/turn/start",
        TurnStartParams(
            session_id=session.session_id, message=[TextContentBlock(text="Read a")]
        ),
        TurnStartResponse,
    )
    await session._wait_for_pending_turns()
    measured, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    before = ApiSessionState(session.session_id, (tmp_path,))
    before.reset(measured, extensions)
    context_tokens = measured.state.context_tokens
    history = measured.state.history
    assert context_tokens
    assert history is not None
    items = list(history.items)
    for kind in last_kinds:
        items.append(_checkpoint(kind, len(items)).entry)
    unmeasured = measured.model_copy(
        update={
            "state": measured.state.model_copy(
                update={
                    "context_tokens": None,
                    "history": history.model_copy(update={"items": items}),
                }
            )
        }
    )

    # Do
    state = ApiSessionState(
        session.session_id,
        (tmp_path,),
        context_usage=before.context_usage,
        reading_position=before.reading_position,
    )
    state.reset(unmeasured, extensions)

    # Assert
    assert _context_tokens(state) == (context_tokens if kept else 0)
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page_kinds", "followed_checkpoint", "context_tokens"),
    [
        # Entries that decide nothing leave the followed state's decision: it
        # kept the reading through a rewind, or a compaction reset it.
        (["host_call"], "rewind", 150),
        (["host_call"], "compaction", 0),
        # A compaction in the page resets a reading the followed state kept.
        (["compaction"], "rewind", 0),
        # A compaction the followed state saw leaves zero. A later keep in
        # the page holds that zero, not the size from before it.
        (["rewind"], "compaction", 0),
        (["model_change"], "compaction", 0),
        (["reply"], "compaction", 0),
        # A compaction newer than the followed state's reading, such as one
        # that ran while no stream followed the Session, replaces it with
        # zero, which a later rewind keeps.
        (["host_call", "compaction", "rewind"], "rewind", 0),
    ],
)
async def test_a_read_keeps_a_followed_reading_unless_a_compaction_reset_it(
    tmp_path: Path, page_kinds: list[str], followed_checkpoint: str, context_tokens: int
) -> None:
    """*Prepare*: A followed Session that holds a reading of 150 tokens and
        has seen a ``followed_checkpoint`` after it, outside the next read's
        page. That read reports no context size, and its page is only
        ``page_kinds``.
    *Do*: Read that page into a state given the followed reading.
    *Assert*: The reading stays unless the followed state or the page saw a
        successful compaction after it, and reads zero then.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    followed = ApiSessionState(session.session_id, (tmp_path,))
    followed.reset(read, extensions)
    batches = StreamBatches(session.session_id)
    followed.apply(batches.batch(_usage(150)))
    followed.apply(batches.batch(_checkpoint(followed_checkpoint, 0)))
    history = read.state.history
    assert history is not None
    items = [_history_entry(kind, index).entry for index, kind in enumerate(page_kinds)]
    page = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={
                    "usage": SessionTokenUsage(
                        input_tokens=100, output_tokens=50, cached_input_tokens=0
                    ),
                    "context_tokens": None,
                    "history": history.model_copy(update={"items": items}),
                }
            )
        }
    )

    # Do
    state = ApiSessionState(
        session.session_id,
        (tmp_path,),
        context_usage=followed.context_usage,
        reading_kept=followed.reading_kept,
        reading_position=followed.reading_position,
    )
    state.reset(page, extensions)

    # Assert
    assert followed.reading_kept is (followed_checkpoint != "compaction")
    assert _context_tokens(state) == context_tokens
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("position", "page_kinds", "older_entries", "context_tokens"),
    [
        # Entries newer than the reading may sit before the page, and may
        # hold a compaction: the reading is unknown and reads zero.
        (0, {5: "host_call", 6: "rewind"}, True, 0),
        # With no older entry, nothing sits before the page.
        (0, {5: "host_call", 6: "rewind"}, False, 150),
        # The page starts right after the reading: nothing is missed.
        (4, {5: "host_call", 6: "rewind"}, True, 150),
        # A reading with no position accounts for none of the page.
        (None, {0: "compaction", 1: "rewind"}, False, 0),
        (None, {0: "host_call", 1: "rewind"}, False, 150),
    ],
)
async def test_a_read_keeps_the_given_reading_only_if_the_page_shows_every_newer_entry(
    tmp_path: Path,
    position: int | None,
    page_kinds: dict[int, str],
    older_entries: bool,
    context_tokens: int,
) -> None:
    """*Prepare*: A reading of 150 tokens that accounts for the history up to
        ``position``, and a read with no context size whose page holds
        ``page_kinds`` at their positions, with or without older entries.
    *Do*: Read that page into a state given the reading and its position.
    *Assert*: The reading stays unless a compaction may come after it: one in
        the page, or entries after it the page does not show.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    history = read.state.history
    assert history is not None
    items = [_history_entry(kind, index).entry for index, kind in page_kinds.items()]
    page = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={
                    "usage": SessionTokenUsage(
                        input_tokens=100, output_tokens=50, cached_input_tokens=0
                    ),
                    "context_tokens": None,
                    "history": history.model_copy(
                        update={
                            "items": items,
                            "next_cursor": "older" if older_entries else None,
                        }
                    ),
                }
            )
        }
    )

    # Do
    state = ApiSessionState(
        session.session_id,
        (tmp_path,),
        context_usage=context_reading(150),
        reading_position=position,
    )
    state.reset(page, extensions)

    # Assert
    assert _context_tokens(state) == context_tokens
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_read_resets_a_followed_reading_for_a_compaction_it_saw_only_start(
    tmp_path: Path,
) -> None:
    """*Prepare*: A followed Session that holds a reading of 150 tokens after a
        host call, then saw a compaction start but not complete. The next
        read reports no context size, and its page shows that compaction
        complete, then a rewind.
    *Do*: Read that page into a state given the followed reading.
    *Assert*: The reading is zero: the compaction was not in the followed
        reading, and the rewind keeps the zero it left.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    followed = ApiSessionState(session.session_id, (tmp_path,))
    followed.reset(read, extensions)
    batches = StreamBatches(session.session_id)
    followed.apply(batches.batch(_history_entry("host_call", 0), _usage(150)))
    followed.apply(batches.batch(_checkpoint("compaction_started", 1)))
    history = read.state.history
    assert history is not None
    items = [
        _history_entry(kind, index).entry
        for index, kind in enumerate(["host_call", "compaction", "rewind"])
    ]
    page = read.model_copy(
        update={
            "state": read.state.model_copy(
                update={
                    "usage": SessionTokenUsage(
                        input_tokens=100, output_tokens=50, cached_input_tokens=0
                    ),
                    "context_tokens": None,
                    "history": history.model_copy(update={"items": items}),
                }
            )
        }
    )

    # Do
    state = ApiSessionState(
        session.session_id,
        (tmp_path,),
        context_usage=followed.context_usage,
        reading_kept=followed.reading_kept,
        reading_position=followed.reading_position,
    )
    state.reset(page, extensions)

    # Assert
    assert _context_tokens(followed) == 150
    assert followed.reading_position == 0
    assert _context_tokens(state) == 0
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kinds", "context_tokens"),
    [
        # The Runtime's own state keeps its reading through replies,
        # checkpoints and a failed compaction.
        (["reply", "model_change"], 150),
        (["model_change", "host_call"], 150),
        (["rewind", "failed_compaction"], 150),
        (["model_change", "reply"], 150),
        (["rewind", "model_call"], 150),
        # A compaction decides only once it completes: the entry the runtime
        # adds when it starts changes nothing, so a failed one keeps it.
        (["compaction_started"], 150),
        (["compaction_started", "failed_compaction"], 150),
        (["compaction_started", "compaction"], 0),
        # A compaction resets it, unless a committed reply, rewind or model
        # change comes after it and keeps the next reading again.
        (["model_change", "compaction"], 0),
        (["reply", "model_change", "compaction"], 0),
        (["compaction", "host_call"], 0),
        # What a later entry keeps is the compaction's zero, not the reading
        # from before it.
        (["compaction", "reply"], 0),
        (["compaction", "rewind"], 0),
        (["compaction", "model_change"], 0),
    ],
)
async def test_a_batch_keeps_the_reading_unless_a_compaction_resets_it(
    tmp_path: Path, kinds: list[str], context_tokens: int
) -> None:
    """*Prepare*: A Session state that holds a reading of 150 tokens.
    *Do*: Apply a batch whose entries are ``kinds``, in order, and whose usage
        has no context size.
    *Assert*: The reading is kept unless a successful compaction is the
        batch's last entry that decides it.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    try:
        host.configure_runtime(
            _core_config("runtime-template"),
            LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
        )
        session = await host.start(SessionStartParams(history_limit=50))
        session_id = session.session_id
        transport = LocalSessionApiTransport(session, session_api_view_of(session))
        try:
            await transport.open()
            read, extensions = await transport.read_with_extensions(
                SessionReadParams(session_id=session_id, history=_ALL)
            )
        finally:
            await transport.close()
    finally:
        await host.shutdown()
    state = ApiSessionState(session_id, (tmp_path,))
    state.reset(read, extensions)
    batches = StreamBatches(session_id)
    state.apply(batches.batch(_usage(150)))

    # Do
    entries = [_history_entry(kind, index) for index, kind in enumerate(kinds)]
    state.apply(batches.batch(*entries, _usage(None)))

    # Assert
    assert _context_tokens(state) == context_tokens


@pytest.mark.asyncio
async def test_the_retry_state_comes_from_the_api_and_ends_with_its_turn(
    tmp_path: Path,
) -> None:
    """*Prepare*: A Session read through the Session API, and a running Turn.
    *Do*: Apply a ``session_retry_updated``, a late clear naming an earlier
        call, a clear naming the retried call, the retry again, another Turn's
        end, read the state again, apply the Turn's end, then a late retry of
        the ended Turn; separately, apply a retry in a category this build does
        not know.
    *Assert*: The Runtime's ``retrying`` follows the event and the read, the
        earlier call's clear and another Turn's end keep it, its own call's
        clear and its Turn's end clear it, the late retry of the ended Turn is
        ignored, and an unknown category reads as ``unknown``.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    state = ApiSessionState(session.session_id, (tmp_path,))
    state.reset(read, extensions)
    batches = StreamBatches(session.session_id)
    retry = RetryState(
        turn_id="turn-1",
        call_id="call-1",
        category="rate_limited",
        detail="HTTP 429 Too Many Requests",
        retry_at=8_000,
        retry_attempt=2,
    )
    running = TurnState(id="turn-1", status="running", started_at=1)

    # Do
    state.apply(
        batches.batch(
            TurnStartedEvent(turn=running), SessionRetryUpdatedEvent(retrying=retry)
        )
    )
    retrying = state.runtime_state().retrying
    state.apply(batches.batch(SessionRetryUpdatedEvent(call_id="call-0")))
    after_late_clear = state.runtime_state().retrying
    state.apply(batches.batch(SessionRetryUpdatedEvent(call_id="call-1")))
    after_clear = state.runtime_state().retrying
    state.apply(batches.batch(SessionRetryUpdatedEvent(retrying=retry)))
    state.apply(
        batches.batch(
            TurnTerminatedEvent(
                turn=TurnState(
                    id="turn-0",
                    status="terminated",
                    started_at=0,
                    completed_at=1,
                    termination=CompletedTermination(),
                )
            )
        )
    )
    after_other_turn_end = state.runtime_state().retrying
    reread = ApiSessionState(session.session_id, (tmp_path,))
    reread.reset(
        read.model_copy(
            update={"state": read.state.model_copy(update={"retrying": retry})}
        ),
        extensions,
    )
    state.apply(
        batches.batch(
            TurnTerminatedEvent(
                turn=running.model_copy(
                    update={
                        "status": "terminated",
                        "completed_at": 2,
                        "termination": CompletedTermination(),
                    }
                )
            )
        )
    )
    state.apply(batches.batch(SessionRetryUpdatedEvent(retrying=retry)))
    unknown = ApiSessionState(session.session_id, (tmp_path,))
    unknown.reset(read, extensions)
    unknown.apply(
        batches.batch(
            TurnStartedEvent(turn=running),
            SessionRetryUpdatedEvent.model_validate({
                "type": "session_retry_updated",
                "retrying": {
                    "turnId": "turn-1",
                    "callId": "call-1",
                    "category": "overloaded",
                    "detail": "busy",
                    "retryAt": 1,
                    "retryAttempt": 1,
                },
            }),
        )
    )

    # Assert
    assert retrying is not None
    assert retrying.model_dump(mode="json", by_alias=True) == {
        "turnId": "turn-1",
        "callId": "call-1",
        "category": "rate_limited",
        "detail": "HTTP 429 Too Many Requests",
        "retryAt": 8_000,
        "retryAttempt": 2,
    }
    assert after_late_clear == retrying
    assert after_clear is None
    assert after_other_turn_end == retrying
    assert reread.runtime_state().retrying == retrying
    assert state.runtime_state().retrying is None
    unknown_retrying = unknown.runtime_state().retrying
    assert unknown_retrying is not None
    assert unknown_retrying.category == "unknown"
    await transport.close()
    await host.shutdown()


def _completed(output: JsonValue, stop_reason: str | None = None) -> TurnState:
    return TurnState(
        id="turn-1",
        status="terminated",
        started_at=1,
        completed_at=2,
        termination=CompletedTermination.model_validate({
            "output": output,
            "stopReason": stop_reason,
        }),
    )


@pytest.mark.parametrize(
    ("output", "stop_reason"),
    [
        (
            [
                {"type": "text", "text": "First part."},
                {"type": "image", "data": "aGk=", "mimeType": "image/png"},
                {"type": "text", "text": "Second part."},
            ],
            None,
        ),
        ([{"type": "text", "text": "First part.\n\nSecond part."}], "output_limit"),
        ("First part.\n\nSecond part.", "iteration_limit"),
    ],
)
def test_a_completed_turn_answers_with_the_text_of_its_output(
    output: JsonValue, stop_reason: str | None
) -> None:
    """*Prepare*: A Turn that completed with an answer, as content blocks or a
        string, ended normally or at a limit.
    *Do*: Take its final answer.
    *Assert*: It is the output's texts joined by a blank line, images left out.
    """
    assert final_answer(_completed(output, stop_reason)) == (
        "First part.\n\nSecond part."
    )


@pytest.mark.parametrize(
    "turn",
    [
        _completed([{"type": "text", "text": "No."}], "skipped"),
        _completed([{"type": "text", "text": "No."}], "rejected"),
        _completed([{"type": "text", "text": "Stopped."}], "repeated_tool_failure"),
        _completed([{"type": "text", "text": "Over budget."}], "budget_exhausted"),
        _completed([]),
        _completed([{"type": "text", "text": "  "}]),
        _completed([{"type": "image", "data": "aGk=", "mimeType": "image/png"}]),
        _completed(None),
        TurnState(
            id="turn-1",
            status="terminated",
            termination=CancelledTermination(
                output=[{"type": "text", "text": "partial"}]
            ),
        ),
        TurnState(id="turn-1", status="running"),
    ],
)
def test_a_turn_without_an_answer_of_its_own_has_no_final_answer(
    turn: TurnState,
) -> None:
    """*Prepare*: A Turn a hook or Core ended with a stated reason, one ended
        for a reason a newer runtime added, one whose answer has no text, one
        that was interrupted, and one still running.
    *Do*: Take its final answer.
    *Assert*: It has none, so a client falls back to what it did before.
    """
    assert final_answer(turn) is None


_QUESTION_INPUT: dict[str, JsonValue] = {
    "questions": [
        {"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}
    ]
}


def _question_batches() -> tuple[StreamBatches, ToolCallHistoryEntry]:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        ToolCallHistoryEntry,
    )

    call = ToolCallHistoryEntry(
        id="effect-question:call",
        index=0,
        turn_id="turn-1",
        generation_status="complete",
        created_at=10,
        updated_at=10,
        tool_call_id="question-1",
        tool_kind="client",
        name="ui.ask_user_question",
        arguments=_QUESTION_INPUT,
    )
    return StreamBatches("session-1"), call


def test_a_question_answered_by_another_reader_settles_from_its_result() -> None:
    """*Prepare*: A Session state that did not send the answer to a question,
        as the Session follower, which reads the Session next to the stream
        clients follow.
    *Do*: Apply the batch that resolves the question, as the runtime sends it,
        without the answer, and ends the Turn.
    *Assert*: The batch applies: the Turn's end is reported, and no settled
        question is made up without its answer.
    """
    # Prepare
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AnsweredCallbackOutcome,
        CallbackOpenedEvent,
        CallbackResolvedEvent,
        ClientToolCallback,
    )
    from vibe.app_server._session_api_session import ApiSessionState
    from vibe.app_server.models import PublicCallbackEntry

    batches, call = _question_batches()
    state = ApiSessionState("session-1", [Path("/work")])
    question = ClientToolCallback(
        id="api-question-1",
        turn_id="turn-1",
        tool_call_id="question-1",
        name="ui.ask_user_question",
        input=_QUESTION_INPUT,
    )
    state.apply(
        batches.batch(
            TurnStartedEvent(turn=TurnState(id="turn-1", status="running")),
            HistoryEntryAddedEvent(entry=call),
            CallbackOpenedEvent(callback=question),
        )
    )

    # Do
    applied = state.apply(
        batches.batch(
            CallbackResolvedEvent(
                callback_id="api-question-1", outcome=AnsweredCallbackOutcome()
            ),
            TurnTerminatedEvent(
                turn=TurnState(
                    id="turn-1", status="terminated", termination=CompletedTermination()
                )
            ),
        )
    )

    # Assert
    assert [turn.id for turn in applied.terminated_turns] == ["turn-1"]
    assert not any(isinstance(entry, PublicCallbackEntry) for entry in state.history)


def test_a_question_answered_here_settles_with_the_answer_it_sent() -> None:
    """*Prepare*: A Session state that noted the answer it sent to a question.
    *Do*: Apply the runtime's resolution, which does not carry the answer.
    *Assert*: The settled question holds the answer that was sent.
    """
    # Prepare
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AnsweredCallbackOutcome,
        CallbackOpenedEvent,
        CallbackResolvedEvent,
        ClientToolCallback,
    )
    from vibe.app_server._session_api_session import ApiSessionState
    from vibe.app_server.models import AnsweredCallbackState, PublicCallbackEntry

    batches, call = _question_batches()
    state = ApiSessionState("session-1", [Path("/work")])
    state.apply(
        batches.batch(
            TurnStartedEvent(turn=TurnState(id="turn-1", status="running")),
            HistoryEntryAddedEvent(entry=call),
            CallbackOpenedEvent(
                callback=ClientToolCallback(
                    id="api-question-1",
                    turn_id="turn-1",
                    tool_call_id="question-1",
                    name="ui.ask_user_question",
                    input=_QUESTION_INPUT,
                )
            ),
        )
    )
    answer: JsonValue = {
        "type": "user_input",
        "result": {"answers": [], "cancelled": True},
    }
    state.answering("api-question-1", answer)

    # Do
    state.apply(
        batches.batch(
            CallbackResolvedEvent(
                callback_id="api-question-1", outcome=AnsweredCallbackOutcome()
            )
        )
    )

    # Assert
    [settled] = [
        entry for entry in state.history if isinstance(entry, PublicCallbackEntry)
    ]
    assert settled.callback_id == "user-input-turn-1-question-1"
    assert isinstance(settled.state, AnsweredCallbackState)
    assert settled.state.output.model_dump(mode="json", by_alias=True) == answer


@pytest.mark.asyncio
async def test_followed_state_skips_hidden_approvals(
    tmp_path: Path, model_using_one_tool: None
) -> None:
    """*Prepare*: An ``ApiSessionState`` wired with ``ApprovalPrompts``, as on
    the target runtime where the gate opens an approval callback for every
    permission-checked call and only shows prompts it asks the user about.
    *Do*: Start a turn, open an approval callback the gate has not shown,
    then show it via ``ApprovalPrompts.ask``.
    *Assert*: While hidden, ``followed_state`` reports ``running`` with no
    open callbacks; once shown, it reports ``blocked`` with the callback ID.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        ApprovalCallback as ApiApprovalCallback,
        CallbackOpenedEvent,
    )
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server._session_follower import FollowedSessionState
    from vibe.app_server.approvals import OpenApproval, RuleAnswer
    from vibe.app_server.approvals._tools import GatedTool, ToolGate

    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    transport = LocalSessionApiTransport(session, session_api_view_of(session))
    await transport.open()
    read, extensions = await transport.read_with_extensions(
        SessionReadParams(session_id=session.session_id, history=_ALL)
    )
    prompts = ApprovalPrompts(lambda _sid, _cid: None)
    state = ApiSessionState(session.session_id, (tmp_path,), approvals=prompts)
    state.reset(read, extensions)
    batches = StreamBatches(session.session_id)

    # Do
    state.apply(
        batches.batch(
            TurnStartedEvent(turn=TurnState(id="turn-1", status="running")),
            CallbackOpenedEvent(
                callback=ApiApprovalCallback(
                    id="cb-1",
                    turn_id="turn-1",
                    tool_call_id="call-1",
                    name="file_system.bash",
                    title="Approve bash",
                    input={"command": "echo hi"},
                )
            ),
        )
    )
    while_hidden = state.followed_state()

    asking = asyncio.create_task(
        prompts.ask(
            OpenApproval(
                callback_id="cb-1",
                session_id=session.session_id,
                turn_id="turn-1",
                tool_call_id="call-1",
                tool_id="file_system.bash",
                arguments={"command": "echo hi"},
                builtin=True,
            ),
            GatedTool(gate=ToolGate.BUILTIN, route="file_system.bash"),
            RuleAnswer(decision="ask", required_permissions=(), reason="check"),
            "check",
        )
    )
    await asyncio.sleep(0)
    while_shown = state.followed_state()

    # Assert
    assert while_hidden == FollowedSessionState(
        status="running", open_callback_ids=frozenset()
    )
    assert while_shown == FollowedSessionState(
        status="blocked", open_callback_ids=frozenset({"cb-1"})
    )
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    await transport.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_failing_on_shown_listener_does_not_abort_approval_prompt() -> None:
    """*Prepare*: ``ApprovalPrompts`` with two ``on_shown`` listeners where
    the first raises an exception.
    *Do*: Call ``ask(...)``, then answer the approval.
    *Assert*: The second listener still runs and ``ask(...)`` waits for and
    returns the user's answer instead of aborting.
    """
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.approvals import OpenApproval, RuleAnswer
    from vibe.app_server.approvals._tools import GatedTool, ToolGate
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )

    prompts = ApprovalPrompts(lambda _sid, _cid: None)
    heard: list[tuple[str, str]] = []

    def broken(_sid: str, _cid: str) -> None:
        raise RuntimeError("listener failed")

    prompts.on_shown(broken)
    prompts.on_shown(lambda sid, cid: heard.append((sid, cid)))

    asking = asyncio.create_task(
        prompts.ask(
            OpenApproval(
                callback_id="cb-1",
                session_id="s-1",
                turn_id="turn-1",
                tool_call_id="call-1",
                tool_id="file_system.bash",
                arguments={"command": "echo hi"},
                builtin=True,
            ),
            GatedTool(gate=ToolGate.BUILTIN, route="file_system.bash"),
            RuleAnswer(decision="ask", required_permissions=(), reason="check"),
            "check",
        )
    )
    await asyncio.sleep(0)

    assert not asking.done()
    assert heard == [("s-1", "cb-1")]
    assert prompts.answer(
        "cb-1",
        ApprovalCallbackOutput(
            decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
        ),
    )
    answer = await asking
    assert answer.choice == "approve"


def test_session_api_open_question_callback_tolerates_unknown_fields() -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        CallbackOpenedEvent,
        ClientToolCallback,
    )
    from vibe.app_server._session_api_session import ApiSessionState
    from vibe.app_server.models import (
        PublicCallbackEntry,
        UserInputCallbackDetail,
        validate_history_entry,
    )

    batches, call = _question_batches()
    state = ApiSessionState("session-1", [Path("/work")])
    question = ClientToolCallback(
        id="api-question-1",
        turn_id="turn-1",
        tool_call_id="question-1",
        name="ui.ask_user_question",
        input={
            "questions": [
                {
                    "question": "Enqueue the PR?",
                    "context": "CI is green.",
                    "options": [{"label": "Yes", "recommended": True}, {"label": "No"}],
                }
            ],
            "futureRequestField": True,
        },
    )
    state.apply(
        batches.batch(
            TurnStartedEvent(turn=TurnState(id="turn-1", status="running")),
            HistoryEntryAddedEvent(entry=call),
            CallbackOpenedEvent(callback=question),
        )
    )

    raw = state.open_callback_entry(question)
    assert raw is not None
    callback = validate_history_entry(raw)
    assert isinstance(callback, PublicCallbackEntry)
    assert isinstance(callback.detail, UserInputCallbackDetail)
    assert callback.detail.request.questions[0].question == "Enqueue the PR?"


@pytest.mark.parametrize(
    ("details", "start_is_input", "expected"),
    [
        pytest.param({"inputEntryId": "queued-1"}, True, "queued-1", id="queued"),
        pytest.param({}, True, "first-1", id="shown start"),
        pytest.param({}, False, None, id="hidden start"),
    ],
)
def test_a_turn_without_an_input_in_history_answers_its_details_then_its_start(
    details: dict[str, JsonValue], start_is_input: bool, expected: str | None
) -> None:
    """*Prepare*: A Turn whose details may name its queued prompt, and whose
        first entry may be no user message Vibe shows.
    *Do*: Build Vibe's Turn with no input worked out from history.
    *Assert*: The details' input wins, then the first entry when it is a shown
        user message; a Turn Vibe's hidden prompt started names none, as on
        the local runtime.
    """
    # Prepare
    turn = TurnState(
        id="turn-1", status="running", started_at=1, history_entry_ids=["first-1"]
    )

    # Do
    raw = runtime_turn(
        turn, "session-1", details, fallback_started_at=0, start_is_input=start_is_input
    )

    # Assert
    assert raw["inputEntryId"] == expected


@pytest.mark.parametrize("entry_kind", ["message", "reasoning"])
@pytest.mark.parametrize(
    ("outcome", "annotations", "expected"),
    [
        pytest.param(None, {}, True, id="committed"),
        pytest.param(Outcome(cause="interrupt"), {}, False, id="outcome interrupt"),
        pytest.param(Outcome(cause="retry"), {}, False, id="outcome retry"),
        pytest.param(
            Outcome.model_validate({"type": "future_type"}),
            {},
            True,
            id="unknown outcome type",
        ),
        pytest.param(
            None,
            {"vibe.outcome": {"type": "discarded", "cause": "interrupt"}},
            False,
            id="annotation discarded",
        ),
    ],
)
def test_commits_reply_excludes_discarded_entries(
    entry_kind: Literal["message", "reasoning"],
    outcome: Outcome | None,
    annotations: dict[str, JsonValue],
    expected: bool,
) -> None:
    entry: MessageHistoryEntry | ReasoningHistoryEntry = (
        MessageHistoryEntry(
            id="msg-1",
            index=1,
            turn_id="turn-1",
            created_at=1,
            updated_at=1,
            generation_status="complete",
            role="assistant",
            content=[TextContentBlock(text="answer")],
            outcome=outcome,
            annotations=annotations,
        )
        if entry_kind == "message"
        else ReasoningHistoryEntry(
            id="reason-1",
            index=1,
            turn_id="turn-1",
            created_at=1,
            updated_at=1,
            generation_status="complete",
            text="thinking",
            outcome=outcome,
            annotations=annotations,
        )
    )

    assert _commits_reply(entry) is expected
