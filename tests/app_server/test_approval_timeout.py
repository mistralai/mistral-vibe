from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextlib
from pathlib import Path

from pydantic import JsonValue, ValidationError
import pytest

from vibe.app_server._approval_timeout import (
    CONSECUTIVE_TIMEOUT_LIMIT,
    SMART_APPROVE_DEFAULT_TIMEOUT_SECONDS,
    ApprovalTimeoutScheduler,
    ApprovalTimeoutState,
    approval_timeout_reason,
    format_timeout_duration,
    remaining_timeout_seconds,
    resolve_approval_timeout,
)
from vibe.app_server.approvals.policy import (
    AskUser,
    ConversationFacts,
    Deny,
    GatedCall,
    RuleOutcome,
    Settlement,
)
from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions
from vibe.app_server.smart_approve._local import LocalToolPolicy
from vibe.app_server.smart_approve._request import (
    Classification,
    ClassificationRequest,
    ClassificationTier,
    ClassificationVerdict,
)
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema


class _StubClassifier:
    def __init__(self, verdict: ClassificationVerdict = ClassificationVerdict.PROMPT):
        self.verdict = verdict

    async def classify(self, request: ClassificationRequest) -> Classification:
        return Classification(
            verdict=self.verdict,
            tier=ClassificationTier.FAST,
            reason=f"Risky {request.tool_name}",
            risk_level="medium",
            user_authorization="none",
        )


class _RecordingTelemetry:
    def __init__(self) -> None:
        self.events: list[dict[str, JsonValue]] = []

    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        self.events.append(dict(properties))


def _call(
    tool_call_id: str,
    command: str,
    *,
    session_id: str = "session-1",
    turn_id: str = "turn-1",
) -> GatedCall:
    return GatedCall(
        session_id=session_id,
        root_session_id=session_id,
        turn_id=turn_id,
        tool_call_id=tool_call_id,
        tool_name="bash",
        tool_id="file_system.bash",
        arguments={"command": command},
        can_ask_user=True,
    )


def _rules() -> RuleOutcome:
    return RuleOutcome(
        allowed_by=None,
        shell_write_paths=(),
        unplaced_shell_writes=(),
        writable_roots=("/work",),
        project_roots=("/work",),
    )


def test_resolve_approval_timeout_respects_mode_and_explicit_setting() -> None:
    assert (
        resolve_approval_timeout(None, smart_approve=True)
        == SMART_APPROVE_DEFAULT_TIMEOUT_SECONDS
    )
    assert resolve_approval_timeout(None, smart_approve=False) is None
    assert resolve_approval_timeout(0, smart_approve=True) is None
    assert resolve_approval_timeout(0, smart_approve=False) is None
    assert resolve_approval_timeout(90, smart_approve=True) == 90.0
    assert resolve_approval_timeout(90, smart_approve=False) == 90.0


def test_format_and_reason_distinguish_normal_and_fast_fail_timeouts() -> None:
    assert format_timeout_duration(300) == "5m"
    assert format_timeout_duration(45) == "45s"
    assert format_timeout_duration(90) == "90s"

    normal = approval_timeout_reason(300, fast_failed=False)
    assert "5m" in normal
    assert "do not immediately retry" in normal.lower()

    fast = approval_timeout_reason(300, fast_failed=True)
    assert str(CONSECUTIVE_TIMEOUT_LIMIT) in fast
    assert "without waiting" in fast.lower()
    assert "do not immediately retry" in fast.lower()


def test_remaining_timeout_preserves_deadline_and_clamps_clock_skew() -> None:
    assert remaining_timeout_seconds(300.0, 100_000, now_ms_value=160_000) == 240.0
    assert remaining_timeout_seconds(300.0, 100_000, now_ms_value=500_000) == 0.0
    assert remaining_timeout_seconds(300.0, 200_000, now_ms_value=100_000) == 300.0
    assert remaining_timeout_seconds(300.0, None, now_ms_value=100_000) == 300.0


@pytest.mark.asyncio
async def test_config_schema_and_env_var_accept_zero_and_reject_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_APPROVAL_TIMEOUT_SECONDS", "120")
    layer = SuppliedUserConfigLayer(data={})
    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema,
        layers=[layer, EnvironmentLayer(schema=VibeConfigSchema)],
        default_layer_resolver=lambda: layer,
    )
    assert orchestrator.config.approval_timeout_seconds == 120

    monkeypatch.setenv("VIBE_APPROVAL_TIMEOUT_SECONDS", "0")
    await orchestrator.reload()
    assert orchestrator.config.approval_timeout_seconds == 0

    with pytest.raises(ValidationError):
        VibeConfigSchema(approval_timeout_seconds=-1)


@pytest.mark.asyncio
async def test_scheduler_fires_after_deadline_and_preserves_opened_at() -> None:
    now_ms = 1_000_000
    expired: list[tuple[str, str, str, bool]] = []
    done = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        expired.append((session_id, callback_id, reason, fast_failed))
        done.set()
        return True

    state = ApprovalTimeoutState(lambda: 0.05, now_ms=lambda: now_ms)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout)
    try:
        scheduler.watch("s1", "cb-past", opened_at_ms=now_ms - 60_000)
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert len(expired) == 1
        assert expired[0][:2] == ("s1", "cb-past")
        assert expired[0][3] is False
        assert state.consecutive_timeouts == 1
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_three_consecutive_timeouts_trigger_fast_fail_until_user_activity() -> (
    None
):
    timeout_s = 0.02
    events: list[tuple[str, bool]] = []
    fired = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        events.append((callback_id, fast_failed))
        fired.set()
        return True

    state = ApprovalTimeoutState(lambda: timeout_s)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout)
    try:
        for index in range(CONSECUTIVE_TIMEOUT_LIMIT):
            fired.clear()
            scheduler.watch("s1", f"cb-{index}")
            await asyncio.wait_for(fired.wait(), timeout=1.0)
        assert [fast for _, fast in events] == [False, False, False]
        assert state.fast_failing() is True

        # Fourth prompt fails fast even with a long configured timeout.
        timeout_s = 300.0
        fired.clear()
        scheduler.watch("s1", "cb-fast")
        await asyncio.wait_for(fired.wait(), timeout=0.5)
        assert events[-1] == ("cb-fast", True)

        # User activity resets the counter so the next prompt waits normally.
        scheduler.on_user_activity()
        assert state.consecutive_timeouts == 0
        assert state.fast_failing() is False
        fired.clear()
        scheduler.watch("s1", "cb-after-reset")
        await asyncio.sleep(0.03)
        assert not fired.is_set()
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_race_with_late_answer_does_not_increment_counter() -> None:
    fired = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        fired.set()
        return False

    state = ApprovalTimeoutState(lambda: 0.01)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout)
    try:
        scheduler.watch("s1", "cb-race")
        await asyncio.wait_for(fired.wait(), timeout=1.0)
        await asyncio.sleep(0)
        assert state.consecutive_timeouts == 0
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_reconcile_cancels_when_disabled_and_arms_when_enabled() -> (
    None
):
    timeout_s: float | None = 0.05
    fired = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        fired.set()
        return True

    state = ApprovalTimeoutState(lambda: timeout_s)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout)
    try:
        scheduler.watch("s1", "cb-1")
        timeout_s = None
        scheduler.reconcile()
        await asyncio.sleep(0.08)
        assert not fired.is_set()

        timeout_s = 0.02
        scheduler.reconcile()
        await asyncio.wait_for(fired.wait(), timeout=1.0)
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_smart_approve_timeout_resets_streak_keeps_denied_and_logs_telemetry() -> (
    None
):
    sessions = SmartApproveSessions()
    telemetry = _RecordingTelemetry()
    policy = SmartApprovePolicy(_StubClassifier(), telemetry, sessions)
    facts = ConversationFacts(
        last_user_message="do the work", answers_since_user_message=()
    )

    # Two deny-and-continue calls build streak to 2; the third escalates.
    ans1 = await policy.decide(_call("c1", "rm -rf /tmp/a"), _rules(), facts)
    assert isinstance(ans1.decision, Deny)
    await policy.settled(
        _call("c1", "rm -rf /tmp/a"), Settlement("denied", "policy", None)
    )

    ans2 = await policy.decide(_call("c2", "rm -rf /tmp/b"), _rules(), facts)
    assert isinstance(ans2.decision, Deny)
    await policy.settled(
        _call("c2", "rm -rf /tmp/b"), Settlement("denied", "policy", None)
    )

    ans3 = await policy.decide(_call("c3", "rm -rf /tmp/c"), _rules(), facts)
    assert isinstance(ans3.decision, AskUser)
    await policy.settled(
        _call("c3", "rm -rf /tmp/c"), Settlement("denied", "timeout", None)
    )

    assert telemetry.events[-1]["outcome"] == "escalated_timed_out"
    assert telemetry.events[-1]["escalated"] is True
    assert "approval_grant" not in telemetry.events[-1]

    # Streak was reset to 0, so a *different* risky call gets deny-and-continue
    # rather than immediately escalating to another blocking prompt.
    ans4 = await policy.decide(_call("c4", "rm -rf /tmp/d"), _rules(), facts)
    assert isinstance(ans4.decision, Deny)

    # Repeating the exact timed-out call still escalates (kept in `denied`).
    ans5 = await policy.decide(_call("c5", "rm -rf /tmp/c"), _rules(), facts)
    assert isinstance(ans5.decision, AskUser)


@pytest.mark.asyncio
async def test_local_tool_policy_upgrades_marked_timeout_settlement() -> None:
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
        ToolPolicySettlement,
    )

    sessions = SmartApproveSessions()
    telemetry = _RecordingTelemetry()
    policy = SmartApprovePolicy(_StubClassifier(), telemetry, sessions)
    local = LocalToolPolicy(policy, lambda: "s1")

    def make_call(call_id: str, cmd: str) -> ToolPolicyCall:
        return ToolPolicyCall(
            session_id="s1",
            turn_id="t1",
            call_id=call_id,
            tool_name="bash",
            arguments={"command": cmd},
            can_ask_user=True,
        )

    rules = ToolPolicyRules(
        allowed_by=None,
        shell_write_paths=(),
        unplaced_shell_writes=(),
        writable_roots=("/work",),
        project_roots=("/work",),
    )
    facts = ToolPolicyFacts(last_user_message="go", answers_since_user_message=())

    # Trigger escalation on the 3rd call, mark timed out in sessions, and
    # settle as the local runtime does ("denied", "user", None).
    for idx in ("c1", "c2", "c3"):
        c = make_call(idx, f"cmd-{idx}")
        await local.decide(c, rules, facts)
        if idx != "c3":
            await local.settled(c, ToolPolicySettlement("denied", "policy", None))

    sessions.mark_timed_out("s1", "c3")
    record = await local.settled(
        make_call("c3", "cmd-c3"), ToolPolicySettlement("denied", "user", None)
    )
    assert record is not None
    assert record["outcome"] == "escalated_timed_out"
    assert telemetry.events[-1]["outcome"] == "escalated_timed_out"
    assert sessions.state("s1").streak == 0


@pytest.mark.asyncio
async def test_wait_for_answer_prefers_completed_answer_over_stale_timeout() -> None:
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.approvals import OpenApproval, RuleAnswer
    from vibe.app_server.approvals._tools import GatedTool, ToolGate
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )

    # Answer resolved synchronously before wait returns wins over timeout.
    state = ApprovalTimeoutState(lambda: 0.001)
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    future.set_result("approved")
    outcome = await state.wait_for_answer(future, opened_at_ms=None)
    assert outcome == ("answered", "approved")

    # ApprovalPrompts.answer returns False after the prompt future was cancelled.
    prompts = ApprovalPrompts(lambda _sid, _cb: None)
    approval = OpenApproval(
        callback_id="cb-late",
        session_id="s1",
        turn_id="t1",
        tool_call_id="c1",
        tool_id="file_system.bash",
        arguments={"command": "rm -rf /tmp/x"},
        builtin=True,
    )
    ask_task = asyncio.create_task(
        prompts.ask(
            approval, GatedTool(ToolGate.BUILTIN, "bash"), RuleAnswer("ask"), None
        )
    )
    await asyncio.sleep(0)
    ask_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ask_task
    late = ApprovalCallbackOutput(
        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
    )
    assert prompts.answer("cb-late", late) is False

    # Answer is rejected once marked expired (one-way expire).
    approval_2 = OpenApproval(
        callback_id="cb-inflight",
        session_id="s1",
        turn_id="t1",
        tool_call_id="c2",
        tool_id="file_system.bash",
        arguments={"command": "rm -rf /tmp/y"},
        builtin=True,
    )
    ask_task_2 = asyncio.create_task(
        prompts.ask(
            approval_2, GatedTool(ToolGate.BUILTIN, "bash"), RuleAnswer("ask"), None
        )
    )
    await asyncio.sleep(0)
    prompts.mark_expired("cb-inflight", "timed out")
    assert prompts.answer("cb-inflight", late) is False
    ask_task_2.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await ask_task_2


def test_history_event_does_not_keep_expired_subagent_callback_in_active_callbacks() -> (
    None
):
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.events import HistoryEntryAdded
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        EffectCallDisplay,
        ExpiredCallbackState,
        GenericEffectDetail,
        IdleSessionStatus,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
        PublicSession,
        PublicSessionState,
    )

    child_id = "child-1"
    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._event_id = 0
    adapter._session = type("Stub", (), {"session_id": "root-1"})()  # type: ignore[assignment]
    adapter._child_states = {
        child_id: PublicSessionState(
            event_id=1,
            session=PublicSession(
                id=child_id,
                title="",
                preview="",
                status=IdleSessionStatus(),
                created_at=1,
                updated_at=1,
            ),
            history=[],
            active_callbacks=[],
        )
    }

    expired = PublicCallbackEntry(
        id="cb-fast",
        session_id=child_id,
        turn_id="turn-1",
        created_at=1,
        updated_at=2,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id="cb-fast",
        title="Approve bash",
        detail=ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="bash",
                input={},
                display=EffectCallDisplay(summary="bash", status_text="Running bash"),
            )
        ),
        state=ExpiredCallbackState(
            reason="Tool approval timed out immediately: 3 unanswered prompts."
        ),
    )

    envelope = adapter._history_event(HistoryEntryAdded(expired))
    assert envelope.child_session is True
    assert adapter._child_states[child_id].active_callbacks == []


@pytest.mark.asyncio
async def test_scheduler_retries_after_transient_timeout_handler_error() -> None:
    attempts = 0
    settled = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient runtime error")
        settled.set()
        return True

    state = ApprovalTimeoutState(lambda: 0.01)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout, retry_delay_s=0.01)
    try:
        scheduler.watch("s1", "cb-retry")
        await asyncio.wait_for(settled.wait(), timeout=1.0)
        assert attempts == 2
        assert state.consecutive_timeouts == 1
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_cancel_during_in_flight_on_timeout_preserves_counter() -> None:
    settled = asyncio.Event()
    scheduler_box: list[ApprovalTimeoutScheduler] = []

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        scheduler_box[0].cancel(session_id, callback_id)
        await asyncio.sleep(0)
        settled.set()
        return True

    state = ApprovalTimeoutState(lambda: 0.01)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout)
    scheduler_box.append(scheduler)
    try:
        scheduler.watch("s1", "cb-self-cancel")
        await asyncio.wait_for(settled.wait(), timeout=1.0)
        await asyncio.sleep(0)
        assert state.consecutive_timeouts == 1
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_cancel_stops_retry_after_transient_error() -> None:
    attempts = 0
    first_failed = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        nonlocal attempts
        attempts += 1
        first_failed.set()
        raise RuntimeError("transient runtime error")

    state = ApprovalTimeoutState(lambda: 0.01)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout, retry_delay_s=0.05)
    try:
        scheduler.watch("s1", "cb-cancel")
        await asyncio.wait_for(first_failed.wait(), timeout=1.0)
        scheduler.cancel("s1", "cb-cancel")
        await asyncio.sleep(0.08)
        assert attempts == 1
        assert state.consecutive_timeouts == 0
    finally:
        await scheduler.close()


def test_session_api_state_keeps_unshown_fast_failed_approval_hidden_and_preserves_non_gate_name(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AnsweredCallbackOutcome,
        ApprovalCallback,
        CallbackOpenedEvent,
        CallbackResolvedEvent,
        Event,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import StreamBatch
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server._session_api_session import ApiSessionState

    # Gate path: unshown fast-failed approval stays completely hidden (no open or resolve entry).
    prompts = ApprovalPrompts(lambda _sid, _cb: None)
    gate_state = ApiSessionState("s1", (tmp_path,), approvals=prompts)
    gate_callback = ApprovalCallback(
        id="cb-fast",
        turn_id="t1",
        tool_call_id="c1",
        tool_id="file_system.bash",
        name=None,
        title="Approve bash",
        description="Run command",
        input={"command": "rm -rf /tmp/x"},
    )
    opened = gate_state.apply(
        StreamBatch(
            events=(
                Event(
                    event_id="1",
                    session_id="s1",
                    emitted_at=1000,
                    payload=CallbackOpenedEvent(callback=gate_callback),
                ),
            )
        )
    )
    assert opened.opened_callbacks == []

    reason = "Tool approval timed out immediately (without waiting)."
    prompts.mark_expired("cb-fast", reason)
    resolved = gate_state.apply(
        StreamBatch(
            events=(
                Event(
                    event_id="2",
                    session_id="s1",
                    emitted_at=1001,
                    payload=CallbackResolvedEvent(
                        callback_id="cb-fast",
                        outcome=AnsweredCallbackOutcome(
                            output={"decision": "deny", "reason": reason}
                        ),
                    ),
                ),
            )
        )
    )
    assert resolved.opened_callbacks == []
    assert resolved.resolved_callbacks == []

    # Non-gate local Session API path keeps callback.name verbatim (e.g. file_system.bash).
    local_state = ApiSessionState("s2", (tmp_path,), approvals=None)
    local_callback = ApprovalCallback(
        id="cb-local",
        turn_id="t1",
        tool_call_id="c1",
        tool_id="file_system.bash",
        name="file_system.bash",
        title="Approve file_system.bash",
        description="Run command",
        input={"command": "echo hi"},
    )
    local_opened = local_state.apply(
        StreamBatch(
            events=(
                Event(
                    event_id="1",
                    session_id="s2",
                    emitted_at=1000,
                    payload=CallbackOpenedEvent(callback=local_callback),
                ),
            )
        )
    )
    assert len(local_opened.opened_callbacks) == 1
    detail = local_opened.opened_callbacks[0]["detail"]
    assert isinstance(detail, dict)
    effect = detail["effect"]
    assert isinstance(effect, dict)
    assert effect["toolName"] == "file_system.bash"


@pytest.mark.asyncio
async def test_local_read_open_callbacks_hides_fast_failing_approvals_and_keeps_resolved_hidden(
    tmp_path: Path,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        EffectCallDisplay,
        GenericEffectDetail,
        OpenCallbackState,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
    )

    watched: list[tuple[str, str]] = []
    done = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        watched.append((session_id, callback_id))
        done.set()
        return True

    state = ApprovalTimeoutState(lambda: 300.0)
    for _ in range(CONSECUTIVE_TIMEOUT_LIMIT):
        state.record_timeout()
    assert state.fast_failing() is True

    open_entry = PublicCallbackEntry(
        id="cb-ff",
        session_id="root-1",
        turn_id="t1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        callback_id="cb-ff",
        title="Approve bash",
        detail=ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="bash",
                input={"command": "echo hi"},
                display=EffectCallDisplay(summary="bash", status_text="Running bash"),
            )
        ),
        state=OpenCallbackState(),
    )

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._closed = False
    adapter._event_id = 0
    adapter._api_path = None
    adapter._host = None
    adapter._session = type(
        "StubSession", (), {"session_id": "root-1", "cwd": str(tmp_path)}
    )()  # type: ignore[assignment]
    adapter._workspace_roots = lambda: ()  # type: ignore[method-assign]
    adapter._open_callbacks = {}
    adapter._callback_inputs = {}
    adapter._recorded_approval_grants = {}
    adapter._child_states = {}
    adapter._notified_callbacks = set()
    adapter._shown_callbacks = set()
    adapter._reported_approval_answers = set()
    adapter._hidden_fast_fail_callbacks = set()
    adapter._timed_out_callbacks = {}
    adapter._approval_timeout_state = state
    adapter._approval_timeouts = ApprovalTimeoutScheduler(state, on_timeout)
    adapter.open_callbacks = lambda: [open_entry]  # type: ignore[method-assign]

    try:
        # read_open_callbacks hides fast-failing approvals from attaching clients
        # while still watching them so they auto-deny immediately.
        returned = await adapter.read_open_callbacks()
        assert returned == []
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert watched == [("root-1", "cb-ff")]

        # Resolving a fast-fail-hidden callback emits no synthetic history entry.
        resolved_events = adapter._callback_events({
            "type": "callback_resolved",
            "callback": {
                "type": "callback",
                "id": "cb-ff",
                "callbackId": "cb-ff",
                "sessionId": "root-1",
                "turnId": "t1",
                "createdAt": 1,
                "updatedAt": 2,
                "generationStatus": "completed",
                "title": "Approve bash",
                "detail": {
                    "kind": "approval",
                    "effect": {
                        "kind": "tool",
                        "toolName": "bash",
                        "input": {"command": "echo hi"},
                        "display": {"summary": "bash", "statusText": "Running bash"},
                    },
                    "requiredPermissions": [],
                    "choices": ["approve", "deny"],
                },
                "state": {"status": "expired", "reason": "fast failed"},
            },
        })
        assert resolved_events == []
    finally:
        await adapter._approval_timeouts.close()


@pytest.mark.asyncio
async def test_start_session_follower_seeds_open_approval_timeouts_synchronously() -> (
    None
):
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    fired: list[tuple[str, str]] = []
    done = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        fired.append((session_id, callback_id))
        done.set()
        return True

    raw_child_cb = {
        "type": "callback",
        "id": "cb-preexisting",
        "callbackId": "cb-preexisting",
        "sessionId": "child-1",
        "turnId": "t1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "title": "Approve bash",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": "bash",
                "input": {"command": "echo hi"},
                "display": {"summary": "bash", "statusText": "Running bash"},
            },
            "requiredPermissions": [],
            "choices": ["approve", "deny"],
        },
        "state": {"status": "open"},
    }

    class _StubHost:
        def open_callbacks(self, session_id: str) -> tuple[dict[str, object], ...]:
            assert session_id == "root-1"
            return (raw_child_cb,)

    class _StubFollower:
        def start(self, *_args: object, **_kwargs: object) -> None:
            pass

    class _StubSession:
        session_id = "root-1"
        cwd = "/work"
        active_turn_id = "t1"

        def observe_events(
            self, _id: str, _cb: object, *, places_notices: bool = True
        ) -> object:
            return type(
                "Snap", (), {"state": type("State", (), {"active_callbacks": []})()}
            )()

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._closed = False
    adapter._api_path = None
    adapter._host = _StubHost()  # type: ignore[assignment]
    adapter._session = _StubSession()  # type: ignore[assignment]
    adapter._follower = _StubFollower()  # type: ignore[assignment]
    adapter._at_open = None
    adapter._prompt_queue = None
    adapter._observing_approval_callbacks = False
    adapter._session_follower_feed = lambda: None  # type: ignore[method-assign,return-value]
    adapter._workspace_roots = lambda: ()  # type: ignore[method-assign]
    adapter._open_callbacks = {}
    adapter._hidden_fast_fail_callbacks = set()
    adapter._approval_timeout_state = ApprovalTimeoutState(lambda: 0.01)
    adapter._approval_timeouts = ApprovalTimeoutScheduler(
        adapter._approval_timeout_state, on_timeout
    )

    try:
        await adapter.start_session_follower()
        assert not hasattr(adapter, "_approval_timeout_catchup_task")
        assert ("child-1", "cb-preexisting") in adapter._open_callbacks
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert fired == [("child-1", "cb-preexisting")]
    finally:
        await adapter._approval_timeouts.close()


@pytest.mark.asyncio
async def test_local_adapter_watches_unsubscribed_subagent_approval_for_timeout() -> (
    None
):
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    fired: list[tuple[str, str]] = []
    done = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        fired.append((session_id, callback_id))
        done.set()
        return True

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._closed = False
    adapter._api_path = None
    adapter._events_subscribed = False
    adapter._open_callbacks = {}
    adapter._notified_callbacks = set()
    adapter._shown_callbacks = set()
    adapter._hidden_fast_fail_callbacks = set()
    adapter._reported_approval_answers = set()
    adapter._timed_out_callbacks = {}
    adapter._session = type(
        "StubSession", (), {"session_id": "root-1", "cwd": "/work"}
    )()  # type: ignore[assignment]
    adapter._workspace_roots = lambda: ()  # type: ignore[method-assign]
    adapter._approval_timeout_state = ApprovalTimeoutState(lambda: 0.01)
    adapter._approval_timeouts = ApprovalTimeoutScheduler(
        adapter._approval_timeout_state, on_timeout
    )

    child_callback = {
        "type": "callback",
        "id": "cb-child-1",
        "callbackId": "cb-child-1",
        "sessionId": "child-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "title": "Approve bash",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": "bash",
                "input": {"command": "echo hi"},
                "display": {"summary": "bash", "statusText": "Running bash"},
            },
            "requiredPermissions": [],
            "choices": ["approve", "deny"],
        },
        "state": {"status": "open"},
    }
    try:
        adapter._observe_approval_callbacks({
            "type": "child_session_event",
            "sessionId": "child-1",
            "event": {"type": "callback_requested", "callback": child_callback},
        })
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert fired == [("child-1", "cb-child-1")]

        # A resolved child callback cancels an armed timer and cleans up state.
        child_callback_2 = {
            **child_callback,
            "id": "cb-child-2",
            "callbackId": "cb-child-2",
        }
        adapter._approval_timeout_state = ApprovalTimeoutState(lambda: 0.2)
        adapter._observe_approval_callbacks({
            "type": "child_session_event",
            "sessionId": "child-1",
            "event": {"type": "callback_requested", "callback": child_callback_2},
        })
        assert ("child-1", "cb-child-2") in adapter._open_callbacks
        adapter._observe_approval_callbacks({
            "type": "child_session_event",
            "sessionId": "child-1",
            "event": {"type": "callback_resolved", "callback": child_callback_2},
        })
        assert ("child-1", "cb-child-2") not in adapter._open_callbacks
    finally:
        await adapter._approval_timeouts.close()


@pytest.mark.asyncio
async def test_local_respond_to_callback_skips_grant_when_timeout_in_flight_and_rewatches_failed_cancel_turn() -> (
    None
):
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
        EffectCallDisplay,
        GenericEffectDetail,
        OpenCallbackState,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
    )
    from vibe.app_server.protocol import (
        CallbackResult,
        CallbackResultParams,
        ProtocolErrorCode,
    )

    entry = PublicCallbackEntry(
        id="cb-race",
        session_id="root-1",
        turn_id="t1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        callback_id="cb-race",
        title="Approve bash",
        detail=ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="bash",
                input={"command": "echo hi"},
                display=EffectCallDisplay(summary="bash", status_text="Running bash"),
            )
        ),
        state=OpenCallbackState(),
    )

    grants: list[object] = []
    fired = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        fired.set()
        return True

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._closed = False
    adapter._api_path = None
    adapter._session = type("StubSession", (), {"session_id": "root-1"})()  # type: ignore[assignment]
    adapter._open_callbacks = {("root-1", "cb-race"): entry}
    adapter._timed_out_callbacks = {("root-1", "cb-race"): "timed out"}
    adapter._approval_timeout_state = ApprovalTimeoutState(lambda: 0.01)
    adapter._approval_timeouts = ApprovalTimeoutScheduler(
        adapter._approval_timeout_state, on_timeout
    )
    adapter._require_session = lambda _sid: None  # type: ignore[method-assign]
    adapter._require_subagent_session = lambda _sid: None  # type: ignore[method-assign]

    async def fake_grant(detail: object, output: object) -> None:
        grants.append((detail, output))

    async def closed_send(_params: object) -> object:
        raise SessionBackendError(ProtocolErrorCode.CALLBACK_CLOSED, "closed")

    adapter._record_approval_grant = fake_grant  # type: ignore[method-assign]
    adapter._send_callback_result = closed_send  # type: ignore[method-assign]

    try:
        # Part 1: timeout already in flight + runtime rejects late user answer -> no grant persisted.
        params_approve = CallbackResultParams(
            session_id="root-1",
            result=CallbackResult(
                callback_id="cb-race",
                output=ApprovalCallbackOutput(
                    decision=ApprovalDecision(
                        type=ApprovalDecisionType.APPROVE_PERMANENTLY
                    )
                ).model_dump(mode="json", by_alias=True),
            ),
        )
        with pytest.raises(SessionBackendError):
            await adapter.respond_to_callback(params_approve)
        assert grants == []

        # Part 2: failed cancel_turn re-arms the approval timeout.
        adapter._timed_out_callbacks.clear()

        async def fail_cancel(*_args: object) -> object:
            raise RuntimeError("transient cancel failure")

        adapter._cancel_turn_from_approval = fail_cancel  # type: ignore[method-assign]
        params_cancel = CallbackResultParams(
            session_id="root-1",
            result=CallbackResult(
                callback_id="cb-race",
                output=ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.CANCEL_TURN)
                ).model_dump(mode="json", by_alias=True),
            ),
        )
        with pytest.raises(RuntimeError, match="transient cancel failure"):
            await adapter.respond_to_callback(params_cancel)
        await asyncio.wait_for(fired.wait(), timeout=1.0)

        # Part 3: non-SessionBackendError in _expire_open_approval clears stale timeout markers.
        adapter._reported_approval_answers = set()
        adapter._commands = type(
            "StubCommands",
            (),
            {
                "respond_to_callback": staticmethod(
                    lambda _p: asyncio.sleep(0, result=None)
                )
            },
        )()  # type: ignore[assignment]

        async def boom(_p: object) -> object:
            raise RuntimeError("transport down")

        adapter._commands.respond_to_callback = boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="transport down"):
            await adapter._expire_open_approval(
                "root-1", "cb-race", "timed out", fast_failed=False
            )
        assert ("root-1", "cb-race") not in adapter._timed_out_callbacks
    finally:
        await adapter._approval_timeouts.close()


def test_callback_events_preserves_winning_user_answer_when_timeout_marker_is_set(
    tmp_path: Path,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.events import HistoryEntryUpdated
    from vibe.app_server.models import (
        AnsweredCallbackState,
        ExpiredCallbackState,
        PublicCallbackEntry,
    )

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._event_id = 0
    adapter._session = type(
        "StubSession", (), {"session_id": "root-1", "cwd": str(tmp_path)}
    )()  # type: ignore[assignment]
    adapter._workspace_roots = lambda: ()  # type: ignore[method-assign]
    adapter._open_callbacks = {}
    adapter._callback_inputs = {}
    adapter._recorded_approval_grants = {}
    adapter._child_states = {}
    adapter._notified_callbacks = set()
    adapter._shown_callbacks = set()
    adapter._reported_approval_answers = set()
    adapter._hidden_fast_fail_callbacks = set()
    adapter._timed_out_callbacks = {
        ("root-1", "cb-win"): "Tool approval timed out after 5m",
        ("root-1", "cb-exp"): "Tool approval timed out after 5m",
    }
    adapter._approval_timeouts = ApprovalTimeoutScheduler(
        ApprovalTimeoutState(lambda: None),
        lambda *_args: asyncio.sleep(0, result=False),
    )

    base_cb = {
        "type": "callback",
        "sessionId": "root-1",
        "turnId": "t1",
        "createdAt": 1,
        "updatedAt": 2,
        "generationStatus": "completed",
        "title": "Approve bash",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": "bash",
                "input": {"command": "echo hi"},
                "display": {"summary": "bash", "statusText": "Running bash"},
            },
            "requiredPermissions": [],
            "choices": ["approve", "deny"],
        },
    }

    # User approve won at runtime despite an in-flight timeout marker -> stays answered.
    win_events = adapter._callback_events({
        "type": "callback_resolved",
        "callback": {
            **base_cb,
            "id": "cb-win",
            "callbackId": "cb-win",
            "state": {
                "status": "answered",
                "output": {"type": "approval", "decision": {"type": "approve"}},
            },
        },
    })
    assert win_events is not None
    assert len(win_events) == 1
    assert isinstance(win_events[0].event, HistoryEntryUpdated)
    assert isinstance(win_events[0].event.entry, PublicCallbackEntry)
    assert isinstance(win_events[0].event.entry.state, AnsweredCallbackState)

    # Matching timeout deny outcome -> rewritten to expired.
    exp_events = adapter._callback_events({
        "type": "callback_resolved",
        "callback": {
            **base_cb,
            "id": "cb-exp",
            "callbackId": "cb-exp",
            "state": {
                "status": "answered",
                "output": {
                    "decision": "deny",
                    "reason": "Tool approval timed out after 5m",
                },
            },
        },
    })
    assert exp_events is not None
    assert len(exp_events) == 1
    assert isinstance(exp_events[0].event, HistoryEntryUpdated)
    assert isinstance(exp_events[0].event.entry, PublicCallbackEntry)
    assert isinstance(exp_events[0].event.entry.state, ExpiredCallbackState)


@pytest.mark.asyncio
async def test_read_open_callbacks_keeps_already_notified_approval_visible_when_fast_failing(
    tmp_path: Path,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.events import HistoryEntryUpdated
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        EffectCallDisplay,
        ExpiredCallbackState,
        GenericEffectDetail,
        OpenCallbackState,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
    )

    state = ApprovalTimeoutState(lambda: 300.0)
    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._closed = False
    adapter._event_id = 0
    adapter._api_path = None
    adapter._host = None
    adapter._context = type(
        "StubContext",
        (),
        {"session_hooks": type("StubHooks", (), {"notification": False})()},
    )()  # type: ignore[assignment]
    adapter._session = type(
        "StubSession", (), {"session_id": "root-1", "cwd": str(tmp_path)}
    )()  # type: ignore[assignment]
    adapter._workspace_roots = lambda: ()  # type: ignore[method-assign]
    adapter._open_callbacks = {}
    adapter._callback_inputs = {}
    adapter._recorded_approval_grants = {}
    adapter._child_states = {}
    adapter._notified_callbacks = set()
    adapter._shown_callbacks = set()
    adapter._reported_approval_answers = set()
    adapter._hidden_fast_fail_callbacks = set()
    adapter._timed_out_callbacks = {}
    adapter._approval_timeout_state = state
    adapter._approval_timeouts = ApprovalTimeoutScheduler(
        state, lambda *_args: asyncio.sleep(0, result=False)
    )

    def _raw_cb(cb_id: str, *, state_payload: dict[str, object]) -> dict[str, object]:
        return {
            "type": "callback",
            "id": cb_id,
            "callbackId": cb_id,
            "sessionId": "root-1",
            "turnId": "t1",
            "createdAt": 1000,
            "updatedAt": 1000,
            "generationStatus": (
                "in_progress" if state_payload["status"] == "open" else "completed"
            ),
            "title": "Approve bash",
            "detail": {
                "kind": "approval",
                "effect": {
                    "kind": "tool",
                    "toolName": "bash",
                    "input": {"command": f"echo {cb_id}"},
                    "display": {"summary": "bash", "statusText": "Running bash"},
                },
                "requiredPermissions": [],
                "choices": ["approve", "deny"],
            },
            "state": state_payload,
        }

    def _open_entry(cb_id: str) -> PublicCallbackEntry:
        return PublicCallbackEntry(
            id=cb_id,
            session_id="root-1",
            turn_id="t1",
            created_at=1000,
            updated_at=1000,
            generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
            callback_id=cb_id,
            title="Approve bash",
            detail=ApprovalCallbackDetail(
                effect=GenericEffectDetail(
                    tool_name="bash",
                    input={"command": f"echo {cb_id}"},
                    display=EffectCallDisplay(
                        summary="bash", status_text="Running bash"
                    ),
                )
            ),
            state=OpenCallbackState(),
        )

    try:
        # D opens before the 3rd timeout, so client 1 already received CallbackRequested.
        opened_d = adapter._callback_events({
            "type": "callback_requested",
            "callback": _raw_cb("cb-d", state_payload={"status": "open"}),
        })
        assert opened_d is not None and len(opened_d) == 2
        assert ("root-1", "cb-d") in adapter._notified_callbacks

        # A-C expire -> streak hits 3 -> fast_failing() becomes True.
        for _ in range(CONSECUTIVE_TIMEOUT_LIMIT):
            state.record_timeout()
        assert state.fast_failing() is True

        # A second client reattaches while D (already shown) and E (never shown) are open.
        adapter.open_callbacks = lambda: [_open_entry("cb-d"), _open_entry("cb-e")]  # type: ignore[method-assign]
        returned = await adapter.read_open_callbacks()
        assert [cb.id for cb in returned] == ["cb-d"]
        assert ("root-1", "cb-d") not in adapter._hidden_fast_fail_callbacks
        assert ("root-1", "cb-e") in adapter._hidden_fast_fail_callbacks

        # When D expires later, its close event must reach the clients showing it.
        adapter._timed_out_callbacks[("root-1", "cb-d")] = (
            "Tool approval timed out after 5m"
        )
        closed_d = adapter._callback_events({
            "type": "callback_resolved",
            "callback": _raw_cb(
                "cb-d",
                state_payload={
                    "status": "answered",
                    "output": {
                        "decision": "deny",
                        "reason": "Tool approval timed out after 5m",
                    },
                },
            ),
        })
        assert closed_d is not None and len(closed_d) == 1
        assert isinstance(closed_d[0].event, HistoryEntryUpdated)
        assert isinstance(closed_d[0].event.entry, PublicCallbackEntry)
        assert isinstance(closed_d[0].event.entry.state, ExpiredCallbackState)

        # E was never shown, so its close stays hidden.
        closed_e = adapter._callback_events({
            "type": "callback_resolved",
            "callback": _raw_cb(
                "cb-e", state_payload={"status": "expired", "reason": "fast-failed"}
            ),
        })
        assert closed_e == []

        # If read_open_callbacks hides F while fast-failing, then user activity
        # resets fast_failing() before callback_requested arrives, emitting F must
        # clear _hidden_fast_fail_callbacks so F's later close is not dropped.
        adapter.open_callbacks = lambda: [_open_entry("cb-f")]  # type: ignore[method-assign]
        assert await adapter.read_open_callbacks() == []
        assert ("root-1", "cb-f") in adapter._hidden_fast_fail_callbacks

        state.record_user_activity()
        assert state.fast_failing() is False
        notified_hooks: list[str] = []
        adapter._notify_callback_opened = lambda cb: notified_hooks.append(cb.id)  # type: ignore[method-assign]

        # Reading open callbacks before callback_requested must not suppress hooks.
        assert [cb.id for cb in await adapter.read_open_callbacks()] == ["cb-f"]
        assert notified_hooks == []
        opened_f = adapter._callback_events({
            "type": "callback_requested",
            "callback": _raw_cb("cb-f", state_payload={"status": "open"}),
        })
        assert opened_f is not None and len(opened_f) == 2
        assert notified_hooks == ["cb-f"]
        assert ("root-1", "cb-f") not in adapter._hidden_fast_fail_callbacks

        closed_f = adapter._callback_events({
            "type": "callback_resolved",
            "callback": _raw_cb(
                "cb-f", state_payload={"status": "expired", "reason": "timed out"}
            ),
        })
        assert closed_f is not None and len(closed_f) == 1
    finally:
        await adapter._approval_timeouts.close()


@pytest.mark.asyncio
async def test_scheduler_does_not_mark_shown_sibling_as_fast_failed_after_full_wait() -> (
    None
):
    fired: list[tuple[str, str, bool]] = []
    all_four = asyncio.Event()
    fifth_done = asyncio.Event()

    async def on_timeout(
        session_id: str, callback_id: str, reason: str, fast_failed: bool
    ) -> bool:
        fired.append((callback_id, reason, fast_failed))
        if len(fired) == 4:
            all_four.set()
        if len(fired) == 5:
            fifth_done.set()
        return True

    state = ApprovalTimeoutState(lambda: 0.03)
    scheduler = ApprovalTimeoutScheduler(state, on_timeout)
    try:
        for idx in range(1, 5):
            scheduler.watch("s1", f"cb-{idx}")
        await asyncio.wait_for(all_four.wait(), timeout=1.0)
        assert [fast for _, _, fast in fired] == [False, False, False, False]
        assert all("without waiting" not in reason.lower() for _, reason, _ in fired)

        scheduler.watch("s1", "cb-5")
        await asyncio.wait_for(fifth_done.wait(), timeout=1.0)
        assert fired[-1][0] == "cb-5"
        assert fired[-1][2] is True
        assert "without waiting" in fired[-1][1].lower()
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_gate_answer_during_in_flight_expiry_raises_callback_closed() -> None:
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
        EffectCallDisplay,
        GenericEffectDetail,
        OpenCallbackState,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
    )
    from vibe.app_server.protocol import (
        CallbackResult,
        CallbackResultParams,
        ProtocolErrorCode,
    )

    detail = ApprovalCallbackDetail(
        effect=GenericEffectDetail(
            tool_name="bash",
            input={"command": "echo hi"},
            display=EffectCallDisplay(summary="bash", status_text="Running bash"),
        ),
        choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
    )
    entry = PublicCallbackEntry(
        id="cb-gate",
        session_id="root-1",
        turn_id="t1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        callback_id="cb-gate",
        title="Approve bash",
        detail=detail,
        state=OpenCallbackState(),
    )

    class StubApiPath:
        def answer_approval(
            self, callback_id: str, output: ApprovalCallbackOutput
        ) -> bool:
            return False

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._api_path = StubApiPath()  # type: ignore[assignment]
    adapter._uses_approval_gate = lambda: True  # type: ignore[method-assign]
    adapter._open_callbacks = {("root-1", "cb-gate"): entry}
    adapter._refuse_malformed_question_answer = lambda _p: None  # type: ignore[method-assign]

    params = CallbackResultParams(
        session_id="root-1",
        result=CallbackResult(
            callback_id="cb-gate",
            output=ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
            ).model_dump(mode="json", by_alias=True),
        ),
    )

    with pytest.raises(SessionBackendError) as exc:
        await adapter.respond_to_callback(params)
    assert exc.value.code is ProtocolErrorCode.CALLBACK_CLOSED
