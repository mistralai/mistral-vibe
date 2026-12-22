from __future__ import annotations

import asyncio
import contextlib
import hashlib
from typing import Any, Literal

from mistralai.vibe.harness.app_server.session.local_execution import (
    LocalSessionExecution,
)
from mistralai.vibe.harness.app_server.session.models.history import (
    CheckpointHistoryEntry,
    HistoryEntry,
    MessageHistoryEntry,
)
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.core._native import HarnessSession
from mistralai.vibe.harness.runtime.session.rewind import (
    RewindRefusedError,
    _kept_capability_texts,
    locate_cut,
    plan_rewind,
)
from mistralai.vibe.harness.runtime.session.state import PendingLLMAction
from mistralai.vibe.harness.runtime.session.transaction import (
    _save_through_cancellation,
    requeue_capability_notices,
)
from mistralai.vibe.harness.session_values import ForkedContext

from mistralai_vibe_local_harness.vibe import (
    SummaryCheck,
    SummaryCheckpointDetails,
    SummaryScope,
)
from mistralai_vibe_local_harness.vibe._summary_checkpoint import (
    SUMMARY_CHECKPOINT_KIND,
)
from vibe.app_server._conversation_summary import (
    _COMPACTION_SUMMARY_CLOSE,
    _COMPACTION_SUMMARY_OPEN,
    _LATER_SUMMARY_PREAMBLE,
    _PREVIOUS_USER_MESSAGES_PREAMBLE,
    _SUMMARY_PREAMBLE,
)
from vibe.app_server._harness_errors import background_processes_running_error
from vibe.app_server._session_api_commands import AGENT_INSTRUCTIONS_KEY
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_session_errors import process_control_refusals
from vibe.app_server._time import now_ms
from vibe.app_server._vibe_annotations import CHECKPOINT_KIND
from vibe.app_server.protocol import ProtocolErrorCode

_SETTLE_SECONDS = 1.0


async def _locate_seed_anchor(
    seed: core_protocol.ConversationSeed, plan: Any, scope: SummaryScope
) -> tuple[int, list[core_protocol.ConversationMessage]]:
    try:
        cut = await asyncio.to_thread(locate_cut, seed, plan)
    except RewindRefusedError as error:
        raise ValueError(str(error)) from error
    messages = seed.messages
    anchor = len(messages)
    if cut.user_messages > 0:
        remaining = cut.user_messages
        for index in range(len(messages) - 1, -1, -1):
            item = messages[index]
            if (
                item.source == "history"
                and isinstance(item.message, core_protocol.UserMessage)
                and not item.message.context
            ):
                remaining -= 1
                if remaining == 0:
                    anchor = index
                    break
    if scope == "from_here":
        anchor_turn_id = messages[anchor].turn_id if anchor < len(messages) else None
        ctx = cut.context_messages
        cursor = anchor - 1
        while ctx > 0 and cursor >= 0:
            prev = messages[cursor]
            if prev.source != "history":
                cursor -= 1
                continue
            if (
                isinstance(prev.message, core_protocol.UserMessage)
                and prev.message.context
                and (anchor_turn_id is None or prev.turn_id == anchor_turn_id)
            ):
                anchor = cursor
                ctx -= 1
                cursor -= 1
            else:
                break
    replaced = messages[anchor:] if scope == "from_here" else messages[:anchor]
    if not replaced:
        raise ValueError(
            "There is nothing before this message to summarize."
            if scope == "up_to_here"
            else "There is nothing from this message on to summarize."
        )
    return anchor, replaced


def _summary_conflict() -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        "The conversation changed while summarizing. Try again.",
        {"reason": "summary_conflict"},
    )


def _require_quiescent(
    execution: LocalSessionExecution,
    *,
    running_processes: Literal["refuse", "stop"] = "refuse",
) -> tuple[Any, Any]:
    runtime = execution._runtime
    if runtime is None:
        raise SessionBackendError(
            ProtocolErrorCode.NOT_FOUND, "Session runtime is not open."
        )
    state = execution.record._require_state()
    if any((
        execution._rewind_running,
        state.active_turn_id is not None,
        bool(state.active_callbacks),
        runtime.has_queued_commands,
        runtime.has_pending_model_input,
        runtime.children_working,
    )):
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT,
            "The Session cannot summarize while it has work in progress.",
        )
    if running_processes == "refuse" and (
        running := [
            (p.process_id, p.command)
            for p in state.background_processes
            if p.status == "running"
        ]
    ):
        raise background_processes_running_error(
            "Cannot summarize while background processes are running.", running
        )
    return runtime, state


async def _settle(
    execution: LocalSessionExecution,
    *,
    running_processes: Literal["refuse", "stop"] = "refuse",
) -> tuple[Any, Any]:
    runtime, _ = _require_quiescent(execution, running_processes=running_processes)
    await runtime.retry_publications()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(
            runtime.wait_until_rewindable(
                ignore_running_processes=running_processes == "stop"
            ),
            timeout=_SETTLE_SECONDS,
        )
    return _require_quiescent(execution, running_processes=running_processes)


def _plan_anchor(
    execution: LocalSessionExecution, state: Any, entry_id: str
) -> tuple[list[HistoryEntry], int, Any]:
    entries = sorted(
        state.history.items if state.history is not None else [],
        key=lambda entry: entry.index,
    )
    public_anchor = next(
        (
            index
            for index, entry in enumerate(entries)
            if entry.id == entry_id
            and isinstance(entry, MessageHistoryEntry)
            and entry.role == "user"
        ),
        None,
    )
    if public_anchor is None:
        raise ValueError(f"Cannot summarize from unknown user entry: {entry_id}")
    config = execution.record.agent_config
    rewrites_possible = config is None or any(
        hook.type == "pre_agent_turn" for hook in [*config.hooks, *config.guardrails]
    )
    turns = state.turns.items if state.turns is not None else []
    try:
        plan = plan_rewind(
            entries, turns, entry_id, rewrites_possible=rewrites_possible
        )
    except RewindRefusedError as error:
        raise ValueError(str(error)) from error
    return entries, public_anchor, plan


async def _commit_summary(
    execution: LocalSessionExecution,
    transaction: Any,
    new_seed: core_protocol.ConversationSeed,
    kept_entries: list[HistoryEntry],
    removed_entries: list[HistoryEntry],
    now: int,
) -> None:
    draft = transaction._state.copy_for_commit()
    producer = draft.event_producer
    epoch = hashlib.sha256(
        f"{producer.id_epoch or ''}:summarize:{producer.next_batch_sequence}".encode()
    ).hexdigest()[:12]
    draft.base_config = draft.base_config.model_copy(
        update={"action_id_namespace": epoch}
    )
    draft.config = draft.config.model_copy(update={"action_id_namespace": epoch})
    # Older supported harness releases predate route-specific prompts.
    core_json = getattr(draft.config, "core_json", None)
    candidate_core = HarnessSession.create(
        core_json()
        if core_json is not None
        else draft.config.model_dump_json(exclude_none=True),
        "[]",
        new_seed.model_dump_json(by_alias=True),
    )

    record = execution.record
    previous_state = record._require_state()
    assert previous_state.history is not None
    kept_entry_ids = {e.id for e in kept_entries}
    kept_turn_ids = {e.turn_id for e in kept_entries if e.turn_id is not None}
    removed_turn_ids = {
        e.turn_id for e in removed_entries if e.turn_id is not None
    } - kept_turn_ids
    new_turns = (
        previous_state.turns.model_copy(
            update={
                "items": [
                    t.model_copy(
                        update={
                            "history_entry_ids": [
                                eid
                                for eid in t.history_entry_ids
                                if eid in kept_entry_ids
                            ]
                        }
                    )
                    for t in previous_state.turns.items
                    if t.id not in removed_turn_ids
                ]
            }
        )
        if previous_state.turns is not None
        else None
    )
    record.state = previous_state.model_copy(
        update={
            "history": previous_state.history.model_copy(
                update={"items": kept_entries}
            ),
            "turns": new_turns,
            "usage": None,
            "context_tokens": None,
            "session": previous_state.session.model_copy(update={"updated_at": now}),
        }
    )
    try:
        cancelled = await _save_through_cancellation(record.save())
        draft.core_checkpoint = candidate_core.checkpoint()
        draft.completion_history = None
        if (
            draft.pending_command is not None
            and draft.pending_command.completion_history is not None
        ):
            draft.pending_command = draft.pending_command.model_copy(
                update={"completion_history": None}
            )
        producer.id_epoch = epoch
        producer.next_history_index = len(kept_entries)
        requeue_capability_notices(
            draft, _kept_capability_texts(kept_entries, removed_entries)
        )
        cancelled = (
            await _save_through_cancellation(transaction._save(draft)) or cancelled
        )
    except BaseException:
        candidate_core.close()
        record.state = previous_state
        with contextlib.suppress(Exception):
            await _save_through_cancellation(record.save())
        raise

    previous_core = transaction._core
    transaction._core = candidate_core
    transaction._next_core_input_id = 1
    transaction._pre_restore_llm_action_ids.update(
        pending.action.action_id
        for pending in draft.pending_actions
        if isinstance(pending, PendingLLMAction)
        and pending.completion_history is not None
    )
    previous_core.close()
    if cancelled:
        raise asyncio.CancelledError


def _message_text(message: core_protocol.UserMessage) -> str:
    return "\n\n".join(
        block.text
        for block in message.content
        if isinstance(block, core_protocol.TextContentBlock)
    )


def _is_instruction_note(item: core_protocol.ConversationMessage) -> bool:
    if (
        item.source != "injection"
        or not isinstance(item.message, core_protocol.UserMessage)
        or not item.message.context
    ):
        return False
    text = _message_text(item.message).strip()
    return ("<Instructions key=" in text and "</Instructions>" in text) or (
        text.startswith("Instructions `") and text.endswith("` no longer apply.")
    )


def _without_agent_notes(
    messages: list[core_protocol.ConversationMessage],
) -> list[core_protocol.ConversationMessage]:
    """``messages`` without the agent instructions an agent switch held: the
    rebuilt Core holds no key, and the app server gives them again under it.
    """
    return [item for item in messages if not _is_agent_note(item)]


def _is_agent_note(item: core_protocol.ConversationMessage) -> bool:
    """The agent instructions an agent switch holds, which the app server gives
    again after the summary (``SessionApiCommands.write_agent_instructions``).
    """
    if not _is_instruction_note(item) or not isinstance(
        item.message, core_protocol.UserMessage
    ):
        return False
    text = _message_text(item.message).strip()
    return f'<Instructions key="{AGENT_INSTRUCTIONS_KEY}">' in text or text == (
        f"Instructions `{AGENT_INSTRUCTIONS_KEY}` no longer apply."
    )


def _split_entries(
    entries: list[HistoryEntry], public_anchor: int, scope: SummaryScope
) -> tuple[list[HistoryEntry], list[HistoryEntry]]:
    if scope == "from_here":
        return entries[:public_anchor], entries[public_anchor:]
    turn_start = public_anchor
    while (
        entries[public_anchor].turn_id is not None
        and turn_start > 0
        and entries[turn_start - 1].turn_id == entries[public_anchor].turn_id
    ):
        turn_start -= 1
    return entries[turn_start:], entries[:turn_start]


def _prior_summaries(entries: list[HistoryEntry]) -> list[tuple[str | None, str]]:
    summaries: list[tuple[str | None, str]] = []
    for entry in entries:
        if (
            isinstance(entry, CheckpointHistoryEntry)
            and (entry.annotations or {}).get(CHECKPOINT_KIND)
            == SUMMARY_CHECKPOINT_KIND
            and isinstance(entry.details, dict)
            and isinstance(summary := entry.details.get("summary"), str)
            and summary.strip()
        ):
            scope = entry.details.get("scope")
            summaries.append((
                scope if isinstance(scope, str) else None,
                summary.strip(),
            ))
    return summaries


def _matches_prior_summary(
    text: str, prior_summaries: list[tuple[str | None, str]]
) -> bool:
    stripped = text.strip()
    for scope, summary in prior_summaries:
        wrapped = f"{_COMPACTION_SUMMARY_OPEN}\n{summary}\n{_COMPACTION_SUMMARY_CLOSE}"
        later_exact = f"{_LATER_SUMMARY_PREAMBLE}\n\n{wrapped}"
        up_to_suffix = f"\n\n{_SUMMARY_PREAMBLE}\n\n{wrapped}"
        if scope == "from_here" and stripped == later_exact:
            return True
        if (
            scope == "up_to_here"
            and stripped.startswith(_PREVIOUS_USER_MESSAGES_PREAMBLE)
            and stripped.endswith(up_to_suffix)
        ):
            return True
        if scope is None and (
            stripped == later_exact
            or (
                stripped.startswith(_PREVIOUS_USER_MESSAGES_PREAMBLE)
                and stripped.endswith(up_to_suffix)
            )
        ):
            return True
    return False


async def check_summarizable(
    execution: LocalSessionExecution,
    entry_id: str,
    *,
    scope: SummaryScope,
    running_processes: Literal["refuse", "stop"] = "refuse",
) -> SummaryCheck:
    runtime, state = await _settle(execution, running_processes=running_processes)
    entries, public_anchor, plan = _plan_anchor(execution, state, entry_id)
    seed, _keys = await runtime.export_for_fork()
    _seed_anchor, replaced = await _locate_seed_anchor(seed, plan, scope)
    _kept_entries, replaced_entries = _split_entries(entries, public_anchor, scope)
    prior_summaries = _prior_summaries(replaced_entries)
    texts: list[str] = []
    for item in replaced:
        if (
            item.source != "injection"
            or not isinstance(item.message, core_protocol.UserMessage)
            or item.message.context
        ):
            continue
        text = _message_text(item.message)
        if text.strip() and not _matches_prior_summary(text, prior_summaries):
            texts.append(text)
    return SummaryCheck(
        last_entry_id=entries[-1].id if entries else None, model_context=tuple(texts)
    )


async def _prepare_summary_cut(
    execution: LocalSessionExecution,
    entry_id: str,
    *,
    scope: SummaryScope,
    expected_last_entry_id: str | None,
    running_processes: Literal["refuse", "stop"] = "refuse",
) -> tuple[list[HistoryEntry], int, core_protocol.ConversationSeed, int]:
    runtime, state = _require_quiescent(execution, running_processes=running_processes)
    entries, public_anchor, plan = _plan_anchor(execution, state, entry_id)
    if (entries[-1].id if entries else None) != expected_last_entry_id:
        raise _summary_conflict()
    seed = runtime._transaction.export_conversation(
        ForkedContext(mode="forked", turns="all")
    )
    seed_anchor, _replaced = await _locate_seed_anchor(seed, plan, scope)
    return entries, public_anchor, seed, seed_anchor


async def summarize(
    execution: LocalSessionExecution,
    entry_id: str,
    *,
    scope: SummaryScope,
    summary: str,
    message: str,
    expected_last_entry_id: str | None,
    running_processes: Literal["refuse", "stop"] = "refuse",
) -> None:
    runtime, state = await _settle(execution, running_processes=running_processes)
    if running_processes == "stop" and any(
        p.status == "running" for p in state.background_processes
    ):
        # Validate the cut under ``_input_lock`` before stopping processes outside it.
        async with runtime._input_lock:
            await _prepare_summary_cut(
                execution,
                entry_id,
                scope=scope,
                expected_last_entry_id=expected_last_entry_id,
                running_processes="stop",
            )
        with process_control_refusals():
            stopped = await runtime.stop_background_processes()
        if stopped is None:
            raise _summary_conflict()
    # Checked before the lock, which `rewindable` counts as work. Quiescence is checked again
    # under the lock, for what starts while the lock is waited for.
    if not runtime.rewindable:
        raise _summary_conflict()
    async with runtime._input_lock:
        entries, public_anchor, seed, seed_anchor = await _prepare_summary_cut(
            execution,
            entry_id,
            scope=scope,
            expected_last_entry_id=expected_last_entry_id,
        )
        summary_msg = core_protocol.ConversationMessage(
            source="injection",
            message=core_protocol.UserMessage(
                content=[core_protocol.TextContentBlock(text=message)]
            ),
        )
        new_seed = core_protocol.ConversationSeed(
            messages=_without_agent_notes(
                [*seed.messages[:seed_anchor], summary_msg]
                if scope == "from_here"
                else [
                    *(
                        item
                        for item in seed.messages[:seed_anchor]
                        if _is_instruction_note(item)
                    ),
                    summary_msg,
                    *seed.messages[seed_anchor:],
                ]
            )
        )
        now = now_ms()
        checkpoint = CheckpointHistoryEntry(
            id=f"checkpoint-summary-{entry_id}-{now}",
            index=0,
            turn_id=None,
            created_at=(
                entries[public_anchor].created_at - 1
                if scope == "up_to_here"
                and isinstance(entries[public_anchor].created_at, int)
                else now
            ),
            updated_at=now,
            generation_status="complete",
            checkpoint_kind="custom",
            message="Conversation summarized",
            details=SummaryCheckpointDetails(
                entry_id=entry_id, summary=summary, scope=scope
            ).model_dump(mode="json"),
            annotations={CHECKPOINT_KIND: SUMMARY_CHECKPOINT_KIND},
        )
        kept_base, removed_entries = _split_entries(entries, public_anchor, scope)
        kept_entries = (
            [*kept_base, checkpoint]
            if scope == "from_here"
            else [checkpoint, *kept_base]
        )
        kept_entries = [
            entry.model_copy(update={"index": i})
            for i, entry in enumerate(kept_entries)
        ]
        await _commit_summary(
            execution,
            runtime._transaction,
            new_seed,
            kept_entries,
            removed_entries,
            now,
        )
