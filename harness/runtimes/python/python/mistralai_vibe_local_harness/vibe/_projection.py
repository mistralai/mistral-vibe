"""Projection from committed Harness activity to Session Protocol state."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
import hashlib
from itertools import repeat
from typing import Any, Literal, cast
from uuid import NAMESPACE_URL, UUID

from pydantic import JsonValue

from mistralai_vibe_local_harness.protocol import (
    RustActionsNextAction,
    RustAgentCompletionCandidateDiscardedObservation,
    RustAssistantMessageCommittedObservation,
    RustCompletedTurn,
    RustCompletionDiscardCause,
    RustContentBlock,
    RustContextCompactedObservation,
    RustContextCompactionFailedObservation,
    RustDispatchActionDirective,
    RustFailedTurn,
    RustImageContentBlock,
    RustInterruptedTurn,
    RustJsonToolArguments,
    RustLLMCallAction,
    RustModelToolCallPart,
    RustNotificationReceivedObservation,
    RustProtocolError,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustReasoningPart,
    RustReasoningSummaryContent,
    RustReasoningTextContent,
    RustRunningTurn,
    RustRuntimeBuiltinToolCall,
    RustRuntimeBuiltinToolCallAction,
    RustSessionTransition,
    RustTextContentBlock,
    RustToolCallAction,
    RustToolDiscoveryFinishedObservation,
    RustToolExecutionFinishedObservation,
    RustToolExecutionStartedObservation,
    RustToolFailureResult,
    RustToolResultCommittedObservation,
    RustToolSuccessResult,
    RustTurnCompletedObservation,
    RustTurnFailedObservation,
    RustTurnInputDiscarded,
    RustTurnInputSettledObservation,
    RustTurnInterruptedObservation,
    RustTurnStartedObservation,
    RustTurnSteeredObservation,
    RustTurnSteeringReceivedObservation,
)
from mistralai_vibe_local_harness.session_protocol import (
    BlockedSessionStatus,
    CompletedPublicTurn,
    FailedPublicTurn,
    FailedSessionStatus,
    IdleSessionStatus,
    InProgressPublicTurn,
    InterruptedPublicTurn,
    JsonObject,
    PublicError,
    PublicSessionState,
    RunningSessionStatus,
    TitleSource,
    TokenUsage,
)
from mistralai_vibe_local_harness.vibe._approval_records import (
    UnprojectedApprovals,
    approval_metadata,
)
from mistralai_vibe_local_harness.vibe._fact_recorder import FactRecorder
from mistralai_vibe_local_harness.vibe._history import (
    EditableHistory,
    HistoryEntries,
    Scope,
    count_entries,
    entry_index,
    filter_entries,
    has_stored_prefix,
    history_copy,
    history_scan,
    history_skeletons,
    map_entries,
    materialized_history,
    prefix_facts,
    same_history,
    split_at_shared_chunks,
    stored_history_of,
    turn_start,
)
from mistralai_vibe_local_harness.vibe._observability import (
    add_uncorrelated_tool_result,
)
from mistralai_vibe_local_harness.vibe._public_content import public_content_block
from mistralai_vibe_local_harness.vibe._runtime_config import (
    CompletionDelta,
    ToolOutputDelta,
)
from mistralai_vibe_local_harness.vibe._storage import (
    ApprovalRecordV1,
    ProjectionDelta,
    ProjectionStateV1,
    SessionApiFactsV1,
    compute_projection_delta,
    replace_projection_entry,
)
from mistralai_vibe_local_harness.vibe._subagents._results import agent_result_entry

_PREVIEW_MAX_CHARS = 200

# The context reading a compaction leaves: the Session API shows it as an
# unknown context size, and the gauge as an empty context.
_UNMEASURED_CONTEXT = TokenUsage(
    input_tokens=0, output_tokens=0, total_tokens=0, cached_input_tokens=0
)

# _meta keys a pre_agent hook leaves on the user message, so public history shows
# what the user typed while the model reads the hook's version. A rewritten text
# block keeps the user's text under the first key; a block the hook added for the
# model carries the second. The Core strips _meta before the model sees a message.
HOOK_ORIGINAL_TEXT_META_KEY = "vibe.hookOriginalText"
HOOK_CONTEXT_META_KEY = "vibe.hookContext"
OMIT_FROM_CUT_META_KEY = "core.omitFromCut"
# _meta key on the skip reason of a pre_agent hook that hid the message it blocked,
# set to that hook's name: public history drops the message, and the pre_agent
# hooks' lines of its Turn, instead of keeping the message as skipped.
HOOK_HIDE_MESSAGE_META_KEY = "vibe.hookHideMessage"
# Marks what Vibe injects for the model alone, such as a goal note or a goal
# continuation's message: it is neither shown nor taken as the user's request.
INJECTED_META_KEY = "vibe.injected"
# Vibe's `/loop` instructions, which the app server appends to the user's `/loop`
# message as a text block of their own: the Session marks that block as it hands
# the message to Core, so the user's words show without it. Clients carry no
# block meta, so the block is known by its shape: a later text block that is a
# whole `<loop_instructions>` element, after a first text block that is a `/loop`
# command.
LOOP_INSTRUCTIONS_META_KEY = "vibe.loopInstructions"
_LOOP_INSTRUCTIONS_OPEN = "<loop_instructions>\n"
_LOOP_INSTRUCTIONS_CLOSE = "\n</loop_instructions>"


def is_loop_instructions(text: str) -> bool:
    """Whether a text block is a whole `<loop_instructions>` element."""
    return text.startswith(_LOOP_INSTRUCTIONS_OPEN) and text.endswith(
        _LOOP_INSTRUCTIONS_CLOSE
    )


def is_loop_command(text: str) -> bool:
    """Whether a text is a `/loop` command, as the app server reads one."""
    words = text.split(None, 1)
    return bool(words) and words[0].casefold() == "/loop"


@dataclass(frozen=True, slots=True)
class ProjectionUpdate:
    projection: ProjectionStateV1
    event: JsonObject
    # ``None`` marks an in-memory-only advance: the snapshot and the event carry
    # it, the journal does not. Used for provisional completion content, which
    # the provider restates from the beginning on every retry and which the
    # committed observation supersedes, so persisting it buys nothing and costs
    # a write per fragment.
    delta: ProjectionDelta | None
    # What the journal holds once ``delta`` lands. ``projection.snapshot`` is the
    # on-screen view and carries provisional entries the store never sees, so a
    # persistence retry deciding whether the store already has this advance must
    # compare against this rather than against what the user is looking at.
    journaled_snapshot: PublicSessionState
    # Session API facts this advance added, journaled with ``delta``. ``None``
    # when the advance added none or is not journaled.
    session_api: SessionApiFactsV1 | None = None
    tool_calls: tuple[tuple[str, str, str, str | None], ...] = ()


class SessionProjector:
    """Builds the next public snapshot from the current one, without copying it.

    Every builder below reads ``self._projection.snapshot`` directly. The snapshot
    carries the whole transcript, so copying it per event costs the length of the
    session on every event; reading it is safe only because a builder replaces what
    it changes instead of mutating it -- entry dicts are rebuilt with ``dict(entry)``
    and the entry list with ``list(...)``. ``_advance`` then diffs the old snapshot
    against the new one, so a builder that mutated in place would corrupt that delta
    rather than merely leak state. Keep the discipline when adding one.
    """

    def __init__(self, projection: ProjectionStateV1, facts: FactRecorder) -> None:
        self._projection = projection.model_copy(
            update={"snapshot": with_session_preview(projection.snapshot)}
        )
        # The snapshot the journal holds. It trails ``_projection.snapshot`` by
        # whatever provisional content is live, so deltas are diffed against
        # what the store actually has rather than against the on-screen view.
        self._durable = self._projection.snapshot
        # Every projector of one Session shares its recorder, so each entry's
        # Session API position is assigned once.
        self._facts = facts
        self._tool_calls: list[tuple[str, str, str, str | None]] = []
        facts.observe(self._projection.snapshot)
        self._projection = self._with_facts(self._projection)

    @property
    def projection(self) -> ProjectionStateV1:
        return self._projection

    def rebased(self, projection: ProjectionStateV1) -> SessionProjector:
        """A projector on ``projection`` that keeps this one's live streamed content.

        Callers that resync to the store mid-turn would otherwise drop the
        provisional entries, which the journal deliberately does not hold: the
        answer on screen would blank out and the next fragment would restart it
        from that fragment alone. Use this wherever the resync is routine
        bookkeeping rather than a decision to abandon the live view.
        """
        rebased = SessionProjector(projection, self._facts)
        # ``_durable`` stays the store's snapshot; only the live view gains the
        # entries back.
        stored = rebased._projection.snapshot
        live = self._projection.snapshot.history.entries
        entries = _restore_live_completion_entries(stored.history.entries, live)
        restored_output = _restore_live_tool_output(entries, live)
        if not restored_output and len(entries) == len(stored.history.entries):
            return rebased
        rebased._projection = rebased._projection.model_copy(
            update={
                "snapshot": stored.model_copy(
                    update={
                        "history": stored.history.model_copy(
                            update={"entries": entries}
                        )
                    }
                )
            }
        )
        return rebased

    def apply_action_started(
        self, action: RustToolCallAction | RustLLMCallAction, *, observed_at: int
    ) -> ProjectionUpdate:
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        input_entry_id = _active_input_entry_id(state.latest_turn, action.turn_id)
        if isinstance(action, RustLLMCallAction):
            if action.purpose != "compaction":
                raise ValueError(
                    "only compaction LLM actions have public start entries"
                )
            entry = _running_compaction_entry(
                state.session.id,
                entries,
                action,
                observed_at,
                input_entry_id=input_entry_id,
            )
        else:
            entry = _running_effect_entry(
                state.session.id,
                entries,
                action,
                observed_at,
                input_entry_id=input_entry_id,
            )
            self._record_tool_call(
                entry, action.call_id, action.call.arguments, action.parent_call_id
            )
        if not _replace_entry(entries, cast(str, entry["id"]), entry):
            entries.append(entry)
        public = state.model_copy(
            update={
                "session": state.session.model_copy(update={"updated_at": observed_at}),
                "history": state.history.model_copy(update={"entries": entries}),
            }
        )
        return self._advance(public)

    def _open_dispatched_reply_calls(
        self,
        transition: RustSessionTransition,
        entries: EditableHistory,
        latest_turn: object,
        *,
        observed_at: int,
    ) -> None:
        """Open the entries of the tool calls a reply committed in ``transition``.

        Core dispatches a reply's tool Actions in the transition that commits
        it, so their entries join the same published state as the reply and
        the reply's usage is reported after all of its entries. A call that
        first waits for a pre-tool hook has no tool Action yet; its entry
        opens when its Action starts.
        """
        next_action = transition.next
        if not isinstance(next_action, RustActionsNextAction):
            return
        reply_call_ids = {
            part.id
            for observation in transition.observations
            if isinstance(observation, RustAssistantMessageCommittedObservation)
            for part in observation.candidate.message.content
            if isinstance(part, RustModelToolCallPart)
        }
        if not reply_call_ids:
            return
        session_id = self._projection.snapshot.session.id
        for directive in next_action.directives:
            if not isinstance(directive, RustDispatchActionDirective):
                continue
            action = directive.action
            if (
                not isinstance(
                    action,
                    RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
                )
                or action.call_id not in reply_call_ids
            ):
                continue
            entry = _running_effect_entry(
                session_id,
                entries,
                action,
                observed_at,
                input_entry_id=_active_input_entry_id(latest_turn, action.turn_id),
            )
            self._record_tool_call(
                entry, action.call_id, action.call.arguments, action.parent_call_id
            )
            if _find_entry(entries, cast(str, entry["id"])) is None:
                entries.append(entry)

    def clear_context_measurement(self, *, observed_at: int) -> ProjectionUpdate | None:
        """Mark the context reading unmeasured, as Core drops it when the model
        facts, the compaction model's window or the image delivery change: it
        measured requests the new settings no longer make. The gauge keeps the
        reading.

        None when there is no reading to mark.
        """
        state = self._projection.snapshot
        reading = state.session.context_usage
        if (
            reading is None
            or reading == _UNMEASURED_CONTEXT
            or state.session.context_unmeasured
        ):
            return None
        return self._advance(
            state.model_copy(
                update={
                    "session": state.session.model_copy(
                        update={"updated_at": observed_at, "context_unmeasured": True}
                    )
                }
            )
        )

    def _record_tool_call(
        self,
        entry: JsonObject,
        call_id: str,
        arguments: JsonObject,
        parent_call_id: str | None = None,
    ) -> None:
        # The public entry holds the action ID, not the model's call ID, and
        # for some tools only a summary of the arguments. Arguments it
        # already shows are not stored twice: the projection has a size limit.
        call: JsonObject = {"toolCallId": call_id}
        if cast(JsonObject, entry["detail"]).get("input") != arguments:
            call["arguments"] = cast(JsonValue, arguments)
        self._facts.record_tool_call(cast(str, entry["id"]), call)
        self._tool_calls.append((
            cast(str, entry["id"]),
            cast(str, entry["turnId"]),
            call_id,
            parent_call_id,
        ))

    def apply(  # noqa: PLR0912, PLR0914, PLR0915 - one branch per observation
        self,
        transition: RustSessionTransition,
        *,
        observed_at: int,
        routed_tool_name: Callable[[str], str] | None = None,
        approvals: UnprojectedApprovals | None = None,
    ) -> ProjectionUpdate:
        """``routed_tool_name`` names a model tool call by the tool Core routes it to;
        ``approvals`` supplies the gate record for committed and interrupted calls.
        """
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        latest_turn = state.latest_turn
        token_usage = state.session.token_usage
        context_usage = state.session.context_usage
        context_unmeasured = state.session.context_unmeasured
        preview = state.session.preview or first_user_message_preview(entries)
        reply_calls: dict[str, RustModelToolCallPart] = {}
        # Calls Core started for the Runtime in this transition and that no
        # committed result has settled yet.
        unsettled_calls: set[str] = set()
        # The cause of each Turn's held input Core discarded: its end, which comes
        # right after, drops or discards the user message.
        discarded_inputs: dict[str, Literal["skipped", "failure", "interrupt"]] = {}
        for observation in transition.observations:
            if isinstance(observation, RustTurnInputSettledObservation):
                if isinstance(observation.outcome, RustTurnInputDiscarded):
                    discarded_inputs[observation.turn_id] = observation.outcome.cause
            elif isinstance(observation, RustTurnStartedObservation):
                latest_turn = InProgressPublicTurn(
                    id=observation.turn_id,
                    session_id=state.session.id,
                    queue_item_id=_content_meta_value(
                        observation.content, "vibe_queue_item_id"
                    ),
                    started_at=observed_at,
                )
                # A context Turn's input is no user's message, so no user entry
                # shows it: notifications or model-only context start it.
                if observation.input_kind == "context" or content_is_injected(
                    observation.content
                ):
                    continue
                preview = preview or _content_preview(
                    displayed_user_content(observation.content)
                )
                entry = _message_entry(
                    state.session.id,
                    observation.turn_id,
                    f"user-{observation.turn_id}-{transition.input_id}",
                    "user",
                    observation.content,
                    observed_at,
                    "turn_start",
                )
                existing = next(
                    (
                        candidate
                        for candidate in _from_turn(entries, observation.turn_id)
                        if candidate.get("type") == "message"
                        and candidate.get("role") == "user"
                        and candidate.get("turnId") == observation.turn_id
                        and candidate.get("source") == "turn_start"
                    ),
                    None,
                )
                if existing is None:
                    entries.append(entry)
                user_entry = existing or entry
                latest_turn = latest_turn.model_copy(
                    update={"input_entry_id": cast(str, user_entry["id"])}
                )
            elif isinstance(observation, RustTurnSteeringReceivedObservation):
                entries.append(
                    _message_entry(
                        state.session.id,
                        observation.turn_id,
                        f"user-{observation.turn_id}-{transition.input_id}",
                        "user",
                        observation.content,
                        observed_at,
                        "turn_steer",
                    )
                )
            elif isinstance(observation, RustTurnSteeredObservation):
                if (
                    not isinstance(latest_turn, InProgressPublicTurn)
                    or latest_turn.id != observation.turn_id
                ):
                    raise ValueError(
                        "turn_steered does not match the active public turn"
                    )
                input_entry_id = _steered_input_entry_id(
                    entries,
                    observation.turn_id,
                    _active_input_entry_id(latest_turn, observation.turn_id),
                    observation.content,
                )
                if input_entry_id is None:
                    raise ValueError("turn_steered has no matching public user entry")
                latest_turn = latest_turn.model_copy(
                    update={"input_entry_id": input_entry_id}
                )
            elif isinstance(observation, RustAssistantMessageCommittedObservation):
                reply_calls.update(
                    (part.id, part)
                    for part in observation.candidate.message.content
                    if isinstance(part, RustModelToolCallPart)
                )
                input_entry_id = _active_input_entry_id(
                    latest_turn, observation.turn_id
                )
                reasoning_parts = [
                    part
                    for part in observation.candidate.message.content
                    if isinstance(part, RustReasoningPart)
                ]
                for index, reasoning_part in enumerate(reasoning_parts):
                    entry = _reasoning_entry(
                        state.session.id,
                        observation.turn_id,
                        f"reasoning-{observation.action_id}-{index}",
                        reasoning_part,
                        observed_at,
                        input_entry_id=input_entry_id,
                    )
                    if entry is not None and not _replace_entry(
                        entries, cast(str, entry["id"]), entry
                    ):
                        entries.append(entry)
                content = [
                    part
                    for part in observation.candidate.message.content
                    if getattr(part, "type", None)
                    in {"text", "image", "audio", "resource_link", "resource"}
                ]
                if content:
                    committed_entry = _message_entry(
                        state.session.id,
                        observation.turn_id,
                        f"assistant-{observation.action_id}",
                        "assistant",
                        content,
                        observed_at,
                        "harness",
                        input_entry_id=input_entry_id,
                    )
                    if not _replace_entry(
                        entries, cast(str, committed_entry["id"]), committed_entry
                    ):
                        entries.append(committed_entry)
                # A provisional projection may hold entries the committed
                # candidate does not confirm (an empty final answer, reasoning
                # a hook dropped, or the tail of a superseded stream). Their
                # committed counterparts above are already settled, so any
                # remaining in-progress entry under this action is provisional
                # and must not outlive the commit. Settle rather than remove:
                # the client learns of history through added/updated events
                # only, so an entry dropped after it was published is never
                # retracted and spins in_progress for the rest of the session.
                entries = map_entries(
                    entries,
                    partial(
                        _settled_if_provisional_of_action,
                        action_id=observation.action_id,
                        observed_at=observed_at,
                        cause="failure",
                    ),
                    Scope(streamed=True),
                )
                usage = observation.candidate.usage
                # Matches Core: a reply without usage or reporting no input
                # leaves no measurement, as an earlier reply's no longer counts
                # what was added since. The gauge keeps its last reading.
                context_unmeasured = context_usage is not None and (
                    usage is None or usage.input_tokens == 0
                )
                if usage is not None:
                    previous = token_usage or TokenUsage(
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        cached_input_tokens=0,
                    )
                    token_usage = TokenUsage(
                        input_tokens=previous.input_tokens + usage.input_tokens,
                        output_tokens=previous.output_tokens + usage.output_tokens,
                        total_tokens=previous.total_tokens + usage.total_tokens,
                        cached_input_tokens=(
                            previous.cached_input_tokens + usage.cached_input_tokens
                        ),
                    )
                if usage is not None and usage.input_tokens > 0:
                    context_usage = TokenUsage(
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        total_tokens=usage.total_tokens,
                        cached_input_tokens=usage.cached_input_tokens,
                    )
            elif isinstance(observation, RustToolExecutionStartedObservation):
                if not observation.executed_by_core:
                    unsettled_calls.add(observation.call_id)
            elif isinstance(observation, RustToolExecutionFinishedObservation):
                call = reply_calls.get(observation.call_id)
                # A call Core started and finished in one transition with no
                # committed result never ran, so no other entry shows it.
                if (
                    call is not None
                    and observation.call_id in unsettled_calls
                    and isinstance(observation.result, RustToolFailureResult)
                ):
                    entry = _rejected_call_effect_entry(
                        state.session.id,
                        entries,
                        observation.turn_id,
                        call,
                        routed_tool_name(call.name)
                        if routed_tool_name is not None
                        else call.name,
                        observation.result,
                        observed_at,
                        input_entry_id=_active_input_entry_id(
                            latest_turn, observation.turn_id
                        ),
                    )
                    entries.append(entry)
                    self._record_tool_call(entry, call.id, _call_input(call))
            elif isinstance(observation, RustToolResultCommittedObservation):
                unsettled_calls.discard(observation.call_id)
                entry = _completed_effect_entry(
                    state.session.id,
                    entries,
                    observation,
                    observed_at,
                    input_entry_id=_active_input_entry_id(
                        latest_turn, observation.turn_id
                    ),
                    approval_record=approvals.of(
                        observation.turn_id, observation.action_id
                    )
                    if approvals is not None
                    else None,
                )
                if not _replace_entry(entries, cast(str, entry["id"]), entry):
                    entries.append(entry)
                    # No start entry kept the call ID (the model's, or Core's ID for a
                    # call inside a program): Core settled the call without starting it.
                    self._record_tool_call(
                        entry,
                        observation.call_id,
                        observation.call.arguments,
                        _program_parent_call(
                            observation.action_id, observation.call_id
                        ),
                    )
            elif isinstance(observation, RustNotificationReceivedObservation):
                entry = agent_result_entry(
                    observation.notification,
                    session_id=state.session.id,
                    turn_id=observation.turn_id,
                    observed_at=observed_at,
                )
                if entry is not None and not _replace_entry(
                    entries, cast(str, entry["id"]), entry
                ):
                    entries.append(entry)
            elif isinstance(observation, RustToolDiscoveryFinishedObservation):
                entry = _completed_tool_discovery_effect_entry(
                    state.session.id,
                    observation,
                    observed_at,
                    input_entry_id=_active_input_entry_id(
                        latest_turn, observation.turn_id
                    ),
                )
                if not _replace_entry(entries, cast(str, entry["id"]), entry):
                    entries.append(entry)
                self._tool_calls.append((
                    cast(str, entry["id"]),
                    observation.turn_id,
                    observation.call_id,
                    None,
                ))
            elif isinstance(observation, RustContextCompactedObservation):
                entry = _completed_compaction_entry(
                    state.session.id,
                    entries,
                    observation,
                    observed_at,
                    input_entry_id=_active_input_entry_id(
                        latest_turn, observation.turn_id
                    ),
                )
                if not _replace_entry(entries, cast(str, entry["id"]), entry):
                    entries.append(entry)
                if observation.usage is not None:
                    token_usage = _add_token_usage(token_usage, observation.usage)
                # Compaction is billed like any other call, but its prompt is the
                # context it replaced, not the one it produced. The summary that
                # survives is unmeasured until the next call reports.
                context_usage = _UNMEASURED_CONTEXT
                context_unmeasured = False
            elif isinstance(observation, RustContextCompactionFailedObservation):
                entry = _failed_compaction_entry(
                    state.session.id,
                    entries,
                    observation,
                    observed_at,
                    input_entry_id=_active_input_entry_id(
                        latest_turn, observation.turn_id
                    ),
                )
                if not _replace_entry(entries, cast(str, entry["id"]), entry):
                    entries.append(entry)
            elif isinstance(
                observation, RustAgentCompletionCandidateDiscardedObservation
            ):
                # A hook retry discards a candidate mid-turn: settle its streamed
                # entries now, not at the end of the turn.
                entries = map_entries(
                    entries,
                    partial(
                        _settled_if_provisional_of_action,
                        action_id=observation.action_id,
                        observed_at=observed_at,
                        cause=_public_discard_cause(observation.cause),
                    ),
                    Scope(streamed=True),
                )
            elif isinstance(observation, RustTurnCompletedObservation):
                started_at = _started_at(latest_turn, observation.turn_id, observed_at)
                # An open effect at a clean turn end never produced a result and
                # is dropped. Provisional assistant output is not: the user has
                # already watched it arrive, so it is settled in place. Committed
                # and discarded candidates have settled their own entries by now,
                # so this only catches a completion the turn left behind without
                # either; "failure" describes that content's fate, not the turn's.
                turn_scope = Scope(turn_id=observation.turn_id, unsettled=True)
                entries = filter_entries(
                    entries,
                    lambda entry, turn_id=observation.turn_id: (
                        not _is_open_effect(entry, turn_id)
                    ),
                    turn_scope,
                )
                entries = map_entries(
                    entries,
                    lambda entry, turn_id=observation.turn_id: (
                        _settled_provisional_entry(entry, observed_at, cause="failure")
                        if _is_provisional(entry) and entry.get("turnId") == turn_id
                        else entry
                    ),
                    turn_scope,
                )
                # Only a pre_agent_turn skip drops the user message: a skipped
                # model call (pre_llm_call) ends a Turn the Core keeps.
                hiding_hook: str | None = None
                discarded = discarded_inputs.pop(observation.turn_id, None)
                if discarded is not None:
                    hiding_hook = message_hiding_hook(observation.output)
                    if hiding_hook is not None:
                        entries, preview = _without_hidden_message(
                            entries, observation.turn_id, preview
                        )
                    else:
                        entries = _with_discarded_user_message(
                            entries, observation.turn_id, observed_at, discarded
                        )
                latest_turn = CompletedPublicTurn(
                    id=observation.turn_id,
                    session_id=state.session.id,
                    queue_item_id=_turn_queue_item_id(latest_turn, observation.turn_id),
                    input_entry_id=None
                    if hiding_hook is not None
                    else _active_input_entry_id(latest_turn, observation.turn_id),
                    started_at=started_at,
                    completed_at=observed_at,
                    stop_reason=_completed_stop_reason(observation),
                    skip_reason=_skip_reason(observation),
                    reject_reason=_reject_reason(observation),
                    repeated_tool_failure=(
                        _output_text(observation)
                        if observation.stop_reason == "repeated_tool_failure"
                        else None
                    ),
                )
            elif isinstance(observation, RustTurnInterruptedObservation):
                started_at = _started_at(latest_turn, observation.turn_id, observed_at)
                entries = _settle_open_effects(
                    entries,
                    observation.turn_id,
                    observed_at,
                    approvals=approvals,
                    cancelled=True,
                    reason=observation.reason or "Turn interrupted",
                )
                discarded = discarded_inputs.pop(observation.turn_id, None)
                if discarded is not None:
                    entries = _with_discarded_user_message(
                        entries, observation.turn_id, observed_at, discarded
                    )
                latest_turn = InterruptedPublicTurn(
                    id=observation.turn_id,
                    session_id=state.session.id,
                    queue_item_id=_turn_queue_item_id(latest_turn, observation.turn_id),
                    input_entry_id=_active_input_entry_id(
                        latest_turn, observation.turn_id
                    ),
                    started_at=started_at,
                    completed_at=observed_at,
                    reason=observation.reason,
                )
            elif isinstance(observation, RustTurnFailedObservation):
                started_at = _started_at(latest_turn, observation.turn_id, observed_at)
                entries = _settle_open_effects(
                    entries,
                    observation.turn_id,
                    observed_at,
                    approvals=approvals,
                    cancelled=False,
                    reason=observation.error.message,
                )
                discarded = discarded_inputs.pop(observation.turn_id, None)
                if discarded is not None:
                    entries = _with_discarded_user_message(
                        entries, observation.turn_id, observed_at, discarded
                    )
                latest_turn = FailedPublicTurn(
                    id=observation.turn_id,
                    session_id=state.session.id,
                    queue_item_id=_turn_queue_item_id(latest_turn, observation.turn_id),
                    input_entry_id=_active_input_entry_id(
                        latest_turn, observation.turn_id
                    ),
                    started_at=started_at,
                    completed_at=observed_at,
                    error=PublicError(
                        code=observation.error.code,
                        message=observation.error.message,
                        details=observation.error.details,
                        retryable=observation.error.retryable,
                    ),
                )

        self._open_dispatched_reply_calls(
            transition, entries, latest_turn, observed_at=observed_at
        )
        turn = transition.turn
        if isinstance(turn, RustRunningTurn):
            status = RunningSessionStatus(active_turn_id=turn.turn_id)
        elif isinstance(turn, RustFailedTurn):
            status = FailedSessionStatus(message=turn.error.message)
        elif isinstance(turn, RustCompletedTurn | RustInterruptedTurn):
            status = IdleSessionStatus()
        else:
            status = IdleSessionStatus()
        public = state.model_copy(
            update={
                "session": state.session.model_copy(
                    update={
                        "status": status,
                        "updated_at": observed_at,
                        "preview": preview,
                        "token_usage": token_usage,
                        "context_usage": context_usage,
                        "context_unmeasured": context_unmeasured,
                    }
                ),
                "history": state.history.model_copy(update={"entries": entries}),
                "latest_turn": latest_turn,
            }
        )
        return self._advance(public)

    def append_public_history_entries(
        self, entries: list[JsonObject], *, observed_at: int
    ) -> ProjectionUpdate:
        state = self._projection.snapshot
        appended = history_copy(state.history.entries)
        appended.extend(entries)
        history = state.history.model_copy(update={"entries": appended})
        public = state.model_copy(
            update={
                "session": state.session.model_copy(update={"updated_at": observed_at}),
                "history": history,
            }
        )
        return self._advance(public)

    def append_provisional_completion_content(
        self, delta: CompletionDelta, *, observed_at: int
    ) -> ProjectionUpdate:
        """Project one provisional fragment of an in-flight completion.

        Fragments upsert in-progress entries under the committed ids
        (``assistant-<action>`` / ``reasoning-<action>-0``), so the committed
        observation replaces them in place. ``restart`` first empties whatever
        the action had already projected, and may carry the replacement
        fragment in the same delta.

        The result is not journaled: see ``ProjectionUpdate.delta``.
        """
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        input_entry_id = _active_input_entry_id(state.latest_turn, delta.turn_id)
        if delta.restart:
            entries = _cleared_provisional_entries(
                entries, delta.action_id, observed_at
            )
        if delta.reasoning:
            entries = _merge_provisional_reasoning(
                entries,
                state.session.id,
                delta,
                observed_at,
                input_entry_id=input_entry_id,
            )
        if delta.text:
            entries = _merge_provisional_message(
                entries,
                state.session.id,
                delta,
                observed_at,
                input_entry_id=input_entry_id,
            )
        history = state.history.model_copy(update={"entries": entries})
        public = state.model_copy(
            update={
                "session": state.session.model_copy(update={"updated_at": observed_at}),
                "history": history,
            }
        )
        return self._advance_provisional(public)

    def append_provisional_tool_output(
        self, delta: ToolOutputDelta
    ) -> ProjectionUpdate | None:
        """Show more of what a running tool Action printed.

        The text joins the ``state.outputText`` of the Action's running entry,
        which only the live view holds (see ``_streamed_output``): the result
        replaces it, and a Turn that ends first drops it. None once the entry
        is no longer running, so output that arrives after the result cannot
        reopen or change it.

        The result is not journaled: see ``ProjectionUpdate.delta``.
        """
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        index = _entry_index(
            entries, effect_entry_id(entries, delta.action_id, delta.turn_id)
        )
        if index is None or not _is_running_effect(entries[index]):
            return None
        entry = entries[index]
        # ``updatedAt`` stays: the journal holds the entry as it started, and
        # the journalable view must be that entry again once the text is gone.
        entries[index] = _with_streamed_output(
            entry, _streamed_output(entry) + delta.text
        )
        return self._advance_provisional(
            state.model_copy(
                update={
                    "history": state.history.model_copy(update={"entries": entries})
                }
            )
        )

    def apply_model_change(self, model: str, *, observed_at: int) -> ProjectionUpdate:
        """Record that the session moved to a different model."""
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        entry = _model_change_entry(
            state.session.id, model, _model_change_count(entries) + 1, observed_at
        )
        entries.append(entry)
        public = state.model_copy(
            update={
                "session": state.session.model_copy(update={"updated_at": observed_at}),
                "history": state.history.model_copy(update={"entries": entries}),
            }
        )
        return self._advance(public)

    def apply_resumed(
        self, turn_id: str, *, observed_at: int
    ) -> ProjectionUpdate | None:
        """Record that a restart cut this turn and it carried on, once per
        turn: an open that fails after the turn carried on is retried, and
        each retry carries it on again.
        """
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        if any(
            (entry_type, kind, entry_turn) == ("checkpoint", "resumed", turn_id)
            for _, entry_type, kind, entry_turn, *_ in history_skeletons(entries)
        ):
            return None
        entries.append(
            _resumed_entry(
                state.session.id, turn_id, _resumed_count(entries) + 1, observed_at
            )
        )
        public = state.model_copy(
            update={
                "session": state.session.model_copy(update={"updated_at": observed_at}),
                "history": state.history.model_copy(update={"entries": entries}),
            }
        )
        return self._advance(public)

    def apply_agent_change(
        self, agent: str, *, observed_at: int, turn_id: str | None = None
    ) -> ProjectionUpdate:
        """Record that the session moved to a different agent profile."""
        state = self._projection.snapshot
        entries = history_copy(state.history.entries)
        entry = _agent_change_entry(
            state.session.id,
            agent,
            _agent_change_count(entries) + 1,
            observed_at,
            turn_id,
        )
        entries.append(entry)
        public = state.model_copy(
            update={
                "session": state.session.model_copy(update={"updated_at": observed_at}),
                "history": state.history.model_copy(update={"entries": entries}),
            }
        )
        return self._advance(public)

    def rename_session(
        self, title: str, *, observed_at: int, source: TitleSource = "manual"
    ) -> ProjectionUpdate:
        return self._advance(
            renamed_session_state(
                self._projection.snapshot, title, observed_at=observed_at, source=source
            )
        )

    def reset_journaled_snapshot(self, snapshot: PublicSessionState) -> None:
        """Derive the next delta from ``snapshot``, what the journal holds after
        a projection write failed. The live view keeps what it shows.
        """
        self._durable = snapshot

    def _advance(self, public: PublicSessionState) -> ProjectionUpdate:
        durable = _without_provisional(public)
        watermark = self._projection.watermark + 1
        # The delta is derived from the last journaled snapshot and this
        # independently authored one; ``durable`` stays the oracle that the
        # delta is checked against, so a missed mutation surfaces as a replay
        # divergence rather than silently changing live behavior.
        delta = compute_projection_delta(self._durable, durable)
        self._durable = durable
        return self._published(public, watermark=watermark, delta=delta)

    def _advance_provisional(self, public: PublicSessionState) -> ProjectionUpdate:
        """Advance the live snapshot without journaling it.

        The watermark stands still because nothing was written; the session
        layer renumbers event ids, so successive provisional events still
        arrive in order.
        """
        return self._published(public, watermark=self._projection.watermark, delta=None)

    def _published(
        self,
        public: PublicSessionState,
        *,
        watermark: int,
        delta: ProjectionDelta | None,
    ) -> ProjectionUpdate:
        self._facts.observe(public)
        self._projection = self._with_facts(
            self._projection.model_copy(
                update={"watermark": watermark, "snapshot": public}
            )
        )
        tool_calls, self._tool_calls = tuple(self._tool_calls), []
        return ProjectionUpdate(
            projection=self._projection,
            event=state_updated_event(
                public, session_id=public.session.id, event_id=watermark
            ),
            delta=delta,
            journaled_snapshot=self._durable,
            session_api=self._facts.unsaved_facts() if delta is not None else None,
            tool_calls=tool_calls,
        )

    def _with_facts(self, projection: ProjectionStateV1) -> ProjectionStateV1:
        """``projection`` holding every recorded fact, so a generation written
        from it is complete. Without recorded facts, saved ones stay untouched.
        """
        facts = self._facts.all_facts()
        if facts is None:
            return projection
        return projection.model_copy(update={"session_api": facts})


def published_state(public: PublicSessionState) -> JsonObject:
    """``public`` as a state update publishes it: a lazily loaded history as
    the entries held in memory, the cursor naming the entry before them.
    """
    history = public.history.entries
    # Builders replace entries instead of mutating them, so subscribers can share them.
    state = public.model_dump(
        mode="json", by_alias=True, exclude={"history": {"entries"}}
    )
    page = cast(dict[str, Any], state["history"])
    if isinstance(history, HistoryEntries) and history.prefix:
        page["entries"] = list(history.tail)
        if page["cursor"].get("before") is None:
            page["cursor"]["before"] = history.entry_id(history.prefix_length - 1)
    else:
        page["entries"] = list(history)
    return state


def state_updated_event(
    public: PublicSessionState, *, session_id: str, event_id: int | None = None
) -> JsonObject:
    """The ``session_state_updated`` event that publishes ``public``.

    Its ``storedHistory`` names, by digest, the stored chunks the published
    page leaves out, so an in-process subscriber that needs the whole history
    rebuilds it from the chunks it holds without reading them.
    """
    event: JsonObject = {"type": "session_state_updated"}
    if event_id is not None:
        event["eventId"] = event_id
    event["sessionId"] = session_id
    event["state"] = published_state(public)
    stored = stored_history_of(public.history.entries)
    if stored is not None:
        event["storedHistory"] = {**stored, "before": public.history.cursor.before}
    return event


def renamed_session_state(
    state: PublicSessionState,
    title: str,
    *,
    observed_at: int,
    source: TitleSource = "manual",
) -> PublicSessionState:
    return state.model_copy(
        update={
            "session": state.session.model_copy(
                update={
                    "title": title,
                    "title_source": source,
                    "updated_at": observed_at,
                }
            )
        }
    )


def public_message_entry(
    session_id: str,
    turn_id: str | None,
    entry_id: str,
    role: str,
    content: Sequence[Any],
    observed_at: int,
    source: str,
) -> JsonObject:
    return _message_entry(
        session_id, turn_id, entry_id, role, content, observed_at, source
    )


def public_context_input_entry(
    session_id: str,
    turn_id: str,
    entry_id: str,
    content: Sequence[Any],
    observed_at: int,
) -> JsonObject:
    """Context sent alone that starts a Turn, as the Target Runtime records it
    (ADR 0042): the Turn's first entry, a ``context`` message of kind ``input``.
    """
    return {
        **_message_entry(
            session_id, turn_id, entry_id, "context", content, observed_at, "harness"
        ),
        "kind": "input",
    }


def displayed_user_content(content: Sequence[Any]) -> list[Any]:
    """The user message as the user sent it, before any pre_agent hook changed it.

    A block a hook added is dropped, as are Vibe's `/loop` instructions, and a
    rewritten text block shows the user's text again; a text a hook put where the user typed none shows nothing. A message
    without hook marks comes back unchanged. What a hook wrote never shows as the
    user's, even when it is all the message holds.
    """
    shown: list[Any] = []
    for part in content:
        meta = getattr(part, "meta", None)
        if not isinstance(meta, dict):
            shown.append(part)
            continue
        if (
            meta.get(HOOK_CONTEXT_META_KEY) is True
            or meta.get(LOOP_INSTRUCTIONS_META_KEY) is True
        ):
            continue
        original = meta.get(HOOK_ORIGINAL_TEXT_META_KEY)
        if isinstance(part, RustTextContentBlock) and isinstance(original, str):
            if not original:
                continue
            rest = {
                key: value
                for key, value in meta.items()
                if key != HOOK_ORIGINAL_TEXT_META_KEY
            }
            part = part.model_copy(update={"text": original, "meta": rest or None})
        shown.append(part)
    return shown


def content_is_injected(content: Sequence[Any]) -> bool:
    for part in content:
        meta = getattr(part, "meta", None)
        if isinstance(meta, dict) and meta.get(INJECTED_META_KEY) is True:
            return True
    return False


def first_user_message_preview(entries: Sequence[JsonObject]) -> str:
    for entry in history_scan(entries):
        if entry.get("type") != "message" or entry.get("role") != "user":
            continue
        content = entry.get("content")
        if not isinstance(content, list):
            continue
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            value = part.get("text")
            if isinstance(value, str):
                parts.append(value)
        text = _text_preview(parts)
        if text:
            return text
    return ""


def with_session_preview(state: PublicSessionState) -> PublicSessionState:
    if state.session.preview:
        return state
    preview = first_user_message_preview(state.history.entries)
    if not preview:
        return state
    return state.model_copy(
        update={"session": state.session.model_copy(update={"preview": preview})}
    )


def preserve_resuming_projection(state: PublicSessionState) -> PublicSessionState:
    """Present an unowned projection whose left turn is being resumed as running.

    Clears any saved in-memory turn queue (which never survives a restart) and
    normalizes a pre-restart ``blocked`` status to ``running`` until the
    resumed session re-emits any live callback.
    """
    if state.turn_queue.items:
        state = state.model_copy(
            update={"turn_queue": state.turn_queue.model_copy(update={"items": []})}
        )
    status = state.session.status
    if isinstance(status, BlockedSessionStatus):
        return state.model_copy(
            update={
                "session": state.session.model_copy(
                    update={
                        "status": RunningSessionStatus(
                            active_turn_id=status.active_turn_id
                        )
                    }
                )
            }
        )
    return state


def settle_stalled_projection(
    state: PublicSessionState, *, observed_at: int
) -> PublicSessionState:
    """Present a projection with no live owner as settled.

    Projects a ``running``/``blocked`` turn as ``interrupted``, settles its open
    effects, and marks the session idle, so clients never render a phantom
    "working" state. Its queue is emptied too: a queue lives only in the
    process that holds the session, so a saved one never runs. A pure
    presentation transform: the caller decides the session is actually unowned
    (e.g. via the lease), not this function.
    """
    if state.turn_queue.items:
        state = state.model_copy(
            update={"turn_queue": state.turn_queue.model_copy(update={"items": []})}
        )
    status = state.session.status
    if not isinstance(status, (RunningSessionStatus, BlockedSessionStatus)):
        return state
    turn_id = status.active_turn_id
    reason = "Interrupted by process restart"
    entries = _settle_open_effects(
        history_copy(state.history.entries),
        turn_id,
        observed_at,
        cancelled=True,
        reason=reason,
    )
    interrupted = InterruptedPublicTurn(
        id=turn_id,
        session_id=state.session.id,
        queue_item_id=_turn_queue_item_id(state.latest_turn, turn_id),
        input_entry_id=_active_input_entry_id(state.latest_turn, turn_id),
        started_at=_started_at(state.latest_turn, turn_id, observed_at),
        completed_at=observed_at,
        reason=reason,
    )
    return state.model_copy(
        update={
            "session": state.session.model_copy(update={"status": IdleSessionStatus()}),
            "history": state.history.model_copy(update={"entries": entries}),
            "latest_turn": interrupted,
        }
    )


def _reasoning_entry(
    session_id: str,
    turn_id: str | None,
    entry_id: str,
    part: RustReasoningPart,
    observed_at: int,
    *,
    input_entry_id: str | None = None,
) -> JsonObject | None:
    """Build a public ``reasoning`` history entry from a ``RustReasoningPart``.

    Text content blocks are concatenated into ``text``; summary blocks are
    collected into ``summary``.  Redacted blocks have no user-visible text and
    are skipped, so a part with neither text nor summary publishes no entry.
    That covers an empty signed thinking block (Claude sends many) and a real
    ``redacted_thinking`` block alike: the generic adapter turns both into the
    same ``data=""`` redacted content, and neither has anything the user can
    read, so a placeholder would only show as an empty "Thought".  The part
    itself stays in the session messages, so the block still replays to the
    provider.
    """
    text_parts: list[str] = []
    summary_parts: list[str] = []
    for item in part.content:
        if isinstance(item, RustReasoningTextContent):
            text_parts.append(item.text)
        elif isinstance(item, RustReasoningSummaryContent):
            summary_parts.append(item.text)
    text = "".join(text_parts)
    if not text and not summary_parts:
        return None
    return cast(
        JsonObject,
        {
            "type": "reasoning",
            "id": entry_id,
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "outcome": {"type": "committed"},
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "text": text,
            "summary": summary_parts,
        },
    )


def _message_entry(
    session_id: str,
    turn_id: str | None,
    entry_id: str,
    role: str,
    content: Sequence[Any],
    observed_at: int,
    source: str,
    *,
    input_entry_id: str | None = None,
) -> JsonObject:
    client_message_id = _client_message_id(content) if role == "user" else None
    user_display_content = (
        _content_meta_object(content, "vibe.userDisplayContent")
        if role in {"user", "context"}
        else None
    )
    if role == "user":
        content = displayed_user_content(content)
    return cast(
        JsonObject,
        {
            "type": "message",
            "id": client_message_id or entry_id,
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "role": role,
            "content": [public_content_block(part) for part in content],
            "source": source,
            **(
                {"userDisplayContent": user_display_content}
                if user_display_content is not None
                else {}
            ),
            **({"outcome": {"type": "committed"}} if role == "assistant" else {}),
        },
    )


def _is_provisional(entry: JsonObject) -> bool:
    """Whether an entry is streamed completion content awaiting its commit.

    The committed builders (``_message_entry``, ``_reasoning_entry``) always
    author ``completed``, so an in-progress assistant message or reasoning
    entry can only have come from ``append_provisional_completion_content``.
    Both the per-action reset and the per-turn settle scope this same
    definition; keep them reading it rather than restating it.
    """
    return entry.get("generationStatus") == "in_progress" and (
        entry.get("type") == "reasoning"
        or (entry.get("type") == "message" and entry.get("role") == "assistant")
    )


def _from_turn(entries: Sequence[JsonObject], turn_id: str) -> Iterable[JsonObject]:
    """``entries`` from the first one of ``turn_id`` on; none if none is."""
    start = turn_start(entries, turn_id)
    return () if start is None else entries[start:]


def _may_hold_streamed_entry(entries: Sequence[JsonObject]) -> bool:
    """Whether any entry may be streamed content (``_is_provisional``) or hold
    streamed tool output (``_streamed_output``), read in C.

    Only an in-progress entry can be either, so most calls on a long history
    end here. A stored prefix answers from its skeletons.
    """
    if isinstance(entries, HistoryEntries) and entries.prefix:
        if prefix_facts(entries).streamed:
            return True
        entries = entries.tail
    return "in_progress" in map(dict.get, entries, repeat("generationStatus"))


def _restore_live_completion_entries(
    stored: Sequence[JsonObject], live: Sequence[JsonObject]
) -> list[JsonObject] | HistoryEntries:
    """Re-insert ``live``'s completion entries the store lacks where they sat.

    These are streamed entries still in progress, and streamed entries an
    earlier rebase settled that the store has not journaled yet. Each one goes
    back after the durable entry it followed in the live view.
    Appending them all at the tail instead would drop a streaming answer below
    whatever was journalled while it streamed -- a steering message, say --
    since the live view holds those after the provisional entry, not before.

    The store may already hold the settled outcome of a streamed completion. A
    live entry whose id the store holds is not restored, since an id must name
    one entry. One the store's outcome left out, such as reasoning a hook
    dropped, is restored settled the way that outcome settled its siblings, and
    kept across later rebases until it is journaled: a published entry is never
    retracted, so dropping it would leave it in progress on the client.
    """
    # The usual rebase, after a durable advance with nothing streaming: the
    # store holds exactly the live entries, and none is in progress, so none
    # can be restored. The list comparison takes each shared entry by identity.
    if same_history(live, stored) and not _may_hold_streamed_entry(live):
        return history_copy(stored)
    # Both views share stored chunks a lazy load left on disk, which hold no
    # streamed content: nothing to restore can sit there.
    split = split_at_shared_chunks(stored, live)
    if split is not None and not prefix_facts(split.shared).streamed:
        return HistoryEntries(
            split.shared.prefix,
            _restore_live_completion_entries(split.left, split.right),
        )
    if has_stored_prefix(stored) or has_stored_prefix(live):
        stored = materialized_history(stored)
        live = materialized_history(live)
    stored_ids = {
        entry_id for entry in stored if isinstance(entry_id := entry.get("id"), str)
    }
    settled = _settled_completion_actions(stored)
    trailing: dict[str | None, list[JsonObject]] = {}
    anchor: str | None = None
    for entry in live:
        entry_id = entry.get("id")
        action_id = _completion_action_id(entry)
        settlement = settled.get(action_id) if action_id is not None else None
        if _is_provisional(entry):
            if entry_id in stored_ids:
                continue
            if settlement is not None:
                settled_at, cause = settlement
                entry = _settled_provisional_entry(entry, settled_at, cause=cause)
            trailing.setdefault(anchor, []).append(entry)
            continue
        if settlement is not None and entry_id not in stored_ids:
            trailing.setdefault(anchor, []).append(entry)
            continue
        if isinstance(entry_id, str):
            anchor = entry_id
    restored = list(trailing.pop(None, []))
    for entry in stored:
        restored.append(entry)
        entry_id = entry.get("id")
        if isinstance(entry_id, str):
            restored.extend(trailing.pop(entry_id, []))
    # Anchored to something the store never wrote: keep the content, at the tail.
    for orphaned in trailing.values():
        restored.extend(orphaned)
    return restored


def _settled_completion_actions(
    entries: Sequence[JsonObject],
) -> dict[str, tuple[int, PublicDiscardCause]]:
    """When and why each settled completion's left-out entries are discarded.

    A committed completion discards what it did not keep as ``failure``, as
    the commit does; a discarded one passes on its own cause.
    """
    settled: dict[str, tuple[int, PublicDiscardCause]] = {}
    for entry in entries:
        action_id = _completion_action_id(entry)
        outcome = entry.get("outcome")
        if action_id is None or _is_provisional(entry) or not isinstance(outcome, dict):
            continue
        cause = outcome.get("cause") if outcome.get("type") == "discarded" else None
        settled[action_id] = (
            cast(int, entry["updatedAt"]),
            cast(PublicDiscardCause, cause) if isinstance(cause, str) else "failure",
        )
    return settled


def _completion_action_id(entry: JsonObject) -> str | None:
    """The completion action an assistant or reasoning entry was produced by."""
    entry_id = entry.get("id")
    if not isinstance(entry_id, str):
        return None
    if entry_id.startswith("assistant-"):
        return entry_id.removeprefix("assistant-")
    if entry_id.startswith("reasoning-"):
        return entry_id.removeprefix("reasoning-").rpartition("-")[0] or None
    return None


def _belongs_to_action(entry: JsonObject, action_id: str) -> bool:
    return _completion_action_id(entry) == action_id


def _settled_if_provisional_of_action(
    entry: JsonObject, *, action_id: str, observed_at: int, cause: PublicDiscardCause
) -> JsonObject:
    if _is_provisional(entry) and _belongs_to_action(entry, action_id):
        return _settled_provisional_entry(entry, observed_at, cause=cause)
    return entry


def _merge_provisional_entry(
    entries: EditableHistory,
    entry_id: str,
    append: JsonObject,
    extend: Callable[[JsonObject], JsonObject],
    observed_at: int,
) -> EditableHistory:
    index = _entry_index(entries, entry_id)
    if index is None:
        entries.append(append)
        return entries
    entry = entries[index]
    if not _is_provisional(entry):
        # Committed or settled content supersedes a late fragment.
        return entries
    updated = extend(entry)
    updated["updatedAt"] = observed_at
    entries[index] = updated
    return entries


def _merge_provisional_message(
    entries: EditableHistory,
    session_id: str,
    delta: CompletionDelta,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> EditableHistory:
    entry_id = f"assistant-{delta.action_id}"

    def extend(entry: JsonObject) -> JsonObject:
        content = entry.get("content")
        blocks = list(content) if isinstance(content, list) else []
        head = (
            blocks[0]
            if blocks and isinstance(blocks[0], dict)
            else {"type": "text", "text": ""}
        )
        text = head.get("text")
        updated_head = {
            **head,
            "text": (text if isinstance(text, str) else "") + delta.text,
        }
        return cast(JsonObject, {**entry, "content": [updated_head, *blocks[1:]]})

    return _merge_provisional_entry(
        entries,
        entry_id,
        cast(
            JsonObject,
            {
                "type": "message",
                "id": entry_id,
                "sessionId": session_id,
                "turnId": delta.turn_id,
                "createdAt": observed_at,
                "updatedAt": observed_at,
                "generationStatus": "in_progress",
                "outcome": None,
                "relatedEntryId": None,
                "inputEntryId": input_entry_id,
                "role": "assistant",
                "content": [{"type": "text", "text": delta.text}],
                "source": "harness",
            },
        ),
        extend,
        observed_at,
    )


def _merge_provisional_reasoning(
    entries: EditableHistory,
    session_id: str,
    delta: CompletionDelta,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> EditableHistory:
    entry_id = f"reasoning-{delta.action_id}-0"

    def extend(entry: JsonObject) -> JsonObject:
        text = entry.get("text")
        return cast(
            JsonObject,
            {
                **entry,
                "text": (text if isinstance(text, str) else "") + delta.reasoning,
            },
        )

    return _merge_provisional_entry(
        entries,
        entry_id,
        cast(
            JsonObject,
            {
                "type": "reasoning",
                "id": entry_id,
                "sessionId": session_id,
                "turnId": delta.turn_id,
                "createdAt": observed_at,
                "updatedAt": observed_at,
                "generationStatus": "in_progress",
                "outcome": None,
                "relatedEntryId": None,
                "inputEntryId": input_entry_id,
                "text": delta.reasoning,
                "summary": [],
            },
        ),
        extend,
        observed_at,
    )


def _cleared_provisional_entries(
    entries: EditableHistory, action_id: str, observed_at: int
) -> EditableHistory:
    """Blank the action's streamed content, keeping the entries themselves.

    A retry restates its answer from the beginning under the same ids, so the
    abandoned attempt's text has to go or the two would read as one. Removing
    the entries would do that too, but the client learns of history through
    added/updated events only: one dropped after it was published is never
    retracted and spins in_progress for the rest of the session. Emptied in
    place it keeps an id the retry can refill and the turn's end can settle.
    """

    def cleared(entry: JsonObject) -> JsonObject:
        if not (_is_provisional(entry) and _belongs_to_action(entry, action_id)):
            return entry
        emptied = (
            {"text": ""}
            if entry.get("type") == "reasoning"
            else {"content": [{"type": "text", "text": ""}]}
        )
        return cast(JsonObject, {**entry, **emptied, "updatedAt": observed_at})

    return map_entries(entries, cleared, Scope(streamed=True))


def _without_provisional(state: PublicSessionState) -> PublicSessionState:
    """The journalable view of ``state``: everything but live streamed content."""
    entries = state.history.entries
    if not _may_hold_streamed_entry(entries):
        return state
    # Streamed tool output is only ever set on an entry in memory, as changing
    # one moves it out of a stored prefix, so the scope of streamed completion
    # content reaches it too.
    durable = map_entries(
        filter_entries(
            entries, lambda entry: not _is_provisional(entry), Scope(streamed=True)
        ),
        _without_streamed_output,
        Scope(streamed=True),
    )
    if same_history(durable, entries):
        return state
    return state.model_copy(
        update={"history": state.history.model_copy(update={"entries": durable})}
    )


def _is_running_effect(entry: JsonObject) -> bool:
    state = entry.get("state")
    return (
        entry.get("type") == "effect"
        and entry.get("generationStatus") == "in_progress"
        and isinstance(state, dict)
        and state.get("status") == "running"
    )


def _streamed_output(entry: JsonObject) -> str:
    """What a running tool Action printed so far, as the live view shows it.

    A running effect's ``state.outputText`` holds nothing else: its builder
    (``_running_effect_entry``) leaves it empty, and only
    ``append_provisional_tool_output`` fills it. The journal never holds it
    (``_without_provisional``), and the Action's result, or the end of its
    Turn, replaces it.
    """
    if not _is_running_effect(entry):
        return ""
    output = cast(JsonObject, entry["state"]).get("outputText")
    return output if isinstance(output, str) else ""


def _with_streamed_output(entry: JsonObject, output: str) -> JsonObject:
    state = cast(JsonObject, entry["state"])
    return cast(JsonObject, {**entry, "state": {**state, "outputText": output}})


def _without_streamed_output(entry: JsonObject) -> JsonObject:
    return _with_streamed_output(entry, "") if _streamed_output(entry) else entry


def _restore_live_tool_output(
    entries: EditableHistory, live: Sequence[JsonObject]
) -> bool:
    """Put back the output ``live`` shows for calls ``entries`` shows running,
    and return whether there was any.

    ``entries`` comes from the store, which never holds that output: without
    this, a resync would blank a running command's output on screen until it
    printed again.
    """
    # Only an entry in memory can hold streamed output; see _without_provisional.
    in_memory = live.tail if isinstance(live, HistoryEntries) else live
    if "in_progress" not in map(dict.get, in_memory, repeat("generationStatus")):
        return False
    restored = False
    for entry in in_memory:
        output = _streamed_output(entry)
        if not output:
            continue
        index = _entry_index(entries, cast(str, entry["id"]))
        if index is None or not _is_running_effect(entries[index]):
            continue
        entries[index] = _with_streamed_output(entries[index], output)
        restored = True
    return restored


def public_notice_entry(  # noqa: PLR0913 - explicit notice fields
    session_id: str,
    entry_id: str,
    *,
    kind: str,
    scope: str,
    observed_at: int,
    turn_id: str | None,
    tool_call_id: str | None = None,
    tool_name: str | None = None,
    hook_name: str | None = None,
    status: str | None = None,
    content: str | None = None,
) -> JsonObject:
    """Build a public ``notice`` history entry (``PublicNoticeEntry`` + ``HookNoticeDetail``
    wire shape) for a user hook, in the Turn ``turn_id`` its hook ran in. Unset detail fields
    are omitted; the client model forbids extra keys and defaults them.
    """
    detail: dict[str, JsonValue] = {"kind": kind, "scope": scope}
    if tool_name is not None:
        detail["toolName"] = tool_name
    if tool_call_id is not None:
        detail["toolCallId"] = tool_call_id
    if hook_name is not None:
        detail["hookName"] = hook_name
    if status is not None:
        detail["status"] = status
    if content is not None:
        detail["content"] = content
    level = (
        "warning" if status == "warning" else "error" if status == "error" else "info"
    )
    return cast(
        JsonObject,
        {
            "type": "notice",
            "id": entry_id,
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "level": level,
            "relatedEntryId": None,
            "inputEntryId": None,
            "message": content or _notice_message(kind, hook_name),
            "detail": detail,
        },
    )


def _notice_message(kind: str, hook_name: str | None) -> str:
    if kind == "hook_run_started":
        return "Running hooks"
    if kind == "hook_run_completed":
        return "Hooks completed"
    if kind == "hook_started":
        return f"Running hook {hook_name}" if hook_name else "Running hook"
    return f"Hook {hook_name} completed" if hook_name else "Hook completed"


def _client_message_id(content: Sequence[Any]) -> str | None:
    return _content_meta_value(content, "vibe_client_message_id")


def _active_input_entry_id(latest_turn: object, turn_id: str | None) -> str | None:
    if (
        isinstance(latest_turn, InProgressPublicTurn)
        and latest_turn.id == turn_id
        and latest_turn.input_entry_id is not None
    ):
        return latest_turn.input_entry_id
    return None


def _steered_input_entry_id(
    entries: Sequence[JsonObject],
    turn_id: str,
    active_input_entry_id: str | None,
    content: Sequence[Any],
) -> str | None:
    client_message_id = _client_message_id(content)
    if client_message_id is not None:
        entry = _find_entry(entries, client_message_id)
        if _is_steering_user_entry(entry, turn_id):
            return client_message_id

    start = turn_start(entries, turn_id)
    if start is None:
        return None
    if active_input_entry_id is not None:
        active = _entry_index(entries, active_input_entry_id)
        if active is None:
            return None
        start = max(start, active + 1)
    for entry in entries[start:]:
        if _is_steering_user_entry(entry, turn_id):
            entry_id = entry.get("id")
            if isinstance(entry_id, str):
                return entry_id
    return None


def _is_steering_user_entry(entry: JsonObject | None, turn_id: str) -> bool:
    return (
        entry is not None
        and entry.get("type") == "message"
        and entry.get("role") == "user"
        and entry.get("source") == "turn_steer"
        and entry.get("turnId") == turn_id
    )


def _content_meta_value(content: Sequence[Any], key: str) -> str | None:
    for part in content:
        meta = getattr(part, "meta", None)
        if isinstance(meta, dict) and isinstance(meta.get(key), str):
            return meta[key]
    return None


def _content_meta_object(content: Sequence[Any], key: str) -> JsonObject | None:
    for part in content:
        meta = getattr(part, "meta", None)
        if isinstance(meta, dict) and isinstance(value := meta.get(key), dict):
            return cast(JsonObject, value)
    return None


def _content_preview(content: Sequence[Any]) -> str:
    return _text_preview([
        part.text for part in content if isinstance(part, RustTextContentBlock)
    ])


def _text_preview(parts: Sequence[str]) -> str:
    text = "\n".join(parts).strip().replace("\n", " ")
    if len(text) > _PREVIEW_MAX_CHARS:
        return text[:_PREVIEW_MAX_CHARS].rstrip() + "…"
    return text


def _running_effect_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    action: RustToolCallAction,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> JsonObject:
    tool_name, detail = _effect_detail(action.call)
    return cast(
        JsonObject,
        {
            "type": "effect",
            "id": effect_entry_id(entries, action.action_id, action.turn_id),
            "sessionId": session_id,
            "turnId": action.turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "in_progress",
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "title": tool_name,
            "detail": detail,
            "state": {"status": "running", "outputText": ""},
            # The model's call ID, which the call's hook notices name.
            "toolCallId": action.call_id,
        },
    )


def _running_compaction_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    action: RustLLMCallAction,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> JsonObject:
    compaction_id = action.compaction_id
    attempt = action.attempt
    if compaction_id is None or attempt is None:
        raise ValueError("compaction action is missing its identity")
    entry_id = f"checkpoint-compaction-{compaction_id}"
    existing = _find_entry(entries, entry_id)
    created_at = existing.get("createdAt") if existing is not None else observed_at
    return cast(
        JsonObject,
        {
            "type": "checkpoint",
            "id": entry_id,
            "sessionId": session_id,
            "turnId": action.turn_id,
            "createdAt": created_at,
            "updatedAt": observed_at,
            "generationStatus": "in_progress",
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "kind": "compaction",
            "message": "Compacting context",
            "details": {"trigger": action.trigger, "attempt": attempt},
        },
    )


def _model_change_count(entries: Sequence[JsonObject]) -> int:
    return count_entries(entries, "checkpoint", "model_change")


def _model_change_entry(
    session_id: str, model: str, sequence: int, observed_at: int
) -> JsonObject:
    return cast(
        JsonObject,
        {
            "type": "checkpoint",
            "id": f"checkpoint-model-change-{sequence}",
            "sessionId": session_id,
            # The change sits between two turns, so it belongs to neither.
            "turnId": None,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": None,
            "kind": "model_change",
            "message": f"Model changed to {model}",
            "details": {"model": model},
        },
    )


def _resumed_count(entries: Sequence[JsonObject]) -> int:
    return count_entries(entries, "checkpoint", "resumed")


def _resumed_entry(
    session_id: str, turn_id: str, sequence: int, observed_at: int
) -> JsonObject:
    return cast(
        JsonObject,
        {
            "type": "checkpoint",
            "id": f"checkpoint-resumed-{sequence}",
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": None,
            "kind": "resumed",
            "message": "Resumed after a restart",
            "details": {},
        },
    )


def _agent_change_count(entries: Sequence[JsonObject]) -> int:
    return count_entries(entries, "checkpoint", "agent_change")


def _agent_change_entry(
    session_id: str, agent: str, sequence: int, observed_at: int, turn_id: str | None
) -> JsonObject:
    return cast(
        JsonObject,
        {
            "type": "checkpoint",
            "id": f"checkpoint-agent-change-{sequence}",
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "kind": "agent_change",
            "message": f"Agent changed to {agent}",
            "details": {"agent": agent},
        },
    )


def _completed_compaction_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    observation: RustContextCompactedObservation,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> JsonObject:
    return _terminal_compaction_entry(
        session_id,
        entries,
        compaction_id=observation.compaction_id,
        turn_id=observation.turn_id,
        observed_at=observed_at,
        input_entry_id=input_entry_id,
        message="Context compacted",
        details={
            "trigger": observation.trigger,
            "attempt": observation.attempt,
            "summaryLength": len(observation.summary),
        },
    )


def _compaction_failure_reason(
    error: RustProtocolError,
) -> Literal["tool_call", "empty_summary"] | None:
    """Map a Core summary rejection to its public compaction-failure reason.

    Core collapses every summary-content rejection into a single
    ``invalid_compaction_summary`` code, so the ``tool_call`` vs ``empty_summary``
    distinction is recovered from the Core-owned message. Other failure codes
    (size overflow, provider stream) have no summary-failure reason and return
    ``None``, so the Host emits ``auto_compact_triggered`` but not
    ``compaction_failed`` for them. This matches the Core error strings in
    ``core/src/core/features/compaction/execution.rs``.
    """
    if error.code != "invalid_compaction_summary":
        return None
    message = error.message.lower()
    if "tool call" in message:
        return "tool_call"
    if "empty" in message:
        return "empty_summary"
    # A malformed-delimiter summary produced no usable text either.
    return "empty_summary"


def _failed_compaction_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    observation: RustContextCompactionFailedObservation,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> JsonObject:
    return _terminal_compaction_entry(
        session_id,
        entries,
        compaction_id=observation.compaction_id,
        turn_id=observation.turn_id,
        observed_at=observed_at,
        input_entry_id=input_entry_id,
        message="Context compaction failed",
        details={
            "trigger": observation.trigger,
            "attempt": observation.attempt,
            "error": {"code": observation.error.code},
            # Public summary-failure reason, recovered where the Core message is
            # available; None for size overflow or provider-stream failures.
            "reason": _compaction_failure_reason(observation.error),
        },
    )


def _terminal_compaction_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    *,
    compaction_id: str,
    turn_id: str | None,
    observed_at: int,
    input_entry_id: str | None,
    message: str,
    details: JsonObject,
) -> JsonObject:
    entry_id = f"checkpoint-compaction-{compaction_id}"
    existing = _find_entry(entries, entry_id)
    created_at = existing.get("createdAt") if existing is not None else observed_at
    existing_input_entry_id = (
        existing.get("inputEntryId") if existing is not None else None
    )
    effective_input_entry_id = (
        existing_input_entry_id
        if isinstance(existing_input_entry_id, str)
        else input_entry_id
    )
    return cast(
        JsonObject,
        {
            "type": "checkpoint",
            "id": entry_id,
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": created_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": effective_input_entry_id,
            "kind": "compaction",
            "message": message,
            "details": details,
        },
    )


def _add_token_usage(current: TokenUsage | None, added: Any) -> TokenUsage:
    previous = current or TokenUsage(
        input_tokens=0, output_tokens=0, total_tokens=0, cached_input_tokens=0
    )
    return TokenUsage(
        input_tokens=previous.input_tokens + added.input_tokens,
        output_tokens=previous.output_tokens + added.output_tokens,
        total_tokens=previous.total_tokens + added.total_tokens,
        cached_input_tokens=previous.cached_input_tokens + added.cached_input_tokens,
    )


def _completed_effect_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    observation: RustToolResultCommittedObservation,
    observed_at: int,
    *,
    input_entry_id: str | None,
    approval_record: ApprovalRecordV1 | None,
) -> JsonObject:
    entry_id = effect_entry_id(entries, observation.action_id, observation.turn_id)
    existing = _find_entry(entries, entry_id)
    result = observation.result
    serialized = _effect_output(result, approval_record)
    # A legacy result and a tool can carry identical keys. Neither is a gate.
    if isinstance(result, RustToolFailureResult):
        effect_state = _failure_effect_state(result, serialized)
    else:
        title = _entry_title(existing) or _tool_effect_detail(observation.call)[0]
        message = _settled_message(existing) or f"{title} completed"
        output = serialized
        display: JsonObject = {"success": True, "message": message}
        note = approval_record.note if approval_record is not None else None
        if note:
            display["approvalNote"] = note
        effect_state = {"status": "completed", "output": output, "display": display}
    _show_decision(effect_state, approval_record)
    if existing is not None:
        updated = dict(existing)
        detail = _completed_effect_detail(existing, result.meta)
        updated.update({
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "detail": detail,
            "state": effect_state,
        })
        return cast(JsonObject, updated)
    # Every started tool Action has an entry, so a failure without one is a call Core settled
    # without starting it (denied, skipped, rejected arguments, stopped program). Core settles
    # calls only with failures: a success without an entry means its start entry is missing.
    if isinstance(result, RustToolSuccessResult):
        add_uncorrelated_tool_result()
        tool_name, detail = _effect_detail(observation.call)
    else:
        # A plain tool entry even for agents.spawn: no subagent started, and the call keeps
        # the arguments Core settled.
        tool_name, detail = _tool_effect_detail(observation.call)
    display = dict(cast(JsonObject, detail["display"]))
    if isinstance(result, RustToolFailureResult):
        # The header names the call without a verb: the call did not run, and the body
        # shows the error.
        display["settledVerb"] = ""
        display["settledMessage"] = display["message"]
    return cast(
        JsonObject,
        {
            "type": "effect",
            "id": entry_id,
            "sessionId": session_id,
            "turnId": observation.turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "title": tool_name,
            "detail": {**detail, "display": display},
            "state": effect_state,
            # A call a pre_tool hook denied names its hook line by this ID too.
            "toolCallId": observation.call_id,
        },
    )


def _failure_effect_state(
    result: RustToolFailureResult, serialized: JsonValue
) -> JsonObject:
    if result.error.code == "tool_skipped":
        reason = effect_output_text({"output": serialized}) or result.error.message
        return {
            "status": "skipped",
            "reason": reason,
            "display": {"success": False, "message": reason},
        }
    message = result.error.message
    return {
        "status": "failed",
        "error": {
            "code": result.error.code,
            "message": message,
            "details": result.error.details,
        },
        "output": serialized,
        "display": {"success": False, "message": message},
    }


def _rejected_call_effect_entry(
    session_id: str,
    entries: Sequence[JsonObject],
    turn_id: str,
    call: RustModelToolCallPart,
    tool_name: str,
    result: RustToolFailureResult,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> JsonObject:
    """The failed entry of a model call Core rejected unrun, such as an unknown tool."""
    display = _generic_display(tool_name, tool_name)
    display["settledVerb"] = ""
    return cast(
        JsonObject,
        {
            "type": "effect",
            "id": effect_entry_id(entries, f"rejected-{call.id}", turn_id),
            "sessionId": session_id,
            "turnId": turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "title": tool_name,
            "detail": {
                "kind": "tool",
                "toolName": tool_name,
                "input": _call_input(call),
                "display": display,
            },
            "state": _failure_effect_state(result, _effect_output(result)),
            "toolCallId": call.id,
        },
    )


def _call_input(call: RustModelToolCallPart) -> JsonObject:
    """The call's arguments, wrapped when they are not a JSON object."""
    arguments = call.arguments
    if not isinstance(arguments, RustJsonToolArguments):
        return {"arguments": arguments.raw}
    if isinstance(arguments.value, dict):
        return arguments.value
    return {"arguments": arguments.value}


def _effect_output(
    result: RustToolSuccessResult | RustToolFailureResult,
    approval: ApprovalRecordV1 | None = None,
) -> JsonValue:
    """The tool result an effect entry keeps, without the bytes of its images.

    The Core history keeps the images the model reads. The entry is what
    clients render, and a client draws no image from it, so a copy of the
    bytes here would only double what the session stores.
    """
    content = [
        part.model_copy(update={"data": ""})
        if isinstance(part, RustImageContentBlock)
        else part
        for part in result.content
    ]
    meta = result.meta
    if shown := approval_metadata(approval):
        meta = dict(meta or {})
        for key, value in shown.items():
            meta.setdefault(key, value)
    return cast(
        JsonValue,
        result.model_copy(update={"content": content, "meta": meta}).model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
    )


def _completed_tool_discovery_effect_entry(
    session_id: str,
    observation: RustToolDiscoveryFinishedObservation,
    observed_at: int,
    *,
    input_entry_id: str | None,
) -> JsonObject:
    """Make the Core-local discovery call visible without exposing its query."""
    message = "for relevant tools"
    return cast(
        JsonObject,
        {
            "type": "effect",
            "id": f"effect-tool-discovery-{observation.call_id}",
            "sessionId": session_id,
            "turnId": observation.turn_id,
            "createdAt": observed_at,
            "updatedAt": observed_at,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "inputEntryId": input_entry_id,
            "title": "Searching for relevant tools",
            "detail": {
                "kind": "tool",
                "toolName": "search_tool_functions",
                "input": {"mode": observation.summary.kind},
                "display": {
                    "summary": "Searching for relevant tools",
                    "verb": "Searching",
                    "message": "Searching for relevant tools",
                    "settledVerb": "Searched",
                    "settledMessage": message,
                    "statusText": "Searching for relevant tools",
                },
            },
            "state": {
                "status": "completed",
                "output": {
                    "mode": observation.summary.kind,
                    "toolCount": observation.summary.tool_count,
                    "connectorNoticeCount": observation.summary.connector_notice_count,
                },
                "outputText": "",
                "display": {"success": True, "verb": "Searched", "message": message},
            },
        },
    )


def _settle_open_effects(
    entries: Sequence[JsonObject],
    turn_id: str,
    observed_at: int,
    *,
    cancelled: bool,
    reason: str,
    approvals: UnprojectedApprovals | None = None,
) -> list[JsonObject] | HistoryEntries:
    # A later call can reuse a model ID. Resolve the current open entry using
    # the same allocator as on start, rather than parsing a suffixed history ID.
    records = {
        effect_entry_id(entries, action_id, turn_id): record
        for action_id, record in (
            approvals.for_turn(turn_id) if approvals else {}
        ).items()
    }

    def settled(entry: JsonObject) -> JsonObject:
        if _is_open_effect(entry, turn_id):
            # What a call streamed is no result of it, and the journal never
            # held it: the settled entry keeps none of it.
            return _settled_open_effect_entry(
                _without_streamed_output(entry),
                observed_at,
                approval=records.get(cast(str, entry["id"])),
                cancelled=cancelled,
                reason=reason,
            )
        if _is_provisional(entry) and entry.get("turnId") == turn_id:
            # Partial assistant text or reasoning from an abandoned or failed
            # completion stays visible with its content, matching the legacy
            # projector's finalize(): the turn will send no more of it. It is
            # discarded rather than committed -- the Core never accepted this
            # content, so it is not in the model's context and must not read
            # to the user as an answer the assistant stands behind.
            return _settled_provisional_entry(
                entry, observed_at, cause="interrupt" if cancelled else "failure"
            )
        return entry

    return map_entries(entries, settled, Scope(turn_id=turn_id, unsettled=True))


def _is_open_effect(entry: JsonObject, turn_id: str) -> bool:
    return (
        entry.get("type") == "effect"
        and entry.get("turnId") == turn_id
        and entry.get("generationStatus") != "completed"
    )


type PublicDiscardCause = Literal["failure", "skipped", "steer", "interrupt", "retry"]


def _discarded_outcome(cause: PublicDiscardCause) -> JsonObject:
    return {"type": "discarded", "cause": cause}


def _is_turn_start_user_message(entry: JsonObject, turn_id: str) -> bool:
    return (
        entry.get("type") == "message"
        and entry.get("role") == "user"
        and entry.get("turnId") == turn_id
        and entry.get("source") == "turn_start"
    )


def message_hiding_hook(output: Sequence[RustContentBlock]) -> str | None:
    """The pre_agent hook that skipped the Turn and hid the message it blocked."""
    for part in output:
        if isinstance(part, RustTextContentBlock):
            name = (part.meta or {}).get(HOOK_HIDE_MESSAGE_META_KEY)
            if isinstance(name, str):
                return name
    return None


def _is_pre_agent_hook_line(entry: JsonObject, turn_id: str) -> bool:
    # The CLI drops the same lines live (``drop_unconfirmed_prompts`` in
    # cli-rust ``transcript/local.rs``): no notification removes an entry.
    detail = entry.get("detail")
    return (
        entry.get("type") == "notice"
        and entry.get("turnId") == turn_id
        and isinstance(detail, dict)
        and detail.get("kind") == "hook_completed"
        and detail.get("scope") == "pre_agent"
    )


def _without_hidden_message(
    entries: EditableHistory, turn_id: str, preview: str
) -> tuple[EditableHistory, str]:
    """``entries`` without the user message a hook hid, nor the lines earlier
    pre_agent hooks left on it, and the session preview, taken from the next user
    message when the hidden one gave it.
    """
    hidden = [
        entry
        for entry in _from_turn(entries, turn_id)
        if _is_turn_start_user_message(entry, turn_id)
    ]
    kept = filter_entries(
        entries,
        lambda entry: (
            not (
                _is_turn_start_user_message(entry, turn_id)
                or _is_pre_agent_hook_line(entry, turn_id)
            )
        ),
        Scope(turn_id=turn_id),
    )
    if hidden and preview == first_user_message_preview(hidden):
        preview = first_user_message_preview(kept)
    return kept, preview


def _with_discarded_user_message(
    entries: Sequence[JsonObject],
    turn_id: str,
    observed_at: int,
    cause: PublicDiscardCause,
) -> list[JsonObject] | HistoryEntries:
    """``entries`` with the user message that started ``turn_id`` marked discarded.

    Core says so when the Turn ended before its pre_agent hook passed the message on:
    the hook skipped the Turn (``"skipped"``), or the Turn was interrupted
    (``"interrupt"``) or failed (``"failure"``). No model call read the message and
    the Core keeps no trace of it, so rewind and fork place it from the public history.
    """

    def discarded(entry: JsonObject) -> JsonObject:
        if _is_turn_start_user_message(entry, turn_id):
            return cast(
                JsonObject,
                {
                    **entry,
                    "updatedAt": observed_at,
                    "outcome": _discarded_outcome(cause),
                },
            )
        return entry

    return map_entries(entries, discarded, Scope(turn_id=turn_id))


def _settled_provisional_entry(
    entry: JsonObject, observed_at: int, *, cause: PublicDiscardCause
) -> JsonObject:
    updated = dict(entry)
    updated.update({
        "updatedAt": observed_at,
        "generationStatus": "completed",
        "outcome": _discarded_outcome(cause),
    })
    return cast(JsonObject, updated)


def _public_discard_cause(cause: RustCompletionDiscardCause) -> PublicDiscardCause:
    """The public lifecycle cause for a candidate the Core discarded.

    A rejected or skipped candidate reads as ``failure``, the cause the turn-end
    settle already gives such content. ``"skipped"`` marks only a user message no
    model call read.
    """
    if cause.type == "interrupt":
        return "interrupt"
    if cause.type == "steer":
        return "steer"
    if cause.type == "retry":
        return "retry"
    return "failure"


def _show_decision(state: JsonObject, record: ApprovalRecordV1 | None) -> None:
    if record is not None and record.decision is not None:
        state["decision"] = record.decision.decision
        state["approvalType"] = record.decision.approval_type
        state["approvalSource"] = record.decision.approval_source


def _settled_open_effect_entry(
    entry: JsonObject,
    observed_at: int,
    *,
    cancelled: bool,
    reason: str,
    approval: ApprovalRecordV1 | None,
) -> JsonObject:
    state = entry.get("state")
    output_text = ""
    if isinstance(state, dict):
        output = state.get("outputText")
        output_text = output if isinstance(output, str) else ""
    if cancelled:
        effect_state: JsonObject = {
            "status": "cancelled",
            "reason": reason,
            "outputText": output_text,
            "display": {"success": False, "message": reason},
        }
    else:
        effect_state = {
            "status": "failed",
            "error": {"message": reason},
            "outputText": output_text,
            "display": {"success": False, "message": reason},
        }
    _show_decision(effect_state, approval)
    updated = dict(entry)
    updated.update({
        "updatedAt": observed_at,
        "generationStatus": "completed",
        "state": effect_state,
    })
    return cast(JsonObject, updated)


def _effect_detail(
    call: RustRuntimeBuiltinToolCall | RustProvidedToolCall,
) -> tuple[str, JsonObject]:
    if isinstance(call, RustRuntimeBuiltinToolCall):
        tool_name = call.name
        if tool_name == "agents.spawn":
            arguments = call.arguments if isinstance(call.arguments, dict) else {}
            agent_name = (
                _str_argument(cast(JsonObject, arguments), "name") or "subagent"
            )
            agent_type = (
                _str_argument(cast(JsonObject, arguments), "config_name") or "generic"
            )
            message = _str_argument(cast(JsonObject, arguments), "message") or ""
            return (
                tool_name,
                {
                    "kind": "subagent",
                    "toolName": tool_name,
                    "input": {"task": message, "agent": agent_type},
                    "childSessionId": None,
                    "agentName": agent_name,
                    "display": {
                        "summary": f"Starting {agent_name}",
                        "verb": "Starting",
                        "message": agent_name,
                        "settledVerb": "Started",
                        "settledMessage": f"Started {agent_name}",
                        "statusText": f"Starting {agent_name}",
                    },
                },
            )
    return _tool_effect_detail(call)


def _tool_effect_detail(
    call: RustRuntimeBuiltinToolCall | RustProvidedToolCall,
) -> tuple[str, JsonObject]:
    """A plain tool effect: the call's own name and arguments, with the generic display."""
    if isinstance(call, RustRuntimeBuiltinToolCall):
        tool_name = call.name
    else:
        tool_name = f"{call.group_name}.{call.tool_name}"
    return (
        tool_name,
        {
            "kind": "tool",
            "toolName": tool_name,
            "input": call.arguments,
            "display": _generic_display(tool_name, tool_name),
        },
    )


def _generic_display(summary: str, tool_name: str) -> JsonObject:
    return {
        "summary": summary,
        "verb": "Running",
        "message": summary,
        "settledVerb": "Ran",
        "settledMessage": summary,
        "statusText": f"Running {tool_name}",
    }


def _str_argument(arguments: JsonObject, name: str) -> str | None:
    value = arguments.get(name)
    return value if isinstance(value, str) else None


def _completed_effect_detail(
    existing: JsonObject, result_meta: JsonObject | None
) -> JsonObject:
    detail = existing.get("detail")
    if not isinstance(detail, dict) or detail.get("kind") != "subagent":
        return cast(JsonObject, detail) if isinstance(detail, dict) else {}
    annotation = (
        result_meta.get("mistral.vibe.subagent") if result_meta is not None else None
    )
    if not isinstance(annotation, dict):
        return cast(JsonObject, detail)
    child_session_id = annotation.get("childSessionId")
    if not isinstance(child_session_id, str) or not child_session_id:
        return cast(JsonObject, detail)
    completed = dict(detail)
    existing_child_session_id = completed.get("childSessionId")
    if existing_child_session_id not in {None, child_session_id}:
        raise ValueError("subagent effect child Session link changed after reservation")
    completed["childSessionId"] = child_session_id
    return cast(JsonObject, completed)


def effect_output_text(state: Mapping[str, Any]) -> str:
    """A settled effect's text output: its ``outputText``, else its output's text content."""
    text = state.get("outputText")
    if isinstance(text, str):
        return text
    output = state.get("output")
    content = output.get("content") if isinstance(output, Mapping) else None
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"]
        for block in content
        if isinstance(block, Mapping)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def _program_parent_call(action_id: str, call_id: str) -> str | None:
    # Core action_id.rs::tool, execution.rs::typescript_execution_id, code_mode/v8.rs::__operationId.
    parts = ("mistral.ai/harness-core/action-id/v1", "tool", "programmatic", call_id)
    name = b"".join(
        len(encoded := part.encode()).to_bytes(8, "big") + encoded for part in parts
    )
    expected = UUID(
        bytes=hashlib.sha1(NAMESPACE_URL.bytes + name).digest()[:16], version=5
    )
    if action_id != str(expected):
        return None
    execution, separator, operation = call_id.rpartition(":tool:")
    if (
        not separator
        or not operation.isdecimal()
        or not execution.startswith("typescript:")
    ):
        return None
    count, separator, parent_round = execution.removeprefix("typescript:").partition(
        ":"
    )
    parent, separator, round_id = parent_round.rpartition(":")
    return parent if count.isdecimal() and separator and round_id.isdecimal() else None


def effect_entry_id(entries: Sequence[JsonObject], action_id: str, turn_id: str) -> str:
    """The public history ID of the effect entry for a tool Action.

    Core names a tool Action after the model's call ID, which a provider can
    reuse, in a later reply of the same turn or in a later turn. The entry is
    ``effect-{action_id}`` while that ID is free or names the Action's own entry
    still in progress; once an earlier run has settled under it, a new run
    takes the first free ``effect-{action_id}-{n}``, so neither overwrites the
    other. Only an entry still in progress can be this Action's own, so
    starting, approving and completing it all resolve to the same ID.
    """
    entry_id = f"effect-{action_id}"
    owner = _find_entry(entries, entry_id)
    if owner is None or _owned_by(owner, turn_id):
        return entry_id
    occurrence = 1
    while True:
        candidate = f"{entry_id}-{occurrence}"
        owner = _find_entry(entries, candidate)
        if owner is None or _owned_by(owner, turn_id):
            return candidate
        occurrence += 1


def _owned_by(entry: JsonObject, turn_id: str) -> bool:
    """Whether ``entry`` can be a tool Action's own: still in progress in its Turn."""
    return (
        entry.get("generationStatus") == "in_progress"
        and entry.get("turnId") == turn_id
    )


def _find_entry(entries: Sequence[JsonObject], entry_id: str) -> JsonObject | None:
    """The first entry with ``entry_id``."""
    index = _entry_index(entries, entry_id)
    return None if index is None else entries[index]


def _replace_entry(
    entries: EditableHistory, entry_id: str, replacement: JsonObject
) -> bool:
    return replace_projection_entry(entries, entry_id, replacement)


def _entry_index(entries: Sequence[JsonObject], entry_id: str) -> int | None:
    """Where the first entry with ``entry_id`` is."""
    return entry_index(entries, entry_id)


def _entry_title(entry: JsonObject | None) -> str | None:
    if entry is None:
        return None
    title = entry.get("title")
    return title if isinstance(title, str) else None


def _settled_message(entry: JsonObject | None) -> str | None:
    if entry is None:
        return None
    detail = entry.get("detail")
    if not isinstance(detail, dict):
        return None
    display = detail.get("display")
    if not isinstance(display, dict):
        return None
    message = display.get("settledMessage")
    return message if isinstance(message, str) else None


def _completed_stop_reason(
    observation: RustTurnCompletedObservation,
) -> Literal["limit", "length"] | None:
    if observation.stop_reason == "iteration_limit":
        return "limit"
    if observation.stop_reason == "output_limit":
        return "length"
    return None


def _skip_reason(observation: RustTurnCompletedObservation) -> str | None:
    # A skipped Turn has no answer: its output, the hook's reason, is the only
    # record of why. Assistant entries from model calls before a skipped
    # ``pre_llm_call`` are not the answer.
    if observation.stop_reason != "skipped":
        return None
    return _output_text(observation)


def _reject_reason(observation: RustTurnCompletedObservation) -> str | None:
    # A rejected Turn has no answer either: the hook discarded it, and assistant
    # entries from earlier model calls are not the answer.
    if observation.stop_reason != "rejected":
        return None
    return _output_text(observation)


def _output_text(observation: RustTurnCompletedObservation) -> str:
    return "".join(
        part.text
        for part in observation.output
        if isinstance(part, RustTextContentBlock)
    )


def _started_at(latest_turn: object, turn_id: str, fallback: int) -> int:
    if isinstance(latest_turn, InProgressPublicTurn) and latest_turn.id == turn_id:
        return latest_turn.started_at
    return fallback


def _turn_queue_item_id(latest_turn: object, turn_id: str) -> str | None:
    if isinstance(latest_turn, InProgressPublicTurn) and latest_turn.id == turn_id:
        return latest_turn.queue_item_id
    return None


__all__ = [
    "ProjectionUpdate",
    "SessionProjector",
    "effect_entry_id",
    "effect_output_text",
]
