"""One Session's state, kept from Session API reads and stream batches.

``ApiSessionState`` starts from a read (``session/read`` plus
``vibe/session/read``, taken at the same moment) and applies the stream's
batches one at a time. It holds what the adapter needs to show the Session:

- the API's ``Session``, latest ``TurnState`` and open callbacks, from which
  the Vibe status and latest Turn are derived;
- the Session's usage and context size, from the read's ``usage`` and
  ``contextTokens`` and ``session_usage_updated``;
- the pending model call retry, from the read's ``retrying`` and
  ``session_retry_updated``;
- the background processes, from the read and ``background_processes_updated``;
- the latest value of each state-carrying ``vibe.*`` item, for what the API
  cannot carry (queue, Turn details);
- the history, through ``ApiHistoryProjection``, one API entry at a time.

``runtime_state`` gives the Runtime's public state without its history, and
``history`` gives Vibe's public entries, so the adapter builds the client's
state the same way on both paths.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
from pathlib import Path
from typing import Any, TypeGuard, cast

from pydantic import JsonValue, ValidationError

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AnsweredCallbackOutcome,
    ApprovalCallback,
    BackgroundProcess,
    BackgroundProcessesUpdatedEvent,
    CallbackOpenedEvent,
    CallbackOutcome,
    CallbackResolvedEvent,
    CancelledCallbackOutcome,
    CancelledTermination,
    CheckpointHistoryEntry,
    ClientToolCallback,
    CompletedTermination,
    Event,
    FailedCallbackOutcome,
    FailedTermination,
    HistoryEntry,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    HistoryEntryPatchedEvent,
    MessageHistoryEntry,
    NoticeEvent,
    NoticeHistoryEntry,
    Page,
    ReasoningHistoryEntry,
    RetryState,
    Session,
    SessionCallback,
    SessionRetryUpdatedEvent,
    SessionTokenUsage,
    SessionUpdatedEvent,
    SessionUsageUpdatedEvent,
    ToolCallHistoryEntry,
    TurnStartedEvent,
    TurnState,
    TurnTerminatedEvent,
    TurnUpdatedEvent,
    UnknownCallbackOutcome,
    UnknownTermination,
    UnknownValue,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    JsonObject,
    PublicBackgroundProcess,
    PublicSessionState as HarnessPublicSessionState,
)
from mistralai_vibe_local_harness.vibe._session_api_entries import TOOL_CALL_SUFFIX
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    CALLBACK_DETAILS,
    TURN_DETAILS,
    TURN_QUEUE_UPDATED,
    StreamBatch,
    VibeExtensionEvent,
    VibeSessionReadResponse,
)
from mistralai_vibe_local_harness.vibe._summary_checkpoint import (
    SUMMARY_CHECKPOINT_KIND,
    SummaryCheckpointDetails,
)
from vibe.app_server._approval_prompts import (
    APPROVAL_SHOWN,
    ApprovalPrompts,
    ShownApproval,
)
from vibe.app_server._content_text import text_block_texts
from vibe.app_server._earlier_inputs import EarlierInputs
from vibe.app_server._provided_tools import USER_QUESTION
from vibe.app_server._session_api_projection import (
    USER_QUESTION_TITLE,
    ApiHistoryProjection,
    EntryChange,
    ReadProjections,
    question_callback_id,
    question_output,
    runtime_notice_data,
)
from vibe.app_server._session_follower import FollowedProcess, FollowedSessionState
from vibe.app_server._unified_history_projection import approval_call_display
from vibe.app_server._vibe_annotations import CHECKPOINT_KIND, OUTCOME, annotation
from vibe.app_server.models import ApprovalDecisionType, PublicHistoryEntry

logger = logging.getLogger(__name__)

_STATE_ITEMS = frozenset({TURN_QUEUE_UPDATED})
"""The ``vibe.*`` items that replace part of the Session's state."""


@dataclass(slots=True)
class AppliedBatch:
    """What one stream batch changed, for the adapter to publish."""

    history_changes: list[EntryChange] = field(default_factory=list)
    runtime_notices: list[NoticeHistoryEntry | NoticeEvent] = field(
        default_factory=list
    )
    signals: list[VibeExtensionEvent] = field(default_factory=list)
    """``vibe.*`` items that carry no state: notices, authorizations, Smart
    Approve classifications, subagents."""
    opened_callbacks: list[JsonObject] = field(default_factory=list)
    """Callbacks the batch opened, in the Runtime's callback entry format."""
    resolved_callbacks: list[JsonObject] = field(default_factory=list)
    """Callbacks the batch resolved, with their final state."""
    terminated_turns: list[TurnState] = field(default_factory=list)
    """The Turns the batch ended, in order."""
    state_changed: bool = False
    """Whether any item in the batch updated session state (not only signals)."""
    model_changed: bool = False
    """Whether the batch recorded a ``model_change`` checkpoint."""
    compacted: bool = False
    """Whether the batch recorded a completed compaction checkpoint."""

    @property
    def turn_terminated(self) -> bool:
        """Whether the batch ended a Turn: a boundary for parked configuration."""
        return bool(self.terminated_turns)


@dataclass(slots=True)
class _OpenCallback:
    callback: SessionCallback
    opened_at: int
    details: dict[str, JsonValue] = field(default_factory=dict)


_QUESTIONS_KEPT = 100
"""How many questions' API callback IDs a state keeps, to send a repeated or
late answer on to the Runtime, which tells it apart from a new one."""


def _opened_at(details: Mapping[str, JsonValue], fallback: int) -> int:
    """A callback's opening time from its details, or ``fallback`` without one."""
    opened_at = details.get("openedAt")
    return opened_at if isinstance(opened_at, int) else fallback


class StampedRead(SessionReadResponse):
    """A read with the history generation the app server was in before it began.

    Entry positions of the read are those of that generation: a cursor made
    from it carries it, whatever the generation is when the cursor is made.
    """

    history_epoch: int


class ApiSessionState:
    """One Session's state, from a read and then stream batches."""

    def __init__(
        self,
        session_id: str,
        display_roots: Sequence[Path],
        *,
        context_usage: JsonObject | None = None,
        reading_kept: bool = True,
        reading_position: int | None = None,
        approvals: ApprovalPrompts | None = None,
        root: bool = True,
        read_projections: ReadProjections | None = None,
        inputs_from_history: bool = False,
        earlier_inputs: EarlierInputs | None = None,
    ) -> None:
        """``approvals`` is set when the approval gate decides approvals.
        ``root`` says whether the Session is the root, the only one whose
        questions reach the user. ``inputs_from_history`` works out the user
        message each entry, Turn and callback answers from the history, for a
        Session whose runtime does not name it (the target runtime).

        ``context_usage`` is the reading the Session showed before the first
        read, which that read keeps where the Runtime's own state keeps it.
        ``reading_kept`` is whether a null context size keeps that reading:
        false only once a compaction reset it, including when the compaction
        sits outside the read's page. ``reading_position`` is the history
        position of the newest entry that reading accounts for: a successful
        compaction after it resets the reading to zero. None when it accounts
        for no entry, so every compaction a read shows resets it.
        """
        self.session_id = session_id
        self._root = root
        self.history_projection = ApiHistoryProjection(
            session_id,
            display_roots,
            root=root,
            read_projections=read_projections,
            inputs_from_history=inputs_from_history,
            earlier_inputs=earlier_inputs,
        )
        self._session: Session | None = None
        self._turn: TurnState | None = None
        self._read_active_turn_id: str | None = None
        self._callbacks: dict[str, _OpenCallback] = {}
        # The API callback ID of each question, by the ID clients know it by.
        self._question_ids: dict[str, str] = {}
        # The client's answer to each question, by API callback ID: the
        # Runtime's resolution need not carry it, nor tell a repeated answer
        # from a different one.
        self._answers: dict[str, JsonValue] = {}
        self._turn_details: dict[str, dict[str, JsonValue]] = {}
        self._tool_call_entries: dict[str, str] = {}
        self._values: dict[str, dict[str, JsonValue]] = {}
        self._token_usage: JsonObject | None = None
        self._context_usage = context_usage
        self._reading_kept = reading_kept
        self._reading_position = reading_position
        self._retrying: RetryState | None = None
        self._processes: list[BackgroundProcess] = []
        self._runtime_notices: list[NoticeHistoryEntry] = []
        self._approvals = approvals
        self.history_epoch: int | None = None

    def reset(
        self, read: SessionReadResponse, extensions: VibeSessionReadResponse
    ) -> None:
        """Replace everything from a read; history comes from ``read``'s page.

        The read's ``turns`` page, newest first, gives the latest Turn. Without
        one (a read that asked for no Turns), only the active Turn's ID is known.
        """
        state = read.state
        self.history_epoch = (
            read.history_epoch if isinstance(read, StampedRead) else None
        )
        entries = list(state.history.items) if state.history is not None else []
        self._session = state.session
        self._read_active_turn_id = state.active_turn_id
        self._retrying = state.retrying
        self._processes = state.background_processes
        compacted_at = max(
            (e.index for e in entries if _compaction_resets(e)), default=None
        )
        self._runtime_notices = [
            entry
            for entry in entries
            if isinstance(entry, NoticeHistoryEntry)
            and runtime_notice_data(entry) is not None
            and not _pruned_by_compaction(entry, compacted_at)
        ]
        turn = state.turns.items[0] if state.turns and state.turns.items else None
        self._turn = None if _rewound_past(turn, entries) else turn
        values = cast(dict[str, dict[str, Any]], extensions.extensions)
        self._values = {key: values[key] for key in _STATE_ITEMS if key in values}
        self._turn_details = dict(values.get(TURN_DETAILS, {}))
        callback_details = values.get(CALLBACK_DETAILS, {})
        # A Runtime that does not send a callback's opening time leaves the
        # Turn's start as the closest one.
        turn = self._turn
        fallback_opened_at = (
            turn.started_at
            if turn is not None and turn.started_at is not None
            else state.session.updated_at
        )
        self._callbacks = {}
        for callback in state.active_callbacks:
            details = callback_details.get(callback.id, {})
            self._callbacks[callback.id] = _OpenCallback(
                callback, _opened_at(details, fallback_opened_at), details
            )
            self._note_question(callback)
        self._tool_call_entries = {
            entry.tool_call_id: entry.id
            for entry in entries
            if isinstance(entry, ToolCallHistoryEntry)
        }
        self.history_projection.reset(entries)
        # Unless a compaction reset it, a read keeps the last reading, as the
        # Runtime's own state does: this state's own, else the one given when
        # it was made. The page is only the newest entries, so the fold starts
        # from whether this state already kept the reading. A compaction newer
        # than that reading replaces it with zero, which a later entry keeps.
        # When entries newer than the reading may sit before the page, one of
        # them may be such a compaction: the reading is unknown, read as zero.
        ordered = sorted(entries, key=lambda entry: entry.index)
        reading = self._context_usage
        if reading is not None and _page_misses_newer_entries(
            state.history, ordered, self._reading_position
        ):
            reading = context_reading(0)
        self._reading_kept, reading = _fold_reading(
            ordered,
            kept=self._reading_kept,
            reading=reading,
            position=self._reading_position,
        )
        for entry in ordered:
            if _settles_reading(entry):
                self._reading_position = _newest(self._reading_position, entry.index)
        kept = reading if self._reading_kept else None
        self._token_usage, self._context_usage = _harness_usage(
            state.usage, state.context_tokens, kept
        )

    def apply(self, batch: StreamBatch) -> AppliedBatch:
        """Apply one stream batch: every item of one Runtime update."""
        applied = AppliedBatch()
        opened: list[str] = []
        for item in batch.events:
            if isinstance(item, VibeExtensionEvent) and item.type == APPROVAL_SHOWN:
                applied.state_changed = True
                callback_id = cast(str, item.data["callbackId"])
                if callback_id in self._callbacks:
                    opened.append(callback_id)
            elif isinstance(item, VibeExtensionEvent):
                self._apply_extension(item, applied)
            else:
                applied.state_changed = True
                self._apply_api_event(item, applied, opened)
        # Details follow their callback in the batch, so the entry is built last.
        for callback_id in opened:
            self._publish_opened(self._callbacks[callback_id], applied)
        return applied

    @property
    def history(self) -> list[PublicHistoryEntry]:
        return self.history_projection.history

    @property
    def runtime_notices(self) -> tuple[NoticeHistoryEntry, ...]:
        return tuple(self._runtime_notices)

    @property
    def context_usage(self) -> JsonObject | None:
        """The Runtime's ``contextUsage`` this state shows."""
        return self._context_usage

    @property
    def reading_kept(self) -> bool:
        """Whether this state's context reading is one a rewind or model change kept."""
        return self._reading_kept

    @property
    def reading_position(self) -> int | None:
        """The history position of the newest entry the context reading
        accounts for, if any.
        """
        return self._reading_position

    def final_answer_of(self, turn_id: str) -> str | None:
        """The final answer of ``turn_id`` when it is the latest Turn, else None."""
        turn = self._turn
        if turn is None or turn.id != turn_id:
            return None
        return final_answer(turn)

    def is_idle(self) -> bool:
        """Whether the Session has no active Turn, callback, retry, or running process."""
        return (
            self._session is not None
            and self._active_turn_id() is None
            and not self._callbacks
            and self._retrying is None
            and not any(p.status == "running" for p in self._processes)
        )

    def followed_state(self) -> FollowedSessionState:
        """The Session's status and the callbacks open in it."""
        session = self._session
        if session is None:
            raise RuntimeError("The Session state was not read yet")
        return FollowedSessionState(
            status=str(self._status(session)["type"]),
            # The stream is this Session's; a callback that names an owner
            # names it.
            open_callback_ids=frozenset(
                callback_id
                for callback_id, open_callback in self._callbacks.items()
                if open_callback.callback.session_id in {None, self.session_id}
                and not self._hidden(open_callback.callback)
            ),
            processes=tuple(
                FollowedProcess(
                    process_id=process.process_id,
                    command=process.command,
                    status=process.status,
                    exit_code=process.exit_code,
                )
                for process in self._processes
                if not isinstance(process.status, UnknownValue)
            ),
        )

    def background_processes(self) -> list[PublicBackgroundProcess]:
        return [
            PublicBackgroundProcess.model_validate(process)
            for process in _harness_processes(self._processes)
        ]

    def runtime_state(self) -> HarnessPublicSessionState:
        """The Runtime's public state, without its history entries."""
        session = self._session
        if session is None:
            raise RuntimeError("The Session state was not read yet")
        raw: dict[str, Any] = {
            "session": {
                "id": session.id,
                "rootSessionId": session.root_session_id,
                "parentSessionId": session.parent_session_id,
                "title": session.title,
                "preview": session.preview,
                "status": self._status(session),
                "createdAt": session.created_at,
                "updatedAt": session.updated_at,
                "tokenUsage": self._token_usage,
                "contextUsage": self._context_usage,
            },
            "history": {"range": "latest", "entries": []},
            "activeCallbacks": [
                callback
                for open_callback in self._callbacks.values()
                if (callback := self._raw_callback(open_callback)) is not None
            ],
            "latestTurn": self._latest_turn(session),
            "turnQueue": self._value(TURN_QUEUE_UPDATED).get("queue")
            or {"items": [], "paused": False, "maxItems": TURN_QUEUE_MAX_ITEMS},
            "backgroundProcesses": _harness_processes(self._processes),
            "retrying": _harness_retrying(self._retrying),
        }
        return HarnessPublicSessionState.model_validate(raw)

    def _status(self, session: Session) -> JsonObject:
        """Vibe's Session status, from the API's Session, Turn and callbacks."""
        if session.archived_at is not None:
            return {"type": "archived"}
        turn = self._turn
        if turn is None:
            turn_id = self._read_active_turn_id
        elif turn.status == "terminated":
            if isinstance(turn.termination, FailedTermination):
                return {"type": "failed", "message": turn.termination.error.message}
            return {"type": "idle"}
        else:
            turn_id = turn.id
        if turn_id is None:
            return {"type": "idle"}
        blocking = [
            raw
            for open_callback in self._callbacks.values()
            if open_callback.callback.turn_id in {turn_id, None}
            and (raw := self._raw_callback(open_callback)) is not None
        ]
        if not blocking:
            return {"type": "running", "activeTurnId": turn_id}
        return {
            "type": "blocked",
            "activeTurnId": turn_id,
            "callbackId": blocking[-1]["id"],
            "callbackKind": cast(JsonObject, blocking[-1]["detail"])["kind"],
        }

    def _latest_turn(self, session: Session) -> JsonObject | None:
        """Vibe's latest Turn, from the API's ``TurnState`` and its details."""
        turn = self._turn
        if turn is None:
            return None
        return self.runtime_turn(turn)

    def runtime_turn(self, turn: TurnState) -> JsonObject:
        """Vibe's Turn in the Runtime's format, with the details this state saw."""
        session = self._session
        if session is None:
            raise RuntimeError("The Session state was not read yet")
        return runtime_turn(
            turn,
            self.session_id,
            self._turn_details.get(turn.id, {}),
            fallback_started_at=session.created_at,
            history_input=self.history_projection.turn_input(turn.id),
            start_is_input=not turn.history_entry_ids
            or self.history_projection.may_be_input(turn.history_entry_ids[0]),
        )

    @property
    def latest_turn_state(self) -> TurnState | None:
        """The API's latest Turn, as the last read or batch left it."""
        return self._turn

    def open_callback_entry(self, callback: SessionCallback) -> JsonObject | None:
        """The Runtime's entry for ``callback``, which the Runtime holds open.

        The entry takes its time and details from what this state saw of the
        callback. None when the stream has not brought the callback yet, as
        the stream sends it once it does, or for a callback Vibe cannot show.
        """
        seen = self._callbacks.get(callback.id)
        if seen is None:
            return None
        return self._raw_callback(_OpenCallback(callback, seen.opened_at, seen.details))

    def question_api_id(self, callback_id: str) -> str | None:
        """The API callback ID of the question clients know as ``callback_id``,
        open or settled, if this state saw it open.
        """
        return self._question_ids.get(callback_id)

    def answering(self, api_callback_id: str, output: JsonValue) -> bool:
        """Note the client's answer to a question before it is sent, so its
        resolution shows the client the answer it gave.

        False when the question already took a different answer.
        """
        given = self._answers.get(api_callback_id)
        if given is not None:
            return given == output
        if api_callback_id in self._callbacks:
            self._answers[api_callback_id] = output
            if len(self._answers) > _QUESTIONS_KEPT:
                del self._answers[next(iter(self._answers))]
        return True

    def answer_refused(self, api_callback_id: str, output: JsonValue) -> None:
        """Forget the answer ``output`` the runtime did not take, while the
        question is still open, so another answer can be sent.
        """
        if (
            api_callback_id in self._callbacks
            and self._answers.get(api_callback_id) == output
        ):
            del self._answers[api_callback_id]

    def _note_question(self, callback: SessionCallback) -> None:
        if not self._asks_user(callback):
            return
        question_id = question_callback_id(callback.turn_id, callback.tool_call_id)
        self._question_ids[question_id] = callback.id
        if len(self._question_ids) > _QUESTIONS_KEPT:
            del self._question_ids[next(iter(self._question_ids))]

    def _asks_user(self, callback: SessionCallback) -> TypeGuard[ClientToolCallback]:
        return (
            self._root
            and isinstance(callback, ClientToolCallback)
            and callback.name == USER_QUESTION
        )

    def holds_callback(self, callback_id: str) -> bool:
        """Whether this state saw ``callback_id`` open, shown to clients or not."""
        return callback_id in self._callbacks

    def callback_tool_call_id(self, callback_id: str) -> str | None:
        open_callback = self._callbacks.get(callback_id)
        if open_callback is not None and isinstance(
            open_callback.callback, ApprovalCallback
        ):
            return open_callback.callback.tool_call_id
        return None

    def callback_opened_at(self, callback_id: str) -> int | None:
        open_callback = self._callbacks.get(callback_id)
        return open_callback.opened_at if open_callback is not None else None

    def open_callbacks(self) -> tuple[SessionCallback, ...]:
        return tuple(item.callback for item in self._callbacks.values())

    def open_callback_entries(self) -> list[JsonObject]:
        """The Runtime's entries for the callbacks this state holds open."""
        return [
            raw
            for open_callback in self._callbacks.values()
            if (raw := self._raw_callback(open_callback)) is not None
        ]

    def _publish_opened(
        self, open_callback: _OpenCallback, applied: AppliedBatch
    ) -> None:
        raw = self._raw_callback(open_callback)
        if raw is not None:
            applied.opened_callbacks.append(raw)

    def _raw_callback(self, open_callback: _OpenCallback) -> JsonObject | None:
        """The Runtime's callback entry for an open API callback.

        None for a callback Vibe cannot show: neither an approval nor a
        question to the user of the root Session (a ``client_tool`` callback
        of ``ui.ask_user_question`` whose input is an object). A question takes
        the ID ``question_callback_id`` gives, which history keeps.
        """
        callback = open_callback.callback
        details = open_callback.details
        base: JsonObject = {
            "type": "callback",
            "id": callback.id,
            "callbackId": callback.id,
            "sessionId": self.session_id,
            "turnId": callback.turn_id,
            "inputEntryId": self.history_projection.turn_input(callback.turn_id)
            or self._turn_details.get(callback.turn_id or "", {}).get("inputEntryId"),
            "createdAt": open_callback.opened_at,
            "updatedAt": open_callback.opened_at,
            "generationStatus": "in_progress",
            "state": {"status": "open"},
        }
        match callback:
            case ApprovalCallback() if not self._hidden(callback):
                shown = self._shown(callback.id)
                name = shown.tool_name if shown is not None else callback.name or ""
                call_entry = self._tool_call_entries.get(callback.tool_call_id)
                related = call_entry.removesuffix(":call") if call_entry else None
                return {
                    **base,
                    "relatedEntryId": related,
                    "title": callback.title,
                    "detail": {
                        "kind": "approval",
                        "effect": {
                            "kind": "tool",
                            "toolName": name,
                            "input": callback.input,
                            "display": approval_call_display(name).model_dump(
                                mode="json"
                            ),
                        },
                        "requiredPermissions": shown.required_permissions
                        if shown is not None
                        else details.get("requiredPermissions") or [],
                        "choices": _offered_choices(
                            shown.choices
                            if shown is not None and shown.choices is not None
                            else details.get("choices")
                        ),
                        "relatedEntryId": related,
                        "reason": (shown.reason if shown is not None else None)
                        or callback.description
                        or None,
                        "gate": (
                            shown.gate
                            if shown is not None and shown.gate is not None
                            else details.get("gate")
                        ),
                        **(
                            {
                                "outsideDefaultScope": True,
                                **(
                                    {"resolvedPath": callback.resolved_path}
                                    if callback.resolved_path is not None
                                    else {}
                                ),
                            }
                            if callback.outside_default_scope is True
                            else {}
                        ),
                    },
                }
            case ClientToolCallback() if self._asks_user(callback):
                if not isinstance(callback.input, dict):
                    return None
                question_id = question_callback_id(
                    callback.turn_id, callback.tool_call_id
                )
                call_entry = self._tool_call_entries.get(callback.tool_call_id)
                related = call_entry.removesuffix(":call") if call_entry else None
                return {
                    **base,
                    "id": question_id,
                    "callbackId": question_id,
                    "relatedEntryId": related,
                    "title": USER_QUESTION_TITLE,
                    "detail": {
                        "kind": "user_input",
                        "request": callback.input,
                        "relatedEntryId": related,
                    },
                }
            case _:
                return None

    def _shown(self, callback_id: str) -> ShownApproval | None:
        return self._approvals.shown(callback_id) if self._approvals else None

    def _hidden(self, callback: SessionCallback) -> bool:
        """Whether ``callback`` is an approval still hidden by the gate."""
        return (
            self._approvals is not None
            and isinstance(callback, ApprovalCallback)
            and self._shown(callback.id) is None
        )

    def _value(self, item_type: str) -> dict[str, JsonValue]:
        return self._values.get(item_type, {})

    def _apply_extension(self, item: VibeExtensionEvent, applied: AppliedBatch) -> None:
        if item.type in _STATE_ITEMS:
            applied.state_changed = True
            self._values[item.type] = item.data
            return
        if item.type == TURN_DETAILS:
            applied.state_changed = True
            self._turn_details[cast(str, item.data["turnId"])] = item.data
            return
        if item.type == CALLBACK_DETAILS:
            applied.state_changed = True
            open_callback = self._callbacks.get(cast(str, item.data["callbackId"]))
            if open_callback is not None:
                open_callback.details = item.data
                open_callback.opened_at = _opened_at(item.data, open_callback.opened_at)
            return
        applied.signals.append(item)

    def _apply_retry(self, event: SessionRetryUpdatedEvent) -> None:
        """Keep the retry ``event`` sets, unless it is stale.

        A clear can arrive after the next call's retry: it names its call, so
        it ends only that call's retry. A retry of a Turn that is not the
        active one is late: no later Turn's end would clear it, so it is
        ignored, as the Session API's client reducer does.
        """
        if (
            event.retrying is not None
            and event.retrying.turn_id != self._active_turn_id()
        ):
            logger.debug(
                "Ignoring the retry of turn %s: it is not the active Turn",
                event.retrying.turn_id,
            )
            return
        pending = self._retrying
        if (
            event.retrying is None
            and event.call_id is not None
            and pending is not None
            and pending.call_id != event.call_id
        ):
            logger.debug(
                "Ignoring the retry clear of call %s: call %s is retrying",
                event.call_id,
                pending.call_id,
            )
            return
        self._retrying = event.retrying

    def _active_turn_id(self) -> str | None:
        """The running Turn's ID: the latest Turn's unless it ended, or the read's."""
        turn = self._turn
        if turn is None:
            return self._read_active_turn_id
        return None if turn.status == "terminated" else turn.id

    def _apply_api_event(
        self, item: Event, applied: AppliedBatch, opened: list[str]
    ) -> None:
        payload = item.payload
        match payload:
            case SessionUpdatedEvent(session=session):
                self._session = session
            case TurnStartedEvent(turn=turn) | TurnUpdatedEvent(turn=turn):
                if turn.started_at is None:
                    turn = turn.model_copy(update={"started_at": item.emitted_at})
                self._turn = turn
            case TurnTerminatedEvent(turn=turn):
                applied.terminated_turns.append(turn)
                # A batch can start a new Turn before it ends an older one.
                if self._turn is None or self._turn.id == turn.id:
                    self._turn = turn
                # A retry cannot outlive its Turn, as the Runtime's own state says.
                if self._retrying is not None and self._retrying.turn_id == turn.id:
                    self._retrying = None
            case SessionRetryUpdatedEvent():
                self._apply_retry(payload)
            case BackgroundProcessesUpdatedEvent(processes=processes):
                self._processes = processes
            case CallbackOpenedEvent(callback=callback):
                self._callbacks[callback.id] = _OpenCallback(callback, item.emitted_at)
                self._note_question(callback)
                opened.append(callback.id)
            case CallbackResolvedEvent(callback_id=callback_id, outcome=outcome):
                self._apply_resolved(
                    callback_id, outcome, item.emitted_at, applied, opened
                )
            case (
                HistoryEntryAddedEvent()
                | HistoryEntryPatchedEvent()
                | HistoryEntryCompletedEvent()
            ):
                self._apply_history(payload, applied)
            case SessionUsageUpdatedEvent():
                self._apply_usage(payload)
            case NoticeEvent() if runtime_notice_data(payload) is not None:
                applied.runtime_notices.append(payload)
            case _:
                pass

    def _apply_resolved(
        self,
        callback_id: str,
        outcome: CallbackOutcome | None,
        resolved_at: int,
        applied: AppliedBatch,
        opened: list[str],
    ) -> None:
        """Close ``callback_id``, and settle it in history if it asked the user.

        A question's answer is the one the client gave (``answering``): the
        Runtime's resolution need not carry it. A state that did not send the
        answer and gets none from the Runtime leaves the question to its tool
        result.
        """
        open_callback = self._callbacks.pop(callback_id, None)
        if open_callback is None:
            return
        if callback_id in opened:
            opened.remove(callback_id)
            self._publish_opened(open_callback, applied)
        raw = self._raw_callback(open_callback)
        if raw is None:
            return
        shown = self._shown(callback_id)
        state = _resolved_state(
            outcome,
            shown.output if shown else None,
            expired_reason=shown.expired_reason if shown else None,
        )
        callback = open_callback.callback
        asks_user = self._asks_user(callback)
        if asks_user and "output" in state:
            answer = self._answers.get(callback_id)
            if answer is None and state["output"] is not None:
                answer = question_output(state["output"])
            if answer is None:
                # Another reader of the Session sent the answer, such as the
                # stream clients follow beside the Session follower: the
                # question's tool result settles it in history.
                return
            state["output"] = answer
        resolved: JsonObject = {
            **raw,
            "updatedAt": resolved_at,
            "generationStatus": "completed",
            "state": state,
        }
        applied.resolved_callbacks.append(resolved)
        if asks_user:
            applied.history_changes.extend(
                self.history_projection.settle_question(
                    callback.turn_id, callback.tool_call_id, resolved
                )
            )

    def _apply_history(
        self,
        event: HistoryEntryAddedEvent
        | HistoryEntryPatchedEvent
        | HistoryEntryCompletedEvent,
        applied: AppliedBatch,
    ) -> None:
        """Apply one history event, and track whether a null context size
        keeps the reading after the entry it adds or completes.
        """
        if not isinstance(event, HistoryEntryPatchedEvent):
            entry = event.entry
            if isinstance(entry, ToolCallHistoryEntry):
                self._tool_call_entries[entry.tool_call_id] = entry.id
            if (
                isinstance(event, HistoryEntryAddedEvent)
                and isinstance(entry, CheckpointHistoryEntry)
                and entry.checkpoint_kind == "model_change"
            ):
                applied.model_changed = True
            if (
                isinstance(entry, NoticeHistoryEntry)
                and runtime_notice_data(entry) is not None
                and all(existing.id != entry.id for existing in self._runtime_notices)
            ):
                self._runtime_notices.append(entry)
                applied.runtime_notices.append(entry)
            self._reading_kept = _reading_kept_after(entry, self._reading_kept)
            # The Runtime's own state holds zero from then on, so a later
            # entry that keeps the reading keeps that zero, not the reading
            # from before the compaction.
            if _compaction_resets(entry):
                applied.compacted = True
                self._runtime_notices = [
                    kept
                    for kept in self._runtime_notices
                    if not _pruned_by_compaction(kept, entry.index)
                ]
                if self._context_usage is not None:
                    self._context_usage = context_reading(0)
            if _settles_reading(entry):
                self._reading_position = _newest(self._reading_position, entry.index)
        applied.history_changes.extend(self.history_projection.apply(event))

    def _apply_usage(self, event: SessionUsageUpdatedEvent) -> None:
        """Keep the usage and context size ``event`` sets. A null context size
        keeps the last reading unless a compaction reset it, as the Runtime's
        own state does.
        """
        kept = self._context_usage if self._reading_kept else None
        self._token_usage, self._context_usage = _harness_usage(
            event.usage, event.context_tokens, kept
        )


def _fold_reading(
    entries: Sequence[HistoryEntry],
    *,
    kept: bool,
    reading: JsonObject | None,
    position: int | None,
) -> tuple[bool, JsonObject | None]:
    """Whether the Runtime's own state keeps its context reading after
    ``entries``, which are in history order (see ``_reading_kept_after``), and
    the reading it keeps.

    ``kept`` is whether it already kept ``reading`` before ``entries``. A
    read's page is only the newest entries, so a compaction outside that page
    still counts when the state already saw it. ``reading`` accounts for the
    entries up to history position ``position``: a successful compaction after
    it replaces the reading with zero. A compaction at or before it is already
    in the reading, which may be a measurement taken after it. With no
    ``position``, the reading accounts for none of ``entries``.
    """
    for entry in entries:
        if (
            reading is not None
            and (position is None or entry.index > position)
            and _compaction_resets(entry)
        ):
            reading = context_reading(0)
        kept = _reading_kept_after(entry, kept)
    return kept, reading


def _page_misses_newer_entries(
    history: Page[HistoryEntry] | None,
    entries: Sequence[HistoryEntry],
    position: int | None,
) -> bool:
    """Whether entries after history position ``position`` may sit before the
    page that holds ``entries`` (in history order): older entries exist, and
    the page starts after the entry that follows ``position``. With no
    ``position``, every entry is after it.
    """
    if history is None or history.next_cursor is None or not entries:
        return False
    return entries[0].index > (-1 if position is None else position) + 1


def _settles_reading(entry: HistoryEntry) -> bool:
    """Whether the context reading accounts for ``entry`` once it is applied.

    A compaction still running does not: whether it resets the reading is known
    only once it completes, which a later read may be the first to show.
    """
    return not (
        isinstance(entry, CheckpointHistoryEntry)
        and entry.checkpoint_kind == "compaction"
        and entry.generation_status != "complete"
    )


def _newest(position: int | None, index: int) -> int:
    """The later of a history position, if any, and ``index``."""
    return index if position is None else max(position, index)


def _reading_kept_after(entry: HistoryEntry, kept: bool) -> bool:
    """Whether the Runtime's own state keeps its context reading after
    ``entry``, given whether it kept it before.

    The Runtime's own state keeps its last context reading whenever the
    Session API gives a null context size: after a rewind, a change of model
    facts or image delivery, or a reply without usage. Only a successful
    compaction resets it, to zero; a committed reply, a rewind or a model
    change after that keeps the next reading again. A compaction decides
    only once it completes: the entry the Runtime adds when one starts, and a
    failed one, change nothing.
    """
    if isinstance(entry, CheckpointHistoryEntry):
        if entry.checkpoint_kind == "compaction":
            return False if _compaction_resets(entry) else kept
        if entry.checkpoint_kind in {"model_change", "rollback"} or (
            annotation(entry.annotations, CHECKPOINT_KIND) == "rewind"
        ):
            return True
        return kept
    return True if _commits_reply(entry) else kept


def _pruned_by_compaction(entry: NoticeHistoryEntry, compacted_at: int | None) -> bool:
    if compacted_at is None or entry.index >= compacted_at:
        return False
    data = runtime_notice_data(entry)
    return data is not None and data["code"] == "images_replaced"


def _compaction_resets(entry: HistoryEntry) -> bool:
    """Whether ``entry`` is a compaction that completed successfully, which
    resets the Runtime's context reading to zero.
    """
    if not isinstance(entry, CheckpointHistoryEntry):
        return False
    if entry.checkpoint_kind != "compaction" or entry.generation_status != "complete":
        return False
    details = entry.details
    if not isinstance(details, Mapping):
        return True
    # The local runtime records a failure as an error, the target runtime as
    # its outcome ("failed" or "cancelled").
    compacted = details.get("outcome") in {None, "compacted"}
    return compacted and details.get("error") is None


def _is_discarded(entry: MessageHistoryEntry | ReasoningHistoryEntry) -> bool:
    if entry.outcome is not None and entry.outcome.type == "discarded":
        return True
    annotated = annotation(entry.annotations, OUTCOME)
    return isinstance(annotated, Mapping) and annotated.get("type") == "discarded"


def _commits_reply(entry: HistoryEntry) -> bool:
    """Whether ``entry`` is part of a reply the model context kept.

    A model's tool call carries the model's own call ID; any other tool entry,
    such as a manual shell command or a tool search, carries its entry ID
    without the ``effect-`` prefix. A streamed or discarded message or
    reasoning entry is not committed.
    """
    match entry:
        case ToolCallHistoryEntry():
            effect_id = entry.id.removesuffix(TOOL_CALL_SUFFIX)
            return entry.tool_call_id != effect_id.removeprefix("effect-")
        case MessageHistoryEntry(role="assistant") | ReasoningHistoryEntry():
            return entry.generation_status == "complete" and not _is_discarded(entry)
        case _:
            return False


def _harness_usage(
    usage: SessionTokenUsage | None, size: int | None, kept: JsonObject | None
) -> tuple[JsonObject | None, JsonObject | None]:
    """The Runtime's ``tokenUsage`` and ``contextUsage`` for an API usage and
    context size.

    The API's context size has no input/output split, so its input carries
    the whole size. The gauge and the subagent list sum the two, so they
    match the direct path. ``/context`` does not: it splits the input across
    categories by prompt size and credits the output to the conversation, so
    on this path the latest reply's tokens are spread over every category.
    Its total matches; the per-category estimates differ by at most that
    reply's size. A null context size reads as ``kept`` when given, the
    reading the Runtime's own state keeps; otherwise as the all-zero reading
    it holds after a compaction.
    """
    if usage is None:
        return None, None
    token_usage: JsonObject = {
        "inputTokens": usage.input_tokens,
        "outputTokens": usage.output_tokens,
        "totalTokens": usage.input_tokens + usage.output_tokens,
        "cachedInputTokens": usage.cached_input_tokens,
    }
    if size is None and kept is not None:
        return token_usage, kept
    return token_usage, context_reading(size or 0)


def context_size(reading: JsonObject) -> int:
    """The context size of a Runtime ``contextUsage``: input plus output."""
    return cast(int, reading["inputTokens"]) + cast(int, reading["outputTokens"])


def context_reading(size: int) -> JsonObject:
    """The Runtime's ``contextUsage`` for a context size: the API gives no
    input/output split, so its input carries the whole size.
    """
    return {
        "inputTokens": size,
        "outputTokens": 0,
        "totalTokens": size,
        "cachedInputTokens": 0,
    }


def _harness_processes(processes: Sequence[BackgroundProcess]) -> list[JsonObject]:
    """The Runtime's ``backgroundProcesses`` for the API's list.

    A process whose status a newer runtime added is left out: clients know only
    the statuses this build lists, and one such process must not fail the whole
    read or event batch.
    """
    return [
        {
            "processId": process.process_id,
            "command": process.command,
            "description": process.description,
            "status": process.status,
            "exitCode": process.exit_code,
            "createdAt": _process_start(process.started_at),
        }
        for process in processes
        if not isinstance(process.status, UnknownValue)
    ]


def _process_start(started_at: int) -> str:
    """``createdAt`` as the local runtime writes it: UTC milliseconds, with ``Z``."""
    seconds, ms = divmod(started_at, 1000)
    moment = datetime.fromtimestamp(seconds, UTC).replace(microsecond=ms * 1000)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _harness_retrying(retrying: RetryState | None) -> JsonObject | None:
    """The Runtime's ``retrying`` for the API's pending retry.

    A category this build does not know reads as ``unknown``.
    """
    if retrying is None:
        return None
    category = retrying.category
    return {
        "turnId": retrying.turn_id,
        "callId": retrying.call_id,
        "category": "unknown" if isinstance(category, UnknownValue) else category,
        "detail": retrying.detail,
        "retryAt": retrying.retry_at,
        "retryAttempt": retrying.retry_attempt,
    }


def runtime_turn(
    turn: TurnState,
    session_id: str,
    details: Mapping[str, JsonValue],
    *,
    fallback_started_at: int,
    history_input: str | None = None,
    start_is_input: bool = True,
) -> JsonObject:
    """Vibe's Turn in the Runtime's format, from the API's ``TurnState``.

    ``details`` are the Turn's ``vibe.turn_details``, empty when unknown;
    ``fallback_started_at`` stands in for a start time the API does not give.
    ``history_input`` is the user message the Turn answers now, worked out from
    the history: its latest steer taken, else its start. It wins over the
    details, which name a queued Turn's start only. Without either, the Turn's
    first entry is its input unless ``start_is_input`` says it is no user
    message Vibe shows (its own hidden prompt, a subagent's result).
    """
    started_at = turn.started_at if turn.started_at is not None else fallback_started_at
    input_entry_id = (
        history_input
        or details.get("inputEntryId")
        or (
            turn.history_entry_ids[0]
            if turn.history_entry_ids and start_is_input
            else None
        )
    )
    base: JsonObject = {
        "id": turn.id,
        "sessionId": session_id,
        "queueItemId": details.get("queueItemId"),
        "inputEntryId": input_entry_id,
        "startedAt": started_at,
    }
    completed_at = turn.completed_at if turn.completed_at is not None else started_at
    match turn.termination:
        case None:
            return {**base, "status": "in_progress"}
        case CompletedTermination(stop_reason=stop_reason, output=output):
            completed: JsonObject = {
                **base,
                "status": "completed",
                "completedAt": completed_at,
                "stopReason": details.get("stopReason")
                or (
                    "limit"
                    if stop_reason == "iteration_limit"
                    else "length"
                    if stop_reason == "output_limit"
                    else None
                ),
            }
            # A reason's text blocks are joined with nothing between them, as the
            # local runtime's ``_output_text`` (``vibe/_projection.py``) joins them.
            if stop_reason == "skipped":
                completed["skipReason"] = "".join(_output_texts(output))
            elif stop_reason == "rejected":
                completed["rejectReason"] = "".join(_output_texts(output))
            return completed
        case FailedTermination(error=error):
            return {
                **base,
                "status": "failed",
                "completedAt": completed_at,
                "error": {
                    "message": error.message,
                    "code": error.code,
                    "details": error.details,
                },
            }
        case CancelledTermination(reason=reason):
            return {
                **base,
                "status": "interrupted",
                "completedAt": completed_at,
                "reason": reason,
            }
        case UnknownTermination(original_outcome=outcome):
            # A newer Runtime's outcome: Vibe has no state for it, so the Turn shows as ended.
            return {
                **base,
                "status": "interrupted",
                "completedAt": completed_at,
                "reason": f"The turn ended with an outcome this version does not know: {outcome}",
            }


_ANSWER_STOP_REASONS = frozenset({"iteration_limit", "output_limit"})
"""Stop reasons whose output is still the model's answer. Any other one, a hook's
skip or reject, Core's stop or one a newer runtime adds, states a reason instead."""


def final_answer(turn: TurnState) -> str | None:
    """The text of the answer that ended ``turn``, from its completed termination.

    The runtime sets the output to the answer it accepted, so a draft a hook
    sent back for a retry is never it. None for a Turn that did not complete,
    one that ended with a stated reason instead of an answer, or an answer with
    no text: the local runtime reports only stated reasons, so it never has one.
    """
    match turn.termination:
        case CompletedTermination(stop_reason=stop_reason, output=output) if (
            stop_reason is None or str(stop_reason) in _ANSWER_STOP_REASONS
        ):
            answer = "\n\n".join(_output_texts(output))
            return answer if answer.strip() else None
        case _:
            return None


def _output_texts(output: JsonValue) -> list[str]:
    """The texts of a termination's output: content blocks on the target runtime,
    a plain string on the local runtime.
    """
    return [output] if isinstance(output, str) else text_block_texts(output)


def _ends_cut_history(entry: HistoryEntry) -> bool:
    """Whether ``entry`` is the checkpoint an in-place rewind or summary ends the history with.

    A target runtime's rewind ends it with a ``rollback`` checkpoint. A summary
    up to a message starts the history instead, and keeps the latest Turn.
    """
    if not isinstance(entry, CheckpointHistoryEntry):
        return False
    if entry.checkpoint_kind == "rollback":
        return True
    kind = annotation(entry.annotations, CHECKPOINT_KIND)
    if kind == "rewind":
        return True
    if kind != SUMMARY_CHECKPOINT_KIND:
        return False
    try:
        details = SummaryCheckpointDetails.model_validate(entry.details)
    except ValidationError:
        return False
    return details.scope == "from_here"


def _rewound_past(turn: TurnState | None, entries: Sequence[HistoryEntry]) -> bool:
    """Whether an in-place rewind removed every Turn from ``turn`` on.

    A rewind keeps the Turns before its anchor, so a read's newest Turn can be
    one that ended before the rewound one. The API cannot say that the latest
    Turn was rewound; the rewind checkpoint after all of ``turn``'s entries
    does. A Turn with no entry is listed only while it is the Runtime's own
    latest Turn, which a rewind clears, so it is never rewound past.
    """
    if turn is None or turn.status != "terminated" or not turn.history_entry_ids:
        return False
    own = set(turn.history_entry_ids)
    last = max((entry.index for entry in entries if entry.id in own), default=-1)
    return any(_ends_cut_history(entry) and entry.index > last for entry in entries)


def _resolved_state(
    outcome: CallbackOutcome | None,
    answer: JsonValue | None = None,
    *,
    expired_reason: str | None = None,
) -> JsonObject:
    """Vibe's callback state for an API outcome; Vibe has no failed state.

    ``answer`` is the client's answer to a gate prompt, which the gate relayed.
    """
    if expired_reason is not None:
        return {"status": "expired", "reason": expired_reason}
    match outcome:
        case AnsweredCallbackOutcome(output=output):
            return {"status": "answered", "output": answer or output}
        case CancelledCallbackOutcome(reason=reason):
            return {"status": "cancelled", "reason": reason or ""}
        case FailedCallbackOutcome(error=error):
            if error.code == "callback_timed_out":
                return {"status": "expired", "reason": error.message}
            return {"status": "cancelled", "reason": error.message}
        case UnknownCallbackOutcome() | None:
            return {"status": "cancelled", "reason": ""}


def _offered_choices(stored: object) -> list[JsonValue]:
    """The answers a callback offers, as far as this build knows them.

    A Runtime that predates the stored list offers every answer.
    """
    if not isinstance(stored, list):
        return [decision.value for decision in ApprovalDecisionType]
    known = {decision.value for decision in ApprovalDecisionType}
    return [choice for choice in stored if choice in known]


__all__ = ["ApiSessionState", "AppliedBatch", "final_answer", "runtime_turn"]
