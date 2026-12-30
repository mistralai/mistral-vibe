"""Durable Harness Step Protocol driving and Runtime-owned effect recovery."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import re
import secrets
import time
from typing import TYPE_CHECKING, Literal, Protocol, TypeGuard, cast

from pydantic import JsonValue, TypeAdapter

from mistralai_vibe_local_harness import HarnessSession
from mistralai_vibe_local_harness._deprecated_tools import deprecated_tool_failure
from mistralai_vibe_local_harness.protocol import (
    DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES,
    RustAction,
    RustActionDirective,
    RustActionsNextAction,
    RustAgentCompletionCandidateDiscardedObservation,
    RustAgentMessageEvent,
    RustAssistantMessageCommittedObservation,
    RustBackgroundProcessNotificationSource,
    RustBashTimeoutSettings,
    RustBlobResourceContents,
    RustCapabilitiesChange,
    RustCompactEvent,
    RustCompletionFailedEvent,
    RustCompletionModelInputResyncRequestedEvent,
    RustCompletionSucceededEvent,
    RustContentBlock,
    RustContextCompactedObservation,
    RustContextCompactionFailedObservation,
    RustContextInputEvent,
    RustContextMessageEvent,
    RustContextSettings,
    RustDeterminismContext,
    RustDispatchActionDirective,
    RustEmbeddedResourceContentBlock,
    RustEnabledModelWait,
    RustEvent,
    RustFailTurnEvent,
    RustFilesystemAction,
    RustFilesystemFailedEvent,
    RustHarnessCapabilitySet,
    RustHarnessConfig,
    RustHarnessHookBinding,
    RustHarnessHookToolKey,
    RustHarnessInput,
    RustHarnessNotification,
    RustHarnessSettings,
    RustHookCallActionBase,
    RustHookFailedEvent,
    RustImageContentBlock,
    RustInterruptEvent,
    RustInvalidCommandRejection,
    RustInvalidStateRejection,
    RustKeepActionDirective,
    RustLLMCallAction,
    RustMessage,
    RustModelToolCallPart,
    RustNotificationEvent,
    RustPendingAction,
    RustPendingCompletionAction,
    RustPendingFilesystemAction,
    RustPendingHookCallAction,
    RustPendingProvidedToolCallAction,
    RustPendingRuntimeBuiltinToolCallAction,
    RustPluginContextDefinition,
    RustPluginsChange,
    RustPreAgentTurnHookAction,
    RustProtocolError,
    RustProvidedToolCallAction,
    RustQueueFullRejection,
    RustReconfigureEvent,
    RustRefreshActionDirective,
    RustRejectedApplyResult,
    RustRunningTurn,
    RustRuntimeBuiltinToolCallAction,
    RustSessionInspection,
    RustSessionTransition,
    RustSettingsChange,
    RustSkillDefinition,
    RustSubagentNotificationSource,
    RustSystemInstructionsChange,
    RustTextContentBlock,
    RustToolCallAction,
    RustToolFailedEvent,
    RustToolFailureResult,
    RustToolSucceededEvent,
    RustTurnStartedObservation,
    RustTurnSteeringReceivedObservation,
    RustUserMessageEvent,
    RustWarningObservation,
    parse_apply_result,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputAvailable,
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessOutputUnavailable,
    BackgroundProcessStopResult,
    JsonObject,
    PublicBackgroundProcess,
    PublicSessionState,
    PublicTurn,
    TitleSource,
)
from mistralai_vibe_local_harness.vibe import _genai_spans as genai_spans
from mistralai_vibe_local_harness.vibe._approval_records import UnprojectedApprovals
from mistralai_vibe_local_harness.vibe._cancellation import finish_despite_cancellation
from mistralai_vibe_local_harness.vibe._completion import request_route
from mistralai_vibe_local_harness.vibe._completion_budget import (
    BudgetStopReason,
    CompletionPricing,
)
from mistralai_vibe_local_harness.vibe._errors import (
    HarnessConfigurationRejectedError,
    HarnessForkActiveTurnError,
    HarnessForkEntryNotFoundError,
    HarnessForkEntryRequiredError,
    HarnessHistoryEntryConflictError,
    HarnessInvalidSessionStoreError,
    HarnessPluginRewriteBusyError,
    HarnessSessionError,
    HarnessStaleTurnError,
)
from mistralai_vibe_local_harness.vibe._fact_recorder import FactRecorder, fact_recorder
from mistralai_vibe_local_harness.vibe._file_images import is_image_media_type
from mistralai_vibe_local_harness.vibe._fork import (
    SessionForkSnapshot,
    active_turn_start,
    history_for_fork,
)
from mistralai_vibe_local_harness.vibe._history import (
    entry_ids,
    entry_index,
    turn_start,
)
from mistralai_vibe_local_harness.vibe._observability import (
    add_recovery_failure,
    record_effect_reconciliation,
    record_session_operation,
)
from mistralai_vibe_local_harness.vibe._process_actions import (
    MutatingProcessAction,
    ProcessActionError,
    ValidatedProcessList,
    ValidatedProcessOutput,
    ValidatedProcessStart,
    ValidatedProcessStop,
    ValidatedProcessWrite,
    manager_error,
    process_error,
    process_failed,
    process_id,
    process_request_sha256,
    process_succeeded,
    resolve_process_start,
    validate_process_action,
    validate_process_config,
)
from mistralai_vibe_local_harness.vibe._processes._backend import PtyBackend
from mistralai_vibe_local_harness.vibe._processes._manager import (
    ProcessManagerError,
    ProcessTerminalSnapshot,
    SessionProcessManager,
)
from mistralai_vibe_local_harness.vibe._processes._output import (
    InvalidCursorError,
    OutputPage,
    OutputUnavailableError,
    ProcessOutputStore,
)
from mistralai_vibe_local_harness.vibe._projection import (
    ProjectionDelta,
    ProjectionUpdate,
    SessionProjector,
    effect_entry_id,
    state_updated_event,
)
from mistralai_vibe_local_harness.vibe._recovery_attempts import (
    count_recovery_attempt,
    reset_recovery_attempts,
)
from mistralai_vibe_local_harness.vibe._runtime_config import (
    CompletionDelta,
    LocalRuntimeAdapterConfig,
    ToolOutputDelta,
    keeping_creation_agent_tools,
)
from mistralai_vibe_local_harness.vibe._self_tools import (
    NOTHING_TO_WAIT_ON_CODE,
    execute_model_wait,
    execute_self_tool,
)
from mistralai_vibe_local_harness.vibe._shell_tools import held_to_bash_limits
from mistralai_vibe_local_harness.vibe._storage import (
    ApprovalRecordV1,
    CommandReservation,
    CommandReservedRecordV1,
    CoreInputRecordV1,
    HarnessStoreCapacityError,
    HeldGeneration,
    IdleStartsV1,
    InteropHistoryMessageV1,
    InteropToolMessageV1,
    InteropUserMessageV1,
    JournalRecordExceedsPageError,
    JournalRecordV1,
    ManagedProcessV1,
    PendingInternalCommand,
    PluginLockV1,
    PreparedProcessStartV1,
    ProjectionStateV1,
    RuntimeActionV1,
    RuntimeCallbackV1,
    RuntimeStateV3,
    SessionApiFactsV1,
    SessionIdentity,
    SessionMetadataV1,
    StoredSession,
    UnifiedInteropSourceV1,
    UnifiedSessionStore,
    apply_projection_delta,
    canonical_json,
    compute_projection_delta,
    history_from_checkpoint,
    parse_stored_settings,
    restore_core_from_checkpoint,
    sha256_json,
    stored_reply,
)
from mistralai_vibe_local_harness.vibe._subagents._models import running_child_turn_ids
from mistralai_vibe_local_harness.vibe._subagents._notifications import (
    ParentInputFullError,
)
from mistralai_vibe_local_harness.vibe._subagents._operations import has_unsettled_child
from mistralai_vibe_local_harness.vibe._subagents._results import agent_result_entry

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._subagents._configuration import (
        ResolvedSubagentConfiguration,
    )
    from mistralai_vibe_local_harness.vibe._subagents._controller import (
        SubagentController,
    )

type ActionExecutor = Callable[[RustAction], Awaitable[RustEvent]]
type ActionRecoverer = Callable[[RuntimeActionV1, RustAction], Awaitable[RustEvent]]
type EventSink = Callable[[JsonObject], Awaitable[None] | None]
type ActionAppliedSink = Callable[[RustAction, RustEvent], Awaitable[None] | None]
type ProcessGate = Callable[
    [RustRuntimeBuiltinToolCallAction], Awaitable[RustEvent | None]
]
type ApprovalRecordSource = Callable[[str], ApprovalRecordV1 | None]
type WorkStateCallback = Callable[[], Awaitable[None] | None]
type IdleTurnStarter = Callable[[], None]
type ResponseFactory = Callable[[RustSessionTransition], JsonValue]
type RuntimeStateUpdate = Callable[[RuntimeStateV3], RuntimeStateV3]
type RecoveryMode = Literal[
    "reconnect_or_fail", "redeliver", "idempotent_retry", "reconcile", "fail"
]

_ACTION_ADAPTER = TypeAdapter(RustAction)
_CAPABILITY_RECONFIGURE_METHOD = "runtime/capabilities/reconfigure"
_CONFIGURATION_RECONFIGURE_METHOD = "runtime/configuration/reconfigure"
_PLUGIN_RECONFIGURE_METHOD = "runtime/plugins/reconfigure"
_PLUGIN_CONTEXTS_ADAPTER = TypeAdapter(list[RustPluginContextDefinition])
_STRING_ADAPTER = TypeAdapter(str)
_SETTINGS_RECONFIGURE_METHOD = "runtime/settings/reconfigure"
_INSTRUCTIONS_RECONFIGURE_METHOD = "runtime/instructions/reconfigure"
_EVENT_ADAPTER = TypeAdapter(RustEvent)
_MESSAGES_ADAPTER = TypeAdapter(list[RustMessage])
_PROCESS_ACTION_OVERHEAD_BYTES = 256 * 1024
_PROCESS_LIFETIME_OVERHEAD_BYTES = 128 * 1024
# Half the 64 MiB per-segment cap: far enough below it that a single transition's
# appends always fit, high enough to avoid compacting every turn. A long
# non-quiescent turn that crosses this mark folds the journal into a fresh
# generation at the top of ``_apply`` rather than marching to the cap.
_JOURNAL_COMPACTION_HIGH_WATER_BYTES = 32 * 1024 * 1024
# Reopening replays every journalled Core input at a few milliseconds each, while
# small inputs can pile up by the thousand without nearing the byte mark. Past
# this many, a fold costs less than the replay it saves.
_JOURNAL_COMPACTION_HIGH_WATER_CORE_INPUTS = 500
# Only ``_resolve_action`` reads a stored result back, and only for an Action Core
# still holds, so the result closing an Action Core dropped is never parsed and
# needs no per-kind event shape.
_STRANDED_ACTION_RESULT = cast(
    JsonValue,
    RustProtocolError(
        code="effect_recovery_failed",
        message="Action cancelled",
        retryable=False,
        details=None,
    ).model_dump(mode="json", by_alias=True, exclude_none=True),
)
_PROCESS_DURABILITY_RETRY_DELAYS_SECONDS = (1, 2, 4, 8, 16, 30)
_TERMINAL_PROJECTION_RETRY_DELAYS_SECONDS = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 30)

logger = logging.getLogger(__name__)
process_logger = logging.getLogger("vibe.unified_harness.processes")


class _AcceptConfiguration(Protocol):
    """Adopts a reconfiguration Core took, folding the journal unless told not to."""

    def __call__(
        self, params: dict[str, JsonValue], *, compact: bool
    ) -> Awaitable[None]: ...


class ContextReplacementRefusedError(RuntimeError):
    """The Runtime refused to replace its context: work is pending, or Core
    holds input that would start a Turn, and the replacement would lose it.
    """

    def __init__(self) -> None:
        super().__init__("cannot replace context while Runtime work is pending")


class _CoreRejectedInputError(RuntimeError):
    """Core refused a durable input. Core refuses the same input every time."""

    def __init__(self, result: RustRejectedApplyResult) -> None:
        rejection = result.rejection
        self.rejection = rejection
        # Core's own words when it gave any: the repr is for the logs.
        self.reason = repr(rejection)
        # The setting Core refused, when it refused a configuration: the same
        # attribute as the binding's InvalidConfigurationError.field, so a host
        # reads either one on the cause chain.
        self.field: str | None = None
        if isinstance(rejection, RustInvalidCommandRejection):
            self.reason = rejection.error.message
            details = rejection.error.details
            field = details.get("field") if isinstance(details, dict) else None
            if isinstance(field, str):
                self.field = field
        super().__init__(f"Core rejected durable input: {result!r}")


@dataclass(frozen=True, slots=True)
class DurableCommandResult:
    response: JsonValue
    transition: RustSessionTransition | None
    replayed_receipt: bool = False


@dataclass(frozen=True, slots=True)
class ContextCompactionSuccess:
    summary: str


@dataclass(frozen=True, slots=True)
class ContextCompactionFailure:
    error: RustProtocolError


type ContextCompactionResult = ContextCompactionSuccess | ContextCompactionFailure


@dataclass(frozen=True, slots=True)
class _StrandedTurn:
    turn_id: str
    error: RustProtocolError
    # Set by a recovery that failed with this turn: the reservations marked to
    # abandon on restart, and the answer to the turn start it ran, are owed
    # once the turn's failure is durable.
    abandons_restart_reservations: bool = False
    # The command whose drive failed. Unset when recovery replays a turn that
    # no caller is left to answer.
    client_command_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecoveredTurn:
    turn_id: str | None
    transition: RustSessionTransition
    started_at: float


@dataclass(frozen=True, slots=True)
class _ReplayedCoreInput:
    sequence: int
    observed_at: int
    transition: RustSessionTransition
    # The transition to recover from before this input: the requests of the
    # Actions it holds.
    pending_before: RustSessionTransition | None


@dataclass(frozen=True, slots=True)
class _PendingProcessActionResult:
    action: RustAction
    durable: RuntimeActionV1
    event: RustEvent
    failed: bool
    approval: ApprovalRecordV1 | None
    completed: asyncio.Future[None]
    # Set once Core has dropped the Action. The retried write still spends the
    # journal reservation, and nothing else acknowledges it afterwards.
    release_reservation: bool = False


@dataclass(frozen=True, slots=True)
class _JournaledProcessCoreInput:
    """Outcome recorded once a pending process Core input reaches the journal.

    ``emit_event`` records whether the projection event is still owed after the
    journal write. Storing this before running a handed-off action
    acknowledgment lets an ack-only retry skip ``record_core_input`` (which
    would otherwise append a duplicate record after a projection fold) while
    preserving the event-emission decision. This guard assumes retries of the
    same pending entry are serialized.
    """

    emit_event: bool


@dataclass(frozen=True, slots=True)
class _PendingProcessCoreInput:
    command: RustEvent
    payload: RustHarnessInput
    transition: RustSessionTransition
    update: ProjectionUpdate
    reservation_owner: str
    wait_for_completion: bool
    completed: asyncio.Future[None]
    # Set when a cancelled caller abandons its wait after Core already took the
    # input. The durability retry then acknowledges the action once the Core
    # input write lands, freeing its journal reservation and start barrier.
    acknowledge_action: tuple[RustAction, RustEvent] | None = None
    # ``None`` until ``_journal_core_transition`` lands; set to
    # ``_JournaledProcessCoreInput`` before any handed-off ack runs.
    journal_outcome: _JournaledProcessCoreInput | None = None


class DurableSessionRuntime:  # noqa: PLR0904 - implements the Runtime port surface
    """Own one Core together with its write-ahead recovery protocol.

    Core inputs and results are serialized while independent Actions may run
    concurrently. An exact retry joins the live command already driving its
    Actions. A Core input is journaled before any resulting action is
    dispatched, action intent is durable before the executor runs, and the
    executor's result event is durable before it is supplied to Core.
    """

    def __init__(  # noqa: PLR0913, PLR0915 - explicit Runtime dependencies
        self,
        *,
        config: RustHarnessConfig,
        store: UnifiedSessionStore,
        core: HarnessSession,
        projection: ProjectionStateV1,
        replayed_transitions: tuple[RustSessionTransition, ...] = (),
        replayed_core_inputs: tuple[_ReplayedCoreInput, ...] = (),
        execute_action: ActionExecutor | None = None,
        recover_action: ActionRecoverer | None = None,
        event_sink: EventSink | None = None,
        process_manager: SessionProcessManager | None = None,
        process_config: LocalRuntimeAdapterConfig | None = None,
        process_gate: ProcessGate | None = None,
        identity: SessionIdentity | None = None,
        facts: FactRecorder | None = None,
        turn_start_response: ResponseFactory | None = None,
    ) -> None:
        self._config = config
        # What a re-sent turn start is answered with. Given, a restore answers
        # the turn starts Core already took (see
        # ``_answer_restored_turn_starts_locked``).
        self._turn_start_response = turn_start_response
        self._post_recovery_capabilities: RustHarnessCapabilitySet | None = None
        self._deferred_capability_updates: list[
            Callable[[RustHarnessCapabilitySet], RustHarnessCapabilitySet]
        ] = []
        self._post_recovery_plugins: list[RustPluginContextDefinition] | None = None
        self._post_recovery_settings: RustHarnessSettings | None = None
        self._post_recovery_system_instructions: str | None = None
        self._store = store
        self._core = core
        self._identity = identity
        # Without the Session API, the Runtime records no Session API facts and
        # leaves any saved ones untouched. A Session that already holds its
        # recorder hands it in, so both share one view.
        self._facts = (
            facts
            if facts is not None
            else fact_recorder(
                enabled=process_config is not None and process_config.session_api,
                saved=projection.session_api,
            )
        )
        self._projector = SessionProjector(projection, self._facts)
        # What readers see. The projector advances before its update is durable
        # and announced, so a read of the projector could hold state whose event
        # is still to come, labelled with the previous event's watermark.
        self._published = self._projector.projection
        # Set when a projection write failed and the store could not be read
        # afterwards: what the journal holds is then unknown to the projector,
        # so the next write reads it before computing its delta.
        self._journaled_projection_unknown = False
        self._replayed_transition = (
            replayed_transitions[-1] if replayed_transitions else None
        )
        self._replayed_core_inputs = replayed_core_inputs
        self._pending_terminal_projection: ProjectionUpdate | None = None
        self._terminal_projection_retry_task: asyncio.Task[None] | None = None
        self._completion_models: dict[str, tuple[str, str]] = {}
        self._pending_tool_models: dict[tuple[str, str], str] = {}
        self._active_tool_models: dict[tuple[str, str], str] = {}
        identity = self.identity
        parent_session_id = (
            identity.parent_session_id if identity.kind == "subagent" else None
        )
        self._genai_spans = genai_spans.LocalSpanTracker(
            self.session_id, parent_session_id, self._genai_span_sink
        )
        self._execution_capture_enabled = False
        self._execution_metadata: dict[
            str, tuple[str | None, int | None, int | None]
        ] = {}
        self._execution_rollback: (
            tuple[
                tuple[
                    dict[str, tuple[str, str]],
                    dict[tuple[str, str], str],
                    dict[tuple[str, str], str],
                ],
                set[str],
            ]
            | None
        ) = None
        # Approval records of settled tool calls until the projection shows them.
        self._unprojected_approvals = UnprojectedApprovals()
        self._use_action_executor(
            execute_action or _unavailable_action, _no_approval_record
        )
        self._recover_action = recover_action
        # Provided tool calls a client answers, asked of it again after a restart.
        self._asked_again_provided_tool: Callable[[str], bool] = _never
        self._event_sink = event_sink
        self._process_manager = process_manager
        self._process_config = process_config
        self._execution_metadata_limit = (
            process_config or LocalRuntimeAdapterConfig()
        ).execution_metadata_limit
        if process_config is not None:
            validate_process_config(process_config)
            if (
                process_manager is not None
                and process_config.command_environment
                != process_manager.backend.command_environment
            ):
                raise ValueError("process manager and command environment do not match")
        self._process_gate = process_gate
        self._process_start_barriers: dict[
            str, asyncio.Future[Literal["accepted", "failed"]]
        ] = {}
        self._terminal_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_terminal_snapshots: dict[str, ProcessTerminalSnapshot] = {}
        self._pending_process_action_results: dict[
            str, _PendingProcessActionResult
        ] = {}
        self._pending_process_action_acks: dict[str, tuple[RustAction, RustEvent]] = {}
        self._pending_process_core_input: _PendingProcessCoreInput | None = None
        self._terminal_retry_task: asyncio.Task[None] | None = None
        self._terminal_retry_wakeup = asyncio.Event()
        # Replaced and set after every committed Core input; wakes standalone waits.
        self._core_input_committed = asyncio.Event()
        self._restored_actions_resolved = asyncio.Event()
        self._drove_recovery = False
        self._logged_terminal_processes: set[str] = set()
        self._process_action_reservations: dict[str, tuple[int, int, str | None]] = {}
        self._process_lifetime_reservations: dict[str, int] = {}
        self._process_callback_reservations: dict[str, str] = {}
        self._process_recovery_initialized = False
        # The processes close() stopped, whose notification then says the
        # shutdown stopped them, not the model or the user.
        self._processes_stopped_by_shutdown: frozenset[str] = frozenset()
        # Processes whose terminal notification starts no idle Turn: their stop
        # makes way for a context replacement the Turn would race. A
        # replacement clears the set; after a fork, or a rewind refused once
        # the stop ran, entries stay, which is harmless since process ids are
        # never reused.
        self._processes_stopped_quietly: set[str] = set()
        # Processes a rewind stopped whose news no Turn has taken yet: first
        # their terminal notification, then the rewind's own, waits in Core.
        # A context replacement before that Turn, including a retry after a
        # rewind that failed once it stopped them, would drop that news, so
        # it is announced again to the new context.
        self._rewind_stops_awaiting_model: dict[str, ManagedProcessV1] = {}
        self._work_state_callback: WorkStateCallback | None = None
        self._idle_turn_starter: IdleTurnStarter | None = None
        # Input that may start a Turn on its own waits in Core: a notification
        # whose ``ExperimentalIdleStarts`` flag is on. Cleared once any Turn is admitted,
        # even if it ends during ``pre_agent_turn`` before starting.
        self._idle_start_wanted = False
        # Whether the Session started its latest Turn on its own, and whether a
        # stop holds the next ones (``ExperimentalIdleStarts.hold_after_stop``). Every
        # generation saves it.
        self._idle_starts = IdleStartsV1()
        # The last Turn ``start_idle_turn`` started: its start is no user's.
        self._automatic_turn_id: str | None = None
        # Whether the user was told that this hold keeps input waiting.
        self._held_idle_start_noted = False
        self._action_applied_sink: ActionAppliedSink | None = None
        self._llm_call_observer: Callable[[RustLLMCallAction], None] | None = None
        self._subagent_controller: SubagentController | None = None
        self._model_wait_action_ids: set[str] = set()
        self._model_wait_wake_source: Callable[[], bool] | None = None
        # The Turn whose model already waited once with nothing to wait on.
        self._nothing_to_wait_on_turn_id: str | None = None
        # A restored pending transition may come either from replaying Core inputs or
        # directly from a stored generation. Both paths lost the Runtime's disposable
        # model-input cache and must refresh it before the next provider call.
        self._model_input_resync_required = bool(replayed_transitions)
        self._lock = asyncio.Lock()
        self._in_flight_commands: dict[str, asyncio.Future[DurableCommandResult]] = {}
        self._cancelled_commands: set[str] = set()
        self._unanswered_commands: dict[str, ResponseFactory] = {}
        # Reservations whose input Core never took, still owed a failed receipt.
        self._unadmitted_commands: dict[str, str] = {}
        self._stranded_turn: _StrandedTurn | None = None
        # Admitted process actions still landing after the drive that owned them
        # failed. Set before the first await of that cleanup, cleared before the
        # failure itself is settled.
        self._action_cleanup: asyncio.Task[None] | None = None
        self._abandoned_actions: set[str] = set()
        self._abandoned_commands: dict[str, str] = {}
        self._stranded_fold_owed: bool = False
        self._live_action_ids: set[str] = set()
        # Set by the Session before its close cancels the running Turn. A model
        # call cancelled from then on stays open, as a crash leaves it, so the
        # next process to resume the Session sends it again.
        self.closing = False
        # Set once ``close`` starts: input that arrives from then on, such as a
        # process that ends as the close stops it, starts no Turn.
        self._closing_starts = False
        self._closed = False

    @classmethod
    def restore(  # noqa: PLR0913 - explicit Runtime dependencies
        cls,
        *,
        config: RustHarnessConfig,
        store: UnifiedSessionStore,
        stored: StoredSession,
        execute_action: ActionExecutor | None = None,
        recover_action: ActionRecoverer | None = None,
        event_sink: EventSink | None = None,
        process_manager: SessionProcessManager | None = None,
        process_config: LocalRuntimeAdapterConfig | None = None,
        process_gate: ProcessGate | None = None,
        facts: FactRecorder | None = None,
        turn_start_response: ResponseFactory | None = None,
        restored_core: tuple[HarnessSession, tuple[RustSessionTransition, ...]]
        | None = None,
    ) -> DurableSessionRuntime:
        # `restored_core` is what `stored.restore_core_with_transitions(config)`
        # returned to the caller; the Runtime takes ownership of that Core.
        core, transitions = restored_core or stored.restore_core_with_transitions(
            config
        )
        replayed_config = stored.replayed_config(config)
        try:
            _check_context_moves_to_model(core, replayed_config, config)
        except BaseException:
            core.close()
            raise
        records = tuple(
            record for record in stored.journal if isinstance(record, CoreInputRecordV1)
        )
        # Folded over the generation's pending transition, so an Action that a
        # journalled input only keeps still has the request an earlier one
        # dispatched.
        pending_transition = stored.runtime_state.pending_transition
        replayed_core_inputs: list[_ReplayedCoreInput] = []
        for record, transition in zip(records, transitions, strict=True):
            replayed_core_inputs.append(
                _ReplayedCoreInput(
                    sequence=record.sequence,
                    observed_at=record.payload.input.determinism.time_unix_ms,
                    transition=transition,
                    pending_before=pending_transition,
                )
            )
            pending_transition = _pending_transition_after(
                pending_transition, transition
            )
        holds_after_stop = (
            process_config is not None
            and process_config.idle_starts is not None
            and process_config.idle_starts.hold_after_stop
        )
        idle_starts, automatic_turn_id = _replay_idle_starts(
            stored, transitions, holds_after_stop=holds_after_stop
        )
        replayed_transitions = (
            (pending_transition,) if pending_transition is not None else ()
        )
        runtime = cls(
            config=replayed_config,
            store=store,
            core=core,
            projection=stored.projection_state,
            replayed_transitions=replayed_transitions,
            replayed_core_inputs=tuple(replayed_core_inputs),
            execute_action=execute_action,
            recover_action=recover_action,
            event_sink=event_sink,
            process_manager=process_manager,
            process_config=process_config,
            process_gate=process_gate,
            identity=stored.runtime_state.identity,
            facts=facts,
            turn_start_response=turn_start_response,
        )
        runtime._unprojected_approvals.recover(
            stored.runtime_state.actions,
            active_turn_id=runtime.inspection.active_turn_id,
            pending_observations=(
                observation
                for replayed in replayed_core_inputs
                if replayed.sequence > stored.projection_state.snapshot_sequence
                for observation in replayed.transition.observations
            ),
        )
        if replayed_config.capabilities != config.capabilities:
            runtime._post_recovery_capabilities = config.capabilities
        settings = keeping_creation_agent_tools(
            replayed_config.settings, config.settings
        )
        if replayed_config.settings != settings:
            runtime._post_recovery_settings = settings
        if replayed_config.plugins != config.plugins:
            runtime._post_recovery_plugins = list(config.plugins)
        if replayed_config.system_instructions != config.system_instructions:
            runtime._post_recovery_system_instructions = config.system_instructions
        runtime._restore_process_storage_reservations(stored)
        runtime._idle_starts = idle_starts
        runtime._automatic_turn_id = automatic_turn_id
        return runtime

    def _replace_core(self, replacement: HarnessSession) -> None:
        # Native reads release the GIL while borrowing the Core. Let the binding
        # close the old handle on drop, once those readers release it.
        self._core = replacement

    @property
    def inspection(self) -> RustSessionInspection:
        return RustSessionInspection.model_validate_json(self._core.inspect())

    def pending_model_input(self) -> list[RustMessage]:
        """What the running Turn admitted that the model has not seen yet, in
        the order Core commits it; empty while idle.
        """
        return _MESSAGES_ADAPTER.validate_json(self._core.pending_model_input())

    @property
    def projection(self) -> PublicSessionState:
        """The latest state announced to the event sink."""
        return self._published.snapshot

    @property
    def facts(self) -> FactRecorder:
        return self._facts

    @property
    def watermark(self) -> int:
        """The watermark of ``projection``."""
        return self._published.watermark

    def turn_has_ended(self, turn_id: str) -> bool:
        """Whether the latest projected state ends ``turn_id``, announced or not."""
        latest_turn = self._projector.projection.snapshot.latest_turn
        return (
            latest_turn is not None
            and latest_turn.id == turn_id
            and latest_turn.status != "in_progress"
        )

    @property
    def session_id(self) -> str:
        return self._store.session_id

    @property
    def session_root(self) -> Path:
        return self._store.session_root

    @property
    def runtime_state(self) -> RuntimeStateV3:
        held = self._store.held_session_unlocked()
        return (held if held is not None else self._store.load()).runtime_state

    @property
    def held_runtime_state(self) -> RuntimeStateV3 | None:
        """``runtime_state`` from memory while the lease is held, else None."""
        held = self._store.held_session_unlocked()
        return None if held is None else held.runtime_state

    def stored_session(self) -> StoredSession:
        return self._store.load()

    def stored_session_loader(self) -> Callable[[], StoredSession]:
        return self._store.load

    async def _loaded_store(self) -> StoredSession:
        """``load`` for the event loop: from memory while the lease holds the
        warm generation, otherwise read from disk on a worker thread.
        """
        held = self._store.held_session_unlocked()
        return held if held is not None else await asyncio.to_thread(self._store.load)

    def held_generation(self) -> HeldGeneration | None:
        return self._store.held_generation()

    @property
    def background_processes(self) -> list[PublicBackgroundProcess]:
        processes = sorted(
            self.runtime_state.processes,
            key=lambda process: (process.created_at, process.process_id),
        )
        return [
            PublicBackgroundProcess(
                process_id=process.process_id,
                command=process.command,
                description=process.description,
                status=process.status,
                exit_code=process.exit_code,
                created_at=process.created_at,
            )
            for process in processes
        ]

    async def stop_background_processes_quietly(
        self, process_ids: Sequence[str]
    ) -> list[ManagedProcessV1]:
        """Stop each process for a context replacement, waking no idle Turn.

        All are marked before the first stop: one that ends on its own while an
        earlier one stops would otherwise start a Turn the replacement races.
        A process that a failed stop leaves running wakes as usual again. Each
        stopped process is remembered as awaiting the model at once, so a
        replacement that fails afterwards loses none of them for a retry.
        Returns the processes in their terminal state.
        """
        self._processes_stopped_quietly.update(process_ids)
        try:
            for process_id in process_ids:
                await self.stop_background_process(process_id)
                terminal = await self._require_process(process_id)
                self._rewind_stops_awaiting_model[process_id] = terminal
        except BaseException:
            running = {
                process.process_id
                for process in self.runtime_state.processes
                if process.status == "running"
            }
            self._processes_stopped_quietly.difference_update(
                running.intersection(process_ids)
            )
            raise
        return [self._rewind_stops_awaiting_model[pid] for pid in process_ids]

    async def announce_rewind_stops(
        self, processes: Sequence[ManagedProcessV1]
    ) -> None:
        """Tell the model, at its next Turn, that a rewind stopped ``processes``."""
        for process in processes:
            # The rewind stopped them, not the model: the news waits for the next Turn.
            await self.deliver_notification(
                build_rewind_stop_notification(process), caused_by_own_stop=True
            )
            self._rewind_stops_awaiting_model[process.process_id] = process

    def rewind_stops_awaiting_model(self) -> list[ManagedProcessV1]:
        """The processes whose rewind notification no Turn has taken yet."""
        self._forget_rewind_stops_the_model_took()
        return list(self._rewind_stops_awaiting_model.values())

    def _forget_rewind_stops_the_model_took(self) -> None:
        # A Turn commits all of Core's pending input to the model at once.
        if self._rewind_stops_awaiting_model and not (
            self.inspection.has_pending_model_input
        ):
            self._rewind_stops_awaiting_model.clear()

    async def stop_background_process(
        self, process_id: str
    ) -> BackgroundProcessStopResult:
        try:
            process = await self._require_process(process_id)
        except ProcessActionError as error:
            raise _harness_process_error(error) from error
        if process.status != "running":
            return BackgroundProcessStopResult(
                process_id=process.process_id,
                status=process.status,
                exit_code=process.exit_code,
            )
        manager = self._process_manager
        if manager is None or not manager.has_live_process(process_id):
            raise HarnessSessionError(
                "process_unavailable",
                "Background process is not attached to this runtime",
                details={"process_id": process_id},
            )
        operation_id = f"ui-stop:{process_id}:{secrets.token_hex(8)}"
        request = ValidatedProcessStop(process_id=process_id)
        digest = process_request_sha256(request)
        try:
            await manager.stop(operation_id, digest, process_id)
            snapshot = manager.terminal_snapshot(process_id)
            if snapshot is not None:
                self.submit_terminal_snapshot(snapshot)
            await self._wait_for_terminal_updates(process_id)
        except ProcessManagerError as error:
            raise HarnessSessionError(
                error.code, error.message, details=error.details
            ) from error
        finally:
            receipt = manager.receipt(operation_id)
            if receipt is not None and receipt.future.done():
                manager.acknowledge(operation_id, digest)
        try:
            terminal = await self._require_process(process_id)
        except ProcessActionError as error:
            raise _harness_process_error(error) from error
        self._notify_work_state_changed()
        return BackgroundProcessStopResult(
            process_id=terminal.process_id,
            status=terminal.status,
            exit_code=terminal.exit_code,
        )

    async def read_background_process_output(
        self, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputResult:
        try:
            process = await self._require_process(request.process_id)
        except ProcessActionError as error:
            raise _harness_process_error(error) from error

        if process.status != "running":
            return await read_finished_process_output(self._store.session_root, request)
        manager = self._process_manager
        if manager is None:
            raise HarnessSessionError(
                "process_unavailable",
                "Background process is not attached to this runtime",
                details={"process_id": request.process_id},
            )
        try:
            page, output_status, _ = await manager.output(
                request.process_id,
                from_end=request.from_end,
                cursor=request.cursor,
                wait_ms=request.wait_ms,
                max_bytes=request.max_bytes,
            )
        except ProcessManagerError as error:
            raise HarnessSessionError(
                "process_unavailable",
                "Background process is not attached to this runtime",
                details={"process_id": request.process_id},
            ) from error
        except OutputUnavailableError:
            return BackgroundProcessOutputUnavailable(process_id=request.process_id)
        except InvalidCursorError as error:
            raise _invalid_cursor_error(request.process_id, error) from error
        except OSError as error:
            raise _output_io_error(request.process_id) from error
        return _output_available(
            request.process_id, page, is_final=output_status != "running"
        )

    @property
    def identity(self) -> SessionIdentity:
        """Who this Session is: its own id, its root, and its parent if it has one.

        Callers reach for this constantly -- deciding whether a Session is a
        subagent is the first thing most Host operations do -- so it is worth
        remembering. Identity is written once, when the store is created, and no
        generation ever rewrites it, which is what makes remembering it safe.
        """
        if self._identity is None:
            self._identity = self.runtime_state.identity
        return self._identity

    @property
    def config(self) -> RustHarnessConfig:
        return self._config.model_copy(deep=True)

    def _capture_execution_model(self, action: RustLLMCallAction, model: str) -> None:
        if not self._execution_capture_enabled:
            return
        if action.purpose == "agent" and action.turn_id is not None:
            self._completion_models[action.action_id] = (action.turn_id, model)
        elif action.purpose == "compaction" and action.compaction_id is not None:
            self._capture_compaction_execution(action)

    def _capture_execution_metadata(self, transition: RustSessionTransition) -> None:
        for observation in transition.observations:
            if isinstance(observation, RustAssistantMessageCommittedObservation):
                captured = self._completion_models.pop(observation.action_id, None)
                for part in observation.candidate.message.content:
                    if isinstance(part, RustModelToolCallPart):
                        key = (observation.turn_id, part.id)
                        self._pending_tool_models.pop(key, None)
                        self._active_tool_models.pop(key, None)
                        if captured is not None:
                            self._pending_tool_models[key] = captured[1]
            elif isinstance(
                observation, RustAgentCompletionCandidateDiscardedObservation
            ):
                self._completion_models.pop(observation.action_id, None)

    def _capture_tool_execution(
        self, entry_id: str, turn_id: str, call_id: str, parent_call_id: str | None
    ) -> None:
        if not self._execution_capture_enabled:
            return
        model = self._pending_tool_models.pop((turn_id, call_id), None)
        if model is None and parent_call_id is not None:
            model = self._pending_tool_models.get((
                turn_id,
                parent_call_id,
            )) or self._active_tool_models.get((turn_id, parent_call_id))
        if model is not None:
            self._active_tool_models[(turn_id, call_id)] = model
            self._retain_execution_metadata(entry_id, (model, None, None))

    def _retain_execution_metadata(
        self, entry_id: str, metadata: tuple[str | None, int | None, int | None]
    ) -> None:
        self._execution_metadata.setdefault(entry_id, metadata)
        while len(self._execution_metadata) > self._execution_metadata_limit:
            del self._execution_metadata[next(iter(self._execution_metadata))]

    def _capture_tool_metadata(self, update: ProjectionUpdate) -> None:
        for entry_id, turn_id, call_id, parent_call_id in update.tool_calls:
            self._capture_tool_execution(entry_id, turn_id, call_id, parent_call_id)
        turn = update.projection.snapshot.latest_turn
        if turn is not None and turn.status != "in_progress":
            self._completion_models = {
                key: value
                for key, value in self._completion_models.items()
                if value[0] != turn.id
            }
            self._pending_tool_models = {
                key: value
                for key, value in self._pending_tool_models.items()
                if key[0] != turn.id
            }
            self._active_tool_models = {
                key: value
                for key, value in self._active_tool_models.items()
                if key[0] != turn.id
            }

    def _capture_compaction_execution(self, action: RustLLMCallAction) -> None:
        if not self._execution_capture_enabled or action.compaction_id is None:
            return
        from mistralai_vibe_local_harness.vibe._session_api_state import (
            context_from_public,
        )

        self._retain_execution_metadata(
            f"checkpoint-compaction-{action.compaction_id}",
            (
                None,
                self._config.settings.context.model_facts.compaction_threshold,
                context_from_public(self._projector.projection.snapshot),
            ),
        )

    def _capture_compaction_metadata(self, transition: RustSessionTransition) -> None:
        if not isinstance(transition.next, RustActionsNextAction):
            return
        if not self._execution_capture_enabled:
            return
        state = self._projector.projection.snapshot
        for directive in transition.next.directives:
            if not isinstance(directive, RustDispatchActionDirective):
                continue
            action = directive.action
            if (
                isinstance(action, RustLLMCallAction)
                and action.purpose == "compaction"
                and action.compaction_id is not None
            ):
                entry_id = f"checkpoint-compaction-{action.compaction_id}"
                if (
                    entry_id not in self._execution_metadata
                    and entry_index(state.history.entries, entry_id) is not None
                ):
                    continue
                self._capture_compaction_execution(action)

    def approval_for_post_tool(
        self, turn_id: str, action_id: str
    ) -> ApprovalRecordV1 | None:
        return self._unprojected_approvals.of(turn_id, action_id)

    def configure_action_executor(
        self,
        execute_action: ActionExecutor,
        approval_records: ApprovalRecordSource | None = None,
    ) -> None:
        """Run Actions with ``execute_action``; ``approval_records`` hands over how
        its gate approved a tool call once the call settles, process calls included.
        """
        self._use_action_executor(
            execute_action, approval_records or _no_approval_record
        )

    def _use_action_executor(
        self, execute_action: ActionExecutor, approval_records: ApprovalRecordSource
    ) -> None:
        self._approval_records_of = approval_records
        # A recovered effect is retried as it was saved; a new one runs under the
        # current bash timeouts.
        self._execute_action = execute_action
        self._execute_held_action = held_to_bash_limits(
            execute_action, self._current_bash_timeout
        )

    def configure_asked_again_provided_tools(
        self, asked_again: Callable[[str], bool]
    ) -> None:
        """Ask again, after a restart, the provided tool calls of the groups
        ``asked_again`` names, as a question to the user is: their client
        answers them, and asking it again is how it learns the call is still
        owed. Their callbacks reopen under the IDs they had.
        """
        self._asked_again_provided_tool = asked_again

    def configure_action_applied_sink(self, sink: ActionAppliedSink) -> None:
        self._action_applied_sink = sink

    def configure_model_wait_wake_source(self, source: Callable[[], bool]) -> None:
        """Register a source of input the Runtime cannot see, such as another
        Session that owes this one a reply: while it is live, a wait does not fail.
        """
        self._model_wait_wake_source = source

    def configure_llm_call_observer(
        self, observer: Callable[[RustLLMCallAction], None]
    ) -> None:
        """Tell ``observer`` of every model call the Core asks for, including one a
        restart answers from the journal without running it again.
        """
        self._llm_call_observer = observer

    def configure_subagent_controller(self, controller: SubagentController) -> None:
        if (
            self._subagent_controller is not None
            and self._subagent_controller is not controller
        ):
            raise RuntimeError("subagent controller is already configured")
        self._subagent_controller = controller

    @property
    def pending_action_ids(self) -> frozenset[str]:
        return frozenset(action.action_id for action in self.inspection.pending_actions)

    async def history_holds_images(self) -> bool:
        """Whether the committed history holds an image a model would read as one.

        A running Turn has not committed its history, so it answers no.
        """
        if self.inspection.active_turn_id is not None:
            return False
        try:
            snapshot = await self.snapshot_for_fork(None, include_entry=True)
        except HarnessForkEntryRequiredError:
            return False
        return any(
            is_image_block(block)
            for message in snapshot.history
            if isinstance(message, InteropUserMessageV1 | InteropToolMessageV1)
            for block in message.content
        )

    async def committed_history(self) -> list[InteropHistoryMessageV1]:
        """The conversation as the Core holds it: what the model was given."""
        return history_from_checkpoint(await self.committed_checkpoint())

    async def committed_checkpoint(self) -> dict[str, JsonValue]:
        """The Core's checkpoint as it stands, whether the store folded it yet."""
        async with self._lock:
            self._guard_open()
            checkpoint, _core_last_input_id = await finish_despite_cancellation(
                asyncio.to_thread(self._capture_core_generation),
                name=f"history-capture-{self._store.session_id}",
            )
            return checkpoint

    async def snapshot_for_fork(
        self, entry_id: str | None, *, include_entry: bool
    ) -> SessionForkSnapshot:
        """Copy completed history without stopping active work.

        Without an entry ID, an idle session copies all committed history and a
        running session the history before its active Turn.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            inspection = self.inspection
            checkpoint, _core_last_input_id = await finish_despite_cancellation(
                asyncio.to_thread(self._capture_core_generation),
                name=f"fork-snapshot-capture-{self._store.session_id}",
            )
            stored = await asyncio.to_thread(self._store.load)
            source = UnifiedInteropSourceV1(
                session_id=self._store.session_id,
                generation=stored.manifest.generation,
                snapshot_sequence=stored.runtime_state.snapshot_sequence,
            )
            history = history_from_checkpoint(checkpoint)
            if entry_id is None and inspection.active_turn_id is not None:
                start = active_turn_start(checkpoint)
                if start is None:
                    raise HarnessForkEntryRequiredError()
                fork_history = history[:start]
            else:
                try:
                    fork_history = history_for_fork(
                        history,
                        entry_id,
                        include_entry=include_entry,
                        public_entries=self.projection.history.entries,
                        checkpoint=checkpoint,
                    )
                except HarnessForkEntryNotFoundError as exc:
                    if entry_id is not None and self._is_active_turn_entry(
                        entry_id, inspection.active_turn_id
                    ):
                        raise HarnessForkActiveTurnError(entry_id) from exc
                    raise
                if entry_id is not None and self._is_active_turn_entry(
                    entry_id, inspection.active_turn_id
                ):
                    raise HarnessForkActiveTurnError(entry_id)
            return SessionForkSnapshot(
                source=source,
                history=tuple(fork_history),
                session_metadata=stored.runtime_state.session_metadata.model_copy(
                    deep=True
                ),
                plugin_lock=stored.runtime_state.plugin_lock.model_copy(deep=True),
            )

    def _is_active_turn_entry(self, entry_id: str, active_turn_id: str | None) -> bool:
        if active_turn_id is None:
            return False
        entries = self._projector.projection.snapshot.history.entries
        start = turn_start(entries, active_turn_id)
        return start is not None and any(
            entry.get("id") == entry_id
            and entry.get("role") == "user"
            and entry.get("turnId") == active_turn_id
            for entry in entries[start:]
        )

    async def commit_runtime_state(self, runtime_state: RuntimeStateV3) -> None:
        """Publish a complete private state generation at a safe effect boundary."""
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            stored = await self._loaded_store()
            if (
                runtime_state.snapshot_sequence
                != stored.runtime_state.snapshot_sequence
            ):
                raise RuntimeError(
                    "Runtime-state update used a stale snapshot sequence"
                )
            await self._commit_runtime_state_off_thread(stored, runtime_state)

    async def update_runtime_state(self, update: RuntimeStateUpdate) -> None:
        """Atomically update private state against the latest recovery sequence."""
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            stored = await self._loaded_store()
            runtime_state = update(stored.runtime_state.model_copy(deep=True))
            if (
                runtime_state.snapshot_sequence
                != stored.runtime_state.snapshot_sequence
            ):
                raise RuntimeError("Runtime-state update changed the snapshot sequence")
            if runtime_state == stored.runtime_state:
                return
            await self._commit_runtime_state_off_thread(stored, runtime_state)

    async def _commit_runtime_state_off_thread(
        self, stored: StoredSession, runtime_state: RuntimeStateV3
    ) -> None:
        """Run a private-state commit on a worker thread, holding ``self._lock`` throughout.

        The commit serialises the Core and rewrites a whole generation, which costs tens
        to hundreds of milliseconds once a transcript grows; on the event loop that is a
        contiguous freeze of every other session. It is shielded because the body retires
        ``self._core``: abandoning it mid-swap releases ``self._lock`` while a worker is
        still installing a replacement, so ``close`` retires the wrong Core and the new one
        leaks. Shielding keeps cancellation as atomic as it was while this ran inline.
        """
        await finish_despite_cancellation(
            asyncio.to_thread(self._commit_runtime_state_locked, stored, runtime_state),
            name=f"runtime-state-commit-{self._store.session_id}",
        )

    def _core_advanced_since(
        self, stored: StoredSession, inspection: RustSessionInspection
    ) -> bool:
        """Report whether the Core has taken input since ``stored`` was published.

        Every Core input is journalled as it is applied, so a journal carrying none
        usually means the Core still holds exactly the checkpoint in ``stored``. Two
        states break that, both of them a write that failed after the Core had already
        accepted the input: a process input parks its record in
        ``_pending_process_core_input``, and a plain one leaves no trace at all. The
        cursor the last generation published is what catches the case nothing else
        records: the Core numbers its own inputs and now carries that sequence across
        generations, so standing anywhere past the published cursor is proof it took
        input the stored checkpoint does not contain.
        """
        if self._pending_process_core_input is not None:
            return True
        if any(isinstance(record, CoreInputRecordV1) for record in stored.journal):
            return True
        return inspection.last_input_id > stored.runtime_state.core_last_input_id

    def _capture_core_generation(self) -> tuple[dict[str, JsonValue], int]:
        """Capture the Core's checkpoint and its accepted-input cursor at one instant.

        The checkpoint carries no delivery state, so the cursor is persisted beside it
        and handed back on restore. Capturing both here keeps them describing the same
        Core: a generation that records one without the other would resume a sequence
        the checkpoint never reached.
        """
        checkpoint = cast(dict[str, JsonValue], json.loads(self._core.checkpoint()))
        return checkpoint, self.inspection.last_input_id

    def _pending_transition_for_generation(self) -> RustSessionTransition | None:
        if self.inspection.status in {"running", "compacting"}:
            return self._replayed_transition
        return None

    def _write_live_generation(
        self,
        stored: StoredSession,
        *,
        runtime_state: RuntimeStateV3,
        projection_state: ProjectionStateV1,
        reuse_stored_checkpoint: bool = False,
    ) -> None:
        inspection = self.inspection
        pending_transition = self._pending_transition_for_generation()
        if reuse_stored_checkpoint and not self._core_advanced_since(
            stored, inspection
        ):
            checkpoint = stored.checkpoint
            core_last_input_id = inspection.last_input_id
        else:
            checkpoint, core_last_input_id = self._capture_core_generation()
        runtime_state = runtime_state.model_copy(
            update={
                "pending_transition": pending_transition,
                "core_last_input_id": core_last_input_id,
                "idle_starts": self._idle_starts,
                "core_capabilities": self._config.capabilities,
                "core_settings": self._config.settings,
                "core_plugins": list(self._config.plugins),
                "core_system_instructions": self._config.system_instructions,
            }
        )
        self._store.write_generation(
            checkpoint=checkpoint,
            runtime_state=runtime_state,
            projection_state=projection_state,
            core_action_ids=self.pending_action_ids,
            unprojected_action_ids=self._unprojected_approvals.action_ids,
        )
        self._projector = self._projector.rebased(projection_state)
        self._replayed_transition = pending_transition
        self._replayed_core_inputs = ()

    def _commit_runtime_state_locked(
        self, stored: StoredSession, runtime_state: RuntimeStateV3
    ) -> None:
        projection_state = stored.projection_state.model_copy(
            update={"snapshot_sequence": runtime_state.snapshot_sequence}
        )
        self._write_live_generation(
            stored,
            runtime_state=runtime_state,
            projection_state=projection_state,
            reuse_stored_checkpoint=True,
        )

    async def deliver_notification(
        self, notification: RustHarnessNotification, *, caused_by_own_stop: bool = False
    ) -> RustSessionTransition:
        """Give Core ``notification``, which may start a Turn while it idles.

        ``caused_by_own_stop`` marks a child's result that this Session's own
        stop of that child caused: it never starts a Turn, whatever
        ``ExperimentalIdleStarts`` says, and waits for the next one, so a stop does not
        start a Turn on its own output.
        """
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._catch_up_projection()
            try:
                transition = await self._apply(
                    RustNotificationEvent(notification=notification)
                )
            except _CoreRejectedInputError as rejected:
                if (
                    isinstance(rejected.rejection, RustQueueFullRejection)
                    and self.inspection.has_pending_model_input
                ):
                    # Core takes it once the Turn commits what it holds. With
                    # nothing pending, no commit would make room: that is final.
                    raise ParentInputFullError(self._core_input_committed) from rejected
                raise
            if not caused_by_own_stop:
                await self._request_idle_turn_locked(notification)
        return await self._drive(transition, recovering=False)

    def configure_idle_turn_starter(self, start: IdleTurnStarter) -> None:
        """Register how the Session starts a Turn for input Core holds while idle.

        ``start`` must not block: the Runtime calls it under its lock, right
        after Core took the input, and the Session starts the Turn later through
        its own turn admission, which calls ``start_idle_turn``.
        """
        self._idle_turn_starter = start

    async def _request_idle_turn_locked(
        self, notification: RustHarnessNotification
    ) -> None:
        """Ask the Session for a Turn when ``notification`` may start one.

        ``wake_idle_on_commands`` must be on, and Core run no Turn.
        During a Turn the notification already joins it. During a compaction
        the Turn is owed and starts once the compaction ends, when the Session
        asks again. A Session that closes starts none: the input waits in Core.
        """
        if self.closing or self._closing_starts:
            return
        config = self._process_config
        match notification.source:
            case (
                RustSubagentNotificationSource()
                | RustBackgroundProcessNotificationSource()
            ):
                allowed = config is not None and config.wake_idle_on_commands
            case _:
                allowed = False
        if allowed and self.inspection.active_turn_id is None:
            self._idle_start_wanted = True
            await self._ask_for_idle_turn()

    def _track_idle_starts(
        self, command: RustEvent, transition: RustSessionTransition
    ) -> None:
        """Track who starts, steers, or stops each Turn for each accepted Core step.

        Runs before persisting the step so any generation fold triggered during
        persistence writes the post-transition ``IdleStartsV1`` state.
        """
        update = _idle_starts_after(
            self._idle_starts,
            self._automatic_turn_id,
            command,
            transition,
            holds_after_stop=self._holds_after_stop,
        )
        self._idle_starts = update.idle_starts
        self._automatic_turn_id = update.automatic_turn_id
        if update.turn_started:
            self._idle_start_wanted = False
        if update.reset:
            self._held_idle_start_noted = False

    @property
    def _holds_after_stop(self) -> bool:
        """Whether a stop holds the Turns the Session would start on its own
        (``ExperimentalIdleStarts.hold_after_stop``).
        """
        config = self._process_config
        return (
            config is not None
            and config.idle_starts is not None
            and config.idle_starts.hold_after_stop
        )

    async def hold_idle_starts(self) -> None:
        """Under ``ExperimentalIdleStarts.hold_after_stop``, start no Turn on the Session's
        own until the user's next Turn or steer, and save the hold now.

        For a stop that ends no Turn in Core, such as one of a Turn not in Core
        yet: no Core input follows that would save it, so a quit and reopen
        would lose it.
        """
        async with self._lock:
            if self._closed or not self._holds_after_stop:
                return
            await self._save_idle_starts_hold_locked()

    async def hold_idle_starts_for_stale_stop(self, expected_turn_id: str) -> None:
        """Under ``ExperimentalIdleStarts.hold_after_stop``, hold the Turns the Session would
        start on its own for the user's stop of ``expected_turn_id``, which ends
        no Turn, and save the hold now.

        The stop holds them when Core runs no Turn, or when ``expected_turn_id``
        is Core's last finished Turn and a Turn the Session started on its own
        runs since: the stop raced that start. That Turn runs on.
        """
        async with self._lock:
            if (
                self._closed
                or not self._holds_after_stop
                or not self._stale_stop_holds_idle_starts(expected_turn_id)
            ):
                return
            await self._save_idle_starts_hold_locked()

    def _stale_stop_holds_idle_starts(self, turn_id: str) -> bool:
        inspection = self.inspection
        if inspection.active_turn_id is None:
            return True
        return (
            turn_id != inspection.active_turn_id
            and turn_id == inspection.last_turn_id
            and self._idle_starts.last_turn_automatic
        )

    async def _save_idle_starts_hold_locked(self) -> None:
        self._idle_starts = self._idle_starts.model_copy(
            update={"held_by_interrupt": True}
        )
        await self._catch_up_projection()
        stored = await asyncio.to_thread(self._store.load)
        if (
            stored.runtime_state.idle_starts == self._idle_starts
            and not self._core_advanced_since(stored, self.inspection)
        ):
            return
        # The generation takes the hold from ``self._idle_starts``.
        await self._commit_runtime_state_off_thread(stored, stored.runtime_state)

    async def _ask_for_idle_turn(self) -> None:
        if not self._core_wants_idle_start():
            return
        if self._idle_start_held():
            await self._note_held_idle_start()
            return
        starter = self._idle_turn_starter
        if starter is not None:
            starter()

    def _idle_start_held(self) -> bool:
        """Whether a stop holds the Turn the Session would start on its own.

        Under ``ExperimentalIdleStarts.hold_after_stop``, the user's stop holds every such
        Turn until the user's next Turn or steer.
        """
        return self._holds_after_stop and self._idle_starts.held_by_interrupt

    async def _note_held_idle_start(self) -> None:
        """Tell the user, once per hold, that input that would start a Turn waits.

        A notice for readers only, as a Core warning is: the model never sees it.
        """
        if self._held_idle_start_noted:
            return
        self._held_idle_start_noted = True
        logger.warning(
            "Idle start held after a stop", extra={"session_id": self._store.session_id}
        )
        if self._event_sink is None:
            return
        try:
            emitted = self._event_sink({
                "type": "notice",
                "level": "warning",
                "code": "idle_start_held",
                "message": "Input arrived after the agent was stopped. It reads it "
                "with the next message.",
            })
            if isinstance(emitted, Awaitable):
                await emitted
        except Exception:
            logger.exception(
                "Failed to publish a held idle start",
                extra={"session_id": self._store.session_id},
            )

    @property
    def waits_with_input(self) -> bool:
        """Core runs no Turn and holds input that may start one; read unlocked,
        False once closed.
        """
        return not self._closed and self._core_waits_with_input()

    def _core_waits_with_input(self) -> bool:
        """Core runs no Turn and holds input that may start one now, in a root
        Session: no stop holds it.
        """
        return self._core_wants_idle_start() and not self._idle_start_held()

    def _core_wants_idle_start(self) -> bool:
        """Core runs no Turn and holds input that may start one, in a root Session.

        A subagent Session never starts a Turn on its own: its parent numbers
        each Turn of the subagent as a generation and starts it.
        """
        return (
            self.identity.kind != "subagent"
            and self._idle_start_wanted
            and self._core_idle_with_input()
        )

    def _core_idle_with_input(self) -> bool:
        inspection = self.inspection
        return (
            inspection.active_turn_id is None
            and inspection.status != "compacting"
            and inspection.has_pending_model_input
        )

    async def start_idle_turn(
        self, *, turn_id: str, on_admitted: Callable[[], None] | None = None
    ) -> RustSessionTransition | None:
        """Start ``turn_id`` for the input Core holds while idle, and drive it.

        Its input is that held input alone, with no user message: a context
        Turn, whose ``pre_agent_turn`` hooks read it in ``context_messages``.
        Returns ``None`` without starting anything when Core runs a Turn or
        holds no input any more, because a Turn took it meanwhile.
        ``on_admitted`` runs once Core holds the Turn, before it is driven.
        """
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._catch_up_projection()
            if not self._core_waits_with_input():
                return None
            transition = await self._apply(
                RustContextInputEvent(turn_id=turn_id, mode="queue", content=[])
            )
        if on_admitted is not None:
            on_admitted()
        terminal = await self._drive(transition, recovering=False)
        async with self._lock:
            self._guard_open()
            await self._settle_idle_locked()
        return terminal

    async def steer_with_context(
        self,
        turn_id: str,
        content: list[RustContentBlock],
        *,
        extends_turn: bool,
        client_command_id: str,
        params: dict[str, JsonValue],
        abandon_on_restart: bool,
    ) -> bool:
        """Give the Turn ``turn_id`` model-only context, once.

        With ``extends_turn`` (a ``message/send`` of context alone), the context
        steers the running Turn ``turn_id``: it extends that Turn as a user's
        steer does, with no steering observation, and lifts a stop's hold. When
        ``turn_id`` does not run, nothing is applied and this returns False.

        Without it (a ``turn/steer`` of context alone), the context never starts
        or extends a Turn, so a hook that sends it after its Turn's answer
        cannot loop that Turn: while ``turn_id`` runs, its model reads the
        context at its next call, or the next Turn's first call when it ends
        first; when no Turn runs, it waits for the next Turn's start.

        A retry under the same ``client_command_id`` applies nothing again and
        returns True, as the first call did.
        """
        async with self._lock_after_settling_stranded_turn(client_command_id):
            self._guard_open()
            await self._catch_up_projection()
            if extends_turn and await self._is_new_steer_of_ended_turn(
                client_command_id, turn_id
            ):
                return False
            await self._receipted_command_locked(
                client_command_id=client_command_id,
                method="turn/steer",
                params=params,
                command=(
                    RustContextInputEvent(
                        turn_id=turn_id, mode="steer", content=content
                    )
                    if extends_turn
                    else RustContextMessageEvent(content=content)
                ),
                response_factory=lambda _transition: {"accepted": True},
                abandon_on_restart=abandon_on_restart,
            )
            return True

    async def fail_pending_action(
        self, *, action_id: str, expected_turn_id: str, error: RustProtocolError
    ) -> RustSessionTransition:
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._catch_up_projection()
            transition = await self._apply(
                RustFailTurnEvent(
                    action_id=action_id, expected_turn_id=expected_turn_id, error=error
                )
            )
        await self._reconcile_subagent_receipts()
        return transition

    @property
    def stranded_turn_id(self) -> str | None:
        """The turn whose driver failed and whose failure is not yet durable."""
        stranded = self._stranded_turn
        return stranded.turn_id if stranded is not None else None

    @property
    def has_unsettled_failure(self) -> bool:
        """A failed turn still owes a durable write only this process remembers.

        The stranded marker is cleared once Core has the failure, so a retry
        does not apply it again. Results for the actions that failure dropped,
        and the receipt of the command that started it, can still be unwritten
        after that. Idle eviction has to see them: resume would rebuild an idle
        Core and leave those rows pending forever.
        """
        return bool(
            self._stranded_turn is not None
            or self._abandoned_actions
            or self._abandoned_commands
            or self._stranded_fold_owed
        )

    async def settle_stranded_turn(self) -> None:
        """Write down the failure of a turn its driver abandoned, if one is owed.

        A turn whose drive fails keeps its pending Actions in Core with nothing
        left to resolve them, so it would hold the Session busy until a restart.
        Its failure is applied when the drive fails, together with failed
        results for the Actions it abandoned and the receipt of the command that
        started it, so the store goes quiescent again. When those writes fail
        too, as they do on a full disk, every later entry point that hands Core
        an input retries them here first: an input applied to the turn instead
        would be refused, or folded into a turn nothing drives. Raises if a
        write still fails, with Core left as the journal describes it.

        An Action still running, or a process reservation whose intent never
        landed, stays owed so a later call can close it. A recovery that still
        owes reservations marked to abandon on restart fails them here once
        the turn is durable and Core is idle.

        A drive that is still applying results of admitted process actions is
        finished first. Failing the turn before those results land would drop
        them, and an input admitted during that wait would join a turn nothing
        is left to drive.
        """
        cleanup = self._action_cleanup
        if cleanup is not None and cleanup is not asyncio.current_task():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        async with self._lock:
            if not self.has_unsettled_failure:
                return
            self._guard_open()
            await self._settle_stranded_turn_locked()
        await self._reconcile_subagent_receipts()

    @asynccontextmanager
    async def _lock_after_settling_stranded_turn(
        self, client_command_id: str | None = None
    ) -> AsyncIterator[None]:
        """Hold the runtime lock once a stranded turn can no longer take input.

        Settlement runs before the lock. A drive still applying the input that
        fails can note that failure and yield in cleanup while this caller waits
        to enter, and the input would then join the turn that failure is about
        to end. If the marker is set once the lock is held, release it and
        settle again.
        """
        while True:
            await self.settle_stranded_turn()
            stranded_on_admission: str | None = None
            admission_error: Exception | None = None
            async with self._lock:
                if self._stranded_turn is not None or self._stranded_fold_owed:
                    continue
                accepted_before = self.inspection.last_input_id
                try:
                    yield
                except Exception as error:
                    stranded_on_admission = self._strand_turn_admitted_without_drive(
                        accepted_before, error, client_command_id
                    )
                    if stranded_on_admission is None:
                        raise
                    admission_error = error
            # The caller has left. Returning stops a second yield, which would
            # drop the lock and try to enter again. A turn stranded on admission
            # has no drive to settle it, so it is settled here, as a failed
            # drive settles its own, before the error reaches the caller.
            if stranded_on_admission is not None and admission_error is not None:
                await self._settle_stranded_turn_logged(stranded_on_admission)
                raise admission_error
            return

    def _strand_turn_admitted_without_drive(
        self, accepted_before: int, error: Exception, client_command_id: str | None
    ) -> str | None:
        """Strand the running turn when admitting an input fails after Core took it.

        Core can accept an input and then a later write of the same admission
        fail, such as the projection append on a full disk. No drive runs for
        it, so no drive failure strands the turn either: Core would keep it
        running with nothing to resolve its actions, and refuse every later
        turn. An input Core never took leaves nothing to strand, since a lost
        journal write already rolls Core back. Returns the stranded turn.

        A drive can note that same turn without the lock while this admission
        still holds it. The receipt is recorded anyway: the drive's settle
        fails only the commands it was told about, and a reserved receipt it
        never hears of keeps the store from going quiescent. Settlement stays
        with that drive.
        """
        if self._closed:
            return None
        if self.inspection.last_input_id == accepted_before:
            return None
        turn_id = self.inspection.active_turn_id
        if turn_id is None or not self.pending_action_ids:
            return None
        already_stranded = self._stranded_turn is not None
        self._note_stranded_turn(turn_id, error, client_command_id)
        if already_stranded:
            return None
        return turn_id

    async def _settle_stranded_turn_locked(self) -> None:
        if self._pending_terminal_projection is not None:
            await self._catch_up_projection()
        stranded = self._stranded_turn
        if (
            stranded is not None
            and stranded.client_command_id is not None
            and self._turn_finished_without_failure(stranded.turn_id)
        ):
            # Core already finished this turn. Failing its receipt would refuse
            # the retry that replays the completed transition.
            self._abandoned_commands.pop(stranded.client_command_id, None)
        if stranded is not None:
            pending = self.pending_action_ids
            if pending and self.inspection.active_turn_id == stranded.turn_id:
                # Owed before the failure is applied: its record can land while
                # a later write still fails, and a retry then finds Core idle.
                # Actions Core still holds are skipped below, so a rolled-back
                # failure leaves them alone.
                self._abandoned_actions.update(pending)
                await self._apply(
                    RustFailTurnEvent(
                        expected_turn_id=stranded.turn_id,
                        action_id=min(pending),
                        error=stranded.error,
                    )
                )
            # Cleared only once nothing the turn owes can still fail: a retry
            # finds Core idle and skips the failure, which already landed.
            if stranded.abandons_restart_reservations:
                await self._abandon_reservations_marked_for_restart_locked()
                await self._answer_restored_turn_starts_locked()
            self._stranded_turn = None
        if self._abandoned_actions:
            stored = await asyncio.to_thread(self._store.load)
            still_pending = self.pending_action_ids
            durable_by_id = {
                durable.action_id: durable for durable in stored.runtime_state.actions
            }
            for action_id in tuple(self._abandoned_actions):
                # Still running, or still held by Core. A result may still be
                # recorded for it, so it stays owed until a later settle finds
                # it finished and can release its reservation.
                if action_id in self._live_action_ids or action_id in still_pending:
                    continue
                durable = durable_by_id.get(action_id)
                if durable is None:
                    self._release_unrecorded_abandoned_action(action_id)
                else:
                    await self._close_abandoned_action_locked(durable)
                self._abandoned_actions.discard(action_id)
        if self._abandoned_commands:
            stored = await asyncio.to_thread(self._store.load)
            for receipt in stored.runtime_state.command_receipts:
                reason = self._abandoned_commands.get(receipt.client_command_id)
                if reason is None:
                    continue
                if receipt.state == "reserved":
                    await asyncio.to_thread(
                        self._store.fail_command, receipt.client_command_id, reason
                    )
                del self._abandoned_commands[receipt.client_command_id]
            # Ids this walk did not settle stay owed. The snapshot can miss a
            # receipt, and a drive can note one after this loop has passed it.
            # Clearing the map drops either, and the reservation never settles.
        if (
            self._stranded_turn is None
            and not self._abandoned_actions
            and not self._abandoned_commands
            and not self.inspection.pending_actions
        ):
            # Nothing the failed turn owed is left. Fold its journal now, so the
            # next turn starts from the settled snapshot: unfolded, the store
            # still offers the failed turn's Actions, and a later call reusing
            # their call IDs is answered with their stored results instead of
            # running fresh.
            self._stranded_fold_owed = True
            await self._compact_store()
            self._stranded_fold_owed = False

    def _release_unrecorded_abandoned_action(self, action_id: str) -> None:
        """Release a process reservation whose intent write never landed.

        The reservation is taken before ``record_action_intent``. When that
        write hits a full disk, Core can still list the Action and the ledger
        never does, so closing ledger rows cannot see it. Nothing else pops
        the reservation, and ``has_active_process_work`` stays true.
        """
        reservation = self._process_action_reservations.pop(action_id, None)
        if reservation is None:
            return
        _temporary, _permanent, process_identifier = reservation
        self._store.release_journal_capacity(action_id)
        if process_identifier is not None:
            self._process_lifetime_reservations.pop(process_identifier, None)
            self._store.release_journal_capacity(process_identifier)
        self._notify_work_state_changed()

    async def _close_abandoned_action_locked(self, durable: RuntimeActionV1) -> None:
        """Close an Action its failed turn abandoned, and release what it reserved.

        Core no longer holds the Action, so no result will ever be applied for
        it: an intent left open keeps the store off quiescence, and a process
        Action's journal reservation keeps the Session counted as running
        process work, so it is never idle-evicted. The reservation is released
        whether or not the intent was still open, since a cancelled process
        Action records its own failure but is never acknowledged. A process
        result whose write is being retried is already on its way, and is left
        to land. That retry spends the journal reservation, so it stays until
        the write does; Core will not acknowledge the Action afterwards.
        """
        reserved = durable.action_id in self._process_action_reservations
        pending = self._pending_process_action_results.get(durable.action_id)
        if pending is not None:
            if reserved and not pending.release_reservation:
                self._pending_process_action_results[durable.action_id] = replace(
                    pending, release_reservation=True
                )
            return
        recorded = durable
        if durable.state in {"pending", "running"}:
            # The durability retry may have recorded the real result and dropped
            # its pending row after this snapshot was taken. Writing a failure
            # over that result conflicts, and nothing would then release the
            # reservation.
            stored = await asyncio.to_thread(self._store.load)
            live = next(
                (
                    item
                    for item in stored.runtime_state.actions
                    if item.action_id == durable.action_id
                ),
                None,
            )
            if live is None or live.state in {"pending", "running"}:
                with self._store.use_journal_reservation(
                    durable.action_id if reserved else None
                ):
                    await asyncio.to_thread(
                        self._store.record_action_result,
                        durable.action_id,
                        _STRANDED_ACTION_RESULT,
                        failed=True,
                    )
            elif live.state == "succeeded":
                recorded = live
        if not reserved:
            return
        action = action_from_recovery_state(durable)
        await self._acknowledge_process_result_applied(
            action, _event_for_abandoned_action(action, recorded)
        )

    def _note_stranded_turn(
        self, turn_id: str, error: Exception, client_command_id: str | None
    ) -> None:
        """Remember a drive failure before its cleanup awaits.

        Recorded synchronously, before admitted process actions are waited on.
        Until this is set, ``settle_stranded_turn`` has nothing to settle, and a
        notification, steer, or command can still be applied to the turn that
        failure is about to drop. Callers that already settled re-check the
        marker under the runtime lock before applying, so one that waited out
        this note does not join that turn.
        """
        if self._closed:
            return
        message = str(error) or type(error).__name__
        if self._stranded_turn is None:
            self._stranded_turn = _StrandedTurn(
                turn_id=turn_id,
                error=RustProtocolError(
                    code=type(error).__name__, message=message, retryable=False
                ),
                client_command_id=client_command_id,
            )
        elif self._stranded_turn.turn_id != turn_id:
            return
        self._remember_stranded_command(turn_id, client_command_id)

    def _remember_stranded_command(
        self, turn_id: str, client_command_id: str | None
    ) -> None:
        """Keep a drive's receipt only when its turn did not already finish.

        The failure is recorded before cleanup, and cleanup can still apply the
        result that completes the turn. A finished turn's receipt stays reserved
        so the retry replays that transition instead of being refused as abandoned.
        """
        if client_command_id is None:
            return
        stranded = self._stranded_turn
        if stranded is None or stranded.turn_id != turn_id:
            return
        if stranded.client_command_id is None:
            stranded = replace(stranded, client_command_id=client_command_id)
            self._stranded_turn = stranded
        if self._turn_finished_without_failure(turn_id):
            self._abandoned_commands.pop(client_command_id, None)
            return
        self._abandoned_commands.setdefault(
            client_command_id, f"the turn it started failed: {stranded.error.message}"
        )

    def _turn_finished_without_failure(self, turn_id: str) -> bool:
        latest = self._projector.projection.snapshot.latest_turn
        return (
            latest is not None
            and latest.id == turn_id
            and latest.status not in {"in_progress", "failed"}
        )

    async def _strand_turn(
        self, turn_id: str, error: Exception, client_command_id: str | None
    ) -> None:
        if self._closed:
            return
        # Do not record the debt again. A settle that ran once cleanup finished
        # may already have cleared it, and replacing it would resurrect a turn
        # whose failure is durable.
        stranded = self._stranded_turn
        if stranded is not None and stranded.turn_id == turn_id:
            self._remember_stranded_command(turn_id, client_command_id)
        elif not self.has_unsettled_failure:
            return
        settling = asyncio.create_task(
            self._settle_stranded_turn_logged(turn_id), name=f"fail-turn-{turn_id}"
        )
        try:
            await asyncio.shield(settling)
        except asyncio.CancelledError:
            # Stranded-turn settlement can wait on running actions and
            # subagents, so a second cancellation must still be able to end it.
            await settling
            raise

    async def _settle_stranded_turn_logged(self, turn_id: str) -> None:
        try:
            await self.settle_stranded_turn()
        except Exception:
            logger.warning(
                "Unified session could not record the failure of an abandoned turn",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "turn_id": turn_id,
                },
                exc_info=True,
            )

    def configure_process_runtime(
        self,
        manager: SessionProcessManager,
        config: LocalRuntimeAdapterConfig,
        process_gate: ProcessGate | None,
    ) -> None:
        self._process_manager = manager
        self._process_config = config
        self._process_gate = process_gate

    @property
    def runs_background_processes(self) -> bool:
        """Whether this Session runs background processes now: they are enabled
        in the Core configuration it runs, which a reconfigure such as `/reload`
        may change, and the adapter has somewhere to run them.
        """
        return (
            self._process_manager is not None
            and self._config.settings.tools.background_processes.mode == "enabled"
        )

    def image_limit(self, purpose: str) -> int | None:
        """The most images Core lets a request of ``purpose`` hold, in the Core
        configuration this Session runs now; ``None`` when it states none.
        """
        return request_image_limit(self._config.settings.context, purpose)

    @property
    def program_time_budget_ms(self) -> int:
        """The time budget of each program in the Core configuration this Session
        runs now, which a reconfigure may change.
        """
        return self._config.settings.tools.programmatic.max_elapsed_ms

    def configure_process_config(self, config: LocalRuntimeAdapterConfig) -> None:
        validate_process_config(config)
        if (
            self._process_manager is not None
            and config.command_environment
            != self._process_manager.backend.command_environment
        ):
            raise ValueError(
                "command environment cannot change while a Session is loaded"
            )
        self._process_config = config

    def configure_work_state_callback(self, callback: WorkStateCallback) -> None:
        self._work_state_callback = callback

    @property
    def model_wait_in_progress(self) -> bool:
        """Whether the Turn only waits: every Action Core holds is a running
        standalone ``wait``, which Core requires to be alone in its tool batch.

        A program ``sleep`` never counts: a message cannot end it without
        stopping the rest of its program.
        """
        waits = self._model_wait_action_ids
        return (
            bool(waits)
            and self._live_action_ids <= waits
            and self.pending_action_ids <= waits
        )

    @property
    def has_active_process_work(self) -> bool:
        manager = self._process_manager
        if manager is not None and manager.has_live_processes():
            return True
        if self._process_action_reservations or self._process_lifetime_reservations:
            return True
        if (
            self._pending_process_core_input is not None
            or self._pending_process_action_acks
        ):
            return True
        return any(
            not task.done() or (not task.cancelled() and task.exception() is not None)
            for task in self._terminal_tasks.values()
        )

    def submit_terminal_snapshot(self, snapshot: ProcessTerminalSnapshot) -> None:
        existing = self._terminal_tasks.get(snapshot.process_id)
        if existing is not None and not existing.done():
            return
        self._pending_terminal_snapshots[snapshot.process_id] = snapshot
        self._schedule_terminal_snapshot(snapshot)
        self._terminal_retry_wakeup.set()

    def _schedule_terminal_snapshot(self, snapshot: ProcessTerminalSnapshot) -> None:
        task = asyncio.create_task(
            self._commit_terminal_snapshot(snapshot),
            name=f"process-terminal-{snapshot.process_id[-8:]}",
        )
        self._terminal_tasks[snapshot.process_id] = task
        task.add_done_callback(self._terminal_task_done)

    async def wait_for_restored_actions(self) -> None:
        """Return once the restored Turn has moved on, or its restore has ended.

        A Turn that continues is released once it runs on new Actions; one
        that ended is released by whoever restored it, once the restore that
        follows recovery is complete.
        """
        await self._restored_actions_resolved.wait()

    def release_restored_actions(self) -> None:
        """Stop waiting on restored Actions: the restore is over or will not run."""
        self._restored_actions_resolved.set()

    async def recover(self) -> RustSessionTransition | None:
        """Reconcile the last durable pending transition, if any."""
        recovered = await self.prepare_recovery()
        if recovered is None:
            return None
        return await self.continue_recovery(recovered)

    async def prepare_recovery(self) -> RecoveredTurn | None:
        """Settle what a stopped process left open, and return the turn left to drive."""
        self._terminal_retry_wakeup.set()
        return await self._recover_session(time.perf_counter())

    async def _recover_session(self, started: float) -> RecoveredTurn | None:
        try:
            await self._close_restarted_approval_callbacks()
            await self._recover_processes_after_restart()
            async with self._lock:
                self._guard_open()
                await self._catch_up_projection()
                if self.inspection.pending_actions:
                    transition = self._replayed_transition
                    if transition is None:
                        raise RuntimeError(
                            "recoverable Core checkpoint has no replayed transition"
                        )
                    transition = await self._settle_kept_actions_without_request(
                        transition
                    )
                    return RecoveredTurn(
                        turn_id=self.inspection.active_turn_id,
                        transition=transition,
                        started_at=started,
                    )
                if (turn_id := self.inspection.active_turn_id) is not None:
                    # Nothing left to drive it on: end it, or every launch
                    # would list it again.
                    await self._apply(
                        RustInterruptEvent(
                            expected_turn_id=turn_id, reason=_UNDRIVABLE_LEFT_TURN
                        )
                    )
                    self._model_input_resync_required = True
                await self._settle_restored_idle_locked()
            await self._wait_for_terminal_updates()
        except Exception as exc:
            self._record_replay_failure(exc, started)
            raise
        record_session_operation(
            time.perf_counter() - started,
            operation="replay",
            outcome="success",
            source_backend="unified",
        )
        return None

    async def _mark_resumed_turn(self, turn_id: str) -> None:
        """Show where a restart cut the turn, and tell the model on its next
        request, not the resent one: that call goes out as it was cut. When
        the restart cut an agent model call that is sent again, the note
        follows that call's answer and the tools it ran, so it says those came
        after the restart. The checkpoint shows once per turn; the note goes
        out on every carry-on. Choosing the note reads the journalled actions,
        one store load per resume.

        Not when the turn's only pending action is a model wait (Core runs a
        wait alone) and a subagent the restart carries on is still running,
        whatever the wait's deadline: the note, being model input, would end
        the wait before the subagent's result. With no subagent running, the
        note ends the wait at once rather than at its deadline.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            update = self._projector.apply_resumed(
                turn_id, observed_at=time.time_ns() // 1_000_000
            )
            if update is not None:
                await self._record_projection_update(update)
            pending = self.inspection.pending_actions
            stored = await asyncio.to_thread(self._store.load)
            if (
                pending
                and all(_is_pending_model_wait(action) for action in pending)
                and running_child_turn_ids(stored.runtime_state.subagents)
            ):
                return
            note = _resumed_turn_note(pending, stored.runtime_state.actions)
            await self._apply(
                RustContextMessageEvent(content=[RustTextContentBlock(text=note)])
            )

    async def end_left_turn(
        self, reason: str, *, expected_turn_id: str | None = None
    ) -> None:
        """End, as interrupted, the turn a stopped process left running,
        without driving anything it left open: no model call is sent again, no
        tool runs, no callback is asked again. The callbacks it left pending are
        closed, and the session settles idle.

        With ``expected_turn_id``, a different active turn is left running.
        """
        self._terminal_retry_wakeup.set()
        await self._recover_processes_after_restart()
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            turn_id = self.inspection.active_turn_id
            if expected_turn_id is not None and turn_id != expected_turn_id:
                return
            if turn_id is not None:
                stored = await asyncio.to_thread(self._store.load)
                for callback in stored.runtime_state.callbacks:
                    if callback.state != "pending":
                        continue
                    await asyncio.to_thread(
                        self._store.resolve_callback,
                        callback.callback_id,
                        {"code": "callback_closed", "message": reason},
                        failed=True,
                    )
                await self._apply(
                    RustInterruptEvent(expected_turn_id=turn_id, reason=reason)
                )
                self._model_input_resync_required = True
            self._replayed_transition = None
            await self._settle_restored_idle_locked()
        await self._wait_for_terminal_updates()
        await self._reconcile_subagent_receipts()
        self.release_restored_actions()

    async def continue_recovery(
        self,
        recovered: RecoveredTurn,
        *,
        on_live_work: Callable[[], None] | None = None,
    ) -> RustSessionTransition:
        """Drive the turn ``prepare_recovery`` returned until it settles.

        ``on_live_work`` runs once the turn has work that can outlast the restore:
        anything but a replayed action that settles from its durable intent. A
        caller stops waiting there, before anything that may need a client.
        """
        if recovered.turn_id is not None:
            # Before driving anything: the drive is what may kill the process.
            await asyncio.to_thread(
                count_recovery_attempt, self._store.session_root, recovered.turn_id
            )
            self._drove_recovery = True
            await self._mark_resumed_turn(recovered.turn_id)
        try:
            terminal = await self._drive(
                recovered.transition, recovering=True, on_live_work=on_live_work
            )
            await self._wait_for_terminal_updates()
            async with self._lock:
                self._guard_open()
                # A recovery that lands blocked (an approval still outstanding, say)
                # keeps its pending actions, so the deferred configuration is adopted
                # by whichever drive next leaves the session idle instead.
                await self._settle_restored_idle_locked()
        except Exception as exc:
            self._record_replay_failure(exc, recovered.started_at)
            await self._settle_after_failed_recovery()
            raise
        record_session_operation(
            time.perf_counter() - recovered.started_at,
            operation="replay",
            outcome="success",
            source_backend="unified",
        )
        stored = await asyncio.to_thread(self._store.load)
        logger.info(
            "Unified session replay completed",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "recovery_journal_sequence": stored.runtime_state.snapshot_sequence,
            },
        )
        return terminal

    async def _settle_after_failed_recovery(self) -> None:
        """Settle what a recovery that failed its turn leaves idle, if it can.

        A recovery whose drive fails still ends its turn, so Core is idle and the
        reservations marked to be abandoned on restart, the answer to the turn
        start it ran, and the journal fold, are owed just as after a recovery
        that succeeded. This runs them when the
        failure of the turn is durable, and only logs if they fail in turn: the
        recovery's own error is the one its caller needs. When the turn is not
        durable yet, the abandon stays owed for the settle that lands the
        failure.
        """
        try:
            async with self._lock:
                if self._closed:
                    return
                stranded = self._stranded_turn
                if stranded is not None:
                    self._stranded_turn = replace(
                        stranded, abandons_restart_reservations=True
                    )
                    return
                if self.inspection.pending_actions:
                    return
                await self._abandon_reservations_marked_for_restart_locked()
                await self._answer_restored_turn_starts_locked()
                await self._settle_idle_locked()
        except Exception:
            logger.warning(
                "Unified session could not settle after a failed replay",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                },
                exc_info=True,
            )

    def _record_replay_failure(self, exc: Exception, started: float) -> None:
        add_recovery_failure(failure_code=type(exc).__name__, phase="replay")
        record_session_operation(
            time.perf_counter() - started,
            operation="replay",
            outcome="failure",
            source_backend="unified",
        )
        logger.warning(
            "Unified session replay failed",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "store_format": "mistral.vibe.unified-session-store/v1",
                "restore_phase": "replay",
                "failure_code": type(exc).__name__,
            },
            exc_info=exc,
        )

    async def _settle_kept_actions_without_request(
        self, transition: RustSessionTransition
    ) -> RustSessionTransition:
        """Resolve each Action Core holds that no record can rebuild.

        An Action whose intent was never recorded and whose request the
        recovered transition does not carry cannot be run as it was asked for.
        Core rebuilds a model call on a model-input resync. Any other Action
        never started, so it fails and the Turn goes on: the model sees the
        failure and can ask again. Without this, recovery could never drive the
        Turn, and every resume of the Session would fail. Runs under the lock.
        """
        stored = await asyncio.to_thread(self._store.load)
        recorded = {action.action_id for action in stored.runtime_state.actions}
        requested = {action.action_id for action in transition.actions}
        for pending in self.inspection.pending_actions:
            if pending.action_id in recorded or pending.action_id in requested:
                continue
            logger.warning(
                "Unified session recovery found an Action with no saved request",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "action_id": pending.action_id,
                    "action_type": pending.type,
                },
            )
            failure = _unstarted_action_failure(pending)
            if failure is None:
                await self._resynchronize_completion_action(pending.action_id)
                self._model_input_resync_required = False
            else:
                await self._apply(failure)
        return self._replayed_transition or transition

    async def adopt_restored_configuration(self) -> None:
        """Settle a Session that binds idle and never recovers.

        ``recover`` settles a Session with a turn to replay. A child bound idle or
        held has none, and would otherwise spend its whole life on the capability
        set its journal replayed and on a reservation no later caller flushes --
        so this runs even with nothing deferred, since the flush is what lets the
        store go quiescent again.
        """
        async with self._lock:
            self._guard_open()
            await self._settle_restored_idle_locked()

    async def drive_transition(
        self, transition: RustSessionTransition
    ) -> RustSessionTransition:
        """Drive an already-admitted command without delaying its caller."""
        terminal = await self._drive(transition, recovering=False)
        async with self._lock:
            self._guard_open()
            await self._settle_idle_locked()
        return terminal

    async def command(
        self,
        *,
        client_command_id: str,
        method: str,
        params: dict[str, JsonValue],
        command: RustEvent,
        response_factory: ResponseFactory,
        accepted_public_history_entries: Sequence[JsonObject] = (),
        abandon_on_restart: bool = False,
        on_admitted: Callable[[], None] | None = None,
    ) -> DurableCommandResult:
        """Admit ``command``, then drive it to its end.

        ``on_admitted`` runs once Core accepted the command and its projection
        was published, before any of its actions run.
        """
        self._terminal_retry_wakeup.set()
        transition: RustSessionTransition | None = None
        owned: asyncio.Future[DurableCommandResult] | None = None
        try:
            async with self._lock_after_settling_stranded_turn(client_command_id):
                self._guard_open()
                await self._catch_up_projection()
                reservation = await asyncio.to_thread(
                    self._store.reserve_command,
                    client_command_id,
                    method,
                    params,
                    abandon_on_restart=abandon_on_restart,
                )
                if reservation.completed:
                    return DurableCommandResult(
                        response=reservation.response,
                        transition=None,
                        replayed_receipt=True,
                    )
                in_flight = self._in_flight_commands.get(client_command_id)
                if in_flight is None:
                    # Admission publishes the turn before model execution starts, so an
                    # interrupt can cancel its caller while _apply is still returning.
                    owned = asyncio.get_running_loop().create_future()
                    self._in_flight_commands[client_command_id] = owned
                    transition = await self._admit_command_locked(
                        client_command_id, command, reservation
                    )
                    # Shutdown must not answer commands Core has not accepted.
                    self._unanswered_commands[client_command_id] = response_factory
                    await self._append_accepted_history_entries(
                        accepted_public_history_entries
                    )
            if on_admitted is not None:
                on_admitted()
            if in_flight is not None:
                completed = await asyncio.shield(in_flight)
                return DurableCommandResult(
                    response=completed.response, transition=None, replayed_receipt=True
                )
            assert transition is not None
            assert owned is not None
            terminal = await self._drive(
                transition,
                recovering=not reservation.newly_reserved,
                client_command_id=client_command_id,
            )
            async with self._lock:
                self._guard_open()
                response = response_factory(terminal)
                await self._answer_command_locked(client_command_id, response)
                await self._settle_idle_locked()
                result = DurableCommandResult(response=response, transition=terminal)
            owned.set_result(result)
            return result
        except BaseException as error:
            if owned is None:
                raise
            if isinstance(error, asyncio.CancelledError):
                owned.cancel()
                self._cancelled_commands.add(client_command_id)
            else:
                self._release_failed_command(client_command_id, owned, error)
            raise
        finally:
            if owned is not None:
                async with self._lock:
                    if self._in_flight_commands.get(client_command_id) is owned:
                        del self._in_flight_commands[client_command_id]

    async def _admit_command_locked(
        self,
        client_command_id: str,
        command: RustEvent,
        reservation: CommandReservation,
    ) -> RustSessionTransition:
        # A re-send takes over a receipt still owed its failure.
        self._unadmitted_commands.pop(client_command_id, None)
        last_input_id = self.inspection.last_input_id
        try:
            if reservation.newly_reserved:
                return await self._apply(command)
            return await self._resume_reserved_command(command)
        except Exception as error:
            if self.inspection.last_input_id == last_input_id:
                await self._fail_unadmitted_command_locked(client_command_id, error)
            raise

    def _release_failed_command(
        self,
        client_command_id: str,
        owned: asyncio.Future[DurableCommandResult],
        error: BaseException,
    ) -> None:
        # An append can fail after Core has already completed the Turn. Its
        # answer is then known and still owed, even after the caller leaves.
        pending = self._pending_terminal_projection
        turn = pending.projection.snapshot.latest_turn if pending is not None else None
        if turn is None or turn.status != "completed":
            self._unanswered_commands.pop(client_command_id, None)
        owned.set_exception(error)
        owned.exception()

    async def _fail_unadmitted_command_locked(
        self, client_command_id: str, error: Exception
    ) -> None:
        """Settle a reservation whose input Core refused or rolled back.

        Nothing else would: a keyed command is not abandoned on restart, and a
        restore only answers the starts Core took, so the reservation would hold
        the Session off quiescence for good. An interrupted admission is not
        settled, because Core may still take its input when the client re-sends it.
        """
        self._unadmitted_commands[client_command_id] = (
            f"Core never took the command's input: {type(error).__name__}"
        )
        await self._fail_unadmitted_commands_locked()

    async def _fail_unadmitted_commands_locked(self) -> None:
        """Write the failed receipts still owed, keeping each duty until its write lands.

        The write finishes despite cancellation as in ``_answer_command_locked``:
        a canceller that let go of the lock around a write still in flight would
        let ``close`` write the outcome a second time.
        """
        for client_command_id, reason in tuple(self._unadmitted_commands.items()):

            async def _fail_one(
                command_id: str = client_command_id, failure_reason: str = reason
            ) -> None:
                await asyncio.to_thread(
                    self._store.fail_command, command_id, failure_reason
                )
                self._unadmitted_commands.pop(command_id, None)

            try:
                await finish_despite_cancellation(
                    _fail_one(), name=f"receipt-{client_command_id}"
                )
            except Exception:
                logger.warning(
                    "Unified session could not settle a command Core never took",
                    exc_info=True,
                    extra={
                        "harness_backend": "unified",
                        "session_id": self._store.session_id,
                        "store_format": "mistral.vibe.unified-session-store/v1",
                        "client_command_id": client_command_id,
                    },
                )

    async def _append_accepted_history_entries(
        self, entries: Sequence[JsonObject]
    ) -> None:
        """Publish the accepted command's entries the projection does not hold yet."""
        if not entries:
            return
        existing_ids = entry_ids(self._projector.projection.snapshot.history.entries)
        missing = [
            entry
            for entry in entries
            if not isinstance(entry_id := entry.get("id"), str)
            or entry_id not in existing_ids
        ]
        if missing:
            now = time.time_ns() // 1_000_000
            await self._record_projection_update(
                self._projector.append_public_history_entries(missing, observed_at=now)
            )

    async def _answer_command_locked(
        self, client_command_id: str, response: JsonValue
    ) -> None:
        """Write a reservation's outcome down, and only then give up the duty to write it.

        Every answer goes through here so that a receipt is answered once, and
        the claim is what makes that true: it is dropped once the write is
        known to have landed, never before. Dropping it earlier would let a
        cancelled caller leave ``close`` with nothing to wait for while the
        worker was still writing, and ``close`` would retire the Core -- and
        skip the fold that puts the Session back at an exported boundary --
        around a write still in flight.

        The write finishes despite cancellation for the same reason
        ``_compact_store`` does: a worker thread does not stop when the task
        awaiting it is cancelled, so the honest thing for a canceller to do is
        wait for it.
        """

        async def _answer_one() -> None:
            await asyncio.to_thread(
                self._store.succeed_command, client_command_id, response
            )
            # A write that failed raises before reaching this line and leaves
            # the claim standing: the receipt is still unanswered, and the
            # Session still owes an answer.
            self._unanswered_commands.pop(client_command_id, None)

        await finish_despite_cancellation(
            _answer_one(), name=f"receipt-{client_command_id}"
        )

    async def _answer_abandoned_commands_locked(self) -> None:
        """Answer the receipts of commands whose turn ended without their caller.

        A command reserves its receipt before Core sees it and answers it once
        the turn it started is through. A Session is shut down by cancelling
        the tasks driving its commands, and Core reaches its terminal
        transition well before the task carrying it has finished writing that
        turn down -- so a shutdown routinely lands between the two and strands
        the reservation. An open reservation is the Session holding a command
        in flight: left open, the Session is never quiescent again, no
        checkpoint is exported, the journal never drains, and every later fork,
        rewind and compaction is refused for want of an export.

        Core holding no pending Actions is what makes the answer honest. It
        says the turn these commands started is over, so their outcome can only
        be the response they would have been answered with. A Session stopped
        while its turn was still running keeps its reservations instead, which
        is what lets a client re-send the command and have the turn picked up
        where it left off -- and a Session that never reached this code at all,
        because the process died, keeps them for the same reason, unless one is
        marked to be abandoned on restart (see
        ``_abandon_reservations_marked_for_restart_locked``).

        The fold runs whether or not there was an answer to write, because a
        caller cancelled after its own answer landed leaves the journal
        unfolded just the same, and a Session is read back from its exported
        boundary: the next reader may be a fork that never resumes it first.
        """
        if self.inspection.pending_actions:
            return
        await self._answer_finished_commands_locked()
        await self._compact_store()

    async def _answer_finished_commands_locked(self) -> None:
        terminal = self._replayed_transition
        for client_command_id, response_factory in tuple(
            self._unanswered_commands.items()
        ):
            response = response_factory(terminal) if terminal is not None else {}
            await self._answer_command_locked(client_command_id, response)
            logger.info(
                "Unified session answered a command receipt its caller left open",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "client_command_id": client_command_id,
                },
            )

    async def command_without_driving_actions(
        self,
        *,
        client_command_id: str,
        method: str,
        params: dict[str, JsonValue],
        command: RustEvent,
        response_factory: ResponseFactory,
        abandon_on_restart: bool = False,
    ) -> DurableCommandResult:
        """Apply ``command`` once under ``client_command_id``; drive none of its actions.

        A new steer whose Turn no longer runs raises ``HarnessStaleTurnError``
        and leaves its ID unreserved, so the caller can send the message as a
        new Turn under the same ID.
        """
        async with self._lock_after_settling_stranded_turn(client_command_id):
            self._guard_open()
            await self._catch_up_projection()
            # Checked here because only this lock keeps the Turn from ending before
            # Core takes the steer; releasing a refused reservation instead would
            # need a new journal record.
            if isinstance(command, RustUserMessageEvent) and command.mode == "steer":
                await self._refuse_new_steer_of_ended_turn(
                    client_command_id, command.turn_id
                )
            return await self._receipted_command_locked(
                client_command_id=client_command_id,
                method=method,
                params=params,
                command=command,
                response_factory=response_factory,
                abandon_on_restart=abandon_on_restart,
            )

    async def _receipted_command_locked(
        self,
        *,
        client_command_id: str,
        method: str,
        params: dict[str, JsonValue],
        command: RustEvent,
        response_factory: ResponseFactory,
        abandon_on_restart: bool,
    ) -> DurableCommandResult:
        """Apply ``command`` once per ``client_command_id``; a retry gets the receipt."""
        reservation = await asyncio.to_thread(
            self._store.reserve_command,
            client_command_id,
            method,
            params,
            abandon_on_restart=abandon_on_restart,
        )
        if reservation.completed:
            return DurableCommandResult(
                response=reservation.response, transition=None, replayed_receipt=True
            )
        transition = (
            await self._apply(command)
            if reservation.newly_reserved
            else await self._resume_reserved_command(command)
        )
        response = response_factory(transition)
        await asyncio.to_thread(
            self._store.succeed_command, client_command_id, response
        )
        return DurableCommandResult(response=response, transition=transition)

    async def _refuse_new_steer_of_ended_turn(
        self, client_command_id: str, turn_id: str
    ) -> None:
        """Raise when a steer seen for the first time names a Turn Core no longer runs.

        The caller holds ``self._lock``, so the Turn cannot end before Core
        takes the steer. Core would refuse it too, but only after its ID was
        reserved for a steer. A steer already reserved goes on to its receipt.
        """
        if await self._is_new_steer_of_ended_turn(client_command_id, turn_id):
            raise HarnessStaleTurnError(self.inspection.active_turn_id)

    async def _is_new_steer_of_ended_turn(
        self, client_command_id: str, turn_id: str
    ) -> bool:
        """Whether a steer seen for the first time names a Turn Core no longer runs.

        The caller holds ``self._lock``. A steer whose ID is already reserved is
        a retry: it goes on to its receipt even when its Turn has ended.
        """
        active_turn_id = self.inspection.active_turn_id
        if active_turn_id == turn_id:
            return False
        if await asyncio.to_thread(self._store.holds_command, client_command_id):
            return False
        logger.debug(
            "A new steer names a Turn that no longer runs",
            extra={
                "session_id": self._store.session_id,
                "turn_id": turn_id,
                "active_turn_id": active_turn_id,
            },
        )
        return True

    async def save_session_api_facts(self) -> None:
        """Journal Session API facts that no projection advance carries.

        Receipts and configuration writes change no public history, so they
        are saved in a projection record with an empty delta.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            facts = self._facts.unsaved_facts()
            if facts is None:
                return
            watermark = self._projector.projection.watermark
            await asyncio.to_thread(
                self._store.advance_projection_delta, watermark, (), facts
            )
            self._facts.mark_saved(facts)

    def effect_entry_id(self, action_id: str, turn_id: str) -> str:
        """The ID of the history entry a running tool Action reports under.

        Ask only while the Action runs: once its entry settles, the same IDs
        name the next run's entry.
        """
        return effect_entry_id(
            self._projector.projection.snapshot.history.entries, action_id, turn_id
        )

    async def append_public_history_entries(self, entries: list[JsonObject]) -> None:
        if not entries:
            return
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            known_ids = entry_ids(self._projector.projection.snapshot.history.entries)
            for entry in entries:
                if isinstance(entry, dict):
                    entry_id = entry.get("id")
                    if isinstance(entry_id, str):
                        if entry_id in known_ids:
                            raise HarnessHistoryEntryConflictError(entry_id)
                        known_ids.add(entry_id)
            now = time.time_ns() // 1_000_000
            await self._record_projection_update(
                self._projector.append_public_history_entries(entries, observed_at=now)
            )

    async def relocate_session(
        self,
        cwd: str,
        checkpoint: JsonObject,
        *,
        plugin_lock: PluginLockV1,
        hook_bindings: Sequence[RustHarnessHookBinding],
        model: str | None = None,
    ) -> SessionMetadataV1:
        """Persist a cwd change and its public checkpoint as one journal record.

        ``hook_bindings`` are the Session's own bindings, without the template's:
        a restore composes the template's bindings on top of the stored ones.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            stored = await asyncio.to_thread(self._store.load)
            if not stored.runtime_state.quiescent:
                raise RuntimeError("cannot relocate a non-quiescent session")

            observed_at = time.time_ns() // 1_000_000
            projector = SessionProjector(stored.projection_state, self._facts)
            if model is not None:
                projector.apply_model_change(model, observed_at=observed_at)
            update = projector.append_public_history_entries(
                [checkpoint], observed_at=observed_at
            )
            delta = compute_projection_delta(
                stored.projection_state.snapshot, update.journaled_snapshot
            )
            metadata = stored.runtime_state.session_metadata.relocated_to(
                cwd
            ).model_copy(update={"hook_bindings": list(hook_bindings)})
            record = await asyncio.to_thread(
                self._store.relocate_session,
                metadata,
                plugin_lock,
                update.projection.watermark,
                delta,
            )
            projection = update.projection.model_copy(
                update={"snapshot_sequence": record.sequence}
            )
            self._projector = SessionProjector(projection, self._facts)
            self._published = projection
            if self._event_sink is not None:
                try:
                    emitted = self._event_sink(update.event)
                    if isinstance(emitted, Awaitable):
                        await emitted
                except Exception:
                    logger.exception(
                        "Failed to publish committed session relocation event",
                        extra={"session_id": self._store.session_id},
                    )
            return metadata

    async def append_provisional_completion_content(
        self, delta: CompletionDelta
    ) -> None:
        """Project a provisional fragment of an in-flight completion.

        Best-effort publication from the completion executor: a projection
        failure must not fail the turn, so it surfaces to the caller (which
        treats the sink as advisory) rather than this method swallowing it.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            now = time.time_ns() // 1_000_000
            await self._record_projection_update(
                self._projector.append_provisional_completion_content(
                    delta, observed_at=now
                )
            )

    async def append_provisional_tool_output(self, delta: ToolOutputDelta) -> None:
        """Show output a running tool Action printed, until its result replaces it.

        Best effort, as ``append_provisional_completion_content``: a failure
        surfaces to the caller, which must not fail the tool call over it.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            update = self._projector.append_provisional_tool_output(delta)
            if update is not None:
                await self._record_projection_update(update)

    async def rename_session(
        self,
        title: str,
        *,
        observed_at: int | None = None,
        source: TitleSource = "manual",
    ) -> None:
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            when = (
                observed_at if observed_at is not None else time.time_ns() // 1_000_000
            )
            await self._record_projection_update(
                self._projector.rename_session(title, observed_at=when, source=source)
            )

    def register_callback(
        self, callback_id: str, kind: str, routing: dict[str, JsonValue]
    ) -> None:
        self._guard_open()
        self._store.register_callback(callback_id, kind, routing)
        logger.info(
            "Unified callback state changed",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "callback_id": callback_id,
                "callback_state": "pending",
            },
        )

    async def register_callback_durable(
        self, callback_id: str, kind: str, routing: dict[str, JsonValue]
    ) -> None:
        async with self._lock:
            owner = self._store.current_journal_reservation_owner
            await asyncio.to_thread(self.register_callback, callback_id, kind, routing)
            if owner is not None:
                self._process_callback_reservations[callback_id] = owner

    def pending_user_question(
        self, action: RustProvidedToolCallAction
    ) -> JsonObject | None:
        """The stored question ``action`` asked that no answer has settled yet.

        A Session that stopped before the user answered leaves it pending, so
        the recovered Turn asks it again under the same callback.
        """
        for callback in self.runtime_state.callbacks:
            routing = callback.routing
            detail = routing.get("detail")
            if (
                callback.kind == "user_input"
                and callback.state == "pending"
                and routing.get("turnId") == action.turn_id
                and isinstance(detail, dict)
                and detail.get("relatedEntryId") == action.call_id
            ):
                return cast(JsonObject, routing)
        return None

    def pending_approval(
        self, action: RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction
    ) -> JsonObject | None:
        """The stored approval ``action`` asked that no answer has settled yet.

        A Session that stopped before the user answered leaves it pending, so
        the recovered Turn asks it again under the same callback.
        """
        callback = _pending_approval_callback(
            self.runtime_state.callbacks, action.turn_id, action.call_id
        )
        return cast(JsonObject, callback.routing) if callback is not None else None

    def resolve_callback(
        self, callback_id: str, result: JsonValue, *, failed: bool = False
    ) -> bool:
        """Store a callback result; return whether the store recorded it."""
        self._guard_open()
        if self._store.resolve_callback(callback_id, result, failed=failed) is None:
            logger.warning(
                "Unified callback result dropped; the callback is not pending",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "callback_id": callback_id,
                },
            )
            return False
        logger.info(
            "Unified callback state changed",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "callback_id": callback_id,
                "callback_state": "failed" if failed else "resolved",
            },
        )
        return True

    async def resolve_callback_durable(
        self, callback_id: str, result: JsonValue, *, failed: bool = False
    ) -> bool:
        async with self._lock:
            owner = self._process_callback_reservations.get(callback_id)
            with self._store.use_journal_reservation(owner):
                recorded = await asyncio.to_thread(
                    self.resolve_callback, callback_id, result, failed=failed
                )
            self._process_callback_reservations.pop(callback_id, None)
            return recorded

    async def reconfigure_skills(self, skills: Sequence[RustSkillDefinition]) -> None:
        await self.reconfigure_capability_dimension(
            lambda live: (
                live
                if live.skills == list(skills)
                else live.model_copy(update={"skills": list(skills)}, deep=True)
            )
        )

    async def reconfigure_configuration(self, config: RustHarnessConfig) -> None:
        """Replace every live Core configuration dimension as one command."""
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._reconfigure_configuration_locked(config)

    async def _reconfigure_configuration_locked(
        self, config: RustHarnessConfig, *, compact: bool = True
    ) -> None:
        pending = await self._flush_pending_configuration_command(compact=compact)
        params = _configuration_reconfigure_params(
            config.model_copy(
                update={
                    "settings": keeping_creation_agent_tools(
                        self._config.settings, config.settings
                    )
                }
            )
        )
        self._post_recovery_capabilities = None
        self._deferred_capability_updates = []
        self._post_recovery_plugins = None
        self._post_recovery_settings = None
        self._post_recovery_system_instructions = None
        if pending is not None and pending.params == params:
            return
        await self._command_without_actions_locked(
            client_command_id=self._store.resolve_internal_command_id("configuration"),
            method=_CONFIGURATION_RECONFIGURE_METHOD,
            params=params,
            command=_configuration_reconfigure_command(params),
            response_factory=lambda _transition: {},
            compact=False,
        )
        await self._accept_configuration(params, compact=compact)

    async def reconfigure_plugins(
        self, plugins: Sequence[RustPluginContextDefinition]
    ) -> None:
        params = _plugin_reconfigure_params(plugins)
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            pending = await self._flush_pending_plugin_command()
            self._post_recovery_plugins = None
            if pending is not None and pending.params == params:
                return
            await self._command_without_actions_locked(
                client_command_id=self._store.resolve_internal_command_id("plugins"),
                method=_PLUGIN_RECONFIGURE_METHOD,
                params=params,
                command=_plugin_reconfigure_command(params),
                response_factory=lambda _transition: {},
                compact=False,
            )
            await self._accept_plugin_config(params)

    async def reconfigure_capability_dimension(
        self, update: Callable[[RustHarnessCapabilitySet], RustHarnessCapabilitySet]
    ) -> None:
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._flush_pending_capability_command()
            # A set the restore deferred replaces Core's at the settle: it
            # takes the change too, or the settle reverts it.
            if self._post_recovery_capabilities is not None:
                self._post_recovery_capabilities = update(
                    self._post_recovery_capabilities
                )
            live = self._config.capabilities
            merged = update(live)
            if merged == live:
                return
            await self._reconfigure_capabilities_locked(
                merged, _capability_revision(merged)
            )

    async def reconfigure_settings(self, settings: RustHarnessSettings) -> None:
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            pending = await self._flush_pending_settings_command()
            # A caller reconfiguring now outranks the set a restore deferred:
            # without this, a resume that stays mid-turn would reinstate the
            # restore-time settings over this one the next time Core goes idle.
            self._post_recovery_settings = None
            settings = keeping_creation_agent_tools(self._config.settings, settings)
            params = _settings_reconfigure_params(settings)
            if pending is not None and pending.params == params:
                return
            if settings == self._config.settings:
                return
            await self._command_without_actions_locked(
                client_command_id=self._store.resolve_internal_command_id("settings"),
                method=_SETTINGS_RECONFIGURE_METHOD,
                params=params,
                command=_settings_reconfigure_command(params),
                response_factory=lambda _transition: {},
                compact=False,
            )
            await self._accept_settings_config(params)

    async def reconfigure_instructions(self, instructions: str) -> None:
        """Replace the instructions Core builds its system prompt from; the
        next request carries the rebuilt prompt.
        """
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._flush_pending_configuration_command()
            pending = await self._flush_pending_instructions_command()
            self._post_recovery_system_instructions = None
            params: dict[str, JsonValue] = {"systemInstructions": instructions}
            if pending is not None and pending.params == params:
                return
            if instructions == self._config.system_instructions:
                return
            await self._command_without_actions_locked(
                client_command_id=self._store.resolve_internal_command_id(
                    "instructions"
                ),
                method=_INSTRUCTIONS_RECONFIGURE_METHOD,
                params=params,
                command=_instructions_reconfigure_command(params),
                response_factory=lambda _transition: {},
                compact=False,
            )
            await self._accept_system_instructions(params)

    async def check_settings_fit(self, settings: RustHarnessSettings) -> None:
        """Refuse settings for a model the current context cannot fit.

        Nothing is applied: Core answers on a throwaway copy of the live
        context, as a reconfigure to these settings would, so a caller can
        refuse a model pick before persisting it. Mid-turn, the answer is for
        the context so far; the reconfigure at the next idle point asks again.
        """
        async with self._lock:
            self._guard_open()
            candidate = self._config.model_copy(update={"settings": settings})
            try:
                await asyncio.to_thread(
                    _check_context_moves_to_model, self._core, self._config, candidate
                )
            except ValueError as refused:
                raise HarnessConfigurationRejectedError(str(refused)) from refused

    async def record_model_change(self, model: str) -> None:
        """Record a move to a different model. The Session decides it is one.

        Under the same lock as every other projection mutation: a concurrent
        update would otherwise race the watermark and drop the entry.
        """
        async with self._lock:
            self._guard_open()
            update = self._projector.apply_model_change(
                model, observed_at=time.time_ns() // 1_000_000
            )
            await self._record_projection_update(update)

    async def record_agent_change(
        self, agent: str, *, turn_id: str | None = None
    ) -> None:
        """Record a move to a different agent profile. The Session decides it is one."""
        async with self._lock:
            self._guard_open()
            update = self._projector.apply_agent_change(
                agent, observed_at=time.time_ns() // 1_000_000, turn_id=turn_id
            )
            await self._record_projection_update(update)

    async def compact_context(
        self,
        *,
        client_command_id: str,
        instructions: str,
        abandon_on_restart: bool = False,
    ) -> ContextCompactionResult:
        result = await self.command(
            client_command_id=client_command_id,
            method="app_server/session/compact",
            params={"instructions": instructions},
            command=RustCompactEvent(extra_instructions=instructions),
            response_factory=_context_compaction_response,
            abandon_on_restart=abandon_on_restart,
        )
        if not self._core_idle_with_input():
            # Nothing the compaction left behind may start a Turn.
            self._idle_start_wanted = False
        return _parse_context_compaction_response(result.response)

    async def fold_idle_journal(self) -> StoredSession:
        """Fold what an idle Session journalled since its last turn ended.

        Inputs that arrive between turns, such as a background process's
        terminal notification, are journalled with no turn end left to fold
        them, so the stored export would lag the Session until the next turn.
        A Session with Runtime work still pending keeps its journal. Returns
        the store as it stood when the fold finished.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            await self._compact_store()
            return await asyncio.to_thread(self._store.load)

    async def replace_quiescent_context(
        self,
        *,
        checkpoint: dict[str, JsonValue],
        projection: PublicSessionState,
        carry: Callable[[dict[str, JsonValue]], list[JsonValue]] | None = None,
    ) -> None:
        """Start a new timeline from ``checkpoint`` under a fresh, recorded task ID.

        Core namespaces completion and compaction Action IDs by task ID, so a
        Core rebuilt under the previous one could reissue the Action IDs of the
        entries the replacement history keeps.

        Raises ``ContextReplacementRefusedError`` when Runtime work is pending.
        Input Core holds for its next Turn goes with the replaced context.
        Without ``carry`` the replacement is refused the same way when that
        input would start a Turn. With it, ``carry`` picks from the replaced
        checkpoint the notifications Core keeps: they are saved as pending
        input of the new generation, ahead of what it already holds, for the
        new Core to restore, and ``projection`` gains the public entry of
        each child result among them that it lacks. Both run under the lock
        the replacement holds, so input that arrives while the caller
        prepared the replacement is never silently dropped, is saved with the
        replacement in one write, and input that arrives after it waits
        behind it.
        """
        async with self._lock:
            self._guard_open()
            await self._catch_up_projection()
            # Projection-only writes between turns, such as a rename, are
            # journalled with nothing left to fold them, so a quiescent Session
            # folds them here instead of refusing the replacement.
            await self._compact_store()
            stored = await self._loaded_store()
            if not stored.runtime_state.quiescent or stored.journal:
                raise ContextReplacementRefusedError()
            if carry is None and self._core_waits_with_input():
                raise ContextReplacementRefusedError()
            if carry is not None:
                carried = carry(stored.checkpoint)
                checkpoint = _with_pending_notifications(checkpoint, carried)
                projection = _with_carried_results(
                    projection, carried, observed_at=time.time_ns() // 1_000_000
                )
            task_id = f"{self._store.session_id}:context:{secrets.token_hex(16)}"
            sequence = stored.runtime_state.snapshot_sequence
            watermark = stored.projection_state.watermark + 1
            # Positions for the entries the replacement adds, such as a rewind
            # marker, are saved with this generation.
            self._facts.observe(projection)
            facts = self._facts.all_facts()
            projection_state = stored.projection_state.model_copy(
                update={
                    "snapshot_sequence": sequence,
                    "watermark": watermark,
                    "snapshot": projection,
                }
                | ({"session_api": facts} if facts is not None else {})
            )
            self._store.write_generation(
                checkpoint=checkpoint,
                runtime_state=_runtime_state_for_replaced_context(
                    stored.runtime_state
                ).model_copy(
                    update={
                        "idle_starts": self._idle_starts,
                        "core_capabilities": self._config.capabilities,
                        "core_settings": self._config.settings,
                        "core_plugins": list(self._config.plugins),
                        "core_system_instructions": self._config.system_instructions,
                        "core_task_id": task_id,
                    }
                ),
                projection_state=projection_state,
                core_action_ids=self.pending_action_ids,
                unprojected_action_ids=self._unprojected_approvals.action_ids,
            )
            self._facts.mark_saved(facts)
            # The replaced ledgers took the quietly stopped processes with them,
            # and the new context holds none of the old one's pending input.
            self._processes_stopped_quietly.clear()
            self._rewind_stops_awaiting_model.clear()
            # On the loop, as the write above: an await here could leave the
            # store on the new context and this Runtime on the old Core.
            refreshed = self._store.load()
            self._config = refreshed.replayed_config(self._config)
            replacement = _rebuilt_core(refreshed.restore_core(self._config), 0)
            self._replace_core(replacement)
            self._projector = SessionProjector(refreshed.projection_state, self._facts)
            self._published = self._projector.projection
            self._replayed_transition = None
            self._replayed_core_inputs = ()
            self._model_input_resync_required = False
            if self._event_sink is not None:
                emitted = self._event_sink(
                    state_updated_event(
                        projection,
                        session_id=self._store.session_id,
                        event_id=watermark,
                    )
                )
                if isinstance(emitted, Awaitable):
                    await emitted

    async def reconfigure_capabilities(
        self, capabilities: RustHarnessCapabilitySet, *, revision: str | None = None
    ) -> None:
        revision = revision or _capability_revision(capabilities)
        params = _capability_reconfigure_params(capabilities, revision)
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            pending = await self._flush_pending_capability_command()
            self._post_recovery_capabilities = None
            self._deferred_capability_updates = []
            if pending is not None and pending.params == params:
                return
            await self._reconfigure_capabilities_locked(capabilities, revision)

    async def _flush_pending_capability_command(
        self, *, compact: bool = True
    ) -> PendingInternalCommand | None:
        return await self._flush_pending_internal_command(
            namespace="capabilities",
            method=_CAPABILITY_RECONFIGURE_METHOD,
            command=_capability_reconfigure_command,
            accept=self._accept_capability_config,
            compact=compact,
        )

    async def _flush_pending_configuration_command(
        self, *, compact: bool = True
    ) -> PendingInternalCommand | None:
        return await self._flush_pending_internal_command(
            namespace="configuration",
            method=_CONFIGURATION_RECONFIGURE_METHOD,
            command=_configuration_reconfigure_command,
            accept=self._accept_configuration,
            compact=compact,
        )

    async def _flush_pending_settings_command(
        self, *, compact: bool = True
    ) -> PendingInternalCommand | None:
        return await self._flush_pending_internal_command(
            namespace="settings",
            method=_SETTINGS_RECONFIGURE_METHOD,
            command=_settings_reconfigure_command,
            accept=self._accept_settings_config,
            compact=compact,
        )

    async def _flush_pending_plugin_command(
        self, *, compact: bool = True
    ) -> PendingInternalCommand | None:
        return await self._flush_pending_internal_command(
            namespace="plugins",
            method=_PLUGIN_RECONFIGURE_METHOD,
            command=_plugin_reconfigure_command,
            accept=self._accept_plugin_config,
            compact=compact,
        )

    async def _flush_pending_instructions_command(
        self, *, compact: bool = True
    ) -> PendingInternalCommand | None:
        return await self._flush_pending_internal_command(
            namespace="instructions",
            method=_INSTRUCTIONS_RECONFIGURE_METHOD,
            command=_instructions_reconfigure_command,
            accept=self._accept_system_instructions,
            compact=compact,
        )

    async def _flush_pending_internal_command(
        self,
        *,
        namespace: str,
        method: str,
        command: Callable[[dict[str, JsonValue]], RustEvent],
        accept: _AcceptConfiguration,
        compact: bool = True,
    ) -> PendingInternalCommand | None:
        """Finish the namespace's interrupted operation, or abandon what cannot be.

        Only one shape is abandoned: a reservation an earlier build folded into
        a snapshot without the parameters to resume it. Left reserved it holds
        the store off quiescence forever, and raised over it fails every restore
        of the session, so those stores are healed on open and counted. Anything
        else reaching this point is a state that should not exist, and is raised
        over rather than papered across.
        """
        await self._abandon_orphaned_internal_commands(namespace)
        pending = self._store.pending_internal_command(namespace)
        if pending is None:
            return None
        if pending.method != method:
            raise HarnessInvalidSessionStoreError(
                self._store.session_id,
                f"pending {namespace} command has an unexpected method",
            )
        await self._command_without_actions_locked(
            client_command_id=pending.client_command_id,
            method=pending.method,
            params=pending.params,
            command=command(pending.params),
            response_factory=lambda _transition: {},
            compact=False,
        )
        await accept(pending.params, compact=compact)
        return pending

    async def _abandon_orphaned_internal_commands(self, namespace: str) -> None:
        """Settle reservations left unresumable by the build that wrote them.

        Counted, not just logged: the population this heals is closed, so the
        measure of whether it stays closed is that this stops firing.
        """
        for orphan in self._store.orphaned_internal_commands(namespace):
            await asyncio.to_thread(
                self._store.fail_command, orphan.client_command_id, orphan.reason
            )
            add_recovery_failure(
                failure_code="OrphanedInternalReservation", phase="replay"
            )
            logger.warning(
                "Unified session abandoned an unresumable internal command",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "client_command_id": orphan.client_command_id,
                    "abandon_reason": orphan.reason,
                },
            )

    async def _abandon_reservations_marked_for_restart_locked(self) -> None:
        """Settle what a stopped process left reserved and marked to abandon on restart.

        A reservation is marked because nothing will ever re-send it, so kept it
        would hold the Session off quiescence for good. Only reservations this
        Runtime is not itself driving count, and only once Core is idle, which is
        what makes settling one without its caller honest.
        """
        if self.inspection.pending_actions:
            return
        driving = (
            self._in_flight_commands.keys()
            | self._unanswered_commands.keys()
            | self._unadmitted_commands.keys()
            | self._cancelled_commands
        )
        for orphan in await asyncio.to_thread(
            self._store.reservations_to_abandon_on_restart
        ):
            if orphan.client_command_id in driving:
                continue
            await asyncio.to_thread(
                self._store.fail_command, orphan.client_command_id, orphan.reason
            )
            add_recovery_failure(failure_code="StrandedReservation", phase="replay")
            logger.warning(
                "Unified session abandoned a reservation nothing will re-send",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "client_command_id": orphan.client_command_id,
                    "abandon_reason": orphan.reason,
                },
            )

    async def _answer_restored_turn_starts_locked(self) -> None:
        """Answer the turn starts a stopped process left reserved after Core took them.

        A keyed turn start stays reserved across a restart so its sender can
        re-send it, but a sender that already had its reply never does, and the
        reservation would hold the Session off quiescence for good. Core idle
        with the start's user message taken means the turn it started is over,
        so its outcome can only be what a re-send would be answered with, and a
        re-send now replays it. A start Core never took stays reserved for its
        sender to re-send.
        """
        response_factory = self._turn_start_response
        inspection = self.inspection
        if (
            response_factory is None
            or inspection.active_turn_id is not None
            or inspection.pending_actions
        ):
            return
        driving = (
            self._in_flight_commands.keys()
            | self._unanswered_commands.keys()
            | self._cancelled_commands
        )
        terminal = self._replayed_transition
        for client_command_id in await asyncio.to_thread(
            self._store.reserved_turn_starts_core_took
        ):
            if client_command_id in driving:
                continue
            response = response_factory(terminal) if terminal is not None else {}
            await self._answer_command_locked(client_command_id, response)
            logger.info(
                "Unified session answered a turn start its sender will not re-send",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "client_command_id": client_command_id,
                },
            )

    async def _settle_restored_idle_locked(self) -> None:
        """Settle what a stopped process left open, then fold the journal.

        Every path that leaves a restored Session idle runs this, so a Session
        reopened through any of them can go quiescent again.
        """
        # An idle child may adopt the restored configuration without calling
        # recover(). Its journal still needs projecting before the idle fold.
        if self._replayed_core_inputs:
            await self._catch_up_projection()
        await self._abandon_reservations_marked_for_restart_locked()
        await self._answer_restored_turn_starts_locked()
        await self._fail_actions_core_no_longer_holds_locked()
        await self._settle_idle_locked()

    async def _fail_actions_core_no_longer_holds_locked(self) -> None:
        """Close the Action intents a stopped process left without a result.

        Core redelivers only the Actions it still holds, so once it is idle an
        intent still open in the ledger has nothing left to answer it, and it
        holds the Session off quiescence for good.
        """
        if self.inspection.pending_actions:
            return
        stored = await asyncio.to_thread(self._store.load)
        for durable in stored.runtime_state.actions:
            if durable.state not in {"pending", "running"}:
                continue
            # A process result whose write is being retried is already on its way.
            if durable.action_id in self._pending_process_action_results:
                continue
            await asyncio.to_thread(
                self._store.record_action_result,
                durable.action_id,
                _STRANDED_ACTION_RESULT,
                failed=True,
            )
            add_recovery_failure(failure_code="StrandedAction", phase="replay")
            logger.warning(
                "Unified session failed an Action Core no longer holds",
                extra={
                    "harness_backend": "unified",
                    "session_id": self._store.session_id,
                    "store_format": "mistral.vibe.unified-session-store/v1",
                    "action_id": durable.action_id,
                    "action_kind": durable.kind,
                },
            )

    async def _reconfigure_capabilities_locked(
        self,
        capabilities: RustHarnessCapabilitySet,
        revision: str,
        *,
        compact: bool = True,
    ) -> None:
        params = _capability_reconfigure_params(capabilities, revision)
        await self._command_without_actions_locked(
            client_command_id=self._store.resolve_internal_command_id("capabilities"),
            method=_CAPABILITY_RECONFIGURE_METHOD,
            params=params,
            command=_capability_reconfigure_command(params),
            response_factory=lambda _transition: {},
            compact=False,
        )
        await self._accept_capability_config(params, compact=compact)

    async def guard_plugin_rewrite(self) -> PluginLockV1:
        """Reject a re-pin this session cannot accept, and report the lock in force.

        The conditions ``rewrite_plugins`` enforces when it applies, offered
        ahead of time: preparing a new set swaps the caller's live plugins, so
        a request refused only at apply time would already have replaced what
        it was refused from replacing. The lock returned is the one a caller
        re-binds should the apply half fail anyway.
        """
        async with self._lock:
            self._guard_open()
            self._reject_running_core()
            stored = await asyncio.to_thread(self._load_quiescent)
            return stored.runtime_state.plugin_lock

    async def rewrite_plugins(
        self,
        *,
        plugin_lock: PluginLockV1,
        config: RustHarnessConfig,
        subagents: ResolvedSubagentConfiguration | None = None,
    ) -> None:
        """Replace the pinned set of an idle session: lock and Core together.

        One generation carries both, so a reader can never see a Core built
        against plugins the lock does not name. Nothing durable is written
        until the replacement Core exists, which is what leaves a failed re-pin
        with the previous lock recorded. The Core keeps the task ID it runs
        under; ``config``'s is not used.
        """
        async with self._lock:
            self._guard_open()
            self._reject_running_core()
            await asyncio.to_thread(self._rewrite_plugins_sync, plugin_lock, config)
        # After the durable write: the new Core advertises agent types filtered
        # against this table, so a controller holding the previous one would refuse
        # to spawn a type the model can now see.
        controller = self._subagent_controller
        if controller is not None and subagents is not None:
            await controller.rebind_agent_types(
                subagents.bindings,
                subagents.policy_ceiling,
                rejected_agent_types=subagents.rejected_agent_types,
            )

    async def interrupt(
        self, *, expected_turn_id: str, reason: str | None = None
    ) -> RustSessionTransition:
        # A stranded turn is failed rather than interrupted: settling it leaves
        # Core idle with the turn as its last, which Core takes this interrupt
        # for as a late one and answers without effect.
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._catch_up_projection()
            pending_completion = any(
                isinstance(action, RustPendingCompletionAction)
                for action in self.inspection.pending_actions
            )
            if pending_completion:
                # Set before _apply: if the Core input lands and only the
                # projection append fails, live recovery reuses this Runtime
                # and must still resync the dropped completion's message cache.
                self._model_input_resync_required = True
            transition = await self._apply(
                RustInterruptEvent(expected_turn_id=expected_turn_id, reason=reason)
            )
            await self._close_cancelled_command_receipts()
            if not self.inspection.pending_actions:
                await self._compact_store()
        await self._reconcile_subagent_receipts()
        return transition

    async def _close_cancelled_command_receipts(self) -> None:
        """Answer the reservations of the commands an interrupt cancelled.

        A command reserves its receipt before it starts and resolves it once it
        is through, so the task an interrupt cancels leaves its reservation
        open. Nothing closes it afterwards: the caller is gone, and a client
        that re-sent the same command would only be told the work it asked to
        stop was already done -- which it is, by the interrupt. An open
        reservation, though, is the Session holding a command in flight, so it
        is never quiescent again: no checkpoint is exported, the journal never
        drains, and every later rewind, fork and compaction is refused for want
        of an export. The interrupt is the last word on those commands, so it
        is the interrupt that writes the outcome down.

        Only commands this Runtime cancelled are closed. A reservation left
        behind by a process that stopped, by contrast, is one a client may
        still re-send to have the turn picked up where it left off -- unless it
        is marked to be abandoned on restart, and recovery settles it instead.

        The outcome recorded is the empty response every command driven this
        way answers with -- starting a turn is the only one there is.
        """
        if not self._cancelled_commands:
            return
        # Keep the claim across a failed read or receipt write. A command
        # Core never took is still owed its failure, not an answer.
        cancelled = self._cancelled_commands.copy()
        stored = await asyncio.to_thread(self._store.load)
        for receipt in stored.runtime_state.command_receipts:
            if (
                receipt.state == "reserved"
                and receipt.client_command_id in cancelled
                and receipt.client_command_id not in self._unadmitted_commands
            ):
                await self._answer_command_locked(receipt.client_command_id, {})
        self._cancelled_commands.difference_update(cancelled)

    async def close(self) -> None:
        self._closing_starts = True
        controller = self._subagent_controller
        self._subagent_controller = None
        try:
            if controller is not None:
                await controller.close()
        finally:
            await self._close_after_subagents()

    async def _close_after_subagents(self) -> None:
        manager = self._process_manager
        if manager is not None:
            self._processes_stopped_by_shutdown = frozenset(
                process.process_id
                for process in self.runtime_state.processes
                if manager.has_live_process(process.process_id)
            )
            config = self._process_config
            turn = self._projector.projection.snapshot.latest_turn
            if (
                config
                and config.release_processes_on_completion is not None
                and config.release_processes_on_completion(self.session_id)
                and _turn_succeeded(turn)
            ):
                await manager.shutdown(release=True)
            else:
                await manager.shutdown()
        try:
            await self._wait_for_terminal_updates()
        except Exception:
            self._ensure_terminal_retry(immediate=True)
        self._terminal_retry_wakeup.set()
        if self._terminal_retry_task is not None:
            await asyncio.shield(self._terminal_retry_task)
        projection_retry = self._terminal_projection_retry_task
        if projection_retry is not None and not projection_retry.done():
            projection_retry.cancel()
            with suppress(asyncio.CancelledError):
                await projection_retry
        async with self._lock:
            if self._closed:
                return
            await self._fail_unadmitted_commands_locked()
            try:
                await self._answer_abandoned_commands_locked()
            except (FileNotFoundError, HarnessInvalidSessionStoreError) as exc:
                # Something outside the Runtime damaged the store: do not write back.
                logger.warning(
                    "Unified session closed without settling its journal: store damaged",
                    exc_info=True,
                    extra={
                        "harness_backend": "unified",
                        "session_id": self._store.session_id,
                        "store_format": "mistral.vibe.unified-session-store/v1",
                        "error_type": type(exc).__name__,
                    },
                )
            self._completion_models.clear()
            self._pending_tool_models.clear()
            self._active_tool_models.clear()
            self._closed = True
            self._core.close()
            if self._drove_recovery:
                # This process survived the recovery it ran.
                await asyncio.to_thread(
                    reset_recovery_attempts, self._store.session_root
                )
            # Wake whoever waits on Core input: nothing commits once closed.
            self._signal_core_input_committed()

    async def _resume_reserved_command(
        self, command: RustEvent
    ) -> RustSessionTransition:
        if self._replayed_transition is not None:
            return self._replayed_transition
        return await self._apply(command)

    async def _core_holds_input(
        self, client_command_id: str, command: RustEvent
    ) -> bool:
        """Whether the journal shows Core consumed the input this reservation made.

        A reconfigure is answered rather than applied only on this evidence, and
        the evidence has to belong to the reservation: an equal command applied
        earlier proves nothing, because a later configuration may have replaced
        it since. So the search runs over the inputs recorded after the
        reservation was made, and where that is depends on whether the fold has
        been past it. A reservation still in the journal names its own starting
        point. One the fold carried into the snapshot predates every record the
        journal now holds, which makes the whole journal its 'after'.

        The replayed transition is not evidence either: a reservation outlives
        whatever is applied after it, so answering from it settles the receipt
        with a transition that is not the command's, and the Runtime ends up
        configured for a capability set Core never received.
        """
        stored = await asyncio.to_thread(self._store.load)

        def reserved_here(record: JournalRecordV1) -> bool:
            return (
                isinstance(record, CommandReservedRecordV1)
                and record.payload.client_command_id == client_command_id
            )

        after_reservation = not any(reserved_here(record) for record in stored.journal)
        for record in stored.journal:
            if reserved_here(record):
                after_reservation = True
                continue
            if not after_reservation:
                continue
            if (
                isinstance(record, CoreInputRecordV1)
                and record.payload.input.command == command
            ):
                return True
        return False

    async def _command_without_actions_locked(
        self,
        *,
        client_command_id: str,
        method: str,
        params: dict[str, JsonValue],
        command: RustEvent,
        response_factory: ResponseFactory,
        compact: bool = True,
    ) -> DurableCommandResult:
        self._guard_open()
        await self._catch_up_projection()
        reservation = await asyncio.to_thread(
            self._store.reserve_command, client_command_id, method, params
        )
        if reservation.completed:
            return DurableCommandResult(
                response=reservation.response, transition=None, replayed_receipt=True
            )
        transition: RustSessionTransition | None = None
        if reservation.newly_reserved or not await self._core_holds_input(
            client_command_id, command
        ):
            try:
                transition = await self._apply(command)
            except _CoreRejectedInputError as rejected:
                # Settled here, as the refusal is final: a reservation left
                # pending is flushed again after every later turn, failing each
                # one or applying the refused change once Core would take it.
                await asyncio.to_thread(
                    self._store.fail_command, client_command_id, str(rejected)
                )
                # Only configuration takes this path, and the Session keeps
                # running the one it had: the caller drops the refused one.
                raise HarnessConfigurationRejectedError(rejected.reason) from rejected
            if transition.actions:
                raise RuntimeError("Core capability reconfiguration emitted actions")
        response = response_factory(transition) if transition is not None else {}
        await asyncio.to_thread(
            self._store.succeed_command, client_command_id, response
        )
        if compact and not self.inspection.pending_actions:
            await self._compact_store()
        return DurableCommandResult(response=response, transition=transition)

    async def _accept_capability_config(
        self, params: dict[str, JsonValue], *, compact: bool = True
    ) -> None:
        capabilities = RustHarnessCapabilitySet.model_validate(
            params.get("capabilities")
        )
        self._config = self._config.model_copy(
            update={"capabilities": capabilities}, deep=True
        )
        if compact and not self.inspection.pending_actions:
            await self._compact_store()

    async def _settle_idle_locked(self) -> None:
        """Adopt the configuration a restore deferred, then fold the journal."""
        await self._fail_unadmitted_commands_locked()
        if self.inspection.pending_actions:
            return
        # One fold for every part of the configuration that changed, also when a
        # later part is refused after earlier ones were applied.
        try:
            await self._restore_current_configuration_locked()
        except HarnessConfigurationRejectedError:
            await self._compact_store()
            raise
        await self._compact_store()

    async def _restore_current_configuration_locked(self) -> None:
        # Finishing the reserved command is what lets the store go quiescent again:
        # a reservation an interrupted reconfigure left behind holds compaction off
        # until some later caller flushes it, and for a session that reconfigures
        # nothing else that caller never comes. Both namespaces are flushed for the
        # same reason: a settings reservation holds the store open just as a
        # capability one does, and nothing else on a restore path answers it.
        # Flushing may itself install the deferred set, which
        # ``_take_deferred_capabilities`` then reports as done.
        await self._flush_pending_configuration_command(compact=False)
        await self._flush_pending_settings_command(compact=False)
        await self._flush_pending_capability_command(compact=False)
        await self._flush_pending_plugin_command(compact=False)
        await self._flush_pending_instructions_command(compact=False)
        capabilities = self._take_deferred_capabilities()
        if capabilities is not None:
            await self._reconfigure_capabilities_locked(
                capabilities, _capability_revision(capabilities), compact=False
            )
        await self._restore_current_settings_locked()
        await self._restore_current_plugins_locked()
        await self._restore_current_system_instructions_locked()

    async def _restore_current_settings_locked(self) -> None:
        """Adopt the settings a restore deferred to replay under the journalled set.

        Replay runs the Core under the settings its journal was written with, so
        the restored Core is still configured for the process that crashed. Core
        refuses a reconfigure mid-turn, which is why this waits for idle, exactly
        as the capability set does.
        """
        settings = self._post_recovery_settings
        self._post_recovery_settings = None
        if settings is None or settings == self._config.settings:
            return
        await self._flush_pending_settings_command(compact=False)
        params = _settings_reconfigure_params(settings)
        await self._command_without_actions_locked(
            client_command_id=self._store.resolve_internal_command_id("settings"),
            method=_SETTINGS_RECONFIGURE_METHOD,
            params=params,
            command=_settings_reconfigure_command(params),
            response_factory=lambda _transition: {},
            compact=False,
        )
        await self._accept_settings_config(params, compact=False)

    def defer_capability_update(
        self, update: Callable[[RustHarnessCapabilitySet], RustHarnessCapabilitySet]
    ) -> None:
        """Fold ``update`` into the capability set the restored Session adopts
        once it settles idle, so both reach Core, and the store, at once. It
        runs at the settle, on the set the restore deferred, else on Core's.
        """
        self._deferred_capability_updates.append(update)

    def _take_deferred_capabilities(self) -> RustHarnessCapabilitySet | None:
        """Claim the live capability set ``restore`` deferred, if Core still lacks it."""
        capabilities = self._post_recovery_capabilities
        updates = self._deferred_capability_updates
        self._post_recovery_capabilities = None
        self._deferred_capability_updates = []
        if updates:
            capabilities = capabilities or self._config.capabilities
            for update in updates:
                capabilities = update(capabilities)
        if capabilities is None or capabilities == self._config.capabilities:
            return None
        return capabilities

    async def _accept_settings_config(
        self, params: dict[str, JsonValue], *, compact: bool = True
    ) -> None:
        settings = parse_stored_settings(params.get("settings"))
        previous = self._config.settings
        self._config = self._config.model_copy(update={"settings": settings}, deep=True)
        await self._clear_stale_context_measurement(previous, settings)
        if compact and not self.inspection.pending_actions:
            await self._compact_store()

    async def _accept_configuration(
        self, params: dict[str, JsonValue], *, compact: bool = True
    ) -> None:
        previous = self._config.settings
        self._config = self._config.model_copy(
            update={
                "settings": parse_stored_settings(params.get("settings")),
                "capabilities": RustHarnessCapabilitySet.model_validate(
                    params.get("capabilities")
                ),
                "plugins": _PLUGIN_CONTEXTS_ADAPTER.validate_python(
                    params.get("plugins")
                ),
                "system_instructions": _STRING_ADAPTER.validate_python(
                    params.get("systemInstructions")
                ),
            },
            deep=True,
        )
        await self._clear_stale_context_measurement(previous, self._config.settings)
        if compact and not self.inspection.pending_actions:
            await self._compact_store()

    async def _clear_stale_context_measurement(
        self, previous: RustHarnessSettings, current: RustHarnessSettings
    ) -> None:
        """Drop the public context reading when Core dropped its own.

        Core forgets the last reported context size when the model facts, the
        compaction model's window or the image delivery change, since it
        measured requests the new settings no longer make; the public reading
        follows it.
        """
        if not _context_measurement_changed(previous.context, current.context):
            return
        update = self._projector.clear_context_measurement(
            observed_at=time.time_ns() // 1_000_000
        )
        if update is not None:
            await self._record_projection_update(update)

    async def _restore_current_plugins_locked(self) -> None:
        plugins = self._post_recovery_plugins
        self._post_recovery_plugins = None
        if plugins is None or plugins == self._config.plugins:
            return
        await self._flush_pending_plugin_command(compact=False)
        params = _plugin_reconfigure_params(plugins)
        await self._command_without_actions_locked(
            client_command_id=self._store.resolve_internal_command_id("plugins"),
            method=_PLUGIN_RECONFIGURE_METHOD,
            params=params,
            command=_plugin_reconfigure_command(params),
            response_factory=lambda _transition: {},
            compact=False,
        )
        await self._accept_plugin_config(params, compact=False)

    async def _restore_current_system_instructions_locked(self) -> None:
        instructions = self._post_recovery_system_instructions
        self._post_recovery_system_instructions = None
        if instructions is None or instructions == self._config.system_instructions:
            return
        await self._reconfigure_configuration_locked(
            self._config.model_copy(update={"system_instructions": instructions}),
            compact=False,
        )

    async def _accept_system_instructions(
        self, params: dict[str, JsonValue], *, compact: bool = True
    ) -> None:
        self._config = self._config.model_copy(
            update={
                "system_instructions": _STRING_ADAPTER.validate_python(
                    params.get("systemInstructions")
                )
            }
        )
        if compact and not self.inspection.pending_actions:
            await self._compact_store()

    async def _accept_plugin_config(
        self, params: dict[str, JsonValue], *, compact: bool = True
    ) -> None:
        plugins = _PLUGIN_CONTEXTS_ADAPTER.validate_python(params.get("plugins"))
        self._config = self._config.model_copy(
            update={"plugins": list(plugins)}, deep=True
        )
        if compact and not self.inspection.pending_actions:
            await self._compact_store()

    async def _drive(  # noqa: PLR0914 - one loop owns the in-flight Actions
        self,
        transition: RustSessionTransition,
        *,
        recovering: bool,
        client_command_id: str | None = None,
        on_live_work: Callable[[], None] | None = None,
    ) -> RustSessionTransition:
        current = transition
        turn_id = self.inspection.active_turn_id
        in_flight: dict[str, tuple[RustAction, asyncio.Task[RustEvent]]] = {}
        finished: asyncio.Queue[str] = asyncio.Queue()
        replayed_ids: set[str] = set()
        restored = _RestoredActions(
            self._restored_actions_resolved if recovering else None
        )
        await self._reconcile_subagent_receipts()
        try:
            while True:
                recovering_transition = recovering
                current = await self._apply_completion_budget(current)
                replayed_ids |= await self._start_transition_actions(
                    current, in_flight, finished, recovering=recovering
                )
                if on_live_work is not None and not set(in_flight) <= replayed_ids:
                    on_live_work()
                    on_live_work = None
                restored.started(in_flight, recovering=recovering)
                recovering = False
                if not in_flight:
                    if recovering_transition and self.pending_action_ids:
                        raise RuntimeError(
                            "Core retained pending actions without durable Runtime work"
                        )
                    return current

                action_id = await finished.get()
                scheduled = in_flight.get(action_id)
                if scheduled is None:
                    continue
                action, task = scheduled
                event = await task
                async with self._lock:
                    self._guard_open()
                    pending_ids = {
                        pending.action_id for pending in self.inspection.pending_actions
                    }
                    if action.action_id not in pending_ids:
                        del in_flight[action_id]
                        continue
                    current = await self._apply_process_action_event_locked(
                        action, event, in_flight
                    )
                    pending_ids = {
                        pending.action_id for pending in self.inspection.pending_actions
                    }
                await self._acknowledge_process_result_applied(action, event)
                await self._reconcile_subagent_receipts()
                if self._action_applied_sink is not None:
                    emitted = self._action_applied_sink(action, event)
                    if isinstance(emitted, Awaitable):
                        await emitted
                del in_flight[action_id]
                abandoned = [
                    in_flight.pop(pending_id)[1]
                    for pending_id in tuple(in_flight)
                    if pending_id not in pending_ids
                ]
                await _cancel_tasks(abandoned)
                if abandoned:
                    # Their receipts were left alone while they ran.
                    await self._reconcile_subagent_receipts()
        except BaseException as error:
            await self._clean_up_failed_drive(
                in_flight, error, turn_id, client_command_id
            )
            raise

    async def _clean_up_failed_drive(
        self,
        in_flight: dict[str, tuple[RustAction, asyncio.Task[RustEvent]]],
        error: BaseException,
        turn_id: str | None,
        client_command_id: str | None,
    ) -> None:
        # A first cancellation during cleanup is shielded so action tasks finish
        # recording their results and do not leave an open intent that blocks
        # future folds; a second cancellation during cleanup can still end the
        # wait on admitted subprocess tasks.
        if isinstance(error, Exception) and turn_id is not None:
            self._note_stranded_turn(turn_id, error, client_command_id)
        settlement = asyncio.ensure_future(
            self._settle_actions_after_drive_failure(in_flight)
        )
        self._action_cleanup = settlement
        try:
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                # Action cleanup can wait on admitted subprocess tasks, so a
                # second cancellation must still be able to end it. The drive's
                # own error is re-raised by its caller; swallowing this
                # cancellation lets that error survive after cleanup and
                # stranding have both finished.
                await settlement
        finally:
            if self._action_cleanup is settlement:
                self._action_cleanup = None
            if isinstance(error, Exception) and turn_id is not None:
                try:
                    await self._strand_turn(turn_id, error, client_command_id)
                except asyncio.CancelledError:
                    # Stranding waits out its settle, then re-raises. Swallowing
                    # that cancellation leaves the drive's own error in place,
                    # so a failed recovery can still mark what a later settle
                    # abandons.
                    pass

    async def _apply_completion_budget(
        self, transition: RustSessionTransition
    ) -> RustSessionTransition:
        """Admit each completion once, before its provider call starts.

        A completion with a stored result is not admitted again: recovery
        redelivers that result without provider work. One left without a result
        is sent again, so it is admitted like a new one.
        """
        config = self._process_config
        if config is None or config.completion_budget is None:
            return transition
        current = transition
        while True:
            candidates = [
                candidate
                for candidate in current.actions
                if isinstance(candidate, RustLLMCallAction)
            ]
            if not candidates:
                return current
            stored = await asyncio.to_thread(self._store.load)
            durable_ids = {
                item.action_id
                for item in stored.runtime_state.actions
                if not _sent_again_on_recovery(item)
            }
            action = next(
                (
                    candidate
                    for candidate in candidates
                    if candidate.action_id not in durable_ids
                ),
                None,
            )
            if action is None:
                return current
            reason = await config.completion_budget.admission_reason(
                request_route(action, config).pricing
            )
            if reason is None:
                return current
            async with self._lock:
                self._guard_open()
                current = await self._apply_completion_budget_stop_locked(
                    action, reason
                )

    async def _apply_completion_budget_stop_locked(
        self, action: RustLLMCallAction, reason: BudgetStopReason
    ) -> RustSessionTransition:
        """End a completion the shared invocation budget no longer admits.

        The caller holds ``self._lock``. A spent limit interrupts the turn; a
        model without pricing under a price limit fails it.
        """
        error = RustProtocolError(
            code=reason, message=reason.replace("_", " ").capitalize(), retryable=False
        )
        turn_id = self.inspection.active_turn_id
        if turn_id is None:
            return await self._apply(
                RustCompletionFailedEvent(action_id=action.action_id, error=error)
            )
        # As in ``interrupt``: Core dropped a completion whose model-input update
        # never reached this Runtime's message cache, so the next one refreshes it.
        self._model_input_resync_required = True
        if reason == "pricing_unavailable":
            return await self._apply(
                RustFailTurnEvent(
                    expected_turn_id=turn_id, action_id=action.action_id, error=error
                )
            )
        return await self._apply(
            RustInterruptEvent(expected_turn_id=turn_id, reason=reason)
        )

    async def _start_transition_actions(
        self,
        transition: RustSessionTransition,
        in_flight: dict[str, tuple[RustAction, asyncio.Task[RustEvent]]],
        finished: asyncio.Queue[str],
        *,
        recovering: bool,
    ) -> set[str]:
        """Start the transition's actions and return the replayed ones that settle at once.

        Each has a durable intent and is not a process or child action, which
        reconciles by waiting on that work, nor a model ``wait``, which waits
        on, nor a model call left without a result, which is sent again.
        """
        settling_at_once: set[str] = set()
        async with self._lock:
            self._guard_open()
            stored = await self._loaded_store()
            pending_ids = {
                pending.action_id for pending in self.inspection.pending_actions
            }
            durable_actions = {
                action.action_id: action for action in stored.runtime_state.actions
            }
            candidates = [(action, recovering) for action in transition.actions]
            if recovering and isinstance(transition.next, RustActionsNextAction):
                scheduled_ids = {action.action_id for action, _ in candidates}
                for directive in transition.next.directives:
                    if not isinstance(directive, RustKeepActionDirective):
                        continue
                    if (
                        directive.action_id in in_flight
                        or directive.action_id in scheduled_ids
                    ):
                        continue
                    durable = durable_actions.get(directive.action_id)
                    if durable is None:
                        raise RuntimeError(
                            f"Core retained action {directive.action_id!r} without durable intent"
                        )
                    candidates.append((action_from_recovery_state(durable), True))

            for action, action_recovering in candidates:
                if action.action_id not in pending_ids or action.action_id in in_flight:
                    continue
                task = asyncio.create_task(
                    self._resolve_action(action, recovering=action_recovering),
                    name=f"harness-action:{action.action_id}",
                )
                task.add_done_callback(
                    lambda _task, completed_id=action.action_id: finished.put_nowait(
                        completed_id
                    )
                )
                task.add_done_callback(
                    lambda _task, completed_id=action.action_id: (
                        self._live_action_ids.discard(completed_id)
                    )
                )
                self._live_action_ids.add(action.action_id)
                in_flight[action.action_id] = (action, task)
                if (
                    action_recovering
                    and (durable := durable_actions.get(action.action_id)) is not None
                    and _action_kind(action) not in {"process", "child"}
                    and not _is_model_wait(action)
                    and not _asked_again_on_recovery(
                        durable,
                        stored.runtime_state,
                        provided_tool=self._asked_again_provided_tool,
                    )
                ):
                    settling_at_once.add(action.action_id)
        return settling_at_once

    async def _reconcile_subagent_receipts(self) -> None:
        controller = self._subagent_controller
        if controller is None:
            return
        await controller.reconcile_actions(self.pending_action_ids)

    async def _apply_process_action_event_locked(
        self,
        action: RustAction,
        event: RustEvent,
        in_flight: dict[str, tuple[RustAction, asyncio.Task[RustEvent]]] | None = None,
    ) -> RustSessionTransition:
        owner = (
            action.action_id
            if action.action_id in self._process_action_reservations
            else None
        )
        with self._store.use_journal_reservation(owner):
            try:
                return await self._apply(event)
            except BaseException:
                if (
                    self._handoff_pending_process_action_ack(action, event)
                    and in_flight is not None
                ):
                    in_flight.pop(action.action_id, None)
                raise

    def _handoff_pending_process_action_ack(
        self, action: RustAction, event: RustEvent
    ) -> bool:
        """Hand a consumed process action's acknowledgment to its pending retry.

        When a caller is cancelled after Core took a process action's result
        but before its journal write landed, the retry loop still needs the
        action's journal reservation until the write succeeds, and then owns
        releasing it and resolving any start barrier. Recording the handoff
        synchronously requires no store I/O, so it works even while the store
        is down.
        """
        pending_core = self._pending_process_core_input
        if (
            pending_core is None
            or pending_core.reservation_owner != action.action_id
            or pending_core.completed.done()
        ):
            return False
        self._pending_process_core_input = replace(
            pending_core, acknowledge_action=(action, event)
        )
        return True

    async def _settle_actions_after_drive_failure(
        self, tasks: dict[str, tuple[RustAction, asyncio.Task[RustEvent]]]
    ) -> None:
        if not tasks:
            return
        admitted: list[tuple[RustAction, asyncio.Task[RustEvent]]] = []
        async with self._lock:
            stored = await asyncio.to_thread(self._store.load)
            durable_actions = {
                item.action_id: item for item in stored.runtime_state.actions
            }
            for action_id, pair in tasks.items():
                durable = durable_actions.get(action_id)
                if durable is not None and durable.process_request_sha256 is not None:
                    admitted.append(pair)
                elif (
                    action_id in self._process_action_reservations
                    and pair[1].done()
                    and not pair[1].cancelled()
                    and pair[1].exception() is None
                ):
                    admitted.append(pair)
                else:
                    pair[1].cancel()
        cancelled = [
            task
            for _, task in tasks.values()
            if all(task is not item[1] for item in admitted)
        ]
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)
        for action, task in admitted:
            await self._settle_admitted_action(action, task)

    async def _settle_admitted_action(
        self, action: RustAction, task: asyncio.Task[RustEvent]
    ) -> None:
        try:
            event = await asyncio.shield(task)
        except Exception:
            logger.warning("background_process.operation_failed")
            return
        needs_apply = False
        handed_off = False
        async with self._lock:
            if self._closed:
                # Core is already retired, so we cannot inspect or apply to it,
                # but handoff and acknowledgment need no Core and must still
                # release reservations and resolve any process.start barrier.
                handed_off = self._handoff_pending_process_action_ack(action, event)
            else:
                try:
                    pending_ids = {
                        item.action_id for item in self.inspection.pending_actions
                    }
                    if action.action_id not in pending_ids:
                        handed_off = self._handoff_pending_process_action_ack(
                            action, event
                        )
                    else:
                        needs_apply = True
                        await self._apply_process_action_event_locked(action, event)
                except Exception:
                    logger.warning("background_process.operation_failed")
                    if (
                        action.action_id in self._process_action_reservations
                        and (
                            self._closed
                            or action.action_id not in self.pending_action_ids
                        )
                        and not self._handoff_pending_process_action_ack(action, event)
                    ):
                        self._park_process_action_ack(action, event)
                    return
        if handed_off:
            return
        try:
            await self._acknowledge_process_result_applied(action, event)
        except Exception:
            logger.warning("background_process.operation_failed")
            self._park_process_action_ack(action, event)
            return
        if needs_apply and self._action_applied_sink is not None:
            try:
                emitted = self._action_applied_sink(action, event)
                if isinstance(emitted, Awaitable):
                    await emitted
            except Exception:
                logger.warning("background_process.operation_failed")

    def _park_process_action_ack(self, action: RustAction, event: RustEvent) -> None:
        if not isinstance(action, RustRuntimeBuiltinToolCallAction):
            return
        if self._closed:
            # A closed runtime will never run another terminal retry or submit
            # another notification; drop in-memory reservations and resolve the
            # start barrier directly instead of spawning a post-close task.
            reservation = self._process_action_reservations.pop(action.action_id, None)
            if reservation is not None:
                _temporary, _permanent, process_identifier = reservation
                self._store.release_journal_capacity(action.action_id)
                if process_identifier is not None:
                    self._process_lifetime_reservations.pop(process_identifier, None)
                    self._store.release_journal_capacity(process_identifier)
            self._pending_process_action_acks.pop(action.action_id, None)
            if action.call.name == "process.start":
                identifier = process_id(
                    self._store.session_id, action.action_id, action.call_id
                )
                barrier = self._process_start_barriers.get(identifier)
                if barrier is not None and not barrier.done():
                    barrier.set_result(
                        "accepted"
                        if isinstance(event, RustToolSucceededEvent)
                        else "failed"
                    )
            self._notify_work_state_changed()
            return
        self._pending_process_action_acks[action.action_id] = (action, event)
        self._ensure_terminal_retry(immediate=False)

    async def _resolve_action(  # noqa: PLR0912, PLR0914, PLR0915 - one branch per action kind
        self, action: RustAction, *, recovering: bool
    ) -> RustEvent:
        capacity_failure: RustEvent | None = None
        if (
            isinstance(action, RustLLMCallAction)
            and self._llm_call_observer is not None
        ):
            self._llm_call_observer(action)
        async with self._lock:  # noqa: PLR1702 - resolution runs under one lock scope
            self._guard_open()
            stored = await asyncio.to_thread(self._store.load)
            durable = next(
                (
                    candidate
                    for candidate in stored.runtime_state.actions
                    if candidate.action_id == action.action_id
                ),
                None,
            )
            tool_action = (
                action
                if isinstance(
                    action,
                    RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
                )
                else None
            )
            compaction_action = (
                action
                if isinstance(action, RustLLMCallAction)
                and action.purpose == "compaction"
                else None
            )
            if durable is not None and durable.state in {"succeeded", "failed"}:
                if durable.result_pruned:
                    # Only an entry from a generation that pruned bodies can get
                    # here, and its result was only dropped once Core had released
                    # the Action, which Core then never redelivers. Say so plainly
                    # rather than validating None if that ever proves wrong.
                    raise RuntimeError(
                        f"Action {durable.action_id} was redelivered after its result was pruned"
                    )
                if tool_action is not None:
                    await self._ensure_action_started(tool_action)
                    if durable.approval is not None:
                        self._unprojected_approvals.remember(
                            tool_action.turn_id, tool_action.action_id, durable.approval
                        )
                elif compaction_action is not None:
                    await self._ensure_action_started(compaction_action)
                # Redelivery performs no provider work in this invocation, so it must
                # return before result recording can charge the fresh completion budget.
                return _EVENT_ADAPTER.validate_python(stored_reply(durable.result))
            if (
                recovering
                and durable is not None
                and _sent_again_on_recovery(durable)
                and isinstance(action, RustLLMCallAction)
            ):
                # This process's model-input cache is empty: Core rebuilds the
                # whole request.
                action = await self._resynchronize_completion_action(action.action_id)
                self._model_input_resync_required = False
                compaction_action = action if action.purpose == "compaction" else None
            if (
                durable is None
                and isinstance(action, RustLLMCallAction)
                and self._model_input_resync_required
            ):
                action = await self._resynchronize_completion_action(action.action_id)
                self._model_input_resync_required = False
                compaction_action = action if action.purpose == "compaction" else None
            if durable is None:
                # Journaled without a program's parent call: this Runtime never
                # reads it, and a build whose Core predates the field can then
                # still load the request and match it on replay.
                request = cast(
                    JsonValue,
                    action.model_dump(
                        mode="json",
                        by_alias=True,
                        exclude_none=True,
                        exclude={"parent_call_id"},
                    ),
                )
                if isinstance(
                    action, RustRuntimeBuiltinToolCallAction
                ) and action.call.name.startswith("process."):
                    config = self._process_config
                    if config is not None and self._process_manager is not None:
                        try:
                            validate_process_action(
                                action, session_id=self._store.session_id, config=config
                            )
                        except ProcessActionError:
                            pass
                        else:
                            denied = (
                                config.tool_modes.get(action.call.name, "allow")
                                == "deny"
                            )
                            if not denied:
                                try:
                                    await self._reserve_process_action_storage(
                                        action, stored
                                    )
                                except HarnessStoreCapacityError:
                                    capacity_failure = _process_persistence_failure(
                                        action, self._store.session_id
                                    )
                owner = (
                    action.action_id
                    if action.action_id in self._process_action_reservations
                    else None
                )
                with self._store.use_journal_reservation(owner):
                    await asyncio.to_thread(
                        self._store.record_action_intent,
                        action_id=action.action_id,
                        kind=_action_kind(action),
                        request=request,
                        recovery_mode=_recovery_mode(action),
                        lease_id=action.action_id,
                    )
                    if tool_action is not None:
                        await self._ensure_action_started(tool_action)
                    elif compaction_action is not None:
                        await self._ensure_action_started(compaction_action)
                durable = next(
                    candidate
                    for candidate in (
                        await asyncio.to_thread(self._store.load)
                    ).runtime_state.actions
                    if candidate.action_id == action.action_id
                )
                recovering = False
                if capacity_failure is not None:
                    value = cast(
                        JsonValue,
                        capacity_failure.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        ),
                    )
                    await asyncio.to_thread(
                        self._store.record_action_result,
                        action.action_id,
                        value,
                        failed=True,
                    )
            elif tool_action is not None:
                await self._ensure_action_started(tool_action)
        if capacity_failure is not None:
            return capacity_failure
        reconcile_started = time.perf_counter() if recovering else None
        tool_started_at_ns = self._genai_spans.tool_start(action)
        # Priced when the call starts, so a model switch while it runs does not
        # change what its result is charged at.
        budget_pricing = (
            request_route(action, self._process_config).pricing
            if isinstance(action, RustLLMCallAction)
            and self._process_config is not None
            else None
        )
        try:
            controller = self._subagent_controller
            if (
                isinstance(action, RustRuntimeBuiltinToolCallAction)
                and action.call.name in DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES
            ):
                event = deprecated_tool_failure(action)
            elif (
                controller is not None
                and isinstance(action, RustRuntimeBuiltinToolCallAction)
                and controller.handles(action, recovering=recovering)
            ):
                event = await controller.execute_core_action(
                    action, recovering=recovering
                )
            elif _is_model_wait(action):
                event = await self._execute_model_wait(action)
            elif isinstance(
                action, RustRuntimeBuiltinToolCallAction
            ) and action.call.name.startswith("process."):
                with self._store.use_journal_reservation(action.action_id):
                    event = await self._resolve_process_action(
                        durable, action, recovering=recovering
                    )
            elif recovering:
                event = await self._recover(durable, action)
                await self._settle_unasked_approval(action)
            elif (
                isinstance(action, RustRuntimeBuiltinToolCallAction)
                and action.call.name == "self.sleep"
            ):
                event = await execute_self_tool(
                    action,
                    max_sleep_ms=self._config.settings.tools.programmatic.max_sleep_ms,
                )
            else:
                event = await self._execute_held_action(action)
        except asyncio.CancelledError:
            approval = self._approval_records_of(action.action_id)
            # A close leaves what recovery carries on open, as a crash does.
            if self.closing and (
                self._asked_again_after_restart(action)
                or durable.recovery_mode in _CARRIED_ON_BY_RECOVERY
            ):
                raise
            event = _failed_action_event(action, "Action cancelled")
            self._genai_spans.tool_end(
                action,
                tool_started_at_ns,
                None,
                approval.decision if approval is not None else None,
            )
            await self._record_action_result(
                action,
                durable,
                event,
                reconcile_started=reconcile_started,
                failed=True,
                budget_pricing=None,
                approval=approval,
            )
            raise
        except Exception as exc:
            event = _failed_action_event(action, exc)
        approval = self._approval_records_of(action.action_id)
        if not isinstance(event, RustToolSucceededEvent | RustToolFailedEvent):
            approval = None
        failed = isinstance(
            event,
            RustCompletionFailedEvent
            | RustFailTurnEvent
            | RustHookFailedEvent
            | RustToolFailedEvent
            | RustFilesystemFailedEvent,
        )
        try:
            await self._record_action_result(
                action,
                durable,
                event,
                reconcile_started=reconcile_started,
                failed=failed,
                budget_pricing=budget_pricing,
                approval=approval,
            )
        except Exception:
            if action.action_id not in self._process_action_reservations:
                raise
            await self._retry_process_action_result(
                action, durable, event, failed=failed, approval=approval
            )
        self._genai_spans.tool_end(
            action,
            tool_started_at_ns,
            event,
            approval.decision if approval is not None else None,
        )
        return event

    def _current_bash_timeout(self) -> RustBashTimeoutSettings | None:
        """The bash timeouts this Session runs now: those it adopts once idle after a
        restore, else its config's.
        """
        settings = self._post_recovery_settings or self._config.settings
        return settings.tools.bash_timeout

    async def _record_action_result(
        self,
        action: RustAction,
        durable: RuntimeActionV1,
        event: RustEvent,
        *,
        reconcile_started: float | None,
        failed: bool,
        budget_pricing: CompletionPricing | None,
        approval: ApprovalRecordV1 | None = None,
    ) -> None:
        """Persist ``event`` as ``action``'s result, with how its gate approved it.

        A successful completion this invocation ran is charged to the completion
        budget at ``budget_pricing``, its route's price when the call started.
        A path that records only failures passes ``None``.
        """
        if reconcile_started is not None:
            record_effect_reconciliation(
                time.perf_counter() - reconcile_started,
                kind=durable.kind,
                outcome="failure" if failed else "success",
            )
        value = cast(
            JsonValue, event.model_dump(mode="json", by_alias=True, exclude_none=True)
        )
        async with self._lock:
            self._guard_open()
            owner = (
                action.action_id
                if action.action_id in self._process_action_reservations
                else None
            )
            with self._store.use_journal_reservation(owner):
                await asyncio.to_thread(
                    self._store.record_action_result,
                    action.action_id,
                    value,
                    failed=failed,
                    approval=approval,
                )
            # A process result write can be retried after the Turn has ended.
            # The ledger still needs its result, but no commit can consume its approval.
            if (
                approval is not None
                and isinstance(
                    action,
                    RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
                )
                and action.turn_id == self.inspection.active_turn_id
            ):
                self._unprojected_approvals.remember(
                    action.turn_id, action.action_id, approval
                )
            if (
                isinstance(event, RustCompletionSucceededEvent)
                and self._process_config is not None
                and self._process_config.completion_budget is not None
            ):
                await self._process_config.completion_budget.record(
                    event.result.usage, budget_pricing
                )
            completed = next(
                item
                for item in (
                    await asyncio.to_thread(self._store.load)
                ).runtime_state.actions
                if item.action_id == action.action_id
            )
        if (
            self._process_manager is not None
            and completed.process_request_sha256 is not None
        ):
            self._process_manager.acknowledge(
                action.action_id, completed.process_request_sha256
            )

    async def _resolve_process_action(  # noqa: PLR0911, PLR0912 - one return per process action, one branch per policy check
        self,
        durable: RuntimeActionV1,
        action: RustRuntimeBuiltinToolCallAction,
        *,
        recovering: bool,
    ) -> RustEvent:
        config = self._process_config
        manager = self._process_manager
        if config is None or manager is None:
            return process_failed(
                action,
                process_error(
                    "tool_denied",
                    "Tool execution denied by approval policy",
                    {"tool": action.call.name},
                ),
            )
        try:
            request = validate_process_action(
                action, session_id=self._store.session_id, config=config
            )
        except ProcessActionError as error:
            return process_failed(action, error.error)
        if config.process_authority == "disabled":
            return process_failed(
                action,
                process_error(
                    "tool_denied",
                    "Tool execution denied by approval policy",
                    {"tool": action.call.name},
                ),
            )
        # A start still waiting on its approval did nothing yet: it asks again.
        if recovering and not (
            durable.process_request_sha256 is None
            and self.pending_approval(action) is not None
        ):
            recovered = await self._recover_process_action(durable, action, request)
            if recovered is not None:
                return recovered
        if self._process_gate is not None:
            # The adapter gate owns policy here: mode, resolver, approval callback.
            if durable.prepared_process_start is None:
                denial = await self._process_gate(action)
                if recovering:
                    await self._settle_unasked_approval(action)
                if denial is not None:
                    return denial
        else:
            # A standalone runtime has no adapter, so the configured mode is the
            # whole policy and only an explicit allow may run.
            mode = config.tool_modes.get(action.call.name, "allow")
            if mode == "ask" and config.bypass_approval:
                mode = "allow"
            if recovering:
                await self._settle_unasked_approval(action)
            if mode != "allow":
                return process_failed(
                    action,
                    process_error(
                        "tool_denied" if mode == "deny" else "approval_required",
                        "Tool execution denied by approval policy"
                        if mode == "deny"
                        else "Approval callbacks are not implemented yet",
                        {"tool": action.call.name},
                    ),
                )
        try:
            if isinstance(request, ValidatedProcessStart):
                return await self._start_process(
                    durable, action, request, config, manager
                )
            if isinstance(request, ValidatedProcessOutput):
                return await self._read_process_output(action, request, manager)
            if isinstance(request, ValidatedProcessWrite):
                return await self._write_process(durable, action, request, manager)
            if isinstance(request, ValidatedProcessList):
                return await self._list_processes(action)
            return await self._stop_process(durable, action, request, manager)
        except ProcessActionError as error:
            return process_failed(action, error.error)
        except ProcessManagerError as error:
            return process_failed(action, manager_error(error))

    async def _start_process(
        self,
        durable: RuntimeActionV1,
        action: RustRuntimeBuiltinToolCallAction,
        request: ValidatedProcessStart,
        config: LocalRuntimeAdapterConfig,
        manager: SessionProcessManager,
    ) -> RustEvent:
        prepared = durable.prepared_process_start
        if prepared is None:
            created_at = _timestamp()
            prepared = PreparedProcessStartV1(
                process_id=request.process_id,
                start_action_id=action.action_id,
                start_call_id=action.call_id,
                manager_instance_id=manager.manager_instance_id,
                command=request.command,
                cwd=str(request.cwd),
                command_environment=cast(
                    Literal["unix", "git_bash", "powershell"],
                    config.command_environment,
                ),
                created_at=created_at,
                description=request.description,
            )
        # Off the event loop: base_env may read $VIBE_HOME/.env, and a hung
        # mount there must stall only this start, not every connection.
        start_request = await asyncio.to_thread(
            resolve_process_start,
            request,
            config=config,
            backend=manager.backend,
            configured_shell=config.shell,
            created_at=prepared.created_at,
        )
        self._start_barrier(request.process_id)
        digest = process_request_sha256(request)
        durable = await self._dispatch_process_operation(
            durable,
            action,
            process_id=request.process_id,
            digest=digest,
            prepared=prepared,
            manager=manager,
        )
        try:
            started = await manager.start(action.action_id, digest, start_request)
        except ProcessManagerError as error:
            if error.details.get("stage") == "post_spawn":
                snapshot = manager.terminal_snapshot(request.process_id)
                if snapshot is not None:
                    await self._record_started_process(
                        prepared,
                        snapshot,
                        start_outcome="failed",
                        failure_stage="post_spawn",
                    )
            raise
        receipt: JsonObject = {"processId": request.process_id, "status": "running"}
        if (
            config.release_processes_on_completion is not None
            and started.pid is not None
        ):
            receipt["pid"] = started.pid
        running = ManagedProcessV1(
            process_id=prepared.process_id,
            start_action_id=prepared.start_action_id,
            start_call_id=prepared.start_call_id,
            manager_instance_id=prepared.manager_instance_id,
            command=prepared.command,
            cwd=prepared.cwd,
            command_environment=prepared.command_environment,
            pty_backend=started.pty_backend,
            start_outcome="accepted",
            start_failure_stage=None,
            status="running",
            exit_code=None,
            created_at=prepared.created_at,
            started_at=started.started_at,
            finished_at=None,
            description=prepared.description,
        )
        try:
            existing = await self._find_process(request.process_id)
            if existing is None:
                async with self._lock:
                    self._guard_open()
                    with self._store.use_journal_reservation(request.process_id):
                        await asyncio.to_thread(
                            self._store.record_process_state, running
                        )
        except Exception:
            if await self._find_process(request.process_id) == running:
                return process_succeeded(action, receipt)
            snapshot = await manager.rollback_start(request.process_id)
            await self._record_started_process(
                prepared, snapshot, start_outcome="failed", failure_stage="persistence"
            )
            raise ProcessActionError(
                process_error(
                    "process_start_failed",
                    "Background process could not be started",
                    {"processId": request.process_id, "stage": "persistence"},
                )
            ) from None
        return process_succeeded(action, receipt)

    async def _write_process(
        self,
        durable: RuntimeActionV1,
        action: RustRuntimeBuiltinToolCallAction,
        request: ValidatedProcessWrite,
        manager: SessionProcessManager,
    ) -> RustEvent:
        process = await self._require_process(request.process_id)
        if process.status != "running":
            raise ProcessActionError(_process_not_running(process))
        digest = process_request_sha256(request)
        await self._dispatch_process_operation(
            durable,
            action,
            process_id=request.process_id,
            digest=digest,
            prepared=None,
            manager=manager,
        )
        result = await manager.write(
            action.action_id, digest, request.process_id, request.data
        )
        return process_succeeded(
            action,
            {
                "processId": result.process_id,
                "status": result.status,
                "bytesWritten": result.bytes_written,
            },
        )

    async def _stop_process(
        self,
        durable: RuntimeActionV1,
        action: RustRuntimeBuiltinToolCallAction,
        request: ValidatedProcessStop,
        manager: SessionProcessManager,
    ) -> RustEvent:
        process = await self._require_process(request.process_id)
        if process.status != "running":
            return process_succeeded(action, _stop_result(process))
        digest = process_request_sha256(request)
        await self._dispatch_process_operation(
            durable,
            action,
            process_id=request.process_id,
            digest=digest,
            prepared=None,
            manager=manager,
        )
        await manager.stop(action.action_id, digest, request.process_id)
        snapshot = manager.terminal_snapshot(request.process_id)
        if snapshot is not None:
            self.submit_terminal_snapshot(snapshot)
        try:
            await self._wait_for_terminal_updates(request.process_id)
        except Exception as error:
            raise ProcessActionError(
                process_error(
                    "process_io_failed",
                    "Background process I/O failed",
                    {
                        "processId": request.process_id,
                        "operation": "stop",
                        "stage": "terminal_persistence",
                    },
                )
            ) from error
        terminal = await self._require_process(request.process_id)
        return process_succeeded(action, _stop_result(terminal))

    async def _read_process_output(
        self,
        action: RustRuntimeBuiltinToolCallAction,
        request: ValidatedProcessOutput,
        manager: SessionProcessManager,
    ) -> RustEvent:
        process = await self._require_process(request.process_id)
        try:
            if process.status == "running" and manager.has_live_process(
                request.process_id
            ):
                page, _, _ = await manager.output(
                    request.process_id,
                    from_end=request.from_end,
                    cursor=request.cursor,
                    wait_ms=request.wait_ms,
                    max_bytes=request.max_bytes,
                )
            else:
                output = await asyncio.to_thread(
                    ProcessOutputStore.recover,
                    self._store.session_root,
                    request.process_id,
                )
                page = await asyncio.to_thread(
                    output.read,
                    from_end=request.from_end,
                    cursor=request.cursor,
                    max_bytes=request.max_bytes,
                )
        except OutputUnavailableError as error:
            raise ProcessActionError(
                process_error(
                    "process_output_unavailable",
                    "Background process output is unavailable",
                    {"processId": request.process_id},
                )
            ) from error
        except InvalidCursorError as error:
            raise ProcessActionError(
                process_error(
                    "invalid_cursor",
                    "Cursor is outside retained process output",
                    {
                        "processId": request.process_id,
                        "cursor": error.cursor,
                        "outputStartCursor": error.output_start_cursor,
                        "bytesAvailable": error.bytes_available,
                    },
                )
            ) from error
        except OSError as error:
            raise ProcessActionError(
                process_error(
                    "process_io_failed",
                    "Background process I/O failed",
                    {
                        "processId": request.process_id,
                        "operation": "output",
                        "stage": "read",
                    },
                )
            ) from error
        try:
            await self._wait_for_terminal_updates(request.process_id)
        except Exception as error:
            raise ProcessActionError(
                process_error(
                    "process_io_failed",
                    "Background process I/O failed",
                    {
                        "processId": request.process_id,
                        "operation": "output",
                        "stage": "terminal_persistence",
                    },
                )
            ) from error
        process = await self._require_process(request.process_id)
        return process_succeeded(
            action,
            {
                "processId": request.process_id,
                "status": process.status,
                "exitCode": process.exit_code,
                "output": page.output.decode("utf-8", errors="replace"),
                "outputStartCursor": page.output_start_cursor,
                "nextCursor": page.next_cursor,
                "bytesAvailable": page.bytes_available,
                "hasMore": page.has_more,
                "truncatedBefore": page.truncated_before,
            },
        )

    async def _list_processes(
        self, action: RustRuntimeBuiltinToolCallAction
    ) -> RustEvent:
        try:
            await self._wait_for_terminal_updates()
        except Exception as error:
            raise ProcessActionError(
                process_error(
                    "process_io_failed",
                    "Background process I/O failed",
                    {"operation": "list", "stage": "terminal_persistence"},
                )
            ) from error
        async with self._lock:
            self._guard_open()
            processes = sorted(
                (await asyncio.to_thread(self._store.load)).runtime_state.processes,
                key=lambda process: (process.created_at, process.process_id),
            )
        return process_succeeded(
            action,
            {
                "processes": cast(
                    JsonValue,
                    [
                        {
                            "processId": process.process_id,
                            "command": process.command,
                            "status": process.status,
                            "exitCode": process.exit_code,
                            "outputPath": None,
                        }
                        for process in processes
                    ],
                )
            },
        )

    def _start_barrier(
        self, process_identifier: str
    ) -> asyncio.Future[Literal["accepted", "failed"]]:
        barrier = self._process_start_barriers.get(process_identifier)
        if barrier is None:
            barrier = asyncio.get_running_loop().create_future()
            self._process_start_barriers[process_identifier] = barrier
        return barrier

    async def _dispatch_process_operation(
        self,
        durable: RuntimeActionV1,
        action: RustRuntimeBuiltinToolCallAction,
        *,
        process_id: str,
        digest: str,
        prepared: PreparedProcessStartV1 | None,
        manager: SessionProcessManager,
    ) -> RuntimeActionV1:
        if durable.process_manager_instance_id is not None:
            if (
                durable.process_manager_instance_id != manager.manager_instance_id
                or durable.process_request_sha256 != digest
                or durable.prepared_process_start != prepared
            ):
                raise ProcessActionError(
                    process_error(
                        "process_identity_conflict",
                        "Process operation identity conflicts with an earlier request",
                        {"actionId": action.action_id, "processId": process_id},
                    )
                )
            return durable
        async with self._lock:
            self._guard_open()
            try:
                await asyncio.to_thread(
                    self._store.record_process_operation_dispatched,
                    action_id=action.action_id,
                    manager_instance_id=manager.manager_instance_id,
                    request_sha256=digest,
                    prepared_start=prepared,
                )
            except Exception:
                stored = await asyncio.to_thread(self._store.load)
                persisted = next(
                    (
                        item
                        for item in stored.runtime_state.actions
                        if item.action_id == action.action_id
                    ),
                    None,
                )
                if (
                    persisted is None
                    or persisted.process_manager_instance_id
                    != manager.manager_instance_id
                    or persisted.process_request_sha256 != digest
                    or persisted.prepared_process_start != prepared
                ):
                    raise
                return persisted
            return next(
                item
                for item in (
                    await asyncio.to_thread(self._store.load)
                ).runtime_state.actions
                if item.action_id == action.action_id
            )

    async def _record_started_process(
        self,
        prepared: PreparedProcessStartV1,
        snapshot: ProcessTerminalSnapshot,
        *,
        start_outcome: Literal["accepted", "failed"],
        failure_stage: Literal["post_spawn", "persistence", "recovery"] | None,
    ) -> ManagedProcessV1:
        process = ManagedProcessV1(
            process_id=prepared.process_id,
            start_action_id=prepared.start_action_id,
            start_call_id=prepared.start_call_id,
            manager_instance_id=prepared.manager_instance_id,
            command=prepared.command,
            cwd=prepared.cwd,
            command_environment=prepared.command_environment,
            pty_backend=snapshot.pty_backend,
            start_outcome=start_outcome,
            start_failure_stage=failure_stage,
            status=snapshot.stored_status,
            released=snapshot.status == "released",
            exit_code=snapshot.exit_code,
            created_at=prepared.created_at,
            started_at=snapshot.started_at,
            finished_at=snapshot.finished_at,
            description=prepared.description,
        )
        async with self._lock:
            self._guard_open()
            with self._store.use_journal_reservation(process.process_id):
                await asyncio.to_thread(self._store.record_process_state, process)
        self._log_terminal_process(process)
        return process

    async def _require_process(self, process_id: str) -> ManagedProcessV1:
        process = await self._find_process(process_id)
        if process is None:
            raise ProcessActionError(
                process_error(
                    "unknown_process",
                    "Unknown background process",
                    {"processId": process_id},
                )
            )
        return process

    async def _recover_process_action(  # noqa: PLR0911 - one return per recovery outcome
        self,
        durable: RuntimeActionV1,
        action: RustRuntimeBuiltinToolCallAction,
        request: ValidatedProcessStart
        | ValidatedProcessOutput
        | ValidatedProcessWrite
        | ValidatedProcessList
        | ValidatedProcessStop,
    ) -> RustEvent | None:
        if isinstance(request, ValidatedProcessOutput | ValidatedProcessList):
            return None
        digest = process_request_sha256(cast(MutatingProcessAction, request))
        manager = self._process_manager
        if durable.process_request_sha256 is not None:
            if durable.process_request_sha256 != digest:
                return process_failed(
                    action, _process_identity_conflict(action, request)
                )
            if manager is not None and (
                durable.process_manager_instance_id == manager.manager_instance_id
            ):
                return None
        process = await self._find_process(request.process_id)
        if process is not None and process.status == "running":
            process = await self._orphan_process(process)
        if isinstance(request, ValidatedProcessStart):
            if durable.process_request_sha256 is None:
                return process_failed(
                    action,
                    _effect_recovery_error(
                        action,
                        request.process_id,
                        "start",
                        "not_started",
                        None,
                        "Background process start was interrupted before dispatch",
                    ),
                )
            if process is None:
                prepared = durable.prepared_process_start
                if prepared is None:
                    return process_failed(
                        action, _process_identity_conflict(action, request)
                    )
                process = await self._record_recovered_start(prepared)
            if process.start_outcome == "accepted":
                return process_succeeded(
                    action, {"processId": process.process_id, "status": "running"}
                )
            if process.start_failure_stage in {"post_spawn", "persistence"}:
                return process_failed(
                    action,
                    process_error(
                        "process_start_failed",
                        "Background process could not be started",
                        {
                            "processId": process.process_id,
                            "stage": process.start_failure_stage,
                        },
                    ),
                )
            return process_failed(
                action,
                _effect_recovery_error(
                    action,
                    request.process_id,
                    "start",
                    "orphaned",
                    None,
                    "Background process start cannot be recovered after restart",
                ),
            )
        if process is None:
            return process_failed(
                action,
                process_error(
                    "unknown_process",
                    "Unknown background process",
                    {"processId": request.process_id},
                ),
            )
        if durable.process_request_sha256 is None:
            if isinstance(request, ValidatedProcessWrite):
                return process_failed(action, _process_not_running(process))
            return process_succeeded(action, _stop_result(process))
        operation = "write" if isinstance(request, ValidatedProcessWrite) else "stop"
        if operation == "stop":
            return process_succeeded(action, _stop_result(process))
        return process_failed(
            action,
            _effect_recovery_error(
                action,
                process.process_id,
                operation,
                process.status,
                process.exit_code,
                "Background process write cannot be recovered after restart",
            ),
        )

    async def _find_process(self, process_id: str) -> ManagedProcessV1 | None:
        async with self._lock:
            self._guard_open()
            stored = await asyncio.to_thread(self._store.load)
        return next(
            (
                item
                for item in stored.runtime_state.processes
                if item.process_id == process_id
            ),
            None,
        )

    async def _orphan_process(self, process: ManagedProcessV1) -> ManagedProcessV1:
        await asyncio.to_thread(
            ProcessOutputStore.ensure_unavailable,
            self._store.session_root,
            process.process_id,
        )
        orphaned = process.model_copy(
            update={
                "status": "orphaned",
                "exit_code": None,
                "finished_at": _timestamp(),
            }
        )
        async with self._lock:
            self._guard_open()
            with self._store.use_journal_reservation(orphaned.process_id):
                await asyncio.to_thread(self._store.record_process_state, orphaned)
        self._log_terminal_process(orphaned)
        return orphaned

    async def _record_recovered_start(
        self, prepared: PreparedProcessStartV1
    ) -> ManagedProcessV1:
        await asyncio.to_thread(
            ProcessOutputStore.ensure_unavailable,
            self._store.session_root,
            prepared.process_id,
        )
        process = ManagedProcessV1(
            process_id=prepared.process_id,
            start_action_id=prepared.start_action_id,
            start_call_id=prepared.start_call_id,
            manager_instance_id=prepared.manager_instance_id,
            command=prepared.command,
            cwd=prepared.cwd,
            command_environment=prepared.command_environment,
            pty_backend=None,
            start_outcome="failed",
            start_failure_stage="recovery",
            status="orphaned",
            exit_code=None,
            created_at=prepared.created_at,
            started_at=None,
            finished_at=_timestamp(prepared.created_at),
            description=prepared.description,
        )
        async with self._lock:
            self._guard_open()
            with self._store.use_journal_reservation(process.process_id):
                await asyncio.to_thread(self._store.record_process_state, process)
        self._log_terminal_process(process)
        # Recording the process is not enough: until its terminal notification is
        # submitted, _record_process_notification_submitted never pops the lifetime
        # reservation, has_active_process_work stays true and the Session can never
        # be idle-evicted again. _recover_processes_after_restart submits for the
        # records it reconciles; this path has to do the same for the ones it writes.
        self.submit_terminal_snapshot(
            ProcessTerminalSnapshot(
                process_id=process.process_id,
                pty_backend=cast(PtyBackend, process.pty_backend),
                started_at=cast(str, process.started_at),
                finished_at=cast(str, process.finished_at),
                # Mirrors the record above; _commit_terminal_snapshot rejects a
                # snapshot whose terminal fields disagree with the stored process.
                status="orphaned",
                exit_code=process.exit_code,
                output_available=False,
            )
        )
        return process

    async def _commit_terminal_snapshot(
        self, snapshot: ProcessTerminalSnapshot
    ) -> None:
        await self._start_barrier(snapshot.process_id)
        if not snapshot.output_available:
            await asyncio.to_thread(
                ProcessOutputStore.ensure_unavailable,
                self._store.session_root,
                snapshot.process_id,
            )
        process = await self._find_process(snapshot.process_id)
        stored_terminal = False
        if process is None:
            async with self._lock:
                stored = await asyncio.to_thread(self._store.load)
                durable = next(
                    (
                        item
                        for item in stored.runtime_state.actions
                        if item.prepared_process_start is not None
                        and item.prepared_process_start.process_id
                        == snapshot.process_id
                    ),
                    None,
                )
            if durable is None or durable.prepared_process_start is None:
                raise RuntimeError("terminal snapshot has no durable process start")
            process = await self._record_started_process(
                durable.prepared_process_start,
                snapshot,
                start_outcome="accepted",
                failure_stage=None,
            )
            stored_terminal = True
        elif process.status == "running":
            process = process.model_copy(
                update={
                    "status": snapshot.stored_status,
                    "released": snapshot.status == "released",
                    "exit_code": snapshot.exit_code,
                    "finished_at": snapshot.finished_at,
                }
            )
            async with self._lock:
                self._guard_open()
                with self._store.use_journal_reservation(process.process_id):
                    await asyncio.to_thread(self._store.record_process_state, process)
            stored_terminal = True
        elif (
            process.status != snapshot.stored_status
            or process.released != (snapshot.status == "released")
            or process.exit_code != snapshot.exit_code
            or process.finished_at != snapshot.finished_at
        ):
            raise RuntimeError("conflicting terminal process snapshot")
        if stored_terminal:
            self._log_terminal_process(process)
        await self._submit_terminal_process(process)

    def _log_terminal_process(self, process: ManagedProcessV1) -> None:
        if process.process_id in self._logged_terminal_processes:
            return
        self._logged_terminal_processes.add(process.process_id)
        if process.released:
            process_logger.info("background_process.released")
        elif process.status == "orphaned":
            process_logger.warning("background_process.orphaned")
        else:
            process_logger.info("background_process.terminal")

    async def _submit_terminal_process(self, process: ManagedProcessV1) -> None:
        await self._start_barrier(process.process_id)
        notification = build_terminal_notification(
            process,
            stopped_by_shutdown=process.process_id
            in self._processes_stopped_by_shutdown,
        )
        async with self._lock:
            self._guard_open()
            stored = await asyncio.to_thread(self._store.load)
            if any(
                item.process_id == process.process_id
                for item in stored.runtime_state.submitted_process_notifications
            ):
                # Already journalled with its Core input; finish the bookkeeping a
                # failed acknowledgement write left behind.
                await self._record_process_notification_submitted(
                    process.process_id, notification.id
                )
                await self._request_idle_turn_unless_quiet(process, notification)
                return
            with self._store.use_journal_reservation(process.process_id):
                await self._apply(RustNotificationEvent(notification=notification))
                await self._record_process_notification_submitted(
                    process.process_id, notification.id
                )
            await self._request_idle_turn_unless_quiet(process, notification)

    async def _request_idle_turn_unless_quiet(
        self, process: ManagedProcessV1, notification: RustHarnessNotification
    ) -> None:
        if process.process_id in self._processes_stopped_quietly:
            return
        await self._request_idle_turn_locked(notification)

    async def _record_process_notification_submitted(
        self, process_id: str, notification_id: str
    ) -> None:
        with self._store.use_journal_reservation(process_id):
            await asyncio.to_thread(
                self._store.record_process_notification_submitted,
                process_id,
                notification_id,
            )
        self._process_lifetime_reservations.pop(process_id, None)
        self._store.release_journal_capacity(process_id)
        pending = self._pending_process_core_input
        if (
            pending is not None
            and not pending.wait_for_completion
            and pending.reservation_owner == process_id
            and isinstance(pending.command, RustNotificationEvent)
            and pending.command.notification.id == notification_id
        ):
            self._pending_process_core_input = None

    async def _recover_processes_after_restart(self) -> None:
        if self._process_recovery_initialized:
            return
        self._process_recovery_initialized = True
        async with self._lock:
            self._guard_open()
            stored = await asyncio.to_thread(self._store.load)
            pending_action_ids = {
                action.action_id for action in self.inspection.pending_actions
            }
        acknowledged = {
            item.process_id
            for item in stored.runtime_state.submitted_process_notifications
        }
        manager = self._process_manager
        for process in stored.runtime_state.processes:
            barrier = self._start_barrier(process.process_id)
            if process.start_action_id not in pending_action_ids and not barrier.done():
                barrier.set_result("accepted")
            if process.status == "running" and (
                manager is None
                or process.manager_instance_id != manager.manager_instance_id
                or not manager.has_live_process(process.process_id)
            ):
                process = await self._orphan_process(process)
            if process.status == "running" or process.process_id in acknowledged:
                continue
            self.submit_terminal_snapshot(
                ProcessTerminalSnapshot(
                    process_id=process.process_id,
                    pty_backend=cast(PtyBackend, process.pty_backend),
                    started_at=cast(str, process.started_at),
                    finished_at=cast(str, process.finished_at),
                    status="released" if process.released else process.status,
                    exit_code=process.exit_code,
                    output_available=not process.released,
                )
            )

    async def _close_restarted_approval_callbacks(self) -> None:
        """Close the approvals no Action Core still holds will ask again."""
        async with self._lock:
            self._guard_open()
            stored = await asyncio.to_thread(self._store.load)
            asked_again = {
                callback.callback_id
                for pending_action in self.inspection.pending_actions
                if isinstance(
                    pending_action,
                    RustPendingRuntimeBuiltinToolCallAction
                    | RustPendingProvidedToolCallAction,
                )
                and (
                    callback := _pending_approval_callback(
                        stored.runtime_state.callbacks,
                        self.inspection.active_turn_id,
                        pending_action.call_id,
                    )
                )
                is not None
            }
            pending = [
                callback
                for callback in stored.runtime_state.callbacks
                if callback.kind == "approval"
                and callback.state == "pending"
                and callback.callback_id not in asked_again
            ]
            for callback in pending:
                await asyncio.to_thread(
                    self._store.resolve_callback,
                    callback.callback_id,
                    {
                        "code": "callback_closed",
                        "message": "Approval request closed after App Server restart",
                    },
                    failed=True,
                )

    def _terminal_task_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        if task.exception() is not None:
            logger.warning("background_process.operation_failed")
            self._ensure_terminal_retry(immediate=False)
        self._notify_work_state_changed()

    def _ensure_terminal_retry(self, *, immediate: bool) -> None:
        if (
            self._pending_process_core_input is None
            and not self._pending_terminal_snapshots
            and not self._pending_process_action_results
            and not self._pending_process_action_acks
        ):
            return
        if self._terminal_retry_task is None or self._terminal_retry_task.done():
            self._terminal_retry_wakeup.clear()
            self._terminal_retry_task = asyncio.create_task(
                self._retry_process_durability(), name="process-durability-retry"
            )
        if immediate:
            self._terminal_retry_wakeup.set()

    async def _retry_process_action_result(
        self,
        action: RustAction,
        durable: RuntimeActionV1,
        event: RustEvent,
        *,
        failed: bool,
        approval: ApprovalRecordV1 | None,
    ) -> None:
        pending = self._pending_process_action_results.get(action.action_id)
        if pending is None:
            pending = _PendingProcessActionResult(
                action=action,
                durable=durable,
                event=event,
                failed=failed,
                approval=approval,
                completed=asyncio.get_running_loop().create_future(),
            )
            self._pending_process_action_results[action.action_id] = pending
        self._ensure_terminal_retry(immediate=True)
        await asyncio.shield(pending.completed)

    async def _retry_process_durability(self) -> None:
        attempt = 0
        while (
            self._pending_process_core_input is not None
            or self._pending_terminal_snapshots
            or self._pending_process_action_results
            or self._pending_process_action_acks
        ):
            delay = _PROCESS_DURABILITY_RETRY_DELAYS_SECONDS[
                min(attempt, len(_PROCESS_DURABILITY_RETRY_DELAYS_SECONDS) - 1)
            ]
            try:
                await asyncio.wait_for(
                    self._terminal_retry_wakeup.wait(), timeout=delay
                )
            except TimeoutError:
                pass
            self._terminal_retry_wakeup.clear()
            failed = False
            pending_core_input = self._pending_process_core_input
            if (
                pending_core_input is not None
                and not pending_core_input.completed.done()
            ):
                if not await self._retry_pending_process_core_input_from_loop(
                    pending_core_input
                ):
                    failed = True
                elif pending_core_input.wait_for_completion:
                    await asyncio.sleep(0)
                    continue
            if failed:
                attempt += 1
                continue
            if not await self._retry_pending_process_action_acks():
                failed = True
            for action_id, pending in tuple(
                self._pending_process_action_results.items()
            ):
                if not await self._commit_retried_process_action_result(
                    action_id, pending
                ):
                    failed = True
            for process_identifier, snapshot in tuple(
                self._pending_terminal_snapshots.items()
            ):
                task = self._terminal_tasks.get(process_identifier)
                if task is not None and not task.done():
                    continue
                try:
                    await self._commit_terminal_snapshot(snapshot)
                except Exception:
                    failed = True
                    logger.warning("background_process.operation_failed")
                    continue
                self._pending_terminal_snapshots.pop(process_identifier, None)
                if self._terminal_tasks.get(process_identifier) is task:
                    self._terminal_tasks.pop(process_identifier, None)
                self._notify_work_state_changed()
            attempt = attempt + 1 if failed else 0

    async def _retry_pending_process_action_acks(self) -> bool:
        ok = True
        for action_id, (action, event) in tuple(
            self._pending_process_action_acks.items()
        ):
            try:
                await self._acknowledge_process_result_applied(action, event)
            except Exception:
                ok = False
                logger.warning("background_process.operation_failed")
                continue
            self._pending_process_action_acks.pop(action_id, None)
        return ok

    async def _commit_retried_process_action_result(
        self, action_id: str, pending: _PendingProcessActionResult
    ) -> bool:
        """Persist one retried process result.

        Returns whether it is durable now. A close that found this write already
        queued leaves the journal reservation in place for the retry, and marks
        it to be released here: Core has dropped the Action, so nothing else will.
        """
        current = pending
        try:
            await self._record_action_result(
                pending.action,
                pending.durable,
                pending.event,
                reconcile_started=None,
                failed=pending.failed,
                budget_pricing=None,
                approval=pending.approval,
            )
            # Close marks release_reservation under this lock as soon as the
            # result write releases it. Sampling the flag and dropping the row
            # have to be the same critical section: a mark that lands between
            # them is popped with the row and never frees the reservation.
            async with self._lock:
                self._guard_open()
                current = self._pending_process_action_results.get(action_id) or pending
                if current.release_reservation:
                    await self._acknowledge_process_result_applied(
                        current.action, current.event
                    )
                self._pending_process_action_results.pop(action_id, None)
        except Exception:
            logger.warning("background_process.operation_failed")
            return False
        if not current.completed.done():
            current.completed.set_result(None)
        self._notify_work_state_changed()
        return True

    def _notify_work_state_changed(self) -> None:
        callback = self._work_state_callback
        if callback is not None:
            result = callback()
            if isinstance(result, Awaitable):
                asyncio.ensure_future(result)

    async def _wait_for_terminal_updates(self, process_id: str | None = None) -> None:
        for identifier, task in tuple(self._terminal_tasks.items()):
            if (
                (process_id is None or identifier == process_id)
                and task.done()
                and not task.cancelled()
                and task.exception() is not None
            ):
                self._schedule_terminal_snapshot(
                    self._pending_terminal_snapshots[identifier]
                )
        tasks = [
            task
            for identifier, task in self._terminal_tasks.items()
            if process_id is None or identifier == process_id
        ]
        if not tasks:
            return
        await asyncio.gather(*tasks)
        for identifier, task in tuple(self._terminal_tasks.items()):
            if task in tasks and task.done() and task.exception() is None:
                del self._terminal_tasks[identifier]
                self._pending_terminal_snapshots.pop(identifier, None)
        self._terminal_retry_wakeup.set()

    async def _acknowledge_process_result_applied(
        self, action: RustAction, event: RustEvent
    ) -> None:
        if not isinstance(action, RustRuntimeBuiltinToolCallAction):
            return
        reservation = self._process_action_reservations.get(action.action_id)
        if reservation is not None:
            _temporary, permanent, process_identifier = reservation
            if action.call.name == "process.start" and process_identifier is not None:
                # Load before popping the action reservation so a transient
                # read failure leaves both reservations intact for a retry.
                stored = await asyncio.to_thread(self._store.load)
                process_exists = any(
                    process.process_id == process_identifier
                    for process in stored.runtime_state.processes
                )
                notification_submitted = any(
                    notification.process_id == process_identifier
                    for notification in stored.runtime_state.submitted_process_notifications
                )
                if not process_exists or notification_submitted:
                    self._process_lifetime_reservations.pop(process_identifier, None)
                    self._store.release_journal_capacity(process_identifier)
            self._process_action_reservations.pop(action.action_id, None)
            self._store.release_journal_capacity(action.action_id)
        self._pending_process_action_acks.pop(action.action_id, None)
        if action.call.name != "process.start":
            self._notify_work_state_changed()
            return
        identifier = process_id(
            self._store.session_id, action.action_id, action.call_id
        )
        barrier = self._process_start_barriers.get(identifier)
        if barrier is not None and not barrier.done():
            barrier.set_result(
                "accepted" if isinstance(event, RustToolSucceededEvent) else "failed"
            )
        self._notify_work_state_changed()

    async def _reserve_process_action_storage(
        self, action: RustRuntimeBuiltinToolCallAction, stored: StoredSession
    ) -> None:
        if action.action_id in self._process_action_reservations:
            return
        temporary, permanent, process_identifier = _process_storage_reservation(
            action, self._store.session_id, stored.runtime_state.processes
        )
        required = temporary + permanent
        if not await asyncio.to_thread(self._store.has_journal_capacity, required):
            await self._compact_store(allow_recoverable=True)
        if not await asyncio.to_thread(self._store.has_journal_capacity, required):
            raise HarnessStoreCapacityError(
                "insufficient space for process Action lifecycle"
            )
        reservations = {action.action_id: temporary}
        if process_identifier is not None:
            reservations[process_identifier] = permanent
        await asyncio.to_thread(self._store.reserve_journal_capacity, reservations)
        self._process_action_reservations[action.action_id] = (
            temporary,
            permanent,
            process_identifier,
        )
        if process_identifier is not None:
            self._process_lifetime_reservations[process_identifier] = permanent

    def _restore_process_storage_reservations(self, stored: StoredSession) -> None:
        pending_action_ids = {
            action.action_id for action in self.inspection.pending_actions
        }
        reserved_process_ids: set[str] = set()
        for durable in stored.runtime_state.actions:
            if durable.kind != "process" or durable.action_id not in pending_action_ids:
                continue
            action = _ACTION_ADAPTER.validate_python(durable.request)
            if not isinstance(action, RustRuntimeBuiltinToolCallAction):
                raise ValueError("stored process Action has the wrong request type")
            reservation = _process_storage_reservation(
                action, self._store.session_id, stored.runtime_state.processes
            )
            self._process_action_reservations[action.action_id] = reservation
            self._store.restore_journal_capacity(action.action_id, reservation[0])
            if reservation[2] is not None:
                reserved_process_ids.add(reservation[2])
                self._process_lifetime_reservations[reservation[2]] = reservation[1]
                self._store.restore_journal_capacity(reservation[2], reservation[1])
        notified = {
            notification.process_id
            for notification in stored.runtime_state.submitted_process_notifications
        }
        for process in stored.runtime_state.processes:
            if (
                process.process_id in notified
                or process.process_id in reserved_process_ids
            ):
                continue
            process_bytes = len(
                canonical_json(
                    cast(
                        JsonValue,
                        process.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        ),
                    )
                )
            )
            self._process_lifetime_reservations[process.process_id] = (
                _PROCESS_LIFETIME_OVERHEAD_BYTES + process_bytes * 2
            )
            self._store.restore_journal_capacity(
                process.process_id,
                self._process_lifetime_reservations[process.process_id],
            )
        pending_starts = {
            action.call_id: action.action_id
            for durable in stored.runtime_state.actions
            if durable.kind == "process" and durable.action_id in pending_action_ids
            for action in [_ACTION_ADAPTER.validate_python(durable.request)]
            if isinstance(action, RustRuntimeBuiltinToolCallAction)
            and action.call.name == "process.start"
        }
        for callback in stored.runtime_state.callbacks:
            if callback.kind != "approval" or callback.state != "pending":
                continue
            matching = [
                action_id
                for call_id, action_id in pending_starts.items()
                if _names_approval_of(callback.callback_id, call_id)
            ]
            if len(matching) == 1:
                self._process_callback_reservations[callback.callback_id] = matching[0]

    async def _resynchronize_completion_action(
        self, action_id: str
    ) -> RustLLMCallAction:
        transition = await self._apply(
            RustCompletionModelInputResyncRequestedEvent(action_id=action_id)
        )
        refreshed = (
            next(
                (
                    directive.action
                    for directive in transition.next.directives
                    if isinstance(directive, RustRefreshActionDirective)
                    and directive.action.action_id == action_id
                ),
                None,
            )
            if isinstance(transition.next, RustActionsNextAction)
            else None
        )
        if not isinstance(refreshed, RustLLMCallAction):
            raise RuntimeError(
                "Core model-input resync did not return a completion refresh"
            )
        return refreshed

    async def _ensure_action_started(
        self, action: RustToolCallAction | RustLLMCallAction
    ) -> None:
        if isinstance(action, RustLLMCallAction):
            if action.purpose != "compaction" or action.compaction_id is None:
                raise ValueError(
                    "only identified compaction actions have public start entries"
                )
            entry_id = f"checkpoint-compaction-{action.compaction_id}"
        else:
            entry_id = effect_entry_id(
                self._projector.projection.snapshot.history.entries,
                action.action_id,
                action.turn_id,
            )
        if (
            entry_index(self._projector.projection.snapshot.history.entries, entry_id)
            is not None
        ):
            if not isinstance(action, RustLLMCallAction):
                try:
                    self._capture_tool_execution(
                        entry_id, action.turn_id, action.call_id, action.parent_call_id
                    )
                except Exception:
                    logger.debug("Tool execution capture failed", exc_info=True)
            return
        update = self._projector.apply_action_started(
            action, observed_at=time.time_ns() // 1_000_000
        )
        try:
            self._capture_tool_metadata(update)
        except Exception:
            logger.debug("Tool execution capture failed", exc_info=True)
        await self._record_projection_update(update)

    async def _settle_unasked_approval(self, action: RustAction) -> None:
        """Settle the approval a stopped process left open for ``action`` when
        the gate decided the call on resume without asking it again: its mode
        or a grant changed meanwhile.
        """
        if not isinstance(
            action, RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction
        ):
            return
        callback = _pending_approval_callback(
            self.runtime_state.callbacks, action.turn_id, action.call_id
        )
        if callback is None:
            return
        await self.resolve_callback_durable(
            callback.callback_id,
            {
                "code": "decided_without_asking",
                "message": "The approval policy decided the call after a restart",
            },
            failed=True,
        )

    def _asked_again_after_restart(self, action: RustAction) -> bool:
        return (
            _asked_again_after_restart(action)
            or (
                isinstance(action, RustProvidedToolCallAction)
                and self._asked_again_provided_tool(action.call.group_name)
            )
        ) or (
            isinstance(
                action, RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction
            )
            and self.pending_approval(action) is not None
        )

    async def _recover(self, durable: RuntimeActionV1, action: RustAction) -> RustEvent:
        if self._recover_action is not None:
            return await self._recover_action(durable, action)
        if durable.recovery_mode in _CARRIED_ON_BY_RECOVERY:
            return await self._execute_action(action)
        if self._asked_again_after_restart(action):
            # A stream cannot be rejoined, but a model call, a question to the
            # user or a tool still waiting on its approval has had no effect
            # outside this Session: asking again carries the turn on. A question
            # or an approval reopens under its stored callback.
            return await self._execute_held_action(action)
        return _failed_action_event(
            action, "The interrupted effect cannot be reconnected safely"
        )

    async def _execute_model_wait(
        self, action: RustRuntimeBuiltinToolCallAction
    ) -> RustEvent:
        # A failed wait returns at once, so a model that ignores the error would
        # call the model again and again. Once a wait in this Turn has failed so,
        # a later wait with still nothing to wait on does not fail: it waits for
        # its timeout or new input, and the Turn goes on. New input does not
        # reset this, since it gives the model nothing to wait on and the model
        # has read the error once; only a wait that had a wake source does.
        repeated = (
            self._nothing_to_wait_on_turn_id == action.turn_id
            and not await self._model_wait_has_wake_source()
        )
        # The Session steers queued user input into a Turn that only waits, so
        # it learns when such a wait begins and ends.
        self._model_wait_action_ids.add(action.action_id)
        self._notify_work_state_changed()
        try:
            event = await execute_model_wait(
                action,
                self._model_input_signal,
                max_wait_ms=self._config.settings.tools.max_wait_ms,
                has_wake_source=(
                    _always_wakeable if repeated else self._model_wait_has_wake_source
                ),
            )
        finally:
            self._model_wait_action_ids.discard(action.action_id)
            self._notify_work_state_changed()
        if (
            isinstance(event, RustToolFailedEvent)
            and event.result.error.code == NOTHING_TO_WAIT_ON_CODE
        ):
            self._nothing_to_wait_on_turn_id = action.turn_id
        elif not repeated:
            self._nothing_to_wait_on_turn_id = None
        return event

    async def _pre_agent_hook_signal(self, turn_id: str) -> asyncio.Event | None:
        # Under the lock, Core state matches the journal: `_apply` commits there.
        async with self._lock:
            # Closed: no hook will finish. The caller's next step reports it.
            if self._closed:
                return None
            inspection = self.inspection
            if inspection.active_turn_id != turn_id or not any(
                isinstance(action, RustPendingHookCallAction)
                and action.hook == "pre_agent_turn"
                for action in inspection.pending_actions
            ):
                return None
            return self._core_input_committed

    async def wait_for_pre_agent_hooks(self, turn_id: str) -> None:
        """Wait until ``turn_id`` is past its pre_agent hooks, no longer active, or
        the Runtime is closed.

        A steer held until then follows the message those hooks pass on, and does
        not end with a turn that they skip.
        """
        while (signal := await self._pre_agent_hook_signal(turn_id)) is not None:
            await signal.wait()

    async def runs_pre_agent_hooks(self, turn_id: str) -> bool:
        """Whether ``turn_id`` is active and still runs its pre_agent hooks."""
        return await self._pre_agent_hook_signal(turn_id) is not None

    async def _model_wait_has_wake_source(self) -> bool:
        # Under the lock, so input committed by a source that just ended counts.
        # A subagent's result stays queued until the parent commits it as input.
        # A user message the Session could steer in does not count: the user can
        # just as well send it once the Turn ends.
        async with self._lock:
            self._guard_open()
            if self.inspection.has_pending_model_input:
                return True
            model_wait = self._config.settings.tools.model_wait
            if (
                isinstance(model_wait, RustEnabledModelWait)
                and model_wait.external_input
            ):
                return True
            if self.has_active_process_work:
                return True
            if (source := self._model_wait_wake_source) is not None and source():
                return True
            subagents = (await self._loaded_store()).runtime_state.subagents
            return subagents is not None and (
                has_unsettled_child(subagents) or bool(subagents.notifications.pending)
            )

    async def _model_input_signal(self) -> asyncio.Event | None:
        # Under the lock, Core state matches the journal: `_apply` commits there.
        async with self._lock:
            self._guard_open()
            if self.inspection.has_pending_model_input:
                return None
            return self._core_input_committed

    def _signal_core_input_committed(self) -> None:
        committed = self._core_input_committed
        self._core_input_committed = asyncio.Event()
        committed.set()

    async def _apply(self, command: RustEvent) -> RustSessionTransition:
        # Wake standalone waits on every path, early returns and failures included.
        # A spurious wake-up is harmless: the wait re-reads Core state.
        try:
            return await self._apply_core_input(command)
        finally:
            self._signal_core_input_committed()
            self._forget_rewind_stops_the_model_took()

    async def _apply_core_input(self, command: RustEvent) -> RustSessionTransition:
        await self._maybe_compact_journal()
        pending = self._pending_process_core_input
        if pending is not None:
            if pending.command == command:
                await self._retry_pending_process_core_input_once(pending)
                return pending.transition
            await self._wait_for_pending_process_core_input(pending)
            if not pending.wait_for_completion:
                if not isinstance(pending.command, RustNotificationEvent):
                    raise RuntimeError(
                        "pending terminal Core input is not a notification"
                    )
                await self._record_process_notification_submitted(
                    pending.reservation_owner, pending.command.notification.id
                )
        inspection = self.inspection
        payload = RustHarnessInput(
            input_id=inspection.last_input_id + 1,
            determinism=RustDeterminismContext(
                time_unix_ms=time.time_ns() // 1_000_000,
                random_seed=secrets.randbits(32),
            ),
            command=command,
        )
        result = parse_apply_result(
            self._core.apply(
                canonical_json(
                    payload.model_dump(mode="json", by_alias=True, exclude_none=False)
                ).decode()
            )
        )
        if isinstance(result, RustRejectedApplyResult):
            rejection = result.rejection
            if (
                isinstance(rejection, RustInvalidStateRejection)
                and rejection.command_type == "user_message"
                and rejection.state == "idle"
            ):
                raise HarnessStaleTurnError(None)
            raise _CoreRejectedInputError(result)
        transition = result.transition
        previous_transition = self._replayed_transition
        execution_before = (
            dict(self._completion_models),
            dict(self._pending_tool_models),
            dict(self._active_tool_models),
        )
        metadata_before = set(self._execution_metadata)
        try:
            self._capture_execution_metadata(transition)
        except Exception:
            logger.debug("Model execution capture failed", exc_info=True)
        update = self._projector.apply(
            _with_unpublished_hook_turn_start(
                transition,
                previous_transition,
                self._projector.projection.snapshot.latest_turn,
            ),
            observed_at=payload.determinism.time_unix_ms,
            routed_tool_name=self._routed_tool_name,
            approvals=self._unprojected_approvals,
        )
        try:
            self._capture_tool_metadata(update)
            self._capture_compaction_metadata(transition)
        except Exception:
            logger.debug("Execution metadata capture failed", exc_info=True)
        # Track the Core's just-applied transition and idle-start state before
        # persisting. A last-resort compaction inside projection journaling
        # (capacity error on the projection append) folds a checkpoint that
        # already includes this input, so it must stamp both post-transition
        # pending_transition and idle_starts — not the previous ones.
        self._replayed_transition = _pending_transition_after(
            previous_transition, transition
        )
        self._track_idle_starts(command, transition)
        self._execution_rollback = (
            execution_before,
            set(self._execution_metadata) - metadata_before,
        )
        if self._store.current_journal_reservation_owner is None:
            # Once the Core input record lands, its projection update is
            # journaled too, even if an interrupt cancels the Turn between them.
            # Only the event stays cancellable: a client that does not read it
            # must not hold the canceller.
            emit = await finish_despite_cancellation(
                self._persist_plain_core_transition(
                    payload, transition, update, previous_transition
                ),
                name=f"core-durability-{payload.input_id}",
            )
            if emit:
                await self._emit_projection_event(update)
        else:
            await self._persist_process_core_transition(
                command, payload, transition, update
            )
        self._execution_rollback = None
        await self._publish_core_warnings(transition)
        return transition

    def _genai_span_sink(self) -> genai_spans.LocalGenAISpanSink | None:
        cfg = self._process_config
        return None if cfg is None else cfg.genai_span_sink

    async def _publish_core_warnings(self, transition: RustSessionTransition) -> None:
        """Show each Core warning as a notice, whatever its code.

        A warning changes nothing in the session: it says why Core is doing
        what it does next, such as compacting after a request was too long.
        Hosts show it by code and message, so a new code needs no host change.
        The step is already saved, so a sink failure is logged, not raised.
        """
        if self._event_sink is None:
            return
        for observation in transition.observations:
            if not isinstance(observation, RustWarningObservation):
                continue
            try:
                notice: JsonObject = {
                    "type": "notice",
                    "level": "warning",
                    "code": observation.code,
                    "message": observation.message,
                    # Core's figures, such as a refused request's estimate,
                    # for a host that acts on the warning.
                    "details": observation.details,
                }
                if observation.turn_id is not None:
                    notice["turnId"] = observation.turn_id
                emitted = self._event_sink(notice)
                if isinstance(emitted, Awaitable):
                    await emitted
            except Exception:
                logger.exception(
                    "Failed to publish a committed Core warning",
                    extra={
                        "session_id": self._store.session_id,
                        "code": observation.code,
                    },
                )

    async def _journal_core_transition(
        self,
        payload: RustHarnessInput,
        transition: RustSessionTransition,
        update: ProjectionUpdate,
    ) -> bool:
        """Journal the Core input, then its projection update.

        Returns whether the update's event is still to be emitted, which the
        caller does outside the durable boundary.
        """
        await asyncio.to_thread(
            self._store.record_core_input,
            payload,
            transition,
            self._config.capabilities,
            self._config.settings,
            self._config.plugins,
            self._config.system_instructions,
        )
        emit = await self._journal_projection_update(update)
        self._unprojected_approvals.settle(transition.observations)
        self._genai_spans.observe(transition.observations)
        return emit

    async def _persist_plain_core_transition(
        self,
        payload: RustHarnessInput,
        transition: RustSessionTransition,
        update: ProjectionUpdate,
        previous_transition: RustSessionTransition | None,
    ) -> bool:
        """Journal the Core input, then its projection update.

        Returns whether the update's event is still to be emitted, which the
        caller does outside the durable part.
        """
        try:
            await asyncio.to_thread(
                self._store.record_core_input,
                payload,
                transition,
                self._config.capabilities,
                self._config.settings,
                self._config.plugins,
                self._config.system_instructions,
            )
        except Exception:
            # Unlike the process path this one has no retry owner, so a lost write
            # would leave the Core numbering ahead of the journal for good: every
            # later input lands under an ID replay rejects, stranding the session.
            # Only the write is compensated -- once the record lands the input is
            # durable, and a projection append that then fails is repaired by replay.
            rollback, self._execution_rollback = self._execution_rollback, None
            if rollback is not None:
                (
                    (
                        completion_models,
                        self._pending_tool_models,
                        self._active_tool_models,
                    ),
                    owned,
                ) = rollback
                self._completion_models = completion_models | self._completion_models
                for key in owned:
                    self._execution_metadata.pop(key, None)
            await asyncio.to_thread(
                self._discard_undurable_core_input, previous_transition
            )
            raise
        self._genai_spans.observe(transition.observations)
        # The input is durable. Unlike catch-up, the live projector keeps its
        # advance on append failure. Never retain settled Actions for redelivery.
        self._unprojected_approvals.settle(transition.observations)
        try:
            return await self._journal_projection_update(update)
        except Exception:
            # A terminal input has no following delta to carry its changes and
            # Core will not repeat it. Finish this one update before the next fold.
            if transition.turn.status in {"failed", "interrupted", "completed"}:
                self._pending_terminal_projection = update
                self._ensure_terminal_projection_retry()
            raise

    def _discard_undurable_core_input(
        self, previous_transition: RustSessionTransition | None
    ) -> None:
        # Synchronous and off the loop, like _rewrite_plugins_sync: a cancelled awaiter
        # must not observe a Runtime holding a Core it has already retired.
        stored = self._store.load()
        replacement, transitions = stored.restore_core_with_transitions(self._config)
        self._replace_core(replacement)
        # _apply advanced the projector before attempting the write, and SessionProjector
        # advances in place, so the discarded input has to be rolled out of it too.
        # Not ``rebased``: this rolls an input back rather than resyncing around one, and
        # streamed content belonging to a turn that is being undone has nothing left to
        # settle it.
        self._projector = SessionProjector(stored.projection_state, self._facts)
        self._replayed_transition = previous_transition
        self._idle_starts, self._automatic_turn_id = _replay_idle_starts(
            stored, transitions, holds_after_stop=self._holds_after_stop
        )
        self._model_input_resync_required = True
        logger.warning(
            "Unified session discarded a Core input that never reached the journal",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "store_format": "mistral.vibe.unified-session-store/v1",
                "generation": stored.manifest.generation,
                "core_last_input_id": self.inspection.last_input_id,
            },
        )

    async def _persist_process_core_transition(
        self,
        command: RustEvent,
        payload: RustHarnessInput,
        transition: RustSessionTransition,
        update: ProjectionUpdate,
    ) -> None:
        owner = self._store.current_journal_reservation_owner
        if owner is None:
            raise RuntimeError("process Core input has no journal reservation")

        async def _attempt_initial_write() -> tuple[
            bool, _PendingProcessCoreInput | None, Exception | None
        ]:
            # Park the pending entry and arm the retry loop inside the
            # shielded work: if the caller is cancelled during a failing store
            # write, finish_despite_cancellation raises CancelledError, and
            # Core has already advanced past this input so it must not be lost.
            try:
                with self._store.use_journal_reservation(owner):
                    emit = await self._journal_core_transition(
                        payload, transition, update
                    )
            except Exception as error:
                logger.warning("background_process.operation_failed")
                pending = _PendingProcessCoreInput(
                    command=command,
                    payload=payload,
                    transition=transition,
                    update=update,
                    reservation_owner=owner,
                    wait_for_completion=not isinstance(command, RustNotificationEvent),
                    completed=asyncio.get_running_loop().create_future(),
                )
                if self._pending_process_core_input is not None:
                    raise RuntimeError(
                        "another process Core input is awaiting durability"
                    ) from error
                self._pending_process_core_input = pending
                self._ensure_terminal_retry(immediate=pending.wait_for_completion)
                return False, pending, error
            return emit, None, None

        emit, pending, failure = await finish_despite_cancellation(
            _attempt_initial_write(), name=f"process-core-durability-{payload.input_id}"
        )
        if pending is None:
            if emit:
                await self._emit_projection_event(update)
            return
        if not pending.wait_for_completion:
            if failure is None:
                raise RuntimeError("missing process Core persistence failure")
            raise failure
        # ``_complete_pending_process_core_input`` clears
        # ``_pending_process_core_input`` for ``wait_for_completion=True``
        # inputs (not terminal-notification inputs, which clear when
        # acknowledged) before the retry loop finishes, so a cancelled caller
        # never leaves ``close`` spinning on an already-completed pending entry.
        await self._wait_for_pending_process_core_input(pending)

    async def _commit_pending_process_core_input(
        self, pending: _PendingProcessCoreInput, *, reraise: bool
    ) -> bool | None:
        """Persist one pending process Core input and complete its bookkeeping.

        Runs the write, any handed-off action acknowledgment, and pending
        completion inside ``finish_despite_cancellation`` so cancellation
        cannot leave waiters stuck or reservations leaked. Returns whether the
        projection event is still to be emitted, or ``None`` when ``reraise``
        is False and the write failed.
        """

        async def _attempt() -> bool | None:
            try:
                current = self._pending_process_core_input
                active = (
                    current
                    if current is not None and current.completed is pending.completed
                    else pending
                )
                outcome = active.journal_outcome
                if outcome is None:
                    with self._store.use_journal_reservation(pending.reservation_owner):
                        emit = await self._journal_core_transition(
                            pending.payload, pending.transition, pending.update
                        )
                    # Read the latest pending entry after the write in case a
                    # cancelled drive attached ``acknowledge_action`` while the
                    # write ran, and record ``journal_outcome`` before the ack
                    # so an ack-only retry skips re-journaling (see
                    # ``_JournaledProcessCoreInput``).
                    outcome = _JournaledProcessCoreInput(emit_event=emit)
                    current = self._pending_process_core_input
                    if current is not None and current.completed is pending.completed:
                        active = replace(current, journal_outcome=outcome)
                        self._pending_process_core_input = active
                    else:
                        active = replace(active, journal_outcome=outcome)
                if active.acknowledge_action is not None:
                    await self._acknowledge_process_result_applied(
                        *active.acknowledge_action
                    )
            except Exception:
                logger.warning("background_process.operation_failed")
                if reraise:
                    self._ensure_terminal_retry(immediate=False)
                    raise
                return None
            self._complete_pending_process_core_input(pending)
            return outcome.emit_event

        return await finish_despite_cancellation(
            _attempt(), name=f"process-core-durability-retry-{pending.payload.input_id}"
        )

    async def _retry_pending_process_core_input_from_loop(
        self, pending: _PendingProcessCoreInput
    ) -> bool:
        emit = await self._commit_pending_process_core_input(pending, reraise=False)
        if emit is None:
            return False
        if emit:
            try:
                await self._emit_projection_event(pending.update)
            except Exception:
                logger.exception(
                    "Failed to emit a committed process projection event",
                    extra={"session_id": self._store.session_id},
                )
        return True

    async def _retry_pending_process_core_input_once(
        self, pending: _PendingProcessCoreInput
    ) -> None:
        if pending.completed.done():
            return
        emit = await self._commit_pending_process_core_input(pending, reraise=True)
        if emit:
            await self._emit_projection_event(pending.update)

    async def _wait_for_pending_process_core_input(
        self, pending: _PendingProcessCoreInput
    ) -> None:
        self._ensure_terminal_retry(immediate=True)
        # ``pending.completed`` is shared by every waiter on this input, so it
        # must stay shielded: cancelling one waiter (even twice) must never
        # cancel the shared future for the other waiters.
        await asyncio.shield(pending.completed)

    def _complete_pending_process_core_input(
        self, pending: _PendingProcessCoreInput
    ) -> None:
        self._replayed_transition = _pending_transition_after(
            self._replayed_transition, pending.transition
        )
        if not pending.completed.done():
            pending.completed.set_result(None)
        current = self._pending_process_core_input
        if (
            pending.wait_for_completion
            and current is not None
            and current.completed is pending.completed
        ):
            self._pending_process_core_input = None

    async def _record_projection_update(self, update: ProjectionUpdate) -> None:
        journal: Awaitable[bool] = self._journal_projection_update(update)
        if update.delta is not None:
            # The projector has already advanced past ``update``: a canceller
            # that abandoned the write would leave it out of the journal while
            # the next delta is diffed from it, and the saved history would
            # lose its entries. The event stays cancellable.
            journal = finish_despite_cancellation(
                journal, name=f"projection-journal-{self._store.session_id}"
            )
        if await journal:
            await self._emit_projection_event(update)

    async def _journal_projection_update(self, update: ProjectionUpdate) -> bool:
        """Journal ``update`` and make it the published view.

        Returns whether its event is still to be emitted: False when the store
        already held this advance. The caller finishes it despite cancellation.
        """
        delta = update.delta
        if delta is None:
            # In-memory advance: no journal write, and no store read to decide
            # on one. Both are per-fragment costs on the live provider stream.
            self._published = update.projection
            return True
        effective = (await asyncio.to_thread(self._store.load)).projection_state
        if effective.watermark >= update.projection.watermark:
            if (
                effective.watermark == update.projection.watermark
                and effective.snapshot != update.journaled_snapshot
            ):
                raise RuntimeError("conflicting public projection persistence retry")
            self._projector = self._projector.rebased(effective)
            self._published = self._projector.projection
            return False
        await self._advance_projection(
            update.projection.watermark,
            delta,
            update.journaled_snapshot,
            update.session_api,
        )
        self._published = update.projection
        return True

    async def _emit_projection_event(self, update: ProjectionUpdate) -> None:
        if self._event_sink is not None:
            emitted = self._event_sink(update.event)
            if isinstance(emitted, Awaitable):
                await emitted

    async def _advance_projection(
        self,
        watermark: int,
        delta: ProjectionDelta,
        snapshot: PublicSessionState,
        session_api: SessionApiFactsV1 | None = None,
        *,
        before: ProjectionStateV1 | None = None,
    ) -> None:
        """Journal ``delta``. When the write fails, the next delta describes the
        change from what the journal still holds.

        A caller that applies the input again after a failure passes ``before``,
        the projection before that input: the projector then drops the input,
        so applying it again does not count it twice.
        """
        try:
            await self._write_projection(watermark, delta, snapshot, session_api)
        except Exception as write_error:
            try:
                stored = (await asyncio.to_thread(self._store.load)).projection_state
            except Exception as reload_error:
                # The write error is what the caller must see; a store that
                # cannot be read either is reported alongside it.
                write_error.add_note(
                    f"Reloading the session store after the failed write also "
                    f"failed: {reload_error!r}"
                )
                logger.exception(
                    "Failed to reload the session store after a projection write failed",
                    extra={"session_id": self._store.session_id},
                )
                self._journaled_projection_unknown = True
                if before is not None:
                    self._projector = self._projector.rebased(before)
            else:
                self._journaled_projection_unknown = False
                if before is not None:
                    self._projector = self._projector.rebased(stored)
                else:
                    self._projector.reset_journaled_snapshot(stored.snapshot)
            raise

    async def _write_projection(
        self,
        watermark: int,
        delta: ProjectionDelta,
        snapshot: PublicSessionState,
        session_api: SessionApiFactsV1 | None,
    ) -> None:
        if self._journaled_projection_unknown:
            # ``delta`` was computed against a snapshot the journal may not
            # hold; describe the change from what it does hold instead. A
            # store that still cannot be read raises here, before any write.
            stored = (await asyncio.to_thread(self._store.load)).projection_state
            self._projector.reset_journaled_snapshot(stored.snapshot)
            delta = compute_projection_delta(stored.snapshot, snapshot)
            self._journaled_projection_unknown = False
        await self._advance_projection_durably(watermark, delta, snapshot, session_api)

    async def _advance_projection_durably(
        self,
        watermark: int,
        delta: ProjectionDelta,
        snapshot: PublicSessionState,
        session_api: SessionApiFactsV1 | None,
    ) -> None:
        try:
            await asyncio.to_thread(
                self._store.advance_projection_delta, watermark, delta, session_api
            )
        except JournalRecordExceedsPageError:
            await self._publish_projection_generation(watermark, delta, snapshot)
            return
        except HarnessStoreCapacityError:
            compacted = await self._compact_store(allow_recoverable=True)
            if compacted:
                try:
                    await asyncio.to_thread(
                        self._store.advance_projection_delta,
                        watermark,
                        delta,
                        session_api,
                    )
                except HarnessStoreCapacityError:
                    pass
                else:
                    self._facts.mark_saved(session_api)
                    effective = (
                        await asyncio.to_thread(self._store.load)
                    ).projection_state
                    self._projector = self._projector.rebased(effective)
                    return
            await self._publish_projection_generation(watermark, delta, snapshot)
            return
        self._facts.mark_saved(session_api)
        effective = (await asyncio.to_thread(self._store.load)).projection_state
        self._projector = self._projector.rebased(effective)

    async def _publish_projection_generation(
        self, watermark: int, delta: ProjectionDelta, snapshot: PublicSessionState
    ) -> None:
        # Read on the event loop: the recorder is not thread-safe.
        facts = self._facts.all_facts()
        written = await asyncio.to_thread(
            self._publish_projection_generation_sync, watermark, delta, snapshot, facts
        )
        if written:
            self._facts.mark_saved(facts)

    def _publish_projection_generation_sync(
        self,
        watermark: int,
        delta: ProjectionDelta,
        snapshot: PublicSessionState,
        facts: SessionApiFactsV1 | None,
    ) -> bool:
        """Write a new generation; False when the store already had this advance."""
        stored = self._store.load()
        projection = stored.projection_state
        if projection.watermark >= watermark:
            if projection.watermark != watermark or projection.snapshot != snapshot:
                raise RuntimeError("conflicting public projection persistence retry")
            self._projector = self._projector.rebased(projection)
            return False
        if apply_projection_delta(projection.snapshot, delta) != snapshot:
            raise RuntimeError("projection changed before generation rollover")
        sequence = stored.runtime_state.snapshot_sequence + 1
        projection = projection.model_copy(
            update={
                "snapshot_sequence": sequence,
                "watermark": watermark,
                "snapshot": snapshot,
            }
            | ({"session_api": facts} if facts is not None else {})
        )
        self._write_live_generation(
            stored,
            runtime_state=stored.runtime_state.model_copy(
                update={"snapshot_sequence": sequence}
            ),
            projection_state=projection,
        )
        return True

    def _routed_tool_name(self, model_name: str) -> str:
        """The name history gives the tool Core routes ``model_name`` to, else the name."""
        [key] = self._core.direct_tool_keys([model_name])
        if key is None:
            return model_name
        return RustHarnessHookToolKey.model_validate_json(key).qualified_name

    def _ensure_terminal_projection_retry(self) -> None:
        if (
            self._closed
            or self._closing_starts
            or self._pending_terminal_projection is None
        ):
            return
        if (
            self._terminal_projection_retry_task is None
            or self._terminal_projection_retry_task.done()
        ):
            self._terminal_projection_retry_task = asyncio.create_task(
                self._retry_terminal_projection(),
                name=f"terminal-projection-retry-{self._store.session_id}",
            )

    async def _retry_terminal_projection(self) -> None:
        attempt = 0
        retry_needed = True
        try:
            while (
                not self._closed
                and not self._closing_starts
                and (
                    self._pending_terminal_projection is not None
                    or (retry_needed and self.has_unsettled_failure)
                )
            ):
                delay = _TERMINAL_PROJECTION_RETRY_DELAYS_SECONDS[
                    min(attempt, len(_TERMINAL_PROJECTION_RETRY_DELAYS_SECONDS) - 1)
                ]
                await asyncio.sleep(delay)
                retry_needed = False
                try:
                    cleanup = self._action_cleanup
                    if cleanup is not None and cleanup is not asyncio.current_task():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
                    async with self._lock:
                        if self._closed or self._closing_starts:
                            return
                        if (
                            self._pending_terminal_projection is None
                            and not self.has_unsettled_failure
                        ):
                            return
                        if self.has_unsettled_failure:
                            await self._settle_stranded_turn_locked()
                        else:
                            await self._catch_up_projection()
                        if (
                            self._pending_terminal_projection is None
                            and not self.inspection.pending_actions
                        ):
                            await self._compact_store()
                    await self._reconcile_subagent_receipts()
                    self._notify_work_state_changed()
                except Exception:
                    attempt += 1
                    retry_needed = True
                    will_retry = (
                        not self._closed
                        and not self._closing_starts
                        and (
                            self._pending_terminal_projection is not None
                            or self.has_unsettled_failure
                        )
                    )
                    logger.warning(
                        "Terminal projection catch-up failed; retrying"
                        if will_retry
                        else "Terminal projection post-catch-up compaction failed",
                        exc_info=True,
                        extra={
                            "harness_backend": "unified",
                            "session_id": self._store.session_id,
                            "attempt": attempt,
                        },
                    )
        finally:
            if self._terminal_projection_retry_task is asyncio.current_task():
                self._terminal_projection_retry_task = None

    async def _catch_up_projection(self) -> None:
        if (update := self._pending_terminal_projection) is not None:
            try:
                await finish_despite_cancellation(
                    self._journal_projection_update(update),
                    name=f"terminal-projection-catch-up-{self._store.session_id}",
                )
                # A stale stop does not call interrupt again. Finish the original
                # Turn's receipts before a new command can reuse its action IDs.
                turn = update.projection.snapshot.latest_turn
                if turn is not None and turn.status == "interrupted":
                    await self._close_cancelled_command_receipts()
                elif turn is not None and turn.status == "completed":
                    await self._answer_finished_commands_locked()
                # The failed live append never announced this update. Attached
                # transports need it too, even if a previous retry wrote the delta
                # but failed while settling the receipt or emitting the event.
                await self._emit_projection_event(update)
            except Exception:
                self._ensure_terminal_projection_retry()
                raise
            self._pending_terminal_projection = None
            if not self.inspection.pending_actions:
                await self._compact_store()
        projected_sequence = self._projector.projection.snapshot_sequence
        pending = tuple(
            replayed
            for replayed in self._replayed_core_inputs
            if replayed.sequence > projected_sequence
        )
        for replayed in pending:
            before = self._projector.projection
            update = self._projector.apply(
                _with_unpublished_hook_turn_start(
                    replayed.transition,
                    replayed.pending_before,
                    self._projector.projection.snapshot.latest_turn,
                ),
                observed_at=replayed.observed_at,
                routed_tool_name=self._routed_tool_name,
                approvals=self._unprojected_approvals,
            )
            if update.delta is not None:
                await finish_despite_cancellation(
                    self._advance_projection(
                        update.projection.watermark,
                        update.delta,
                        update.journaled_snapshot,
                        update.session_api,
                        before=before,
                    ),
                    name=f"projection-catch-up-{self._store.session_id}",
                )
            # A failed append rolls back the projection. Retain its approvals for
            # the next recover() on this same Runtime until the delta is durable.
            self._unprojected_approvals.settle(replayed.transition.observations)
        # Replayed inputs were announced before the restart, if at all; they
        # have no events of their own to wait for.
        self._published = self._projector.projection
        self._replayed_core_inputs = ()

    async def _maybe_compact_journal(self) -> None:
        """Fold the journal into a fresh generation before it can reach the cap,
        or before replaying it on reopen would cost more than a fold.

        Runs at the top of ``_apply``, the one boundary where the previous
        transition is fully persisted and no Core input is mid-flight, so folding
        cannot double-apply a journalled input. A process Core input awaiting
        durability or a live Action journal reservation means we are mid-flight;
        skip and retry on a later clean boundary. Most turns reach an idle fold
        long before either mark; it is a safety valve, not routine cost.

        Compaction resets ``_replayed_core_inputs``, so it must only run once
        their transitions are projected. Public entry points drain them via
        ``_catch_up_projection`` before dispatching to ``_apply``; guarding here
        turns that caller contract into a skip rather than silent data loss if a
        future path reaches ``_apply`` with replayed inputs still pending.
        """
        if self._pending_process_core_input is not None:
            return
        if self._store.current_journal_reservation_owner is not None:
            return
        if self._replayed_core_inputs:
            return
        journal_bytes = await asyncio.to_thread(self._store.journal_bytes)
        if (
            journal_bytes < _JOURNAL_COMPACTION_HIGH_WATER_BYTES
            and await asyncio.to_thread(self._journalled_core_inputs)
            < _JOURNAL_COMPACTION_HIGH_WATER_CORE_INPUTS
        ):
            return
        await self._compact_store(allow_recoverable=True)

    def _journalled_core_inputs(self) -> int:
        return sum(
            isinstance(record, CoreInputRecordV1)
            for record in self._store.load().journal
        )

    async def _compact_store(self, allow_recoverable: bool = False) -> bool:
        """Fold the journal on a worker, without letting a canceller abandon it.

        The fold serialises the Core, and a worker thread does not stop when the
        task awaiting it is cancelled: abandoning the await leaves the worker
        holding the Core while ``close`` retires it, and the Core rejects the
        second borrow. The canceller waits for a fold already under way instead.
        """
        # Close may run after a failed live append or a failed replay. In
        # either case folding the older snapshot would erase the missing input.
        if self._pending_terminal_projection is not None or (
            self._replayed_core_inputs
            and self._replayed_core_inputs[-1].sequence
            > self._projector.projection.snapshot_sequence
        ):
            return False
        return await finish_despite_cancellation(
            asyncio.to_thread(self._compact_store_sync, allow_recoverable),
            name=f"journal-fold-{self._store.session_id}",
        )

    def _compact_store_sync(self, allow_recoverable: bool = False) -> bool:
        started = time.perf_counter()
        stored = self._store.load()
        runtime_state = stored.runtime_state.model_copy(
            update={"pending_transition": self._pending_transition_for_generation()}
        )
        if not allow_recoverable and runtime_state.unsettled_work(
            besides_running_processes=True
        ):
            return False
        if not stored.journal:
            return False
        journal_bytes = self._store.journal_bytes()
        sequence = stored.runtime_state.snapshot_sequence
        self._write_live_generation(
            stored,
            runtime_state=runtime_state.model_copy(
                update={"snapshot_sequence": sequence}
            ),
            projection_state=stored.projection_state.model_copy(
                update={"snapshot_sequence": sequence}
            ),
        )
        published = self._store.last_publication
        refreshed = self._store.load()
        record_session_operation(
            time.perf_counter() - started,
            operation="compaction",
            outcome="success",
            source_backend="unified",
        )
        logger.info(
            "Unified session compaction completed",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "store_format": "mistral.vibe.unified-session-store/v1",
                "generation": refreshed.manifest.generation,
                "recovery_journal_sequence": sequence,
                "recovery_journal_bytes": journal_bytes,
                # Chunks written stays near zero as a session grows unless the
                # transcript is being rewritten rather than appended to, which is
                # the workload where the chunk pool stops paying for itself.
                "pooled_chunks_written": published.written,
                "pooled_chunks_reused": published.reused,
                "pooled_bytes_written": published.bytes_written,
            },
        )
        return True

    def _reject_running_core(self) -> None:
        if self.inspection.status == "running":
            raise HarnessPluginRewriteBusyError(("a turn is running",))

    def _load_quiescent(self) -> StoredSession:
        stored = self._store.load()
        if not stored.runtime_state.quiescent:
            raise HarnessPluginRewriteBusyError(stored.runtime_state.unsettled_work())
        return stored

    def _rewrite_plugins_sync(
        self, plugin_lock: PluginLockV1, config: RustHarnessConfig
    ) -> None:
        config = config.model_copy(
            update={
                "task_id": self._config.task_id,
                "settings": keeping_creation_agent_tools(
                    self._config.settings, config.settings
                ),
            }
        )
        stored = self._load_quiescent()
        sequence = stored.runtime_state.snapshot_sequence
        checkpoint, core_last_input_id = self._capture_core_generation()
        # Building the replacement is the step that rejects a configuration the
        # new plugin set cannot satisfy, so it runs before anything durable is
        # written: a Core that will not build leaves the previous lock recorded.
        # The re-pin can carry other settings than the live Core's, so Core
        # moves the context onto them by the rule a reconfiguration applies:
        # new model facts start the estimate correction over, and are refused
        # when the next Turn could not carry the context under them.
        replacement = restore_core_from_checkpoint(
            config,
            checkpoint,
            resume_input_id=core_last_input_id,
            moved_from=self._config,
        )
        try:
            checkpoint = cast(
                dict[str, JsonValue], json.loads(replacement.checkpoint())
            )
            self._store.write_generation(
                checkpoint=checkpoint,
                runtime_state=stored.runtime_state.model_copy(
                    update={
                        "snapshot_sequence": sequence,
                        "plugin_lock": plugin_lock,
                        "core_last_input_id": core_last_input_id,
                        "idle_starts": self._idle_starts,
                        "core_capabilities": config.capabilities,
                        "core_settings": config.settings,
                        "core_plugins": list(config.plugins),
                        "core_system_instructions": config.system_instructions,
                    }
                ),
                projection_state=stored.projection_state.model_copy(
                    update={"snapshot_sequence": sequence}
                ),
                core_action_ids=self.pending_action_ids,
                unprojected_action_ids=self._unprojected_approvals.action_ids,
            )
        except BaseException:
            replacement.close()
            raise
        refreshed = self._store.load()
        self._replace_core(replacement)
        self._config = config
        self._projector = SessionProjector(refreshed.projection_state, self._facts)
        self._replayed_transition = None
        self._replayed_core_inputs = ()
        self._model_input_resync_required = False
        logger.info(
            "Unified session plugins re-pinned",
            extra={
                "harness_backend": "unified",
                "session_id": self._store.session_id,
                "store_format": "mistral.vibe.unified-session-store/v1",
                "generation": refreshed.manifest.generation,
                "plugin_count": len(plugin_lock.plugins),
            },
        )

    def _guard_open(self) -> None:
        if self._closed:
            raise RuntimeError("The durable session Runtime is closed")


def _process_storage_reservation(
    action: RustRuntimeBuiltinToolCallAction,
    session_id: str,
    processes: list[ManagedProcessV1],
) -> tuple[int, int, str | None]:
    action_bytes = len(
        canonical_json(
            cast(
                JsonValue,
                action.model_dump(mode="json", by_alias=True, exclude_none=True),
            )
        )
    )
    temporary = _PROCESS_ACTION_OVERHEAD_BYTES + action_bytes * 3
    permanent = 0
    process_identifier: str | None = None
    if action.call.name == "process.output":
        temporary += 3 * 64_000
    elif action.call.name == "process.list":
        temporary += 3 * len(
            canonical_json(
                cast(
                    JsonValue,
                    [
                        process.model_dump(mode="json", by_alias=True)
                        for process in processes
                    ],
                )
            )
        )
    elif action.call.name == "process.start":
        process_identifier = process_id(session_id, action.action_id, action.call_id)
        permanent = _PROCESS_LIFETIME_OVERHEAD_BYTES + action_bytes * 2
    return temporary, permanent, process_identifier


def _process_persistence_failure(
    action: RustRuntimeBuiltinToolCallAction, session_id: str
) -> RustEvent:
    if action.call.name == "process.start":
        return process_failed(
            action,
            process_error(
                "process_start_failed",
                "Background process could not be started",
                {
                    "processId": process_id(
                        session_id, action.action_id, action.call_id
                    ),
                    "stage": "persistence",
                },
            ),
        )
    details: JsonObject = {
        "operation": action.call.name.removeprefix("process."),
        "stage": "persistence",
    }
    process_identifier = action.call.arguments.get("processId")
    if isinstance(process_identifier, str):
        details["processId"] = process_identifier
    return process_failed(
        action,
        process_error("process_io_failed", "Background process I/O failed", details),
    )


def _check_context_moves_to_model(
    core: HarnessSession, replayed: RustHarnessConfig, config: RustHarnessConfig
) -> None:
    """Refuse a restore onto model facts Core would not move the context onto.

    Replay runs under the settings the journal was written with, and the new
    settings only reach Core at the next idle point, through the reconfiguration
    that also resets the estimate correction. A Session reopened under other
    model facts would otherwise open and fail later, so a probe moves the
    context onto the new facts now, by the same Core rule, before anything is
    written.
    """
    if replayed.settings.context.model_facts == config.settings.context.model_facts:
        return
    HarnessSession.restore(
        replayed.model_copy(update={"settings": config.settings}).model_dump_json(
            by_alias=True, exclude_none=False
        ),
        core.checkpoint(),
        moved_from_json=replayed.settings.context.model_dump_json(
            by_alias=True, exclude_none=True
        ),
    ).close()


def _rebuilt_core(core: HarnessSession, expected_last_input_id: int) -> HarnessSession:
    """Check that a Core rebuilt from a fresh generation resumed where the live one stood.

    Discarding the resident Core and rebuilding it from the checkpoint just written is
    what proves the generation is self-sufficient. That only holds if the rebuild is
    transparent: the Runtime keeps numbering inputs from the live Core's cursor, so a
    replacement that resumed anywhere else would reject the next input or silently reuse
    an ID the journal already records.
    """
    resumed = RustSessionInspection.model_validate_json(core.inspect()).last_input_id
    if resumed != expected_last_input_id:
        core.close()
        raise RuntimeError(
            f"rebuilt Core resumed at input {resumed}, expected {expected_last_input_id}"
        )
    return core


def _with_pending_notifications(
    checkpoint: dict[str, JsonValue], notifications: Sequence[JsonValue]
) -> dict[str, JsonValue]:
    """``checkpoint`` holding ``notifications`` as pending input, first."""
    if not notifications:
        return checkpoint
    pending = checkpoint.get("pending_input")
    held: list[JsonValue] = list(pending) if isinstance(pending, list) else []
    carried: list[JsonValue] = [
        {"type": "notification", "notification": notification}
        for notification in notifications
    ]
    return {**checkpoint, "pending_input": [*carried, *held]}


def _with_carried_results(
    projection: PublicSessionState,
    notifications: Sequence[JsonValue],
    *,
    observed_at: int,
) -> PublicSessionState:
    """``projection`` with the public entry of each child result among the
    carried ``notifications`` it lacks, after its history.

    The cut that built ``projection`` drops an entry that came after where
    it cuts, and misses one for a result that arrived while it was built;
    the result itself still waits for the next Turn, so its entry stays in
    the history, as for any result received between Turns.
    """
    entries = list(projection.history.entries)
    present = {cast(str, entry.get("id")) for entry in entries}
    added: list[JsonObject] = []
    for notification in notifications:
        entry = agent_result_entry(
            RustHarnessNotification.model_validate(notification),
            session_id=projection.session.id,
            turn_id=None,
            observed_at=observed_at,
        )
        if entry is not None and (entry_id := cast(str, entry["id"])) not in present:
            present.add(entry_id)
            added.append(entry)
    if not added:
        return projection
    return projection.model_copy(
        update={
            "history": projection.history.model_copy(
                update={"entries": [*entries, *added]}
            )
        }
    )


def _runtime_state_for_replaced_context(
    runtime_state: RuntimeStateV3,
) -> RuntimeStateV3:
    """Drop the ledgers that belong to the timeline a replaced context abandons.

    The replacement runs under a fresh task ID, but a rebuilt Core's tool
    Action IDs derive from the model's call IDs, so its new Actions, with the
    provider operations, callbacks and processes named after them, can carry
    identities the old ledgers record. Carried across, such an Action is
    answered by the old timeline's durable record -- the Runtime replays that
    result and never asks the model -- so the ledgers are dropped with the
    turns they describe. Only a quiescent session can get here, so nothing
    being dropped is still in flight and every recorded process has already
    terminated.

    The accepted-input cursor restarts with them. Every other generation write
    carries it forward so its rebuild is transparent; this one is the single place
    the Runtime deliberately begins a new sequence.
    """
    return runtime_state.model_copy(
        update={
            "command_receipts": [],
            "actions": [],
            "callbacks": [],
            "provider_operations": [],
            "processes": [],
            "submitted_process_notifications": [],
            "core_last_input_id": 0,
        }
    )


def _turn_succeeded(turn: PublicTurn | None) -> bool:
    if turn is None or turn.status != "completed":
        return False
    return all(
        reason is None
        for reason in (
            turn.stop_reason,
            turn.skip_reason,
            turn.reject_reason,
            turn.repeated_tool_failure,
        )
    )


def build_terminal_notification(
    process: ManagedProcessV1, *, stopped_by_shutdown: bool = False
) -> RustHarnessNotification:
    if process.status == "running":
        raise ValueError("running process cannot produce a terminal notification")
    level, message = {
        "completed": ("info", f"Background process {process.process_id} completed."),
        "failed": ("error", f"Background process {process.process_id} failed."),
        "stopped": (
            "info",
            f"Background process {process.process_id} stopped because the App"
            " Server shut down or restarted. Start it again if you still need it."
            if stopped_by_shutdown
            else f"Background process {process.process_id} stopped.",
        ),
        # After a crash the process may well still be running.
        "orphaned": (
            "warning",
            "The App Server can no longer manage background process "
            f"{process.process_id} or confirm whether it is running, for example"
            " after it restarted, and its output is unavailable. If you still need"
            " it, check whether it is running before you start it again.",
        ),
    }[process.status]
    if process.released:
        level = "info"
        message = (
            f"Background process {process.process_id} was released at the end of the "
            "headless run. The session no longer manages it or collects its output."
        )
    exit_code = (
        process.exit_code
        if process.status == "completed"
        and process.exit_code is not None
        and -(2**31) <= process.exit_code <= 2**31 - 1
        else None
    )
    return RustHarnessNotification(
        id=f"background-process:{process.process_id}:terminal",
        source=RustBackgroundProcessNotificationSource(
            process_id=process.process_id, status=process.status, exit_code=exit_code
        ),
        level=cast(Literal["info", "warning", "error"], level),
        message=message,
    )


async def _always_wakeable() -> bool:
    return True


async def read_finished_process_output(
    session_root: Path, request: BackgroundProcessOutputRead
) -> BackgroundProcessOutputResult:
    """A page of a finished process's saved output, read from its Session's store.

    Needs no live Runtime, so a Session that is not loaded still serves the
    output of its finished processes. Output that was never saved, as for a
    process that failed to start, or that cannot be trusted is unavailable.
    """
    try:
        output = await asyncio.to_thread(
            ProcessOutputStore.recover, session_root, request.process_id
        )
    except (FileNotFoundError, ValueError):
        return BackgroundProcessOutputUnavailable(process_id=request.process_id)
    except OSError as error:
        raise _output_io_error(request.process_id) from error
    try:
        page = await asyncio.to_thread(
            output.read,
            from_end=request.from_end,
            cursor=request.cursor,
            max_bytes=request.max_bytes,
        )
    except OutputUnavailableError:
        return BackgroundProcessOutputUnavailable(process_id=request.process_id)
    except InvalidCursorError as error:
        raise _invalid_cursor_error(request.process_id, error) from error
    except OSError as error:
        raise _output_io_error(request.process_id) from error
    return _output_available(request.process_id, page, is_final=True)


def _output_available(
    process_id: str, page: OutputPage, *, is_final: bool
) -> BackgroundProcessOutputAvailable:
    return BackgroundProcessOutputAvailable(
        process_id=process_id,
        output_base64=base64.b64encode(page.output).decode("ascii"),
        output_start_cursor=page.output_start_cursor,
        next_cursor=page.next_cursor,
        bytes_available=page.bytes_available,
        has_more=page.has_more,
        truncated_before=page.truncated_before,
        is_final=is_final,
    )


def _invalid_cursor_error(
    process_id: str, error: InvalidCursorError
) -> HarnessSessionError:
    return HarnessSessionError(
        "invalid_cursor",
        "Cursor is outside retained process output",
        details={
            "process_id": process_id,
            "cursor": error.cursor,
            "output_start_cursor": error.output_start_cursor,
            "bytes_available": error.bytes_available,
        },
    )


def _output_io_error(process_id: str) -> HarnessSessionError:
    return HarnessSessionError(
        "process_io_failed",
        "Background process output could not be read",
        details={"process_id": process_id},
    )


def build_rewind_stop_notification(
    process: ManagedProcessV1,
) -> RustHarnessNotification:
    """Tell the model that a rewind stopped a process its kept history started.

    A rewind replaces the context the process's terminal notification was
    waiting in, and the new timeline no longer tracks the process. The model
    still sees the start, so this notification closes it. It has its own ID: its
    message differs from the terminal notification's, and a notification ID
    names one payload.
    """
    terminal = build_terminal_notification(process)
    return RustHarnessNotification(
        id=f"background-process:{process.process_id}:rewind",
        source=terminal.source,
        level=terminal.level,
        message=(
            f"Background process {process.process_id} was stopped when the"
            " conversation was rewound. Start it again if you still need it."
            if process.status == "stopped"
            else terminal.message
        ),
    )


def _harness_process_error(error: ProcessActionError) -> HarnessSessionError:
    details = error.error.details
    return HarnessSessionError(
        error.error.code,
        error.error.message,
        details=details if isinstance(details, dict) else None,
    )


def _process_not_running(process: ManagedProcessV1) -> RustProtocolError:
    return process_error(
        "process_not_running",
        "Background process is not running",
        {"processId": process.process_id, "status": process.status},
    )


def _process_identity_conflict(
    action: RustRuntimeBuiltinToolCallAction,
    request: ValidatedProcessStart | ValidatedProcessWrite | ValidatedProcessStop,
) -> RustProtocolError:
    return process_error(
        "process_identity_conflict",
        "Process operation identity conflicts with an earlier request",
        {"actionId": action.action_id, "processId": request.process_id},
    )


def _effect_recovery_error(
    action: RustRuntimeBuiltinToolCallAction,
    process_id: str,
    operation: Literal["start", "write", "stop"],
    status: str,
    exit_code: int | None,
    message: str,
) -> RustProtocolError:
    return process_error(
        "effect_recovery_failed",
        message,
        {
            "actionId": action.action_id,
            "processId": process_id,
            "operation": operation,
            "status": status,
            "exitCode": exit_code,
        },
    )


def _stop_result(process: ManagedProcessV1) -> JsonObject:
    return {
        "processId": process.process_id,
        "status": process.status,
        "exitCode": process.exit_code if process.status == "completed" else None,
    }


def _timestamp(minimum: str | None = None) -> str:
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return max(now, minimum) if minimum is not None else now


def _context_compaction_response(transition: RustSessionTransition) -> JsonValue:
    terminal = [
        observation
        for observation in transition.observations
        if isinstance(
            observation,
            RustContextCompactedObservation | RustContextCompactionFailedObservation,
        )
        and observation.trigger == "manual"
    ]
    if len(terminal) != 1:
        raise RuntimeError(
            "manual context compaction has no single terminal observation"
        )
    observation = terminal[0]
    if isinstance(observation, RustContextCompactedObservation):
        return {"type": "succeeded", "summary": observation.summary}
    return {
        "type": "failed",
        "error": cast(
            JsonValue,
            observation.error.model_dump(mode="json", by_alias=True, exclude_none=True),
        ),
    }


def _parse_context_compaction_response(response: JsonValue) -> ContextCompactionResult:
    if not isinstance(response, dict):
        raise RuntimeError("stored context-compaction response is not an object")
    result_type = response.get("type")
    if result_type == "succeeded":
        summary = response.get("summary")
        if not isinstance(summary, str) or not summary:
            raise RuntimeError("stored context-compaction response has no summary")
        return ContextCompactionSuccess(summary=summary)
    if result_type == "failed":
        return ContextCompactionFailure(
            error=RustProtocolError.model_validate(response.get("error"))
        )
    raise RuntimeError("stored context-compaction response has an unknown result type")


def _capability_reconfigure_params(
    capabilities: RustHarnessCapabilitySet, revision: str
) -> dict[str, JsonValue]:
    return {
        "revision": revision,
        "capabilities": cast(
            JsonValue,
            capabilities.model_dump(mode="json", by_alias=True, exclude_none=True),
        ),
    }


def _configuration_reconfigure_params(
    config: RustHarnessConfig,
) -> dict[str, JsonValue]:
    return {
        "systemInstructions": config.system_instructions,
        "settings": cast(
            JsonValue,
            config.settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        ),
        "capabilities": cast(
            JsonValue,
            config.capabilities.model_dump(
                mode="json", by_alias=True, exclude_none=True
            ),
        ),
        "plugins": cast(
            JsonValue,
            [
                plugin.model_dump(mode="json", by_alias=True, exclude_none=True)
                for plugin in config.plugins
            ],
        ),
    }


def request_image_limit(context: RustContextSettings, purpose: str) -> int | None:
    """The most images ``context`` lets a request of ``purpose`` hold; ``None`` when
    it states none. A compaction request reads the compaction model's limit, as Core
    does.
    """
    if purpose == "compaction":
        return context.compaction_model_max_images or context.model_facts.max_images
    return context.model_facts.max_images


def _context_measurement_changed(
    previous: RustContextSettings, current: RustContextSettings
) -> bool:
    """Whether a move between these settings changes the model facts, the
    compaction model's window or the image delivery, the change after which
    Core drops its context measurement.
    """
    return (
        previous.model_facts != current.model_facts
        or previous.compaction_model_window != current.compaction_model_window
        or _image_delivery(previous) != _image_delivery(current)
    )


def _image_delivery(context: RustContextSettings) -> tuple[bool, bool, int | None]:
    """Whether the agent model and the compaction model each read images, and the
    compaction model's image limit (the agent's is in the model facts).
    """
    compaction = context.compaction_model_input_modalities
    agent_images = "image" in context.model_facts.input_modalities
    return (
        agent_images,
        agent_images if compaction is None else "image" in compaction,
        context.compaction_model_max_images or context.model_facts.max_images,
    )


def _settings_reconfigure_params(settings: RustHarnessSettings) -> dict[str, JsonValue]:
    return {
        "settings": cast(
            JsonValue,
            settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        )
    }


def _plugin_reconfigure_params(
    plugins: Sequence[RustPluginContextDefinition],
) -> dict[str, JsonValue]:
    return {
        "plugins": cast(
            JsonValue,
            [
                plugin.model_dump(mode="json", by_alias=True, exclude_none=True)
                for plugin in plugins
            ],
        )
    }


def _settings_reconfigure_command(params: dict[str, JsonValue]) -> RustReconfigureEvent:
    settings = parse_stored_settings(params.get("settings"))
    return RustReconfigureEvent(changes=[RustSettingsChange(value=settings)])


def _instructions_reconfigure_command(
    params: dict[str, JsonValue],
) -> RustReconfigureEvent:
    return RustReconfigureEvent(
        changes=[
            RustSystemInstructionsChange(
                value=_STRING_ADAPTER.validate_python(params.get("systemInstructions"))
            )
        ]
    )


def _plugin_reconfigure_command(params: dict[str, JsonValue]) -> RustReconfigureEvent:
    plugins = _PLUGIN_CONTEXTS_ADAPTER.validate_python(params.get("plugins"))
    return RustReconfigureEvent(changes=[RustPluginsChange(value=plugins)])


def _configuration_reconfigure_command(
    params: dict[str, JsonValue],
) -> RustReconfigureEvent:
    return RustReconfigureEvent(
        changes=[
            RustSystemInstructionsChange(
                value=_STRING_ADAPTER.validate_python(params.get("systemInstructions"))
            ),
            RustSettingsChange(value=parse_stored_settings(params.get("settings"))),
            RustCapabilitiesChange(
                value=RustHarnessCapabilitySet.model_validate(
                    params.get("capabilities")
                )
            ),
            RustPluginsChange(
                value=_PLUGIN_CONTEXTS_ADAPTER.validate_python(params.get("plugins"))
            ),
        ]
    )


def _capability_revision(capabilities: RustHarnessCapabilitySet) -> str:
    return sha256_json(
        cast(
            JsonValue,
            capabilities.model_dump(mode="json", by_alias=True, exclude_none=True),
        )
    )


def _capability_reconfigure_command(
    params: dict[str, JsonValue],
) -> RustReconfigureEvent:
    capabilities = RustHarnessCapabilitySet.model_validate(params.get("capabilities"))
    return RustReconfigureEvent(changes=[RustCapabilitiesChange(value=capabilities)])


class _RestoredActions:
    """Tells recovery once the restored Turn has moved on to new work.

    The Actions restored from the store resolve before the ones they lead to.
    A Turn that ended with them is released by whoever restored it, once the
    Session is settled, so no new Turn starts on the configuration it restored.
    """

    def __init__(self, resolved: asyncio.Event | None) -> None:
        self._resolved = resolved
        self._pending: frozenset[str] = frozenset()

    def started(self, in_flight: Mapping[str, object], *, recovering: bool) -> None:
        if self._resolved is None:
            return
        if recovering:
            self._pending = frozenset(in_flight)
        if in_flight and self._pending.isdisjoint(in_flight):
            self._resolved.set()
            self._resolved = None


def _action_kind(
    action: RustAction,
) -> Literal[
    "completion", "tool", "hook", "process", "callback", "child", "filesystem"
]:
    if isinstance(action, RustLLMCallAction):
        return "completion"
    if isinstance(action, RustHookCallActionBase):
        return "hook"
    if isinstance(action, RustFilesystemAction):
        return "filesystem"
    if isinstance(action, RustRuntimeBuiltinToolCallAction):
        if action.call.name.startswith("process."):
            return "process"
        # Deprecated: `subagent.` is the retired prefix of `agents.`, kept only
        # for Actions restored from earlier sessions.
        if action.call.name.startswith(("agents.", "subagent.")):
            return "child"
    return "tool"


def _sent_again_on_recovery(durable: RuntimeActionV1) -> bool:
    """A model call a stop or a crash left without a result."""
    return durable.kind == "completion" and durable.state in {"pending", "running"}


def _asked_again_on_recovery(
    durable: RuntimeActionV1,
    runtime_state: RuntimeStateV3,
    *,
    provided_tool: Callable[[str], bool],
) -> bool:
    """A model call, a question, a provided tool call ``provided_tool`` names by
    its group, or a tool waiting on its approval, that a stop or a crash left
    without a result.
    """
    if durable.state not in {"pending", "running"}:
        return False
    if _sent_again_on_recovery(durable) or _requests_user_question(durable.request):
        return True
    request = durable.request
    if not isinstance(request, dict):
        return False
    call = request.get("call")
    if (
        request.get("type") == "provided_tool_call"
        and isinstance(call, dict)
        and isinstance(group_name := call.get("group_name"), str)
        and provided_tool(group_name)
    ):
        return True
    call_id = request.get("call_id")
    return (
        isinstance(call_id, str)
        and _pending_approval_callback(
            runtime_state.callbacks, cast(str | None, request.get("turn_id")), call_id
        )
        is not None
    )


def _names_approval_of(callback_id: str, call_id: str) -> bool:
    """Whether ``callback_id`` is ``approval-<call_id>``, bare or with the
    random suffix: never the approval of a call ``call_id`` only prefixes.
    """
    prefix = f"approval-{call_id}"
    if callback_id == prefix:
        return True
    suffix = callback_id.removeprefix(f"{prefix}-")
    return suffix != callback_id and _CALLBACK_ID_SUFFIX.fullmatch(suffix) is not None


def _pending_approval_callback(
    callbacks: Sequence[RuntimeCallbackV1], turn_id: str | None, call_id: str
) -> RuntimeCallbackV1 | None:
    for callback in callbacks:
        if (
            callback.kind == "approval"
            and callback.state == "pending"
            and callback.routing.get("turnId") == turn_id
            and _names_approval_of(callback.callback_id, call_id)
        ):
            return callback
    return None


_CARRIED_ON_BY_RECOVERY = frozenset({"idempotent_retry", "reconcile", "redeliver"})


def _is_model_wait(action: RustAction) -> TypeGuard[RustRuntimeBuiltinToolCallAction]:
    return (
        isinstance(action, RustRuntimeBuiltinToolCallAction)
        and action.call.name == "self.wait"
    )


def _is_pending_model_wait(pending: RustPendingAction) -> bool:
    return (
        isinstance(pending, RustPendingRuntimeBuiltinToolCallAction)
        and pending.name == "self.wait"
    )


def _asked_again_after_restart(action: RustAction) -> bool:
    return isinstance(action, RustLLMCallAction) or (
        isinstance(action, RustProvidedToolCallAction)
        and _is_user_question(action.call.group_name, action.call.tool_name)
    )


def _never(_group_name: str) -> bool:
    return False


def _requests_user_question(request: JsonValue) -> bool:
    if not isinstance(request, dict) or request.get("type") != "provided_tool_call":
        return False
    call = request.get("call")
    return isinstance(call, dict) and _is_user_question(
        call.get("group_name"), call.get("tool_name")
    )


USER_QUESTION_GROUP = "ui"
USER_QUESTION_TOOL = "ask_user_question"


def _is_user_question(group_name: object, tool_name: object) -> bool:
    return group_name == USER_QUESTION_GROUP and tool_name == USER_QUESTION_TOOL


# The random part ``_unique_callback_id`` appends to a callback ID.
_CALLBACK_ID_SUFFIX = re.compile(r"[0-9a-f]{8}")
_UNDRIVABLE_LEFT_TURN = "Interrupted: nothing was left to resume after the restart"
_RESUMED_TURN_NOTE = (
    "The app restarted while you were working, and this turn was resumed: a"
    " request or tool cut by the restart may have been sent or run again, or"
    " left incomplete. Check the current state before repeating actions."
)
_RESUMED_MODEL_CALL_NOTE = (
    "The app restarted while a model request was in flight; this turn was"
    " resumed and that request sent again. Any response to it, and any tools"
    " that response called, came after this restart."
    " Check the current state before repeating actions."
)


def _resumed_turn_note(
    pending: Sequence[RustPendingAction], actions: Sequence[RuntimeActionV1]
) -> str:
    """The note for a resumed turn: the model-call one when the restart cut an
    agent model call that goes out again, the general one otherwise. A call
    whose answer was stored before the restart is redelivered, not sent again,
    and a compaction call answers with a summary, not a response.

    The choice is made before recovery drives the call, so it is a forecast:
    a budget stop, a non-retryable provider error or a user interrupt can end
    the resend with no response, hence "any response" in the note. Each
    restart adds its own note, so "this restart" is the one that note follows.

    A pending agent model call is always alone: Core's awaiting-completion
    phase holds just that call (``pending_actions`` in Core's ``state.rs``),
    so no cut tool shares the turn with it.
    """
    durable = {action.action_id: action for action in actions}
    for action in pending:
        if (
            not isinstance(action, RustPendingCompletionAction)
            or action.purpose != "agent"
        ):
            continue
        stored = durable.get(action.action_id)
        if stored is None or _sent_again_on_recovery(stored):
            return _RESUMED_MODEL_CALL_NOTE
    return _RESUMED_TURN_NOTE


def _recovery_mode(action: RustAction) -> RecoveryMode:
    kind = _action_kind(action)
    if kind == "completion":
        # Kept for older readers, which fail it; ``_recover`` sends it again.
        return "reconnect_or_fail"
    if kind in {"process", "child"}:
        return "reconcile"
    if kind == "filesystem":
        return "idempotent_retry"
    if _is_model_wait(action):
        # Recovery waits on until the wait's own deadline.
        return "reconcile"
    return "fail"


def _no_approval_record(_action_id: str) -> ApprovalRecordV1 | None:
    return None


async def _unavailable_action(action: RustAction) -> RustEvent:
    return _failed_action_event(
        action, "No Runtime adapter is configured for this action"
    )


async def _cancel_tasks(tasks: Sequence[asyncio.Task[RustEvent]]) -> None:
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _event_for_abandoned_action(
    action: RustAction, recorded: RuntimeActionV1
) -> RustEvent:
    """The event that releases a reservation without denying a stored success.

    ``process.start`` completes its barrier from this event's type. A synthetic
    failure reports a start Core already accepted as cancelled.
    """
    if recorded.state == "succeeded":
        event = _stored_tool_success(recorded)
        if event is not None:
            return event
        if (
            isinstance(action, RustRuntimeBuiltinToolCallAction)
            and action.call.name == "process.start"
        ):
            return process_succeeded(action, {"status": "running"})
    return _failed_action_event(action, "Action cancelled")


def _stored_tool_success(recorded: RuntimeActionV1) -> RustToolSucceededEvent | None:
    if not isinstance(recorded.result, dict):
        return None
    try:
        event = _EVENT_ADAPTER.validate_python(stored_reply(recorded.result))
    except Exception:
        return None
    if isinstance(event, RustToolSucceededEvent):
        return event
    return None


def _failed_action_event(action: RustAction, reason: str | Exception) -> RustEvent:
    message = (
        reason if isinstance(reason, str) else str(reason) or type(reason).__name__
    )
    error = RustProtocolError(
        code="effect_recovery_failed", message=message, retryable=False, details=None
    )
    if isinstance(action, RustLLMCallAction):
        return RustCompletionFailedEvent(action_id=action.action_id, error=error)
    if isinstance(action, RustHookCallActionBase):
        return RustHookFailedEvent(action_id=action.action_id, error=error)
    if isinstance(
        action, RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction
    ):
        return RustToolFailedEvent(
            action_id=action.action_id,
            call_id=action.call_id,
            result=RustToolFailureResult(error=error),
        )
    if isinstance(action, RustFilesystemAction):
        return RustFilesystemFailedEvent(action_id=action.action_id, error=error)
    raise TypeError(f"Unsupported action type: {type(action).__name__}")


@dataclass(frozen=True, slots=True)
class _IdleStartsUpdate:
    idle_starts: IdleStartsV1
    automatic_turn_id: str | None
    turn_started: bool = False
    reset: bool = False


def _replay_idle_starts(
    stored: StoredSession,
    transitions: Sequence[RustSessionTransition],
    *,
    holds_after_stop: bool,
) -> tuple[IdleStartsV1, str | None]:
    """Reconstruct ``IdleStartsV1`` and active automatic turn ID from a generation and journal."""
    idle_starts = stored.runtime_state.idle_starts
    pending = stored.runtime_state.pending_transition
    automatic_turn_id = (
        pending.turn.turn_id
        if idle_starts.last_turn_automatic
        and pending is not None
        and isinstance(pending.turn, RustRunningTurn)
        else None
    )
    records = tuple(
        record for record in stored.journal if isinstance(record, CoreInputRecordV1)
    )
    for record, transition in zip(records, transitions, strict=True):
        update = _idle_starts_after(
            idle_starts,
            automatic_turn_id,
            record.payload.input.command,
            transition,
            holds_after_stop=holds_after_stop,
        )
        idle_starts = update.idle_starts
        automatic_turn_id = update.automatic_turn_id
    return idle_starts, automatic_turn_id


def _idle_starts_after(
    idle_starts: IdleStartsV1,
    automatic_turn_id: str | None,
    command: RustEvent,
    transition: RustSessionTransition,
    *,
    holds_after_stop: bool,
) -> _IdleStartsUpdate:
    """Advance idle-start tracking for one accepted Core command and transition."""
    next_idle_starts = idle_starts
    next_automatic_turn_id = automatic_turn_id
    turn_started = False
    reset = False

    if isinstance(command, RustContextInputEvent):
        if command.mode == "queue":
            turn_started = True
            if not command.content:
                next_automatic_turn_id = command.turn_id
                next_idle_starts = next_idle_starts.model_copy(
                    update={"last_turn_automatic": True}
                )
            else:
                reset = True
        elif command.mode == "steer":
            reset = True
    elif (
        isinstance(command, RustUserMessageEvent | RustAgentMessageEvent)
        and command.mode == "queue"
    ):
        turn_started = True
        reset = True

    for observation in transition.observations:
        if isinstance(observation, RustTurnStartedObservation):
            turn_started = True
            if observation.turn_id != next_automatic_turn_id:
                reset = True
        elif isinstance(observation, RustTurnSteeringReceivedObservation):
            reset = True

    if reset:
        next_automatic_turn_id = None
        next_idle_starts = next_idle_starts.model_copy(
            update={"last_turn_automatic": False, "held_by_interrupt": False}
        )

    if (
        holds_after_stop
        and isinstance(command, RustInterruptEvent)
        and command.reason not in {_UNDRIVABLE_LEFT_TURN, "token_limit", "price_limit"}
    ):
        next_idle_starts = next_idle_starts.model_copy(
            update={"held_by_interrupt": True}
        )

    return _IdleStartsUpdate(
        idle_starts=next_idle_starts,
        automatic_turn_id=next_automatic_turn_id,
        turn_started=turn_started,
        reset=reset,
    )


def _pending_transition_after(
    previous: RustSessionTransition | None, transition: RustSessionTransition
) -> RustSessionTransition:
    """The transition to recover from once Core has returned ``transition``.

    Core names an Action it still holds with ``keep``, which carries the ID and
    not the request. An Action dispatched by an earlier transition can be kept
    before the Runtime records its intent: a write that fails between the two
    leaves no other record of the request. The transition the Runtime recovers
    from therefore carries forward the request of every Action it keeps, so
    recovery can still run an Action that never started.

    A model-input refresh names only the Action it rebuilds, so it replaces
    that Action's request and leaves the other Actions the previous transition
    holds in place.
    """
    if previous is None or not isinstance(transition.next, RustActionsNextAction):
        return transition
    if not isinstance(previous.next, RustActionsNextAction):
        return transition
    if all(
        isinstance(directive, RustRefreshActionDirective)
        for directive in transition.next.directives
    ):
        refreshed = {action.action_id: action for action in transition.actions}
        return previous.model_copy(
            update={
                "next": RustActionsNextAction(
                    directives=[
                        _with_request(directive, refreshed)
                        for directive in previous.next.directives
                    ]
                )
            }
        )
    held = {action.action_id: action for action in previous.actions}
    directives = [
        _with_request(directive, held)
        if isinstance(directive, RustKeepActionDirective)
        else directive
        for directive in transition.next.directives
    ]
    if directives == transition.next.directives:
        return transition
    return transition.model_copy(
        update={"next": RustActionsNextAction(directives=directives)}
    )


def _with_unpublished_hook_turn_start(
    transition: RustSessionTransition,
    pending_before: RustSessionTransition | None,
    latest_turn: PublicTurn | None,
) -> RustSessionTransition:
    """``transition``, opening first a Turn whose pre-agent Hook was pending, unpublished.

    Core reports a Turn's start with its Hook's Action, so the projection opens the
    Turn then. A session saved by a Harness release before ADR 0046 holds such a Turn
    unpublished, with its start message in the Hook's request, and Core will not
    report its start again: the Turn opens before whatever this transition does to it.
    TODO(once sessions saved by Harness releases before ADR 0046 are no longer resumed): remove.
    """
    if pending_before is None:
        return transition
    for action in pending_before.actions:
        if not isinstance(action, RustPreAgentTurnHookAction):
            continue
        if latest_turn is not None and latest_turn.id == action.turn_id:
            return transition
        if any(
            isinstance(observation, RustTurnStartedObservation)
            and observation.turn_id == action.turn_id
            for observation in transition.observations
        ):
            return transition
        started = RustTurnStartedObservation(
            turn_id=action.turn_id,
            content=action.input.user_content,
            input_kind=action.input.input_kind,
        )
        return transition.model_copy(
            update={"observations": [started, *transition.observations]}
        )
    return transition


def _with_request(
    directive: RustActionDirective, requests: Mapping[str, RustAction]
) -> RustActionDirective:
    action_id = (
        directive.action_id
        if isinstance(directive, RustKeepActionDirective)
        else directive.action.action_id
    )
    request = requests.get(action_id)
    if request is None:
        return directive
    return RustDispatchActionDirective(action=request)


def _unstarted_action_failure(pending: RustPendingAction) -> RustEvent | None:
    """The failure that settles an Action no record can rebuild, or None for a
    model call, which Core rebuilds on request.
    """
    error = RustProtocolError(
        code="effect_recovery_failed",
        message=(
            "The session was interrupted before it started this action, "
            "and its request was not saved. Run it again if it is still needed."
        ),
        retryable=False,
        details=None,
    )
    if isinstance(pending, RustPendingCompletionAction):
        return None
    if isinstance(pending, RustPendingHookCallAction):
        return RustHookFailedEvent(action_id=pending.action_id, error=error)
    if isinstance(pending, RustPendingFilesystemAction):
        return RustFilesystemFailedEvent(action_id=pending.action_id, error=error)
    return RustToolFailedEvent(
        action_id=pending.action_id,
        call_id=pending.call_id,
        result=RustToolFailureResult(error=error),
    )


def action_from_recovery_state(action: RuntimeActionV1) -> RustAction:
    # Only an entry from a generation that pruned bodies can carry a pruned
    # request, dropped once Core no longer held the Action, and Core can only keep
    # Actions it already held, so reaching here with one is a storage bug rather
    # than a digest mismatch. Say so plainly instead of blaming the digest.
    if action.request_pruned:
        raise ValueError("Durable action request was pruned and cannot be recovered")
    if action.request_sha256 != _sha256_request(action.request):
        raise ValueError("Durable action request digest does not match its content")
    return _ACTION_ADAPTER.validate_python(action.request)


def _sha256_request(value: JsonValue) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(value)).hexdigest()


__all__ = [
    "USER_QUESTION_GROUP",
    "USER_QUESTION_TOOL",
    "ActionExecutor",
    "ActionRecoverer",
    "ContextReplacementRefusedError",
    "DurableCommandResult",
    "DurableSessionRuntime",
    "EventSink",
    "action_from_recovery_state",
    "build_rewind_stop_notification",
    "build_terminal_notification",
]


def is_image_block(block: object) -> bool:
    """Whether `block` is an image block, or an embedded resource that holds an image.

    The media type is read by `is_image_media_type`: Core's `embedded_image` rule.
    """
    if isinstance(block, RustImageContentBlock):
        return True
    return (
        isinstance(block, RustEmbeddedResourceContentBlock)
        and isinstance(block.resource, RustBlobResourceContents)
        and is_image_media_type(block.resource.mime_type)
    )
