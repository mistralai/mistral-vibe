"""Durable parent-side orchestration for Core stateful-subagent Actions."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import difflib
import logging
from pathlib import Path
import time
from typing import Literal, Protocol, cast

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import JsonValue, ValidationError

from mistralai_vibe_local_harness._deprecated_tools import deprecated_tool_failure
from mistralai_vibe_local_harness.protocol import (
    DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES,
    JsonObject,
    RustEvent,
    RustFailTurnEvent,
    RustHarnessConfig,
    RustHarnessNotification,
    RustProtocolError,
    RustRuntimeBuiltinToolCallAction,
    RustSubagentNotificationSource,
    RustToolSucceededEvent,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe._errors import HarnessStaleTurnError
from mistralai_vibe_local_harness.vibe._observability import (
    add_subagent_active_turns,
    add_subagent_recovery_failure,
    record_subagent_notification_lag,
    record_subagent_operation,
)
from mistralai_vibe_local_harness.vibe._storage import (
    ChildStopV1,
    RuntimeStateV3,
    sha256_json,
)
from mistralai_vibe_local_harness.vibe._subagents._closed_log import (
    ClosedSubagentLog,
    known_child_records,
)
from mistralai_vibe_local_harness.vibe._subagents._core_adapter import (
    CORE_AGENT_TOOL_NAMES,
    controller_action,
    core_failure,
    core_list_configs_output,
    core_list_output,
)
from mistralai_vibe_local_harness.vibe._subagents._host import (
    ChildHostClosedError,
    ChildSessionHandle,
    ChildSessionHost,
    ResolvedChildSessionBinding,
)
from mistralai_vibe_local_harness.vibe._subagents._models import (
    AbandoningReceipt,
    ActiveSubagentReceiptState,
    ChildCommandAcceptedReceipt,
    ChildGenerationRef,
    ChildLifecycleState,
    ChildSessionRecord,
    ChildTombstone,
    ChildTurnOutcome,
    CloseCleanupStartedReceipt,
    CloseIdleTarget,
    CloseNotificationCommittedReceipt,
    CloseOutcomeRecordedReceipt,
    CloseRunningTarget,
    CompletedChildTurnOutcome,
    CreationCleanupPendingChild,
    CreationFailedChild,
    DeletingIdleChild,
    DeletingRunningChild,
    FailedChildTurnOutcome,
    FailedReceipt,
    IdleChild,
    InterruptedChildTurnOutcome,
    InterruptTarget,
    PreparedReceipt,
    ReservedChild,
    ResolvedSubagentPolicyCeiling,
    RunningChild,
    SendIntentTarget,
    SendStartTarget,
    SendSteerTarget,
    SessionIdentity,
    SpawnTarget,
    SubagentFailure,
    SubagentLimits,
    SubagentOperationReceipt,
    SubagentOperationTarget,
    SubagentRuntimeState,
    SubagentSessionIdentity,
    SucceededReceipt,
    TurnFailedChild,
    WaitTarget,
)
from mistralai_vibe_local_harness.vibe._subagents._notifications import (
    ParentInputFullError,
    pending_notification,
)
from mistralai_vibe_local_harness.vibe._subagents._operations import (
    CHILD_WATCH_FAILED,
    AgentInput,
    InterruptInput,
    ListInput,
    MessageInput,
    SpawnInput,
    WaitInput,
    child_is_sendable,
    child_session_id,
    child_unavailable_failure,
    error_output,
    failure,
    has_unsettled_child,
    is_unsettled,
    listed_agent,
    live_child_count,
    request_digest,
    running_child_count,
    success_output,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class ParentRuntime(Protocol):
    @property
    def session_id(self) -> str: ...

    @property
    def runtime_state(self) -> RuntimeStateV3: ...

    @property
    def identity(self) -> SessionIdentity: ...

    @property
    def session_root(self) -> Path: ...

    @property
    def config(self) -> RustHarnessConfig: ...

    async def update_runtime_state(
        self, update: Callable[[RuntimeStateV3], RuntimeStateV3]
    ) -> None: ...

    async def deliver_notification(
        self, notification: RustHarnessNotification, *, caused_by_own_stop: bool
    ) -> object:
        """Give the parent ``notification``.

        Raises ``ParentInputFullError`` when the parent holds all the pending
        input it takes until its next commit: the caller keeps the notification
        and delivers it again once that error's event is set.
        """
        ...

    def configure_subagent_controller(self, controller: SubagentController) -> None: ...


@dataclass(frozen=True, slots=True)
class ChildInterruptResult:
    """What a host's interrupt did to one child that was running.

    ``interrupted``: its Turn was interrupted. ``not_running``: it ended on
    its own first. ``failed``: the interrupt raised ``error`` and the child
    may still be running.
    """

    agent_name: str
    child_session_id: str
    outcome: Literal["interrupted", "not_running", "failed"]
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ChildMessageResult:
    """What a host's message did to one child.

    ``started``: the message started a new Turn of the child. ``busy``: the
    child, or the parent's concurrent Turn limit, was running a Turn, so the
    message was not delivered. ``unavailable``: the child cannot take messages
    now, for the reason in ``error``.
    """

    outcome: Literal["started", "busy", "unavailable"]
    error: str | None = None


_BUSY_CHILD_FAILURES = frozenset({"subagent_busy", "subagent_concurrency_limit"})
_RECORD_GRACE_SECONDS = 1.0


class SubagentController:
    """Own the parent graph, receipts, child operations, and notifications."""

    def __init__(
        self,
        *,
        runtime: ParentRuntime,
        child_host: ChildSessionHost,
        bindings: Mapping[str | None, ResolvedChildSessionBinding],
        policy_ceiling: ResolvedSubagentPolicyCeiling,
        limits: SubagentLimits,
        rejected_agent_types: Mapping[str, str] | None = None,
    ) -> None:
        self._runtime = runtime
        self._child_host = child_host
        self._bindings = dict(bindings)
        self._rejected_agent_types = dict(rejected_agent_types or {})
        self._policy_ceiling = policy_ceiling
        self._limits = limits
        self._closed_log = ClosedSubagentLog(runtime.session_root)
        self._graph_lock = asyncio.Lock()
        self._notification_lock = asyncio.Lock()
        self._delivery_retry: asyncio.Task[None] | None = None
        self._delivery_retry_waiting = False
        self._turn_admission_lock = asyncio.Lock()
        self._name_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._watchers: dict[tuple[str, int], asyncio.Task[None]] = {}
        # Watchers currently waiting on ``wait_for_child_generation`` (past
        # ``_open_current_child``) and watchers already saving a finished Turn.
        self._awaiting_watchers: set[tuple[str, int]] = set()
        self._recording_watchers: set[tuple[str, int]] = set()
        self._closing = False
        # Signalled on every commit to the graph, so a waiter re-reads it.
        self._graph_changed = asyncio.Condition()
        # Operations running in this process, Core Actions and the host's own
        # alike, and the abandonments a reconciliation is finishing:
        # reconciliation leaves their receipts alone.
        self._running_operations: set[str] = set()
        self._abandoning_operations: set[str] = set()
        # What close() unloads: a child can leave the state while still loaded.
        self._loaded_children: set[str] = set()
        self._child_host_calls = 0
        self._child_host_idle = asyncio.Condition()

    @classmethod
    async def open(
        cls,
        *,
        runtime: ParentRuntime,
        child_host: ChildSessionHost,
        bindings: Mapping[str | None, ResolvedChildSessionBinding],
        policy_ceiling: ResolvedSubagentPolicyCeiling,
        limits: SubagentLimits | None = None,
        rejected_agent_types: Mapping[str, str] | None = None,
        end_left_turns: str | None = None,
    ) -> SubagentController:
        """``end_left_turns``: end the turns a stopped process left the
        children running, as interrupted with that reason, instead of carrying
        them on.
        """

        def initialize_subagents(state: RuntimeStateV3) -> RuntimeStateV3:
            if isinstance(state.identity, SubagentSessionIdentity):
                raise ValueError(
                    "a depth-one child cannot install a subagent controller"
                )
            if state.subagents is None:
                return state.model_copy(
                    update={
                        "subagents": SubagentRuntimeState(policy_ceiling=policy_ceiling)
                    },
                    deep=True,
                )
            if _same_enforced_policy(state.subagents.policy_ceiling, policy_ceiling):
                return state
            return state.model_copy(
                update={
                    "subagents": state.subagents.model_copy(
                        update={"policy_ceiling": policy_ceiling}, deep=True
                    )
                },
                deep=True,
            )

        await runtime.update_runtime_state(initialize_subagents)
        controller = cls(
            runtime=runtime,
            child_host=child_host,
            bindings=bindings,
            policy_ceiling=policy_ceiling,
            limits=limits or SubagentLimits(),
            rejected_agent_types=rejected_agent_types,
        )
        # Moves the closed children an older build kept in the state to the log.
        await controller._commit(controller._subagents())
        # A recovered notification can immediately ask the model for more child
        # work, so install the controller before replaying any queued delivery.
        runtime.configure_subagent_controller(controller)
        await controller._adopt_current_bindings()
        await controller._preflight_children()
        if end_left_turns is not None:
            await controller._end_left_child_turns(end_left_turns)
        await controller.deliver_pending_notifications()
        controller.start_watchers()
        return controller

    async def rebind_agent_types(
        self,
        bindings: Mapping[str | None, ResolvedChildSessionBinding],
        policy_ceiling: ResolvedSubagentPolicyCeiling,
        *,
        rejected_agent_types: Mapping[str, str] | None = None,
    ) -> None:
        # The ceiling is durable state every live child was admitted under.
        # A plugin re-pin must not silently change it, so a drift there is
        # refused; live policy changes use ``reconfigure_agent_types`` instead.
        async with self._graph_lock:
            if not _same_enforced_policy(self._policy_ceiling, policy_ceiling):
                raise ValueError(
                    "cannot rebind subagent agent types under a different policy ceiling"
                )
            self._bindings = dict(bindings)
            self._rejected_agent_types = dict(rejected_agent_types or {})

    async def reconfigure_agent_types(
        self,
        bindings: Mapping[str | None, ResolvedChildSessionBinding],
        policy_ceiling: ResolvedSubagentPolicyCeiling,
        *,
        rejected_agent_types: Mapping[str, str] | None = None,
    ) -> None:
        """Apply parent policy and child bindings without exposing mixed digests.

        Update every existing child, including idle and reserved children. If
        the Host cannot find a child, retain its stored digests so recovery
        continues to fail closed rather than claiming an unapplied policy.
        """
        async with self._turn_admission_lock, self._graph_lock:
            previous = self._subagents()
            state = previous.model_copy(
                update={"policy_ceiling": policy_ceiling}, deep=True
            )
            # A rollback needs each child's previous binding.
            reversible = [
                name
                for name, child in state.children.items()
                if child.agent_type in self._bindings
            ]
            attempted: list[str] = []
            try:
                await self._adopt_bindings(
                    state, bindings, reversible, attempted=attempted
                )
                if state != previous:
                    await self._commit(state)
            except BaseException as exc:
                # A cancelled write may have committed before raising. Restore
                # both stores, including the child whose update raised.
                for name in reversed(attempted):
                    child = previous.children[name]
                    previous_binding = self._bindings[child.agent_type]
                    try:
                        restored = await self._child_host.reconfigure_child(
                            ChildSessionHandle(session_id=child.child_session_id),
                            previous_binding,
                        )
                        if restored:
                            previous.children[name] = _with_binding(
                                child, previous_binding
                            )
                    except BaseException as rollback_error:
                        exc.add_note(
                            f"Failed to restore child {child.child_session_id}: "
                            f"{rollback_error}"
                        )
                try:
                    await self._commit(previous)
                except BaseException as rollback_error:
                    exc.add_note(
                        f"Failed to restore parent subagent state: {rollback_error}"
                    )
                raise
            self._policy_ceiling = policy_ceiling
            self._bindings = dict(bindings)
            self._rejected_agent_types = dict(rejected_agent_types or {})

    def handles(
        self, action: RustRuntimeBuiltinToolCallAction, *, recovering: bool = False
    ) -> bool:
        return action.call.name in CORE_AGENT_TOOL_NAMES or (
            action.call.name in DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES
        )

    async def execute_core_action(
        self, action: RustRuntimeBuiltinToolCallAction, *, recovering: bool
    ) -> RustEvent:
        if action.call.name in DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES:
            return deprecated_tool_failure(action)
        if action.call.name == "agents.list_configs":
            return self._list_configs(action)
        try:
            adapted = controller_action(action)
        except ValueError as exc:
            return core_failure(action, "agents_invalid_arguments", str(exc))
        event = await self.execute(adapted, recovering=recovering)
        if isinstance(event, RustToolSucceededEvent):
            if action.call.name == "agents.list":
                return _result_event(action, core_list_output(self._subagents()))
            output = event.result.structured_content
            if isinstance(output, dict) and output.get("type") == "error":
                error = output.get("error")
                message = error if isinstance(error, str) else "Agent operation failed"
                code, separator, detail = message.partition(": ")
                return core_failure(
                    action,
                    code if separator else "agents_operation_failed",
                    detail if separator else message,
                )
        return event

    def _list_configs(self, action: RustRuntimeBuiltinToolCallAction) -> RustEvent:
        if action.call.arguments:
            return core_failure(
                action, "agents_invalid_arguments", "list_configs takes no arguments"
            )
        return _result_event(
            action, core_list_configs_output(self._runtime.config, self._bindings)
        )

    async def reconcile_actions(self, pending_action_ids: frozenset[str]) -> None:
        """Prune consumed receipts and finish effects abandoned by Core."""
        abandoning: list[tuple[int, str]] = []
        changed = False
        async with self._graph_lock:
            state = self._subagents()
            for action_id, receipt in tuple(state.operation_receipts.items()):
                if (
                    action_id in pending_action_ids
                    or action_id in self._running_operations
                    or action_id in self._abandoning_operations
                ):
                    continue
                if isinstance(receipt.state, SucceededReceipt | FailedReceipt):
                    del state.operation_receipts[action_id]
                    changed = True
                    continue
                if not isinstance(receipt.state, AbandoningReceipt):
                    receipt.state = AbandoningReceipt(previous=receipt.state)
                    changed = True
                abandoning.append((receipt.admission_sequence, action_id))
            if changed:
                await self._commit(state)
            self._abandoning_operations.update(action_id for _, action_id in abandoning)
        try:
            for _sequence, action_id in sorted(abandoning):
                await self._finish_abandonment(action_id)
        finally:
            self._abandoning_operations.difference_update(
                action_id for _, action_id in abandoning
            )

    async def execute(
        self, action: RustRuntimeBuiltinToolCallAction, *, recovering: bool
    ) -> RustEvent:
        operation = _operation_name(action.call.name)
        started_at = time.perf_counter()
        with tracer.start_as_current_span("subagent_operation") as span:
            span.set_attribute("mistral_ai.vibe_harness.subagent.operation", operation)
            span.set_attribute("mistral_ai.vibe_harness.recovering", recovering)
            self._running_operations.add(action.action_id)
            try:
                event = await self._execute(action, recovering=recovering)
            except BaseException as exc:
                elapsed_s = time.perf_counter() - started_at
                failure_code = type(exc).__name__
                record_subagent_operation(
                    elapsed_s,
                    operation=operation,
                    outcome="failure",
                    recovering=recovering,
                )
                span.set_attribute("mistral_ai.vibe_harness.outcome", "failure")
                span.set_attribute("error.type", failure_code)
                logger.warning(
                    "Unified subagent operation failed unexpectedly",
                    extra={
                        "harness_backend": "unified",
                        "subagent_operation": operation,
                        "subagent_outcome": "failure",
                        "subagent_recovering": recovering,
                        "failure_code": failure_code,
                        "duration_ms": elapsed_s * 1000,
                    },
                    exc_info=exc,
                )
                raise
            finally:
                self._running_operations.discard(action.action_id)
            outcome, failure_code = _event_outcome(event, operation=operation)
            elapsed_s = time.perf_counter() - started_at
            record_subagent_operation(
                elapsed_s, operation=operation, outcome=outcome, recovering=recovering
            )
            span.set_attribute("mistral_ai.vibe_harness.outcome", outcome)
            if failure_code is not None:
                span.set_attribute("error.type", failure_code)
                span.set_status(Status(StatusCode.ERROR))
            if isinstance(event, RustFailTurnEvent):
                add_subagent_recovery_failure(
                    failure_code=event.error.code, phase="action_reconciliation"
                )
            logger.info(
                "Unified subagent operation finished",
                extra={
                    "harness_backend": "unified",
                    "subagent_operation": operation,
                    "subagent_outcome": outcome,
                    "subagent_recovering": recovering,
                    "failure_code": failure_code,
                    "duration_ms": elapsed_s * 1000,
                },
            )
            return event

    async def _execute(  # noqa: PLR0911 - one return per execution outcome
        self, action: RustRuntimeBuiltinToolCallAction, *, recovering: bool
    ) -> RustEvent:
        try:
            digest = request_digest(action)
            receipt = self._subagents().operation_receipts.get(action.action_id)
            if receipt is not None and receipt.request_digest != digest:
                if recovering:
                    return _unsafe_recovery_event(
                        action,
                        "subagent_recovery_receipt_conflict",
                        "Pending subagent Action conflicts with its durable parent receipt",
                    )
                return _result_event(
                    action,
                    error_output(
                        failure(
                            "subagent_operation_conflict",
                            "Subagent Action ID was reused with different arguments",
                            retryable=False,
                        )
                    ),
                )
            if receipt is not None and isinstance(receipt.state, AbandoningReceipt):
                return _unsafe_recovery_event(
                    action,
                    "subagent_recovery_abandonment_conflict",
                    "Pending subagent Action is already being abandoned",
                )
            output, annotations = await self._dispatch(action, receipt)
            return _result_event(action, output, annotations)
        except ValidationError as exc:
            return _result_event(
                action,
                error_output(
                    failure("subagent_invalid_arguments", str(exc), retryable=False)
                ),
            )
        except ExpectedSubagentError as exc:
            return _result_event(action, error_output(exc.failure))
        except UnsafeSubagentRecovery as exc:
            return _unsafe_recovery_event(action, exc.code, str(exc))

    async def wait_until_settled(self) -> None:
        """Return once no child has a spawn or Turn running or a close under way.

        Every child is then idle, failed or closed. A child's late result stays
        queued for the parent; waiting starts no parent Turn. Returns at once
        when the controller is closing.
        """
        async with self._graph_changed:
            await self._graph_changed.wait_for(self._settled)

    async def interrupt_running_children(
        self, reason: str, *, turn_ids: frozenset[str] | None = None
    ) -> tuple[ChildInterruptResult, ...]:
        """Interrupt each child's running Turn on the host's behalf, and
        return one result per child that was running, in name order.

        Each interrupt takes the path a parent's ``interrupt`` call takes, with
        a durable receipt of its own: a process that dies mid-interrupt
        finishes it on restore. A child that ends on its own meanwhile is left
        as it ended, and reported as not running. A child whose interrupt
        raises is reported failed with the error and left running, with its
        receipt, and the others are still interrupted. Does not wait for the
        children to settle. With ``turn_ids``, only the children running those
        Turns are interrupted.
        """
        results: list[ChildInterruptResult] = []
        for agent_name, child in sorted(self._subagents().children.items()):
            if not isinstance(child.state, RunningChild):
                continue
            if turn_ids is not None and child.state.active.turn_id not in turn_ids:
                continue
            operation_key = (
                f"host-interrupt:{child.child_session_id}:"
                f"{child.state.active.generation}"
            )
            try:
                output = await self._interrupt_on_host_behalf(
                    agent_name, operation_key, reason
                )
            except Exception as exc:
                logger.warning(
                    "Could not interrupt subagent %s", agent_name, exc_info=True
                )
                results.append(
                    ChildInterruptResult(
                        agent_name=agent_name,
                        child_session_id=child.child_session_id,
                        outcome="failed",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            interrupted = output == success_output()
            error = output.get("error")
            results.append(
                ChildInterruptResult(
                    agent_name=agent_name,
                    child_session_id=child.child_session_id,
                    outcome="interrupted" if interrupted else "not_running",
                    error=None if interrupted or not isinstance(error, str) else error,
                )
            )
        return tuple(results)

    async def _end_left_child_turns(self, reason: str) -> None:
        # Preflight opened each running child without starting its execution.
        for agent_name, child in sorted(self._subagents().children.items()):
            if not isinstance(child.state, RunningChild):
                continue
            try:
                await self._interrupt_on_host_behalf(
                    agent_name,
                    f"host-interrupt:{child.child_session_id}:"
                    f"{child.state.active.generation}",
                    reason,
                )
            except Exception:
                logger.warning(
                    "Could not end subagent %s's left turn", agent_name, exc_info=True
                )

    async def _interrupt_on_host_behalf(
        self, agent_name: str, operation_key: str, reason: str
    ) -> dict[str, JsonValue]:
        self._running_operations.add(operation_key)
        try:
            result = await self._interrupt_child(
                agent_name,
                operation_key,
                _host_operation_digest("interrupt", agent_name),
                self._subagents().operation_receipts.get(operation_key),
                reason=reason,
            )
        finally:
            self._running_operations.discard(operation_key)
        await self._remove_receipt(operation_key)
        return result

    def child_binding(
        self, child_session_id: str
    ) -> ResolvedChildSessionBinding | None:
        """The binding a child of this parent opens under, or None for another Session."""
        if self._runtime.runtime_state.subagents is None:
            return None
        for child in self.known_child_records():
            if child.child_session_id == child_session_id:
                return self._bindings.get(child.agent_type)
        return None

    async def message_idle_child(
        self,
        child_session_id: str,
        message: str,
        *,
        content_meta: JsonObject | None = None,
    ) -> ChildMessageResult:
        """Start a new Turn of an idle child with ``message``, on the host's behalf.

        Takes the path a parent's ``send_message`` call takes, with a durable
        receipt of its own, except that it never steers: a child running a
        Turn, or one the concurrent Turn limit keeps waiting, is reported
        ``busy`` and left as it is. The child's result reaches the parent like
        any other child result.
        """
        admitted = await self._admit_host_message(child_session_id)
        if isinstance(admitted, ChildMessageResult):
            return admitted
        child, operation_key = admitted
        request = MessageInput(agentName=child.agent_name, message=message)
        self._running_operations.add(operation_key)
        try:
            output = await self._send(
                operation_key,
                _host_operation_digest("send", child.agent_name),
                request,
                None,
                allow_steer=False,
                content_meta=content_meta,
            )
        except HarnessStaleTurnError:
            # The child started a Turn of its own after the check above.
            await self._settle_failed_host_message(operation_key, child.agent_name)
            return ChildMessageResult(
                outcome="busy", error="Subagent is running a Turn"
            )
        except Exception:
            await self._settle_failed_host_message(operation_key, child.agent_name)
            raise
        finally:
            self._running_operations.discard(operation_key)
        await self._remove_receipt(operation_key)
        if output == success_output():
            return ChildMessageResult(outcome="started")
        error = output.get("error")
        message = error if isinstance(error, str) else "Subagent cannot take messages"
        code, _, detail = message.partition(": ")
        if code in _BUSY_CHILD_FAILURES:
            return ChildMessageResult(outcome="busy", error=detail)
        return ChildMessageResult(outcome="unavailable", error=message)

    async def _admit_host_message(
        self, child_session_id: str
    ) -> tuple[ChildSessionRecord, str] | ChildMessageResult:
        """The child and operation key of a host message, or why it cannot go."""
        child = next(
            (
                record
                for record in self._subagents().children.values()
                if record.child_session_id == child_session_id
            ),
            None,
        )
        if child is None:
            return ChildMessageResult(outcome="unavailable", error="Subagent not found")
        if not child_is_sendable(child):
            return ChildMessageResult(
                outcome="unavailable", error=child_unavailable_failure(child).message
            )
        operation_key = (
            f"host-send:{child_session_id}:"
            f"{_require_current_generation(child).generation}"
        )
        if operation_key in self._subagents().operation_receipts:
            # An earlier attempt failed midway and could not be settled at once.
            # Reconciliation settles it; only one path may, so wait for it.
            return ChildMessageResult(
                outcome="busy", error="Subagent is taking an earlier message"
            )
        if isinstance(
            child.state, RunningChild
        ) or await self._child_host.child_turn_in_flight(child_session_id):
            return ChildMessageResult(
                outcome="busy", error="Subagent is running a Turn"
            )
        return child, operation_key

    async def _settle_failed_host_message(
        self, operation_key: str, agent_name: str
    ) -> None:
        """Settle what a failed host message admitted, the way reconciliation
        settles an abandoned parent call, so the next message finds no receipt
        in its way. The key is still a host operation, so reconciliation skips
        it meanwhile. A failure here leaves the receipt to reconciliation; the
        caller's own error is the one it sees.
        """
        try:
            await self._abandon_host_operation(operation_key)
        except Exception:
            logger.warning(
                "Could not settle a failed message to subagent %s",
                agent_name,
                exc_info=True,
            )

    async def _abandon_host_operation(self, operation_key: str) -> None:
        async with self._graph_lock:
            state = self._subagents()
            receipt = state.operation_receipts.get(operation_key)
            if receipt is None:
                return
            if not isinstance(receipt.state, AbandoningReceipt):
                receipt.state = AbandoningReceipt(previous=receipt.state)
                await self._commit(state)
        await self._finish_abandonment(operation_key)

    def _settled(self) -> bool:
        if self._closing:
            return True
        subagents = self._runtime.runtime_state.subagents
        return subagents is None or not has_unsettled_child(subagents)

    async def _watcher_turn_ended(self, key: tuple[str, int]) -> bool:
        """Whether the child Turn watched by ``key`` has already ended."""
        if key in self._recording_watchers:
            return True
        if key not in self._awaiting_watchers:
            # The watcher has not even reached ``wait_for_child_generation``
            # yet (still opening its child): do not let it run while closing,
            # or ``_open_child`` will raise ``subagent controller is closed``
            # and record a spurious ``child_watch_failed`` failure.
            return False
        subagents = self._runtime.runtime_state.subagents
        if subagents is None:
            return False
        child = subagents.children.get(key[0])
        if child is None:
            return False
        try:
            return not await self._child_host.child_turn_in_flight(
                child.child_session_id
            )
        except Exception:
            return False

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        async with self._graph_changed:
            self._graph_changed.notify_all()
        retry, self._delivery_retry = self._delivery_retry, None
        if retry is not None:
            if self._delivery_retry_waiting:
                retry.cancel()
            else:
                await asyncio.wait({retry}, timeout=_RECORD_GRACE_SECONDS)
                retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)
        finishing: list[asyncio.Task[None]] = []
        cancel_now: list[asyncio.Task[None]] = []
        for key, watcher in list(self._watchers.items()):
            if watcher.done():
                continue
            if await self._watcher_turn_ended(key):
                finishing.append(watcher)
            else:
                # Cancel before awaiting ``finishing`` so a watcher still in
                # ``_open_current_child`` does not wake up under ``_closing``
                # and record a spurious ``child_watch_failed`` failure.
                watcher.cancel()
                cancel_now.append(watcher)
        if finishing:
            await asyncio.wait(finishing, timeout=_RECORD_GRACE_SECONDS)
        watchers = list(dict.fromkeys([*cancel_now, *self._watchers.values()]))
        for watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        self._watchers.clear()
        self._awaiting_watchers.clear()
        self._recording_watchers.clear()
        # No child loads from here on (`_open_child` refuses while closing),
        # so after the in-flight calls drain, the loaded set only shrinks.
        async with self._child_host_idle:
            await self._child_host_idle.wait_for(lambda: self._child_host_calls == 0)
        failures: list[Exception] = []
        for session_id in sorted(self._loaded_children):
            try:
                await self._unload(ChildSessionHandle(session_id=session_id))
            except Exception as error:
                failures.append(error)
        if failures:
            raise failures[0]

    async def _finish_abandonment(self, action_id: str) -> None:
        async with self._graph_lock:
            receipt = self._subagents().operation_receipts.get(action_id)
            if receipt is None:
                return
            if not isinstance(receipt.state, AbandoningReceipt):
                raise RuntimeError(
                    "abandoned receipt lost its durable abandonment marker"
                )
            previous = receipt.state.previous
            agent_name = receipt.agent_name

        if isinstance(
            previous, SucceededReceipt | FailedReceipt | PreparedReceipt
        ) and isinstance(previous.target, WaitTarget):
            await self._remove_receipt(action_id)
            return
        if isinstance(previous, SucceededReceipt | FailedReceipt):
            await self._remove_receipt(action_id)
            return
        if isinstance(previous.target, CloseIdleTarget | CloseRunningTarget):
            await self._stop(action_id, AgentInput(agentName=agent_name), receipt)
            await self._remove_receipt(action_id)
            return
        if isinstance(previous.target, SpawnTarget | SendIntentTarget):
            async with self._turn_admission_lock:
                await self._finish_abandoned_child_command(
                    action_id, agent_name, previous
                )
            return
        if isinstance(
            previous.target, SendStartTarget | SendSteerTarget | InterruptTarget
        ):
            await self._finish_abandoned_child_command(action_id, agent_name, previous)
            return
        raise RuntimeError("unsupported abandoned subagent receipt")

    async def _finish_abandoned_child_command(
        self, action_id: str, agent_name: str, previous: ActiveSubagentReceiptState
    ) -> None:
        child = self._require_child(agent_name)
        target = previous.target
        if isinstance(previous, PreparedReceipt):
            admission = await self._child_host.child_command_admission(
                child.child_session_id, operation_key=action_id
            )
            if admission is None:
                if isinstance(target, SpawnTarget):
                    await self._cleanup_abandoned_spawn(action_id, agent_name, target)
                else:
                    await self._remove_receipt(action_id)
                return
            target = admission.target
            if admission.turn_id != target.command.turn_id:
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe",
                    "Abandoned child command receipt has a conflicting Turn identity",
                )
            if isinstance(previous.target, SpawnTarget) and target != previous.target:
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe",
                    "Abandoned spawn command receipt changed its target",
                )
            if isinstance(previous.target, SendIntentTarget) and not isinstance(
                target, SendStartTarget | SendSteerTarget
            ):
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe",
                    "Abandoned send command receipt has an invalid target",
                )
            async with self._graph_lock:
                state = self._subagents()
                current = state.operation_receipts[action_id]
                if not isinstance(current.state, AbandoningReceipt):
                    raise RuntimeError(
                        "abandoned command receipt changed phase unexpectedly"
                    )
                current.state = AbandoningReceipt(
                    previous=ChildCommandAcceptedReceipt(target=target)
                )
                if isinstance(target, SpawnTarget | SendStartTarget | SendSteerTarget):
                    state.children[agent_name].state = RunningChild(
                        active=target.command
                    )
                await self._commit(state)
            previous = ChildCommandAcceptedReceipt(target=target)
        if not isinstance(previous, ChildCommandAcceptedReceipt):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe",
                "Abandoned child command has an invalid durable phase",
            )
        handle = await self._open_current_child(agent_name, require_existing=True)
        await self._child_host.acknowledge_child_command(
            handle, operation_key=action_id
        )
        if isinstance(previous.target, SpawnTarget | SendStartTarget | SendSteerTarget):
            self._ensure_watcher(agent_name, previous.target.command)
        await self._remove_receipt(action_id)

    async def _cleanup_abandoned_spawn(
        self, action_id: str, agent_name: str, target: SpawnTarget
    ) -> None:
        abandoned = failure(
            "subagent_action_abandoned",
            "Subagent spawn was abandoned before child Turn admission",
            retryable=False,
        )
        async with self._graph_lock:
            state = self._subagents()
            state.children[agent_name].state = CreationCleanupPendingChild(
                failure=abandoned
            )
            await self._commit(state)
        try:
            await self._delete(target.child_session_id)
        except Exception:
            return
        async with self._graph_lock:
            state = self._subagents()
            state.children[agent_name].state = CreationFailedChild(failure=abandoned)
            state.operation_receipts.pop(action_id, None)
            await self._commit(state)

    async def _remove_receipt(self, action_id: str) -> None:
        async with self._graph_lock:
            state = self._subagents()
            if state.operation_receipts.pop(action_id, None) is not None:
                await self._commit(state)

    def start_watchers(self) -> None:
        for name, child in self._subagents().children.items():
            if isinstance(child.state, RunningChild):
                self._ensure_watcher(name, child.state.active)

    async def deliver_pending_notifications(self) -> None:
        """Hand the parent each queued notification, in order, while it takes them.

        A parent that holds all the pending input it takes keeps the rest queued
        here, in the durable state, and gets them as it commits what it holds.
        Waiting for it would hold up a parent Turn that is itself waiting on this.
        """
        async with self._notification_lock:
            while self._subagents().notifications.pending:
                async with self._graph_lock:
                    before = self._subagents()
                    pending = before.notifications.pending[0]
                    outcome = _pending_notification_outcome(
                        before, pending.agent_name, pending.generation
                    )
                    source = pending.notification.source
                    stopped = (
                        isinstance(source, RustSubagentNotificationSource)
                        and source.status == "interrupted"
                    ) and any(
                        stop.agent_name == pending.agent_name
                        and stop.generation == pending.generation
                        for stop in self._runtime.runtime_state.child_stops
                    )
                try:
                    await self._runtime.deliver_notification(
                        pending.notification, caused_by_own_stop=stopped
                    )
                except ParentInputFullError as full:
                    self._deliver_again_when(full.committed)
                    return
                async with self._graph_lock:
                    state = self._subagents()
                    current = state.notifications.pending[0]
                    if current != pending:
                        raise RuntimeError(
                            "child notification queue changed during delivery"
                        )
                    state.notifications.pending.pop(0)
                    state.notifications.last_committed_sequence = pending.sequence
                    child = state.children[pending.agent_name]
                    child.last_notified_generation = max(
                        child.last_notified_generation, pending.generation
                    )
                    close_receipt = _close_receipt_for_generation(
                        state, pending.agent_name, pending.generation
                    )
                    if close_receipt is not None and isinstance(
                        close_receipt.state, CloseOutcomeRecordedReceipt
                    ):
                        if not isinstance(child.state, DeletingRunningChild):
                            raise RuntimeError(
                                "close outcome notification has no deleting-running child"
                            )
                        child.state = DeletingIdleChild()
                        close_receipt.state = CloseNotificationCommittedReceipt(
                            target=close_receipt.state.target,
                            notification_id=pending.notification.id,
                        )
                    await self._commit(
                        state,
                        child_stops=_stops_after_delivery(
                            pending.agent_name, pending.generation
                        ),
                    )
                # No outcome: its child took a Turn since, so the lag is not known.
                if outcome is not None:
                    record_subagent_notification_lag(
                        max(0, _now_milliseconds() - outcome.completed_at_unix_ms)
                        / 1000,
                        outcome=outcome.type,
                    )

    def _deliver_again_when(self, committed: asyncio.Event) -> None:
        retry = self._delivery_retry
        if self._closing or (
            retry is not None
            and not retry.done()
            and retry is not asyncio.current_task()
        ):
            return
        self._delivery_retry_waiting = True
        self._delivery_retry = asyncio.create_task(
            self._deliver_after(committed), name="harness-subagent-notify"
        )
        self._delivery_retry.add_done_callback(self._delivery_retry_done)

    async def _deliver_after(self, committed: asyncio.Event) -> None:
        self._delivery_retry_waiting = True
        try:
            await committed.wait()
        finally:
            self._delivery_retry_waiting = False
        await self.deliver_pending_notifications()

    def _delivery_retry_done(self, retry: asyncio.Task[None]) -> None:
        if retry.cancelled() or (error := retry.exception()) is None:
            return
        logger.error(
            "Unified subagent notification delivery terminated unexpectedly",
            extra={"harness_backend": "unified", "failure_code": type(error).__name__},
            exc_info=(type(error), error, error.__traceback__),
        )

    async def _dispatch(
        self,
        action: RustRuntimeBuiltinToolCallAction,
        receipt: SubagentOperationReceipt | None,
    ) -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
        match action.call.name:
            case "agents.list":
                ListInput.model_validate(action.call.arguments)
                return await self._list(), {}
            case "agents.spawn":
                request = SpawnInput.model_validate(action.call.arguments)
                return await self._spawn(action, request, receipt)
            # Deprecated: `subagent.wait` and `subagent.stop` are replay-only;
            # use standalone `wait`. `stop` has no replacement.
            case "subagent.wait":
                request = WaitInput.model_validate(action.call.arguments)
                return await self._wait(action, request, receipt), {}
            case "agents.send_message":
                request = MessageInput.model_validate(action.call.arguments)
                return (
                    await self._send(
                        action.action_id, request_digest(action), request, receipt
                    ),
                    {},
                )
            case "agents.interrupt":
                request = InterruptInput.model_validate(action.call.arguments)
                return await self._interrupt(action, request, receipt), {}
            # Deprecated: replay-only, see `subagent.wait` above.
            case "subagent.stop":
                request = AgentInput.model_validate(action.call.arguments)
                return await self._stop(action, request, receipt), {}
            case _:
                raise TypeError(f"unsupported subagent action: {action.call.name}")

    async def _list(self) -> dict[str, JsonValue]:
        async with self._graph_lock:
            agents: list[JsonValue] = []
            for child in self._subagents().children.values():
                match child.state:
                    case ReservedChild() | RunningChild():
                        agents.append(listed_agent(child, "running"))
                    case IdleChild():
                        agents.append(listed_agent(child, "idle"))
                    case ChildTombstone() | CreationFailedChild():
                        continue
                    case CreationCleanupPendingChild(failure=stored_failure):
                        agents.append(
                            listed_agent(child, "failed", stored_failure.message)
                        )
                    case TurnFailedChild(outcome=outcome):
                        agents.append(
                            listed_agent(child, "failed", outcome.failure.message)
                        )
                    case DeletingRunningChild() | DeletingIdleChild():
                        agents.append(
                            listed_agent(child, "failed", "Subagent is closing")
                        )
            return {"agents": agents}

    async def _spawn(
        self,
        action: RustRuntimeBuiltinToolCallAction,
        request: SpawnInput,
        receipt: SubagentOperationReceipt | None,
    ) -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
        async with self._name_locks[request.agent_name], self._turn_admission_lock:
            evicted: ChildSessionRecord | None = None
            if receipt is None:
                async with self._graph_lock:
                    binding = self._bindings.get(request.agent_type)
                    if binding is None:
                        return error_output(
                            _unbound_agent_type_failure(
                                request.agent_type,
                                self._rejected_agent_types,
                                self._bindings,
                                lists_configs=self._runtime.config.settings.lists_agent_configs(),
                            )
                        ), {}
                    state = self._subagents()
                    conflict = self._name_conflict(state, request.agent_name)
                    if conflict is not None:
                        return error_output(conflict), {}
                    if live_child_count(state) >= self._limits.max_children:
                        evicted = _longest_waiting_child(state)
                        if evicted is None:
                            return error_output(
                                failure(
                                    "subagent_child_limit",
                                    "Subagent child limit reached",
                                    retryable=True,
                                )
                            ), {}
                    if running_child_count(state) >= self._limits.max_concurrent_turns:
                        return error_output(
                            failure(
                                "subagent_concurrency_limit",
                                "Subagent concurrent Turn limit reached; wait for a"
                                " child to finish, or do the work yourself",
                                retryable=False,
                            )
                        ), {}
                    child_id = child_session_id(
                        self._runtime.session_id,
                        action.action_id,
                        state.next_operation_sequence,
                    )
                    command = ChildGenerationRef(
                        generation=1, turn_id=f"{child_id}:turn:1"
                    )
                    target = SpawnTarget(
                        child_session_id=child_id,
                        command=command,
                        child_command_id=f"{action.action_id}:start",
                    )
                    state.children[request.agent_name] = ChildSessionRecord(
                        agent_name=request.agent_name,
                        admission_sequence=state.next_operation_sequence,
                        agent_type=request.agent_type,
                        instructions=(
                            request.instructions if request.agent_type is None else None
                        ),
                        child_session_id=child_id,
                        spawn_action_id=action.action_id,
                        spawn_request_digest=request_digest(action),
                        template_digest=binding.template_digest,
                        policy_ceiling_digest=binding.policy_ceiling_digest,
                        state=ReservedChild(),
                    )
                    _add_receipt(state, action, request.agent_name, target)
                    if evicted is not None:
                        # Closed in the spawn's own commit; its store stays for
                        # usage and transcripts until the Session tree is deleted.
                        state.children[evicted.agent_name].state = ChildTombstone()
                    await self._commit(state)
                receipt_state: ActiveSubagentReceiptState = PreparedReceipt(
                    target=target
                )
            else:
                receipt_state = _active_receipt(receipt)
            if evicted is not None:
                await self._unload_evicted_child(evicted)
            output = await self._resume_spawn(action, request, receipt_state)
            annotations = (
                self._spawn_annotations(request.agent_name, action.call_id)
                if output["type"] == "success"
                else {}
            )
            return output, annotations

    async def _unload_evicted_child(self, child: ChildSessionRecord) -> None:
        # Only frees memory: the child is already closed, so the spawn goes on.
        try:
            await self._unload(ChildSessionHandle(session_id=child.child_session_id))
        except Exception:
            logger.warning(
                "Could not unload subagent %s closed to make room for a new one",
                child.agent_name,
                exc_info=True,
            )

    async def _resume_spawn(
        self,
        action: RustRuntimeBuiltinToolCallAction,
        request: SpawnInput,
        receipt_state: ActiveSubagentReceiptState,
    ) -> dict[str, JsonValue]:
        replay = _terminal_receipt_output(receipt_state)
        if replay is not None:
            return replay
        if not isinstance(receipt_state, PreparedReceipt | ChildCommandAcceptedReceipt):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Invalid spawn receipt phase"
            )
        target = receipt_state.target
        if not isinstance(target, SpawnTarget):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Spawn receipt target changed"
            )
        child = await self._open_current_child(request.agent_name)
        if isinstance(receipt_state, PreparedReceipt):
            try:
                admission = await self._child_host.start_child_turn(
                    child,
                    message=request.message,
                    target=target,
                    operation_key=action.action_id,
                )
            except Exception as exc:
                return await self._fail_spawn(
                    action.action_id, request.agent_name, target, exc
                )
            if (
                admission.target != target
                or admission.turn_id != target.command.turn_id
            ):
                return await self._fail_spawn(
                    action.action_id,
                    request.agent_name,
                    target,
                    RuntimeError("child rejected its initial Turn identity"),
                )
            async with self._graph_lock:
                state = self._subagents()
                state.children[request.agent_name].state = RunningChild(
                    active=target.command
                )
                _set_receipt_state(
                    state, action.action_id, ChildCommandAcceptedReceipt(target=target)
                )
                await self._commit(state)
        await self._child_host.acknowledge_child_command(
            child, operation_key=action.action_id
        )
        result = success_output()
        await self._finish_receipt(
            action.action_id, SucceededReceipt(target=target, result=result)
        )
        self._ensure_watcher(request.agent_name, target.command)
        return result

    async def _fail_spawn(
        self, action_id: str, agent_name: str, target: SpawnTarget, error: Exception
    ) -> dict[str, JsonValue]:
        stored_failure = failure("subagent_spawn_failed", str(error), retryable=True)
        async with self._graph_lock:
            state = self._subagents()
            state.children[agent_name].state = CreationCleanupPendingChild(
                failure=stored_failure
            )
            _set_receipt_state(
                state, action_id, FailedReceipt(target=target, failure=stored_failure)
            )
            await self._commit(state)
        try:
            await self._delete(target.child_session_id)
        except Exception:
            pass
        else:
            async with self._graph_lock:
                state = self._subagents()
                state.children[agent_name].state = CreationFailedChild(
                    failure=stored_failure
                )
                await self._commit(state)
        return error_output(stored_failure)

    async def _wait(
        self,
        action: RustRuntimeBuiltinToolCallAction,
        request: WaitInput,
        receipt: SubagentOperationReceipt | None,
    ) -> dict[str, JsonValue]:
        if receipt is None:
            async with self._name_locks[request.agent_name], self._graph_lock:
                child = self._require_child(request.agent_name)
                generation = _current_generation(child)
                if generation is None:
                    return error_output(child_unavailable_failure(child))
                target = WaitTarget(
                    generation=generation,
                    deadline_unix_ms=_now_milliseconds() + request.timeout_ms,
                )
                state = self._subagents()
                _add_receipt(state, action, request.agent_name, target)
                await self._commit(state)
            receipt_state: ActiveSubagentReceiptState = PreparedReceipt(target=target)
        else:
            receipt_state = _active_receipt(receipt)
        replay = _terminal_receipt_output(receipt_state)
        if replay is not None:
            return replay
        if not isinstance(receipt_state, PreparedReceipt) or not isinstance(
            receipt_state.target, WaitTarget
        ):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Invalid wait receipt phase"
            )
        target = receipt_state.target
        child = self._require_child(request.agent_name)
        immediate = _stored_outcome(child, target.generation)
        try:
            outcome = immediate or await self._child_host.wait_for_child_generation(
                await self._open_current_child(request.agent_name),
                target.generation,
                max(0, target.deadline_unix_ms - _now_milliseconds()),
            )
        except TimeoutError:
            stored_failure = failure(
                "subagent_wait_timeout",
                f"Timed out waiting for {request.agent_name}",
                retryable=True,
            )
            await self._finish_receipt(
                action.action_id, FailedReceipt(target=target, failure=stored_failure)
            )
            return error_output(stored_failure)
        await self._record_outcome(request.agent_name, outcome)
        await self.deliver_pending_notifications()
        if isinstance(outcome, CompletedChildTurnOutcome):
            result: dict[str, JsonValue] = {
                "type": "success",
                "value": outcome.final_answer,
            }
            await self._finish_receipt(
                action.action_id, SucceededReceipt(target=target, result=result)
            )
            return result
        stored_failure = (
            outcome.failure
            if isinstance(outcome, FailedChildTurnOutcome)
            else failure("subagent_interrupted", outcome.reason, retryable=True)
        )
        await self._finish_receipt(
            action.action_id, FailedReceipt(target=target, failure=stored_failure)
        )
        return error_output(stored_failure)

    async def _send(
        self,
        operation_key: str,
        digest: str,
        request: MessageInput,
        receipt: SubagentOperationReceipt | None,
        *,
        allow_steer: bool = True,
        content_meta: JsonObject | None = None,
    ) -> dict[str, JsonValue]:
        async with self._send_locks(request.agent_name):
            if receipt is None:
                async with self._graph_lock:
                    child = self._require_child(request.agent_name)
                    if not child_is_sendable(child):
                        return error_output(child_unavailable_failure(child))
                    if not allow_steer and isinstance(child.state, RunningChild):
                        return error_output(
                            failure(
                                "subagent_busy",
                                "Subagent is running a Turn",
                                retryable=True,
                            )
                        )
                    if not isinstance(child.state, RunningChild) and (
                        running_child_count(self._subagents())
                        >= self._limits.max_concurrent_turns
                    ):
                        return error_output(
                            failure(
                                "subagent_concurrency_limit",
                                "Subagent concurrent Turn limit reached; wait for a"
                                " child to finish, or do the work yourself",
                                retryable=False,
                            )
                        )
                    target = SendIntentTarget(child_session_id=child.child_session_id)
                    state = self._subagents()
                    binding = self._bindings.get(child.agent_type)
                    if (
                        binding is not None
                        and not _binding_matches(binding, child)
                        and not isinstance(child.state, RunningChild)
                    ):
                        # A child that is not running adopts the current binding
                        # before it takes a message, as after a plugin re-pin.
                        await self._adopt_bindings(
                            state,
                            self._bindings,
                            [request.agent_name],
                            tolerate_host_errors=True,
                        )
                    _add_operation_receipt(
                        state, operation_key, digest, request.agent_name, target
                    )
                    await self._commit(state)
                receipt_state: ActiveSubagentReceiptState = PreparedReceipt(
                    target=target
                )
            else:
                receipt_state = _active_receipt(receipt)
            return await self._resume_send(
                operation_key, request, receipt_state, content_meta=content_meta
            )

    async def _resume_send(
        self,
        operation_key: str,
        request: MessageInput,
        receipt_state: ActiveSubagentReceiptState,
        *,
        content_meta: JsonObject | None = None,
    ) -> dict[str, JsonValue]:
        replay = _terminal_receipt_output(receipt_state)
        if replay is not None:
            return replay
        if not isinstance(receipt_state, PreparedReceipt | ChildCommandAcceptedReceipt):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Invalid send receipt phase"
            )
        target = receipt_state.target
        if not isinstance(target, SendIntentTarget | SendStartTarget | SendSteerTarget):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Send target changed"
            )
        child = self._require_child(request.agent_name)
        handle = await self._open_current_child(request.agent_name)
        if isinstance(receipt_state, PreparedReceipt):
            if not isinstance(target, SendIntentTarget):
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe",
                    "Prepared send already resolved its target",
                )
            admission = await self._child_host.send_child_message(
                handle,
                message=request.message,
                known_generation=_require_current_generation(child),
                operation_key=operation_key,
                content_meta=content_meta,
            )
            resolved = admission.target
            if not isinstance(resolved, SendStartTarget | SendSteerTarget):
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe", "Child returned an invalid send target"
                )
            async with self._graph_lock:
                state = self._subagents()
                state.children[request.agent_name].state = RunningChild(
                    active=resolved.command
                )
                _set_receipt_state(
                    state, operation_key, ChildCommandAcceptedReceipt(target=resolved)
                )
                await self._commit(state)
            target = resolved
        if not isinstance(target, SendStartTarget | SendSteerTarget):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Accepted send has no target"
            )
        await self._child_host.acknowledge_child_command(
            handle, operation_key=operation_key
        )
        result = success_output()
        await self._finish_receipt(
            operation_key, SucceededReceipt(target=target, result=result)
        )
        self._ensure_watcher(request.agent_name, target.command)
        return result

    async def _interrupt(
        self,
        action: RustRuntimeBuiltinToolCallAction,
        request: InterruptInput,
        receipt: SubagentOperationReceipt | None,
    ) -> dict[str, JsonValue]:
        return await self._interrupt_child(
            request.agent_name,
            action.action_id,
            request_digest(action),
            receipt,
            reason=request.reason or "interrupted by parent",
        )

    async def _interrupt_child(
        self,
        agent_name: str,
        operation_key: str,
        digest: str,
        receipt: SubagentOperationReceipt | None,
        *,
        reason: str,
    ) -> dict[str, JsonValue]:
        async with self._name_locks[agent_name]:
            if receipt is None:
                async with self._graph_lock:
                    child = self._require_child(agent_name)
                    if not isinstance(child.state, RunningChild):
                        return error_output(
                            failure(
                                "subagent_not_running",
                                "Subagent has no active Turn",
                                retryable=False,
                            )
                            if isinstance(child.state, IdleChild | TurnFailedChild)
                            else child_unavailable_failure(child)
                        )
                    target = InterruptTarget(
                        command=child.state.active,
                        child_command_id=f"{operation_key}:interrupt",
                    )
                    state = self._subagents()
                    _add_operation_receipt(
                        state, operation_key, digest, agent_name, target
                    )
                    # Saved before the child takes the stop: its result for this
                    # Turn may reach the watcher before the stop returns.
                    stop = ChildStopV1(
                        agent_name=agent_name,
                        generation=target.command.generation,
                        stop_id=operation_key,
                    )
                    await self._commit(state, child_stops=lambda stops: [*stops, stop])
                receipt_state: ActiveSubagentReceiptState = PreparedReceipt(
                    target=target
                )
            else:
                receipt_state = _active_receipt(receipt)
            replay = _terminal_receipt_output(receipt_state)
            if replay is not None:
                return replay
            if not isinstance(
                receipt_state, PreparedReceipt | ChildCommandAcceptedReceipt
            ):
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe", "Invalid interrupt receipt phase"
                )
            target = receipt_state.target
            if not isinstance(target, InterruptTarget):
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe", "Interrupt target changed"
                )
            # A restored child's turn is ended, not carried on first.
            handle = await self._open_current_child(agent_name, start_new_actions=False)
            if isinstance(receipt_state, PreparedReceipt):
                admission = await self._child_host.interrupt_child(
                    handle, target=target, operation_key=operation_key, reason=reason
                )
                if admission.target != target:
                    raise UnsafeSubagentRecovery(
                        "subagent_recovery_unsafe", "Child interrupt target changed"
                    )
                async with self._graph_lock:
                    state = self._subagents()
                    _set_receipt_state(
                        state, operation_key, ChildCommandAcceptedReceipt(target=target)
                    )
                    await self._commit(state)
            await self._child_host.acknowledge_child_command(
                handle, operation_key=operation_key
            )
            result = success_output()
            await self._finish_receipt(
                operation_key, SucceededReceipt(target=target, result=result)
            )
            return result

    async def _stop(
        self,
        action: RustRuntimeBuiltinToolCallAction | str,
        request: AgentInput,
        receipt: SubagentOperationReceipt | None,
    ) -> dict[str, JsonValue]:
        action_id = (
            action.action_id
            if isinstance(action, RustRuntimeBuiltinToolCallAction)
            else action
        )
        async with self._name_locks[request.agent_name]:
            if receipt is None:
                if not isinstance(action, RustRuntimeBuiltinToolCallAction):
                    raise RuntimeError("new close operation requires its Core Action")
                async with self._graph_lock:
                    child = self._require_child(request.agent_name)
                    if request.agent_name not in self._subagents().children:
                        # Retired to the closed log: already closed.
                        return success_output()
                    if isinstance(child.state, ChildTombstone):
                        target: CloseIdleTarget | CloseRunningTarget = CloseIdleTarget(
                            child_session_id=child.child_session_id
                        )
                        state = self._subagents()
                        _add_receipt(state, action, request.agent_name, target)
                        _set_receipt_state(
                            state,
                            action_id,
                            SucceededReceipt(target=target, result=success_output()),
                        )
                        await self._commit(state)
                        return success_output()
                    if isinstance(child.state, RunningChild):
                        target = CloseRunningTarget(
                            child_session_id=child.child_session_id,
                            command=child.state.active,
                            child_command_id=f"{action_id}:interrupt",
                        )
                        next_state = DeletingRunningChild(active=child.state.active)
                    elif isinstance(
                        child.state,
                        IdleChild
                        | TurnFailedChild
                        | CreationFailedChild
                        | CreationCleanupPendingChild
                        | ReservedChild,
                    ):
                        target = CloseIdleTarget(
                            child_session_id=child.child_session_id
                        )
                        next_state = DeletingIdleChild()
                    else:
                        return error_output(child_unavailable_failure(child))
                    state = self._subagents()
                    state.children[request.agent_name].state = next_state
                    _add_receipt(state, action, request.agent_name, target)
                    # A close of a running child stops its Turn, as an interrupt does:
                    # saved before the child takes it, its result for that Turn is this
                    # Session's own stop and starts no Turn of it.
                    if isinstance(target, CloseRunningTarget):
                        stop = ChildStopV1(
                            agent_name=request.agent_name,
                            generation=target.command.generation,
                            stop_id=action_id,
                        )
                        await self._commit(
                            state, child_stops=lambda saved: [*saved, stop]
                        )
                    else:
                        await self._commit(state)
                receipt_state: ActiveSubagentReceiptState = PreparedReceipt(
                    target=target
                )
            else:
                receipt_state = _active_receipt(receipt)
            return await self._resume_stop(action_id, request, receipt_state)

    async def _resume_stop(
        self,
        action_id: str,
        request: AgentInput,
        receipt_state: ActiveSubagentReceiptState,
    ) -> dict[str, JsonValue]:
        replay = _terminal_receipt_output(receipt_state)
        if replay is not None:
            return replay
        target = receipt_state.target
        if not isinstance(target, CloseIdleTarget | CloseRunningTarget):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Close target changed"
            )
        child = self._require_child(request.agent_name)
        await self._cancel_watcher(request.agent_name, _target_generation(target))
        async with self._graph_lock:
            state = self._subagents()
            receipt_state = _active_receipt(state.operation_receipts[action_id])
            child = state.children[request.agent_name]
        handle: ChildSessionHandle | None = None
        # Only a running close must reach the live child to interrupt its turn,
        # which requires re-opening it under its Host binding. An idle close is
        # pure teardown: it unloads and deletes durable state by session id and
        # never re-runs the child, so it must not re-resolve the Host policy.
        # Gating idle teardown on a still-matching binding lets policy drift
        # strand a quiescent child that can no longer be stopped, failing the
        # parent turn with subagent_policy_revoked instead of cleaning up.
        if isinstance(target, CloseRunningTarget) and not isinstance(
            receipt_state, CloseCleanupStartedReceipt
        ):
            handle = await self._open_current_child(
                request.agent_name,
                require_existing=not isinstance(child.state, DeletingIdleChild),
            )
            receipt_state = await self._finish_running_close(
                action_id, request.agent_name, handle, target, receipt_state
            )
        if isinstance(
            receipt_state, PreparedReceipt | CloseNotificationCommittedReceipt
        ):
            async with self._graph_lock:
                state = self._subagents()
                state.children[request.agent_name].state = DeletingIdleChild()
                _set_receipt_state(
                    state, action_id, CloseCleanupStartedReceipt(target=target)
                )
                await self._commit(state)
            receipt_state = CloseCleanupStartedReceipt(target=target)
        if not isinstance(receipt_state, CloseCleanupStartedReceipt):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Close did not reach cleanup"
            )
        if handle is not None:
            await self._unload(handle)
        await self._delete(child.child_session_id)
        result = success_output()
        async with self._graph_lock:
            state = self._subagents()
            state.children[request.agent_name].state = ChildTombstone()
            _set_receipt_state(
                state, action_id, SucceededReceipt(target=target, result=result)
            )
            await self._commit(state)
        return result

    async def _finish_running_close(
        self,
        action_id: str,
        agent_name: str,
        handle: ChildSessionHandle,
        target: CloseRunningTarget,
        receipt_state: ActiveSubagentReceiptState,
    ) -> ActiveSubagentReceiptState:
        if isinstance(receipt_state, PreparedReceipt):
            admission = await self._child_host.interrupt_child(
                handle, target=target, operation_key=action_id
            )
            if admission.target != target:
                raise UnsafeSubagentRecovery(
                    "subagent_recovery_unsafe", "Child close interrupt target changed"
                )
            async with self._graph_lock:
                state = self._subagents()
                current = _active_receipt(state.operation_receipts[action_id])
                if isinstance(current, PreparedReceipt):
                    current = ChildCommandAcceptedReceipt(target=target)
                    _set_receipt_state(state, action_id, current)
                    await self._commit(state)
                receipt_state = current
        if isinstance(receipt_state, ChildCommandAcceptedReceipt):
            outcome = await self._child_host.wait_for_child_generation(
                handle, target.command.generation, 2_147_483_647
            )
            await self._record_close_outcome(action_id, agent_name, target, outcome)
            async with self._graph_lock:
                receipt_state = _active_receipt(
                    self._subagents().operation_receipts[action_id]
                )
        if isinstance(receipt_state, CloseOutcomeRecordedReceipt):
            await self._child_host.acknowledge_child_command(
                handle, operation_key=action_id
            )
            await self.deliver_pending_notifications()
            async with self._graph_lock:
                state = self._subagents()
                receipt_state = _active_receipt(state.operation_receipts[action_id])
        if isinstance(receipt_state, CloseNotificationCommittedReceipt):
            return receipt_state
        if isinstance(receipt_state, CloseCleanupStartedReceipt):
            return receipt_state
        raise UnsafeSubagentRecovery(
            "subagent_recovery_unsafe",
            "Close outcome did not reach a committed notification",
        )

    async def _record_close_outcome(
        self,
        action_id: str,
        agent_name: str,
        target: CloseRunningTarget,
        outcome: ChildTurnOutcome,
    ) -> None:
        async with self._graph_lock:
            state = self._subagents()
            child = state.children[agent_name]
            _queue_outcome_notification(state, child, outcome)
            current = _active_receipt(state.operation_receipts[action_id])
            if isinstance(current, CloseOutcomeRecordedReceipt):
                if current.outcome != outcome:
                    raise RuntimeError("close outcome changed after commitment")
            elif isinstance(
                current, CloseNotificationCommittedReceipt | CloseCleanupStartedReceipt
            ):
                return
            elif isinstance(current, PreparedReceipt | ChildCommandAcceptedReceipt):
                _set_receipt_state(
                    state,
                    action_id,
                    CloseOutcomeRecordedReceipt(target=target, outcome=outcome),
                )
            else:
                raise RuntimeError("close receipt reached an invalid outcome phase")
            await self._commit(state)

    async def _record_outcome(self, agent_name: str, outcome: ChildTurnOutcome) -> None:
        async with self._graph_lock:
            state = self._subagents()
            child = state.children[agent_name]
            current = _current_generation(child)
            if current is not None and outcome.generation < current:
                return
            existing = _stored_outcome(child, outcome.generation)
            if existing is not None:
                if existing != outcome:
                    raise RuntimeError(
                        "child generation outcome changed after commitment"
                    )
                return
            if isinstance(child.state, DeletingRunningChild):
                close_receipt = _close_receipt_for_generation(
                    state, agent_name, outcome.generation
                )
                if close_receipt is None:
                    raise RuntimeError(
                        "deleting-running child has no matching close receipt"
                    )
                current = _active_receipt(close_receipt)
                if isinstance(current, CloseOutcomeRecordedReceipt):
                    if current.outcome != outcome:
                        raise RuntimeError("close outcome changed after commitment")
                elif isinstance(current, PreparedReceipt | ChildCommandAcceptedReceipt):
                    if not isinstance(current.target, CloseRunningTarget):
                        raise RuntimeError(
                            "deleting-running child has an invalid close target"
                        )
                    close_receipt.state = CloseOutcomeRecordedReceipt(
                        target=current.target, outcome=outcome
                    )
                elif isinstance(
                    current,
                    CloseNotificationCommittedReceipt | CloseCleanupStartedReceipt,
                ):
                    return
                else:
                    raise RuntimeError(
                        "deleting-running child has an invalid close receipt"
                    )
            elif isinstance(outcome, FailedChildTurnOutcome):
                child.state = TurnFailedChild(
                    outcome=outcome, reusable=outcome.failure.code != CHILD_WATCH_FAILED
                )
            else:
                child.state = IdleChild(last_outcome=outcome)
            _queue_outcome_notification(state, child, outcome)
            await self._commit(state)

    def _ensure_watcher(self, agent_name: str, generation: ChildGenerationRef) -> None:
        if self._closing:
            return
        key = (agent_name, generation.generation)
        existing = self._watchers.get(key)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._watch_generation(agent_name, generation),
            name=f"harness-subagent-watch:{agent_name}:{generation.generation}",
        )
        self._watchers[key] = task
        add_subagent_active_turns(1)
        task.add_done_callback(
            lambda done, watcher_key=key: self._watcher_done(watcher_key, done)
        )

    async def _watch_generation(
        self, agent_name: str, generation: ChildGenerationRef
    ) -> None:
        key = (agent_name, generation.generation)
        recorded = False
        try:
            handle = await self._open_current_child(agent_name)
            self._awaiting_watchers.add(key)
            outcome = await self._child_host.wait_for_child_generation(
                handle, generation.generation, 2_147_483_647
            )
            self._awaiting_watchers.discard(key)
            self._recording_watchers.add(key)
            await self._record_outcome(agent_name, outcome)
            recorded = True
            await self.deliver_pending_notifications()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._awaiting_watchers.discard(key)
            if recorded:
                # The Turn's outcome is durable: a later failure must not replace it.
                raise
            if self._closing or isinstance(exc, ChildHostClosedError):
                # Host admission can close before the controller starts closing.
                # In either case, leave the child for the next resume.
                return
            self._recording_watchers.add(key)
            add_subagent_recovery_failure(
                failure_code=CHILD_WATCH_FAILED, phase="child_watch"
            )
            outcome = FailedChildTurnOutcome(
                generation=generation.generation,
                turn_id=generation.turn_id,
                completed_at_unix_ms=_now_milliseconds(),
                failure=failure(CHILD_WATCH_FAILED, str(exc), retryable=False),
            )
            await self._record_outcome(agent_name, outcome)
            await self.deliver_pending_notifications()
        finally:
            self._awaiting_watchers.discard(key)
            self._recording_watchers.discard(key)

    async def _cancel_watcher(self, agent_name: str, generation: int | None) -> None:
        if generation is None:
            return
        watcher = self._watchers.pop((agent_name, generation), None)
        if watcher is None or watcher is asyncio.current_task():
            return
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)

    def _forget_watcher(
        self, key: tuple[str, int], watcher: asyncio.Task[None]
    ) -> None:
        if self._watchers.get(key) is watcher:
            self._watchers.pop(key, None)

    def _watcher_done(self, key: tuple[str, int], watcher: asyncio.Task[None]) -> None:
        add_subagent_active_turns(-1)
        self._forget_watcher(key, watcher)
        if watcher.cancelled():
            return
        error = watcher.exception()
        if error is not None:
            logger.error(
                "Unified subagent watcher terminated unexpectedly",
                extra={
                    "harness_backend": "unified",
                    "failure_code": type(error).__name__,
                },
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _adopt_current_bindings(self) -> None:
        """Move each restored child with work to recover onto its type's
        current binding.

        A child continues under the current binding the way a resumed root
        continues under the current configuration: a Turn the stop cut is ended
        by the child's own recovery, not by its parent. Only a child that cannot
        take a binding, because its type is gone or its Host cannot write it, is
        settled here, since nothing can reopen it to recover its own work. Every
        other child adopts its binding when it is next opened, so a resume does
        not touch the store of each subagent the Session ever had.
        """
        async with self._graph_lock:
            previous = self._subagents()
            state = previous.model_copy(deep=True)
            recoverable = _recoverable_children(state)
            stale = [
                name
                for name, child in state.children.items()
                if name in recoverable
                and _may_have_child_store(child.state)
                and (binding := self._bindings.get(child.agent_type)) is not None
                and not _binding_matches(binding, child)
            ]
            await self._adopt_bindings(
                state, self._bindings, stale, tolerate_host_errors=True
            )
            unbindable = _unbindable_recoverable_children(state, self._bindings)
            if unbindable:
                state = _settle_children_for_restore(
                    state, unbindable, observed_at=_now_milliseconds()
                )
            if state != previous:
                await self._commit(state)

    async def _adopt_bindings(
        self,
        state: SubagentRuntimeState,
        bindings: Mapping[str | None, ResolvedChildSessionBinding],
        agent_names: Iterable[str],
        *,
        attempted: list[str] | None = None,
        tolerate_host_errors: bool = False,
    ) -> None:
        """Push each named child's binding to its Host, then record it in ``state``.

        A child whose type is unbound, or whose Host cannot find it, keeps its
        stored digests and fails closed. ``attempted`` receives every child the
        Host may have rewritten, including the one whose write raised.
        With ``tolerate_host_errors``, a write that raises is logged and its
        child is left as stored in ``state`` and not reported, although its
        Host may hold the new binding; otherwise the error propagates.
        """
        for name in agent_names:
            child = state.children[name]
            binding = bindings.get(child.agent_type)
            if binding is None:
                continue
            if attempted is not None:
                attempted.append(name)
            try:
                adopted = await self._child_host.reconfigure_child(
                    ChildSessionHandle(session_id=child.child_session_id), binding
                )
            except Exception:
                if not tolerate_host_errors:
                    raise
                if attempted is not None:
                    attempted.pop()
                logger.warning("Could not rebind subagent %s", name, exc_info=True)
                continue
            if not adopted:
                if attempted is not None:
                    attempted.pop()
                continue
            state.children[name] = _with_binding(child, binding)

    async def _preflight_children(self) -> None:
        opened: list[ChildSessionHandle] = []
        try:
            for child in sorted(
                self._subagents().children.values(),
                key=lambda item: item.child_session_id,
            ):
                # Only a running child has a Turn to reattach. Every other child
                # opens on first use, so a resume does not open, and discover the
                # integrations of, each subagent the Session ever had.
                if not isinstance(child.state, RunningChild | DeletingRunningChild):
                    continue
                try:
                    handle = await self._open_child(
                        child,
                        self._binding(child),
                        start_new_actions=False,
                        require_existing=True,
                    )
                except ChildHostClosedError:
                    # Abort this resume rather than registering a root on a closed host.
                    raise
                except Exception as exc:
                    if isinstance(child.state, RunningChild):
                        await self._skip_unrestorable_child(child, child.state, exc)
                    else:
                        # Its close, part of the parent's turn, settles it.
                        _log_unrestorable_child(child, exc)
                    continue
                opened.append(handle)
        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError | ChildHostClosedError):
                add_subagent_recovery_failure(
                    failure_code=getattr(exc, "code", type(exc).__name__),
                    phase="child_preflight",
                )
            for handle in reversed(opened):
                await self._unload(handle)
            raise

    async def _skip_unrestorable_child(
        self, child: ChildSessionRecord, running: RunningChild, error: Exception
    ) -> None:
        """Let the root resume without a child whose store cannot be reopened.

        The store is left as it is. The parent model learns the Turn is lost
        and can spawn a replacement.
        """
        _log_unrestorable_child(child, error)
        await self._record_outcome(
            child.agent_name,
            FailedChildTurnOutcome(
                generation=running.active.generation,
                turn_id=running.active.turn_id,
                completed_at_unix_ms=_now_milliseconds(),
                failure=failure(
                    CHILD_WATCH_FAILED,
                    f"Subagent {child.agent_name} could not be restored after the"
                    " restart, so its unfinished work is lost and it can no longer"
                    " take messages. Spawn a new subagent to redo the work."
                    f" Cause: {error}",
                    retryable=False,
                ),
            ),
        )

    @asynccontextmanager
    async def _send_locks(self, agent_name: str) -> AsyncIterator[None]:
        """Hold a send's locks once the child is past its pre_agent hooks."""
        # Waits outside the locks, so a waiting child holds up no sibling or interrupt.
        while True:
            await self._wait_until_child_takes_messages(agent_name)
            async with self._name_locks[agent_name], self._turn_admission_lock:
                handle = await self._open_sendable_child(agent_name)
                if handle is None or not (
                    await self._child_host.child_runs_pre_agent_hooks(handle.session_id)
                ):
                    yield
                    return

    async def _wait_until_child_takes_messages(self, agent_name: str) -> None:
        # Opening schedules the recovery of a Turn the child restored, so the
        # wait that follows covers it.
        handle = await self._open_sendable_child(agent_name)
        if handle is not None:
            await self._child_host.wait_until_child_takes_messages(handle.session_id)

    async def _open_sendable_child(self, agent_name: str) -> ChildSessionHandle | None:
        child = self._subagents().children.get(agent_name)
        if child is None or not child_is_sendable(child):
            return None
        try:
            return await self._open_current_child(agent_name)
        except UnsafeSubagentRecovery:
            return None

    async def _open_current_child(
        self,
        agent_name: str,
        *,
        require_existing: bool | None = None,
        start_new_actions: bool = True,
    ) -> ChildSessionHandle:
        # Reconfiguration changes Host metadata as well as the parent record.
        # Keep both stable through opening, then release before waiting on a Turn.
        async with self._graph_lock:
            child = self._require_child(agent_name)
            return await self._open_child(
                child,
                self._binding(child),
                start_new_actions=start_new_actions,
                require_existing=require_existing,
            )

    async def _open_child(
        self,
        child: ChildSessionRecord,
        binding: ResolvedChildSessionBinding,
        *,
        start_new_actions: bool = True,
        require_existing: bool | None = None,
    ) -> ChildSessionHandle:
        if self._closing:
            raise RuntimeError("subagent controller is closed")
        async with self._child_host_call():
            handle = await self._child_host.create_or_restore_child(
                identity=SubagentSessionIdentity(
                    session_id=child.child_session_id,
                    root_session_id=self._runtime.identity.root_session_id,
                    parent_session_id=self._runtime.session_id,
                ),
                binding=binding,
                instructions=child.instructions,
                spawn_key=child.spawn_action_id,
                start_new_actions=start_new_actions,
                require_existing=(
                    not isinstance(child.state, ReservedChild)
                    if require_existing is None
                    else require_existing
                ),
            )
            self._loaded_children.add(handle.session_id)
        return handle

    @asynccontextmanager
    async def _child_host_call(self) -> AsyncIterator[None]:
        self._child_host_calls += 1
        try:
            yield
        finally:
            self._child_host_calls -= 1
            async with self._child_host_idle:
                self._child_host_idle.notify_all()

    async def _unload(self, handle: ChildSessionHandle) -> None:
        async with self._child_host_call():
            await self._child_host.unload_child(handle)
            self._loaded_children.discard(handle.session_id)

    async def _delete(self, child_session_id: str) -> None:
        async with self._child_host_call():
            await self._child_host.delete_child(child_session_id)
            self._loaded_children.discard(child_session_id)

    def _binding(self, child: ChildSessionRecord) -> ResolvedChildSessionBinding:
        binding = self._bindings.get(child.agent_type)
        if binding is None:
            raise UnsafeSubagentRecovery(
                "subagent_policy_revoked", "Stored subagent type is no longer available"
            )
        if not _binding_matches(binding, child):
            raise UnsafeSubagentRecovery(
                "subagent_policy_revoked",
                "Stored subagent binding no longer matches Host policy",
            )
        return binding

    def _require_child(self, agent_name: str) -> ChildSessionRecord:
        child = self._subagents().children.get(agent_name)
        if child is None:
            child = self._closed_log.record(agent_name)
        if child is None:
            raise ExpectedSubagentError(
                failure(
                    "subagent_not_found",
                    f"Unknown subagent: {agent_name}",
                    retryable=False,
                )
            )
        return child

    def _subagents(self) -> SubagentRuntimeState:
        state = self._runtime.runtime_state.subagents
        if state is None:
            raise RuntimeError("subagent controller state is not initialized")
        return state.model_copy(deep=True)

    def _name_conflict(
        self, state: SubagentRuntimeState, agent_name: str
    ) -> SubagentFailure | None:
        child = state.children.get(agent_name)
        if child is not None and not _is_closed(child):
            return failure(
                "subagent_name_conflict",
                f"Subagent name is already reserved: {agent_name}",
                retryable=False,
            )
        if child is None and self._closed_log.record(agent_name) is None:
            return None
        return failure(
            "subagent_name_conflict",
            "Subagent name belongs to a closed subagent; choose another name: "
            f"{agent_name}",
            retryable=False,
        )

    def known_child_records(self) -> tuple[ChildSessionRecord, ...]:
        return known_child_records(self._subagents(), self._closed_log)

    async def _commit(
        self,
        subagents: SubagentRuntimeState,
        *,
        child_stops: Callable[[list[ChildStopV1]], list[ChildStopV1]] | None = None,
    ) -> None:
        """Save ``subagents``, and the stops ``child_stops`` makes of the saved
        ones, in one commit.
        """
        retired = _retirable_children(subagents)
        if retired:
            # Write-ahead: a crash before the generation leaves the record in
            # both places, and readers prefer the state's copy.
            await asyncio.to_thread(self._closed_log.append, retired)
            retired_names = {child.agent_name for child in retired}
            subagents = subagents.model_copy(
                update={
                    "children": {
                        name: child
                        for name, child in subagents.children.items()
                        if name not in retired_names
                    }
                }
            )
        updated_subagents = _sorted_state(subagents)

        def update(state: RuntimeStateV3) -> RuntimeStateV3:
            changes: dict[str, object] = {"subagents": updated_subagents}
            if child_stops is not None:
                changes["child_stops"] = child_stops(list(state.child_stops))
            return state.model_copy(update=changes, deep=True)

        await self._runtime.update_runtime_state(update)
        async with self._graph_changed:
            self._graph_changed.notify_all()

    async def _finish_receipt(
        self, action_id: str, receipt_state: SucceededReceipt | FailedReceipt
    ) -> None:
        async with self._graph_lock:
            state = self._subagents()
            _set_receipt_state(state, action_id, receipt_state)
            await self._commit(state)

    def _spawn_annotations(
        self, agent_name: str, spawn_call_id: str
    ) -> dict[str, JsonValue]:
        child = self._subagents().children[agent_name]
        return {
            "mistral.vibe.subagent": {
                "agentName": child.agent_name,
                "agentType": child.agent_type,
                "childSessionId": child.child_session_id,
                "generation": 1,
                # The model's tool call that spawned the child. Settled spawn
                # requests are pruned from runtime state, so this is the one
                # durable link from a child back to its parent's tool call.
                "spawnCallId": spawn_call_id,
            }
        }


class ExpectedSubagentError(Exception):
    def __init__(self, stored_failure: SubagentFailure) -> None:
        self.failure = stored_failure
        super().__init__(stored_failure.message)


class UnsafeSubagentRecovery(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


# Bounds the names an unknown agent type error lists.
_LISTED_AGENT_TYPES = 30


def _unbound_agent_type_failure(
    agent_type: str | None,
    rejected_agent_types: Mapping[str, str],
    bound: Iterable[str | None],
    *,
    lists_configs: bool,
) -> SubagentFailure:
    reason = rejected_agent_types.get(agent_type) if agent_type is not None else None
    if reason is None:
        names = sorted(name for name in bound if name is not None)
        if agent_type is None:
            message = "A generic subagent is not available."
        else:
            message = f"Unknown subagent type {agent_type!r}."
            if close := difflib.get_close_matches(agent_type, names, n=3):
                message += f" Did you mean {', '.join(map(repr, close))}?"
        listed = ", ".join(names[:_LISTED_AGENT_TYPES]) or "none"
        if len(names) > _LISTED_AGENT_TYPES:
            listed += f" and {len(names) - _LISTED_AGENT_TYPES} more"
            if lists_configs:
                listed += " (tools.agents.list_configs lists them all)"
        return failure(
            "subagent_type_not_found",
            f"{message} Available types: {listed}",
            retryable=False,
        )
    return failure(
        "subagent_type_rejected",
        f"Subagent type {agent_type!r} was rejected: {reason}",
        retryable=False,
    )


def _same_enforced_policy(
    stored: ResolvedSubagentPolicyCeiling, current: ResolvedSubagentPolicyCeiling
) -> bool:
    # Compare enforced policy only: ambient env names are launcher noise, not drift.
    excluded = {"allowed_environment_names"}
    return stored.model_dump(exclude=excluded) == current.model_dump(exclude=excluded)


def _is_closed(child: ChildSessionRecord) -> bool:
    return isinstance(child.state, ChildTombstone | CreationFailedChild)


def _retirable_children(state: SubagentRuntimeState) -> list[ChildSessionRecord]:
    named = {receipt.agent_name for receipt in state.operation_receipts.values()}
    named.update(item.agent_name for item in state.notifications.pending)
    return [
        child
        for child in state.children.values()
        if _is_closed(child) and child.agent_name not in named
    ]


def _may_have_child_store(state: ChildLifecycleState) -> bool:
    return not isinstance(
        state, CreationFailedChild | CreationCleanupPendingChild | ChildTombstone
    )


def _binding_matches(
    binding: ResolvedChildSessionBinding, child: ChildSessionRecord
) -> bool:
    return (
        binding.template_digest == child.template_digest
        and binding.policy_ceiling_digest == child.policy_ceiling_digest
    )


def _with_binding(
    child: ChildSessionRecord, binding: ResolvedChildSessionBinding
) -> ChildSessionRecord:
    return child.model_copy(
        update={
            "template_digest": binding.template_digest,
            "policy_ceiling_digest": binding.policy_ceiling_digest,
        },
        deep=True,
    )


def _unbindable_recoverable_children(
    state: SubagentRuntimeState,
    bindings: Mapping[str | None, ResolvedChildSessionBinding],
) -> frozenset[str]:
    """Children with work to recover whose digests match no current binding.

    A child has work to recover while it runs, is being created or closed, or
    an operation that reaches it is still open. Closing an idle child reaches
    only its store, so it needs no binding. Settling these lets the root resume
    instead of failing preflight, and keeps their receipts from reaching a
    ``_binding`` that would reject them.
    """
    unbindable: set[str] = set()
    for name in _recoverable_children(state):
        child = state.children[name]
        binding = bindings.get(child.agent_type)
        if binding is None or not _binding_matches(binding, child):
            unbindable.add(name)
    return frozenset(unbindable)


def _recoverable_children(state: SubagentRuntimeState) -> frozenset[str]:
    """Children a resume reaches: running, being created or closed, or the
    target of an operation still open (an idle close needs only the store).
    """
    open_operations = {
        receipt.agent_name
        for receipt in state.operation_receipts.values()
        if not isinstance(
            active := _active_receipt(receipt), SucceededReceipt | FailedReceipt
        )
        and not isinstance(active.target, CloseIdleTarget)
    }
    return frozenset(
        name
        for name, child in state.children.items()
        if name in open_operations or is_unsettled(child)
    )


def _settle_children_for_restore(
    state: SubagentRuntimeState, agent_names: frozenset[str], *, observed_at: int
) -> SubagentRuntimeState:
    """Settle the named children and their receipts on a cold restore.

    The process that owned any in-flight child turn or parent operation has
    exited, so none of it is live: transition the named running children to an
    interrupted idle outcome and terminate their open operation receipts, so
    recovery replays those to a terminal result instead of re-driving child work.
    Siblings not named are left untouched and recover normally.
    """
    children = {
        name: (
            child.model_copy(
                update={
                    "state": _settle_child_for_restore(
                        child.state, observed_at=observed_at
                    )
                },
                deep=True,
            )
            if name in agent_names
            else child
        )
        for name, child in state.children.items()
    }
    receipts = {
        action_id: (
            _settle_receipt_for_restore(receipt)
            if receipt.agent_name in agent_names
            else receipt
        )
        for action_id, receipt in state.operation_receipts.items()
    }
    return state.model_copy(
        update={"children": children, "operation_receipts": receipts}, deep=True
    )


def _log_unrestorable_child(child: ChildSessionRecord, error: Exception) -> None:
    add_subagent_recovery_failure(
        failure_code=getattr(error, "code", type(error).__name__),
        phase="child_preflight_skipped",
    )
    logger.warning("Could not restore subagent %s", child.agent_name, exc_info=error)


def _settle_child_for_restore(
    state: ChildLifecycleState, *, observed_at: int
) -> ChildLifecycleState:
    if isinstance(state, RunningChild):
        return IdleChild(
            last_outcome=InterruptedChildTurnOutcome(
                generation=state.active.generation,
                turn_id=state.active.turn_id,
                completed_at_unix_ms=observed_at,
                reason="Subagent turn interrupted by host restart",
            )
        )
    if isinstance(state, ReservedChild):
        return CreationFailedChild(
            failure=SubagentFailure(
                code="subagent_interrupted",
                message="Subagent creation interrupted by host restart",
                retryable=False,
            )
        )
    if isinstance(state, DeletingRunningChild):
        return DeletingIdleChild()
    return state


def _settle_receipt_for_restore(
    receipt: SubagentOperationReceipt,
) -> SubagentOperationReceipt:
    active = _active_receipt(receipt)
    if isinstance(active, SucceededReceipt | FailedReceipt):
        # Already terminal: drop any abandonment wrapper so recovery replays it.
        return receipt.model_copy(update={"state": active}, deep=True)
    return receipt.model_copy(
        update={
            "state": FailedReceipt(
                target=active.target,
                failure=SubagentFailure(
                    code="subagent_interrupted",
                    message="Subagent operation interrupted by host restart",
                    retryable=True,
                ),
            )
        },
        deep=True,
    )


def _add_receipt(
    state: SubagentRuntimeState,
    action: RustRuntimeBuiltinToolCallAction,
    agent_name: str,
    target: SubagentOperationTarget,
) -> None:
    _add_operation_receipt(
        state, action.action_id, request_digest(action), agent_name, target
    )


def _add_operation_receipt(
    state: SubagentRuntimeState,
    operation_key: str,
    digest: str,
    agent_name: str,
    target: SubagentOperationTarget,
) -> None:
    sequence = state.next_operation_sequence
    state.next_operation_sequence += 1
    state.operation_receipts[operation_key] = SubagentOperationReceipt(
        action_id=operation_key,
        admission_sequence=sequence,
        agent_name=agent_name,
        request_digest=digest,
        state=PreparedReceipt(target=target),
    )


def _host_operation_digest(operation: str, agent_name: str) -> str:
    return sha256_json({
        "name": f"host.{operation}",
        "arguments": {"agentName": agent_name},
    })


def _set_receipt_state(
    state: SubagentRuntimeState,
    action_id: str,
    receipt_state: ActiveSubagentReceiptState,
) -> None:
    state.operation_receipts[action_id].state = receipt_state


def _active_receipt(receipt: SubagentOperationReceipt) -> ActiveSubagentReceiptState:
    if isinstance(receipt.state, AbandoningReceipt):
        return receipt.state.previous
    return receipt.state


def _terminal_receipt_output(
    receipt: ActiveSubagentReceiptState,
) -> dict[str, JsonValue] | None:
    if isinstance(receipt, SucceededReceipt):
        if not isinstance(receipt.result, dict):
            raise UnsafeSubagentRecovery(
                "subagent_recovery_unsafe", "Stored subagent result is not an object"
            )
        return cast(dict[str, JsonValue], receipt.result)
    if isinstance(receipt, FailedReceipt):
        return error_output(receipt.failure)
    return None


def _result_event(
    action: RustRuntimeBuiltinToolCallAction,
    output: dict[str, JsonValue],
    annotations: dict[str, JsonValue] | None = None,
) -> RustToolSucceededEvent:
    return RustToolSucceededEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolSuccessResult(
            structured_content=cast(JsonValue, output), _meta=annotations or None
        ),
    )


def _unsafe_recovery_event(
    action: RustRuntimeBuiltinToolCallAction, code: str, message: str
) -> RustFailTurnEvent:
    return RustFailTurnEvent(
        expected_turn_id=action.turn_id,
        action_id=action.action_id,
        error=RustProtocolError(
            code=code,
            message=message,
            retryable=False,
            details={"action_kind": action.call.name},
        ),
    )


def _current_generation(child: ChildSessionRecord) -> int | None:
    if isinstance(child.state, RunningChild | DeletingRunningChild):
        return child.state.active.generation
    if isinstance(child.state, IdleChild):
        return child.state.last_outcome.generation
    if isinstance(child.state, TurnFailedChild):
        return child.state.outcome.generation
    return None


def _require_current_generation(child: ChildSessionRecord) -> ChildGenerationRef:
    if isinstance(child.state, RunningChild | DeletingRunningChild):
        return child.state.active
    if isinstance(child.state, IdleChild):
        outcome = child.state.last_outcome
    elif isinstance(child.state, TurnFailedChild):
        outcome = child.state.outcome
    else:
        raise UnsafeSubagentRecovery(
            "subagent_recovery_unsafe", "Sendable child has no current generation"
        )
    return ChildGenerationRef(generation=outcome.generation, turn_id=outcome.turn_id)


def _stored_outcome(
    child: ChildSessionRecord, generation: int
) -> ChildTurnOutcome | None:
    if (
        isinstance(child.state, IdleChild)
        and child.state.last_outcome.generation == generation
    ):
        return child.state.last_outcome
    if (
        isinstance(child.state, TurnFailedChild)
        and child.state.outcome.generation == generation
    ):
        return child.state.outcome
    return None


def _longest_waiting_child(state: SubagentRuntimeState) -> ChildSessionRecord | None:
    """The finished child idle the longest, skipping any an operation or result still needs."""
    busy = {
        receipt.agent_name
        for receipt in state.operation_receipts.values()
        if not isinstance(_active_receipt(receipt), SucceededReceipt | FailedReceipt)
    }
    busy.update(item.agent_name for item in state.notifications.pending)
    waiting: list[tuple[int, int, ChildSessionRecord]] = []
    for child in state.children.values():
        if child.agent_name in busy:
            continue
        if isinstance(child.state, IdleChild):
            finished_at = child.state.last_outcome.completed_at_unix_ms
        elif isinstance(child.state, TurnFailedChild):
            finished_at = child.state.outcome.completed_at_unix_ms
        else:
            continue
        waiting.append((finished_at, child.admission_sequence, child))
    if not waiting:
        return None
    return min(waiting, key=lambda item: item[:2])[2]


def _target_generation(target: CloseIdleTarget | CloseRunningTarget) -> int | None:
    return target.command.generation if isinstance(target, CloseRunningTarget) else None


def _queue_outcome_notification(
    state: SubagentRuntimeState, child: ChildSessionRecord, outcome: ChildTurnOutcome
) -> None:
    if child.last_notified_generation >= outcome.generation:
        return
    if any(
        item.agent_name == child.agent_name and item.generation == outcome.generation
        for item in state.notifications.pending
    ):
        return
    state.notifications.pending.append(pending_notification(state, child, outcome))
    state.notifications.next_sequence += 1


def _sorted_state(state: SubagentRuntimeState) -> SubagentRuntimeState:
    state.children = dict(sorted(state.children.items()))
    state.operation_receipts = dict(sorted(state.operation_receipts.items()))
    state.notifications.pending.sort(key=lambda item: item.sequence)
    return SubagentRuntimeState.model_validate(state.model_dump(mode="python"))


def _now_milliseconds() -> int:
    return time.time_ns() // 1_000_000


def _operation_name(
    action_name: str,
) -> Literal["list", "spawn", "wait", "send_message", "interrupt", "close"]:
    match action_name:
        case "agents.list":
            return "list"
        case "agents.spawn":
            return "spawn"
        # Deprecated: replay-only; `wait` is now standalone.
        case "subagent.wait":
            return "wait"
        case "agents.send_message":
            return "send_message"
        case "agents.interrupt":
            return "interrupt"
        # Deprecated: replay-only; `stop` has no replacement.
        case "subagent.stop":
            return "close"
        case _:
            raise ValueError(f"unsupported subagent operation: {action_name}")


def _event_outcome(
    event: RustEvent,
    *,
    operation: Literal["list", "spawn", "wait", "send_message", "interrupt", "close"],
) -> tuple[Literal["failure", "success", "timeout"], str | None]:
    if isinstance(event, RustFailTurnEvent):
        return "failure", event.error.code
    if not isinstance(event, RustToolSucceededEvent):
        return "failure", type(event).__name__
    content = event.result.structured_content
    if operation == "list":
        return "success", None
    if isinstance(content, dict) and content.get("type") == "success":
        return "success", None
    error = content.get("error") if isinstance(content, dict) else None
    failure_code = (
        error.partition(":")[0] if isinstance(error, str) else "invalid_result"
    )
    if operation == "wait" and failure_code == "subagent_wait_timeout":
        return "timeout", failure_code
    return "failure", failure_code


def _stops_after_delivery(
    agent_name: str, generation: int
) -> Callable[[list[ChildStopV1]], list[ChildStopV1]]:
    """The stops left once the result of ``agent_name``'s Turn ``generation`` is
    delivered: that Turn's stop, and any older one of the child, are done.
    """

    def remaining(stops: list[ChildStopV1]) -> list[ChildStopV1]:
        return [
            stop
            for stop in stops
            if stop.agent_name != agent_name or stop.generation > generation
        ]

    return remaining


def _pending_notification_outcome(
    state: SubagentRuntimeState, agent_name: str, generation: int
) -> ChildTurnOutcome | None:
    """The stored outcome of a queued notification's Turn; none once its child
    has taken a later Turn, as the notification does not need it to be delivered.
    """
    child = state.children[agent_name]
    outcome = _stored_outcome(child, generation)
    if outcome is not None:
        return outcome
    for receipt in state.operation_receipts.values():
        receipt_state = _active_receipt(receipt)
        if (
            receipt.agent_name == agent_name
            and isinstance(receipt_state, CloseOutcomeRecordedReceipt)
            and receipt_state.outcome.generation == generation
        ):
            return receipt_state.outcome
    return None


def _close_receipt_for_generation(
    state: SubagentRuntimeState, agent_name: str, generation: int
) -> SubagentOperationReceipt | None:
    for receipt in state.operation_receipts.values():
        receipt_state = _active_receipt(receipt)
        if receipt.agent_name != agent_name:
            continue
        target = receipt_state.target
        if (
            isinstance(target, CloseRunningTarget)
            and target.command.generation == generation
        ):
            return receipt
    return None


__all__ = ["ChildInterruptResult", "ChildMessageResult", "SubagentController"]
