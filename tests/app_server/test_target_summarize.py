from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Literal, Self
from unittest.mock import AsyncMock, MagicMock, PropertyMock

from mistralai.vibe.harness.app_server.session.models.content import TextContentBlock
from mistralai.vibe.harness.app_server.session.models.history import (
    CapabilityContextMessageHistoryEntry,
    CheckpointHistoryEntry,
    MessageHistoryEntry,
)
from mistralai.vibe.harness.app_server.session.models.state import (
    CompletedTermination,
    SessionState,
    TurnState,
)
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime.session.background_processes import (
    ProcessControlError,
)
import pytest

from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_summarize import check_summarizable, summarize
from vibe.app_server._vibe_annotations import CHECKPOINT_KIND
from vibe.app_server.protocol import ProtocolErrorCode


def _msg(
    entry_id: str,
    index: int,
    turn_id: str,
    role: Literal["user", "assistant"],
    text: str,
) -> MessageHistoryEntry:
    return MessageHistoryEntry(
        id=entry_id,
        index=index,
        turn_id=turn_id,
        created_at=1000 + index * 100,
        updated_at=1000 + index * 100,
        generation_status="complete",
        role=role,
        content=[TextContentBlock(text=text)],
    )


def _turn(turn_id: str, entry_ids: list[str]) -> TurnState:
    return TurnState(
        id=turn_id,
        status="terminated",
        termination=CompletedTermination(),
        history_entry_ids=entry_ids,
    )


def _seed(
    role: Literal["user", "assistant"],
    text: str,
    *,
    source: Literal["history", "injection"] = "history",
    context: bool = False,
) -> core_protocol.ConversationMessage:
    if role == "user":
        msg: core_protocol.UserMessage | core_protocol.AssistantMessage = (
            core_protocol.UserMessage(
                content=[core_protocol.TextContentBlock(text=text)], context=context
            )
        )
    else:
        msg = core_protocol.AssistantMessage(
            content=[core_protocol.TextContentBlock(text=text)]
        )
    return core_protocol.ConversationMessage(source=source, message=msg)


def _first_text(msg: core_protocol.ConversationMessage) -> str:
    assert isinstance(msg.message, core_protocol.UserMessage)
    block = msg.message.content[0]
    assert isinstance(block, core_protocol.TextContentBlock)
    return block.text


class _Page:
    def __init__(self, items: list[Any]) -> None:
        self.items = items

    def model_copy(self, *, update: dict[str, Any]) -> Self:
        return type(self)(update.get("items", self.items))


def _make_execution(
    *,
    entries: list[Any],
    turns: list[TurnState],
    seed_messages: list[core_protocol.ConversationMessage],
    active_turn_id: str | None = None,
    background_processes: list[Any] | None = None,
) -> tuple[Any, MagicMock]:
    session_meta = MagicMock()
    session_meta.model_copy.side_effect = lambda **kw: session_meta
    state = MagicMock(spec=SessionState)
    state.active_turn_id = active_turn_id
    state.active_callbacks = []
    state.background_processes = list(background_processes or ())
    state.history = _Page(entries)
    state.turns = _Page(turns)
    state.session = session_meta
    state.usage = MagicMock()
    state.context_tokens = 100

    def _copy(*, update: dict[str, Any] | None = None) -> Any:
        nxt = MagicMock(spec=SessionState)
        for attr in (
            "active_turn_id",
            "active_callbacks",
            "background_processes",
            "history",
            "turns",
            "session",
            "usage",
            "context_tokens",
        ):
            setattr(nxt, attr, getattr(state, attr))
        for k, v in (update or {}).items():
            setattr(nxt, k, v)
        return nxt

    state.model_copy.side_effect = _copy
    record = MagicMock(state=state, agent_config=None, save=AsyncMock())
    record._require_state.side_effect = lambda: record.state

    seed = core_protocol.ConversationSeed(messages=seed_messages)
    draft = MagicMock()
    draft.base_config.model_copy.return_value = draft.base_config
    draft.config.model_copy.return_value = draft.config
    draft.config.model_dump_json.return_value = "{}"
    draft.event_producer.id_epoch = "e0"
    draft.event_producer.next_batch_sequence = 1
    draft.completion_history = MagicMock()
    pending_cmd = MagicMock(completion_history=MagicMock())
    pending_cmd.model_copy.side_effect = lambda *, update: SimpleNamespace(
        completion_history=update.get("completion_history")
    )
    draft.pending_command = pending_cmd

    old_core = MagicMock()
    tx = MagicMock(_core=old_core, _save=AsyncMock())
    tx.export_conversation.return_value = seed
    tx._state.copy_for_commit.return_value = draft

    runtime = MagicMock(
        has_queued_commands=False,
        has_pending_model_input=False,
        children_working=False,
        rewindable=True,
        retry_publications=AsyncMock(),
        wait_until_rewindable=AsyncMock(),
        stop_background_processes=AsyncMock(return_value=[]),
        export_for_fork=AsyncMock(return_value=(seed, ())),
        _transaction=tx,
        _input_lock=asyncio.Lock(),
    )
    return SimpleNamespace(
        _runtime=runtime, _rewind_running=False, record=record
    ), old_core


def _patch_core(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], list[dict[str, Any]]]:
    created: list[str] = []
    requeued: list[dict[str, Any]] = []
    new_core = MagicMock(checkpoint=MagicMock(return_value='{"cp": 1}'))
    monkeypatch.setattr(
        "vibe.app_server._target_summarize.HarnessSession.create",
        lambda _c, _h, conv_json: created.append(conv_json) or new_core,
    )
    monkeypatch.setattr(
        "vibe.app_server._target_summarize.requeue_capability_notices",
        lambda _draft, kept_texts: requeued.append(dict(kept_texts)),
    )
    return created, requeued


def _two_turns() -> tuple[
    list[Any], list[TurnState], list[core_protocol.ConversationMessage]
]:
    return (
        [
            _msg("u1", 0, "t1", "user", "first"),
            _msg("a1", 1, "t1", "assistant", "reply1"),
            _msg("u2", 2, "t2", "user", "second"),
            _msg("a2", 3, "t2", "assistant", "reply2"),
        ],
        [_turn("t1", ["u1", "a1"]), _turn("t2", ["u2", "a2"])],
        [
            _seed("user", "first"),
            _seed("assistant", "reply1"),
            _seed("user", "second"),
            _seed("assistant", "reply2"),
        ],
    )


@pytest.mark.asyncio
async def test_summarize_from_here_and_up_to_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries, turns, seed_messages = _two_turns()
    execution, old_core = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_messages
    )
    created, _ = _patch_core(monkeypatch)

    check = await check_summarizable(execution, "u2", scope="from_here")
    assert check.last_entry_id == "a2"
    assert check.model_context == ()

    await summarize(
        execution,
        "u2",
        scope="from_here",
        summary="Tail",
        message="Tail msg",
        expected_last_entry_id="a2",
    )
    new_seed = core_protocol.ConversationSeed.model_validate_json(created[0])
    assert len(new_seed.messages) == 3
    assert _first_text(new_seed.messages[-1]) == "Tail msg"
    kept = execution.record.state.history.items
    assert [e.id for e in kept[:2]] == ["u1", "a1"]
    assert isinstance(kept[2], CheckpointHistoryEntry)
    assert kept[2].annotations[CHECKPOINT_KIND] == "summary"
    assert kept[2].details["scope"] == "from_here"
    assert [t.id for t in execution.record.state.turns.items] == ["t1"]
    assert execution.record.state.usage is None
    assert execution.record.state.context_tokens is None
    saved_draft = execution._runtime._transaction._save.call_args.args[0]
    assert saved_draft.completion_history is None
    assert saved_draft.pending_command.completion_history is None
    old_core.close.assert_called_once()

    entries2, turns2, seed2 = _two_turns()
    cap = CapabilityContextMessageHistoryEntry(
        id="cap1",
        index=0,
        turn_id="t1",
        created_at=900,
        updated_at=900,
        generation_status="complete",
        source_id="mcp:docs",
        content=[TextContentBlock(text="docs")],
    )
    entries2 = [
        cap,
        *(e.model_copy(update={"index": i + 1}) for i, e in enumerate(entries2)),
    ]
    anchor_ctx = _seed("user", "anchor ctx", context=True)
    seed2 = [*seed2[:2], anchor_ctx, *seed2[2:]]
    execution2, old_core2 = _make_execution(
        entries=entries2, turns=turns2, seed_messages=seed2
    )
    created2, requeued2 = _patch_core(monkeypatch)

    await summarize(
        execution2,
        "u2",
        scope="up_to_here",
        summary="Head",
        message="Head msg",
        expected_last_entry_id="a2",
    )
    new_seed2 = core_protocol.ConversationSeed.model_validate_json(created2[0])
    assert _first_text(new_seed2.messages[0]) == "Head msg"
    assert _first_text(new_seed2.messages[1]) == "second"
    kept2 = execution2.record.state.history.items
    assert isinstance(kept2[0], CheckpointHistoryEntry)
    assert [e.id for e in kept2[1:]] == ["u2", "a2"]
    assert requeued2 == [{"mcp:docs": None}]
    old_core2.close.assert_called_once()


@pytest.mark.asyncio
async def test_from_here_keeps_earlier_entries_in_anchor_turn_and_rolls_back_on_save_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [
        _msg("a0", 0, "t1", "assistant", "prelude"),
        _msg("u1", 1, "t1", "user", "first"),
        _msg("a1", 2, "t1", "assistant", "reply1"),
    ]
    execution, old_core = _make_execution(
        entries=entries,
        turns=[_turn("t1", ["a0", "u1", "a1"])],
        seed_messages=[
            _seed("assistant", "prelude"),
            _seed("user", "first"),
            _seed("assistant", "reply1"),
        ],
    )
    _patch_core(monkeypatch)

    await summarize(
        execution,
        "u1",
        scope="from_here",
        summary="Tail",
        message="Tail msg",
        expected_last_entry_id="a1",
    )
    assert execution.record.state.history.items[0].id == "a0"
    assert [t.id for t in execution.record.state.turns.items] == ["t1"]
    assert execution.record.state.turns.items[0].history_entry_ids == ["a0"]

    entries2, turns2, seed2 = _two_turns()
    execution2, old_core2 = _make_execution(
        entries=entries2, turns=turns2, seed_messages=seed2
    )
    orig_state = execution2.record.state
    execution2._runtime._transaction._save = AsyncMock(
        side_effect=RuntimeError("disk full")
    )
    _patch_core(monkeypatch)

    with pytest.raises(RuntimeError, match="disk full"):
        await summarize(
            execution2,
            "u2",
            scope="from_here",
            summary="s",
            message="m",
            expected_last_entry_id="a2",
        )
    assert execution2.record.state is orig_state
    old_core2.close.assert_not_called()


@pytest.mark.asyncio
async def test_summarize_refuses_empty_conflicts_and_collects_model_context() -> None:
    entries, turns, seed_messages = _two_turns()
    seed_with_handoff = [
        _seed("user", "compaction handoff", source="injection"),
        *seed_messages,
    ]
    handoff_exec, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_with_handoff
    )
    assert (
        await check_summarizable(handoff_exec, "u2", scope="up_to_here")
    ).model_context == ("compaction handoff",)

    execution, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_messages
    )
    with pytest.raises(ValueError, match="nothing before this message"):
        await check_summarizable(execution, "u1", scope="up_to_here")
    with pytest.raises(SessionBackendError) as stale:
        await summarize(
            execution,
            "u2",
            scope="from_here",
            summary="s",
            message="m",
            expected_last_entry_id="stale",
        )
    assert stale.value.code == ProtocolErrorCode.CONFLICT

    busy_exec, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_messages, active_turn_id="t2"
    )
    with pytest.raises(SessionBackendError) as busy:
        await check_summarizable(busy_exec, "u2", scope="from_here")
    assert busy.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_up_to_here_leaves_the_agent_instructions_to_the_app_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The app server gives the ``vibe.agent`` instructions again after a
    summary, under their key: a summary up to a message copies the other notes,
    not that one.
    """
    # Prepare
    entries, turns, seed_messages = _two_turns()
    rule = '<Instructions key="product.rule">\nkeep rule\n</Instructions>'
    agent = '<Instructions key="vibe.agent">\nReview the code.\n</Instructions>'
    notes = [
        _seed("user", rule, source="injection", context=True),
        _seed("user", agent, source="injection", context=True),
        _seed(
            "user",
            "Instructions `vibe.agent` no longer apply.",
            source="injection",
            context=True,
        ),
    ]
    execution, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=[*notes, *seed_messages]
    )
    created, _ = _patch_core(monkeypatch)

    # Do
    await summarize(
        execution,
        "u2",
        scope="up_to_here",
        summary="Head",
        message="Head msg",
        expected_last_entry_id="a2",
    )

    # Assert
    new_seed = core_protocol.ConversationSeed.model_validate_json(created[0])
    assert [_first_text(m) for m in new_seed.messages[:3]] == [
        rule,
        "Head msg",
        "second",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["from_here", "up_to_here"])
async def test_a_summary_keeps_no_agent_instructions_on_either_side_of_the_cut(
    monkeypatch: pytest.MonkeyPatch, scope: Literal["from_here", "up_to_here"]
) -> None:
    """The rebuilt Core holds no key: the ``vibe.agent`` notes before and after
    the cut go, so none outlives the instructions the app server gives again.
    """
    # Prepare
    entries, turns, seed_messages = _two_turns()
    agent = '<Instructions key="vibe.agent">\nReview the code.\n</Instructions>'
    rule = '<Instructions key="product.rule">\nkeep rule\n</Instructions>'

    def note(text: str) -> core_protocol.ConversationMessage:
        return _seed("user", text, source="injection", context=True)

    execution, _ = _make_execution(
        entries=entries,
        turns=turns,
        seed_messages=[
            note(rule),
            note(agent),
            *seed_messages[:2],
            note(agent),
            *seed_messages[2:],
            note(agent),
        ],
    )
    created, _ = _patch_core(monkeypatch)

    # Do
    await summarize(
        execution,
        "u2",
        scope=scope,
        summary="Summary",
        message="Summary msg",
        expected_last_entry_id="a2",
    )

    # Assert
    new_seed = core_protocol.ConversationSeed.model_validate_json(created[0])
    texts = [
        _first_text(m)
        for m in new_seed.messages
        if isinstance(m.message, core_protocol.UserMessage)
    ]
    assert rule in texts
    assert agent not in texts


@pytest.mark.asyncio
async def test_instruction_notes_prior_summary_and_using_execution_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from mistralai.vibe.harness.app_server.session.local import LocalSessionClosedError
    from mistralai.vibe.harness.runtime.agents.control_plane import (
        SESSION_IN_USE,
        SessionControlPlaneError,
    )

    from vibe.app_server._conversation_summary import summary_message
    from vibe.app_server._target_session_store import TargetSessionStore

    # 1. _using_execution maps SessionControlPlaneError and LocalSessionClosedError to CONFLICT.
    @asynccontextmanager
    async def _refuse(_session_id: str) -> AsyncIterator[Any]:
        raise SessionControlPlaneError(SESSION_IN_USE, "closing")
        yield

    store: Any = object.__new__(TargetSessionStore)
    store._manager = SimpleNamespace(
        _sessions=SimpleNamespace(records={"s1": object()}), _using_execution=_refuse
    )
    with pytest.raises(SessionBackendError) as refused:
        async with store._using_execution("s1"):
            pass
    assert refused.value.code == ProtocolErrorCode.CONFLICT

    @asynccontextmanager
    async def _closed(_session_id: str) -> AsyncIterator[Any]:
        raise LocalSessionClosedError("closed")
        yield

    store._manager = SimpleNamespace(
        _sessions=SimpleNamespace(records={"s1": object()}), _using_execution=_closed
    )
    with pytest.raises(SessionBackendError) as closed_err:
        async with store._using_execution("s1"):
            pass
    assert closed_err.value.code == ProtocolErrorCode.CONFLICT

    # 2. Standing instruction notes are preserved on up_to_here; unmarked injected context is not.
    entries, turns, seed_messages = _two_turns()
    note = _seed(
        "user",
        '<Instructions key="product.rule">\nkeep rule\n</Instructions>',
        source="injection",
        context=True,
    )
    pending_ctx = _seed("user", "pending ctx", source="injection", context=True)
    seed_with_note = [note, pending_ctx, *seed_messages]
    note_exec, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_with_note
    )
    created, _ = _patch_core(monkeypatch)
    await summarize(
        note_exec,
        "u2",
        scope="up_to_here",
        summary="Head",
        message="Head msg",
        expected_last_entry_id="a2",
    )
    new_seed = core_protocol.ConversationSeed.model_validate_json(created[0])
    assert [_first_text(m) for m in new_seed.messages[:3]] == [
        '<Instructions key="product.rule">\nkeep rule\n</Instructions>',
        "Head msg",
        "second",
    ]

    # 3. On from_here, non-history notes are skipped during cut.context_messages walk-back.
    entries_fh, turns_fh, seed_fh = _two_turns()
    ctx_u2 = _seed("user", "u2 ctx", context=True)
    note_before_u2 = _seed(
        "user",
        '<Instructions key="product.rule">\nrule note\n</Instructions>',
        source="injection",
        context=True,
    )
    fh_exec, _ = _make_execution(
        entries=entries_fh,
        turns=turns_fh,
        seed_messages=[*seed_fh[:2], ctx_u2, note_before_u2, *seed_fh[2:]],
    )
    created_fh, _ = _patch_core(monkeypatch)
    with monkeypatch.context() as mp:
        mp.setattr(
            "vibe.app_server._target_summarize.locate_cut",
            lambda _seed, _plan: SimpleNamespace(user_messages=1, context_messages=1),
        )
        await summarize(
            fh_exec,
            "u2",
            scope="from_here",
            summary="Tail",
            message="Tail msg",
            expected_last_entry_id="a2",
        )
    new_seed_fh = core_protocol.ConversationSeed.model_validate_json(created_fh[0])
    assert len(new_seed_fh.messages) == 3
    assert _first_text(new_seed_fh.messages[0]) == "first"
    assert _first_text(new_seed_fh.messages[2]) == "Tail msg"

    # 4. Prior formatted summary is excluded from model_context, while bare substring matches are kept.
    prior_ckpt = CheckpointHistoryEntry(
        id="checkpoint-summary-u1-1",
        index=0,
        turn_id=None,
        created_at=500,
        updated_at=500,
        generation_status="complete",
        checkpoint_kind="custom",
        message="Conversation summarized",
        details={"entry_id": "u1", "summary": "Earlier summary", "scope": "up_to_here"},
        annotations={CHECKPOINT_KIND: "summary"},
    )
    entries3, turns3, seed3 = _two_turns()
    entries3 = [
        prior_ckpt,
        *(e.model_copy(update={"index": i + 1}) for i, e in enumerate(entries3)),
    ]
    formatted_prior = summary_message("Earlier summary", "up_to_here", ["first"])
    seed3 = [
        _seed("user", formatted_prior, source="injection"),
        _seed("user", "Unrelated note mentioning Earlier summary", source="injection"),
        *seed3,
    ]
    prior_exec, _ = _make_execution(entries=entries3, turns=turns3, seed_messages=seed3)
    assert (
        await check_summarizable(prior_exec, "u2", scope="up_to_here")
    ).model_context == ("Unrelated note mentioning Earlier summary",)

    # 5. Cancellation during transaction._save still finishes the save and swaps _core.
    entries5, turns5, seed5 = _two_turns()
    cancel_exec, _ = _make_execution(
        entries=entries5, turns=turns5, seed_messages=seed5
    )
    _patch_core(monkeypatch)
    started = asyncio.Event()
    finish = asyncio.Event()
    saved = False

    async def _slow_save(_draft: Any) -> None:
        nonlocal saved
        started.set()
        await finish.wait()
        saved = True

    cancel_exec._runtime._transaction._save = _slow_save
    old_core = cancel_exec._runtime._transaction._core
    task = asyncio.create_task(
        summarize(
            cancel_exec,
            "u2",
            scope="up_to_here",
            summary="Head",
            message="Head msg",
            expected_last_entry_id="a2",
        )
    )
    await started.wait()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert saved
    assert cancel_exec._runtime._transaction._core is not old_core


@pytest.mark.asyncio
async def test_summarize_checks_rewindable_before_taking_the_input_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Runtime that, like the real one, counts a held input lock as work: `rewindable`
    is false while the lock is held.
    *Do*: Summarize from the second message of two Turns.
    *Assert*: The summary is made: the check does not run under the lock it would count.
    """
    # Prepare
    entries, turns, seed_messages = _two_turns()
    execution, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_messages
    )
    _patch_core(monkeypatch)
    runtime = execution._runtime
    monkeypatch.setattr(
        type(runtime),
        "rewindable",
        PropertyMock(side_effect=lambda: not runtime._input_lock.locked()),
        raising=False,
    )

    # Do
    await summarize(
        execution,
        "u2",
        scope="from_here",
        summary="Tail",
        message="Tail msg",
        expected_last_entry_id="a2",
    )

    # Assert
    kept = execution.record.state.history.items
    assert [e.id for e in kept[:2]] == ["u1", "a1"]
    assert isinstance(kept[2], CheckpointHistoryEntry)
    assert kept[2].annotations[CHECKPOINT_KIND] == "summary"


@pytest.mark.asyncio
async def test_summarize_refuses_a_session_that_is_not_rewindable_and_changes_nothing() -> (
    None
):
    """*Prepare*: A Runtime that is not rewindable.
    *Do*: Summarize.
    *Assert*: The summary is refused as a conversation that changed, and nothing was saved.
    """
    # Prepare
    entries, turns, seed_messages = _two_turns()
    execution, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_messages
    )
    execution._runtime.rewindable = False

    # Do
    with pytest.raises(SessionBackendError) as error:
        await summarize(
            execution,
            "u2",
            scope="from_here",
            summary="Tail",
            message="Tail msg",
            expected_last_entry_id="a2",
        )

    # Assert
    assert error.value.code == ProtocolErrorCode.CONFLICT
    execution.record.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_summarize_checks_the_session_again_once_it_holds_the_input_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Runtime whose input lock is held by other work when the summary starts.
    *Do*: Start the summary, let model input arrive while it waits for the lock, release the lock.
    *Assert*: The summary is refused as work in progress, and nothing was saved.
    """
    # Prepare
    entries, turns, seed_messages = _two_turns()
    execution, _ = _make_execution(
        entries=entries, turns=turns, seed_messages=seed_messages
    )
    _patch_core(monkeypatch)
    runtime = execution._runtime
    await runtime._input_lock.acquire()
    task = asyncio.create_task(
        summarize(
            execution,
            "u2",
            scope="from_here",
            summary="Tail",
            message="Tail msg",
            expected_last_entry_id="a2",
        )
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not task.done()

    # Do
    runtime.has_pending_model_input = True
    runtime._input_lock.release()
    with pytest.raises(SessionBackendError) as error:
        await task

    # Assert
    assert error.value.code == ProtocolErrorCode.CONFLICT
    execution.record.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_summarize_refusal_omits_stopped_processes_and_checks_active_work_first() -> (
    None
):
    entries, turns, seed_messages = _two_turns()
    execution, _ = _make_execution(
        entries=entries,
        turns=turns,
        seed_messages=seed_messages,
        background_processes=[
            SimpleNamespace(process_id="p0", command="echo done", status="stopped"),
            SimpleNamespace(process_id="p1", command="sleep 30", status="running"),
        ],
    )
    with pytest.raises(SessionBackendError) as refused:
        await check_summarizable(execution, "u2", scope="from_here")
    assert refused.value.code == ProtocolErrorCode.CONFLICT
    assert refused.value.data == {
        "harnessCode": "background_processes_running",
        "reason": "background_processes_running",
        "details": {
            "reason": "background_processes_running",
            "processes": [{"process_id": "p1", "command": "sleep 30"}],
        },
    }
    execution.record.state.active_turn_id = "t2"
    with pytest.raises(SessionBackendError) as busy_err:
        await check_summarizable(execution, "u2", scope="from_here")
    assert busy_err.value.code == ProtocolErrorCode.CONFLICT
    assert busy_err.value.data is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expected_last_entry_id", "stop_result", "expected_code", "expected_data"),
    [
        ("stale", [], ProtocolErrorCode.CONFLICT, {"reason": "summary_conflict"}),
        ("a2", None, ProtocolErrorCode.CONFLICT, {"reason": "summary_conflict"}),
        (
            "a2",
            ProcessControlError("process_not_found", "gone", process_id="p1"),
            ProtocolErrorCode.NOT_FOUND,
            None,
        ),
        (
            "a2",
            ProcessControlError("process_unavailable", "down", process_id="p1"),
            ProtocolErrorCode.INTERNAL_ERROR,
            {"harnessCode": "process_unavailable", "details": {"process_id": "p1"}},
        ),
    ],
    ids=["stale_history", "session_busy", "process_not_found", "process_unavailable"],
)
async def test_summarize_stop_refusals_and_process_control_errors(
    expected_last_entry_id: str,
    stop_result: list[Any] | Exception | None,
    expected_code: ProtocolErrorCode,
    expected_data: dict[str, Any] | None,
) -> None:
    entries, turns, seed_messages = _two_turns()
    execution, _ = _make_execution(
        entries=entries,
        turns=turns,
        seed_messages=seed_messages,
        background_processes=[
            SimpleNamespace(process_id="p1", command="sleep 30", status="running")
        ],
    )
    stop_mock = execution._runtime.stop_background_processes
    if isinstance(stop_result, Exception):
        stop_mock.side_effect = stop_result
    else:
        stop_mock.return_value = stop_result
    orig_history = execution.record.state.history

    with pytest.raises(SessionBackendError) as err:
        await summarize(
            execution,
            "u2",
            scope="from_here",
            summary="Tail",
            message="Tail msg",
            expected_last_entry_id=expected_last_entry_id,
            running_processes="stop",
        )
    assert (err.value.code, err.value.data) == (expected_code, expected_data)
    assert execution.record.state.history is orig_history
    if expected_last_entry_id == "stale":
        stop_mock.assert_not_awaited()
    else:
        stop_mock.assert_awaited_once()
