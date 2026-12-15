"""How a Session hands Smart Approve to the local runtime.

With the switch on and the Session in Smart Approve mode, the derivation binds
the app server's policy as the local runtime's ``tool_policy``; otherwise the
runtime keeps its built-in classifier. The switch is read once, when the Session
opens. The policy reports through the Session's own telemetry and budget.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.app_server.backend_contract.conftest import add_models
from tests.app_server.test_unified_harness_backend_adapter import _RecordingSession
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from vibe.app_server import _runtime as runtime_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server.protocol import SessionOptions

_SAFE = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "lists"}'
_HIGH_RISK_ASKED_FOR = (
    '{"safe": true, "risk_level": "high", "user_authorization": "high", '
    '"reason": "pushes the branch"}'
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("switch", "policy", "bound"),
    [
        pytest.param(True, "smart-approve", True, id="on-in-smart-approve"),
        pytest.param(False, "smart-approve", False, id="off"),
        pytest.param(True, "ask", False, id="on-in-ask"),
    ],
)
async def test_the_policy_is_bound_only_when_the_switch_is_on_in_smart_approve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    switch: bool,
    policy: str,
    bound: bool,
) -> None:
    """*Prepare*: A Session context with the switch on or off.
    *Do*: Derive its config in Smart Approve or ask mode.
    *Assert*: The runtime gets a ``tool_policy`` only with the switch on in
        Smart Approve mode; the gate stays ``classify`` in Smart Approve either way.
    """
    # Prepare
    context = await _context(tmp_path, monkeypatch, process_services, switch=switch)
    assert context.agents is not None
    context.agents.switch_policy(policy)

    # Do
    derivation = context.derive(_settings())

    # Assert
    assert (derivation.adapter_config.tool_policy is not None) is bound
    expected_mode = "classify" if policy == "smart-approve" else "ask"
    assert derivation.adapter_config.tool_modes["file_system.bash"] == expected_mode


@pytest.mark.asyncio
async def test_a_session_keeps_the_switch_it_opened_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session opened with the switch on, in Smart Approve mode.
    *Do*: Turn the switch off, then derive the Session's config again.
    *Assert*: The Session still decides through the app server.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.core.config.patch import ReplaceOperationPatch

    # Prepare
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        context.derive(_settings()),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )

    # Do
    await context.config_orchestrator.apply_patch(
        [ReplaceOperationPatch(path="/smart_approve_in_app_server", value=False)],
        reason="test",
    )
    again = context.derive(adapter._settings)

    # Assert
    assert adapter._settings.smart_approve_in_app_server is True
    assert again.adapter_config.tool_policy is not None


@pytest.mark.asyncio
async def test_a_classification_reaches_the_sessions_telemetry_and_request_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session in Smart Approve mode whose adapter adopted the
        derivation, and a provider that judges the call safe.
    *Do*: Decide a call through the runtime's ``tool_policy`` and settle it.
    *Assert*: One ``vibe.tool_classification`` on the Session's telemetry, and
        one request-sent report with the ``smart_approve`` call type queued for
        ``vibe.request_sent``.
    """
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyAllow,
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
        ToolPolicySettlement,
    )
    from vibe.app_server._completion_attribution import request_call_type
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    # Prepare
    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    derivation = context.derive(_settings())
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        derivation,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    sent: list[tuple[str, dict[str, Any]]] = []
    adapter._telemetry = cast(Any, _Telemetry(sent))
    policy = derivation.adapter_config.tool_policy
    assert policy is not None
    call = ToolPolicyCall(
        session_id="session-1",
        turn_id="t1",
        call_id="c1",
        tool_name="file_system.bash",
        arguments={"command": "ls"},
        can_ask_user=True,
    )

    # Do
    decision = await policy.decide(
        call,
        ToolPolicyRules(None, (), (), (str(tmp_path),), ()),
        ToolPolicyFacts("list the files", ()),
    )
    record = await policy.settled(call, ToolPolicySettlement("allowed", "policy", None))

    # Assert
    assert decision == ToolPolicyAllow(note="Auto-approved: lists")
    assert record is not None and record["outcome"] == "auto_approved"
    [(name, properties)] = sent
    assert name == "vibe.tool_classification"
    assert (properties["outcome"], properties["call_id"]) == ("auto_approved", "c1")
    [request] = context.request_sent.drain()
    assert request_call_type(request.purpose, request.iteration) == "smart_approve"


@pytest.mark.asyncio
async def test_a_starters_brief_reaches_the_policy_as_delegated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session in Smart Approve mode, and a provider that allows a
        high-risk call the request authorizes highly.
    *Do*: Decide the call on a request the runtime marks delegated.
    *Assert*: The user is asked, as for any high-risk call only a brief asks for.
    """
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyAskUser,
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )

    FakeUtilityCompletion(_HIGH_RISK_ASKED_FOR).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    policy = context.derive(_settings()).adapter_config.tool_policy
    assert policy is not None

    decision = await policy.decide(
        ToolPolicyCall(
            "session-1",
            "t1",
            "c1",
            "file_system.bash",
            {"command": "git push --force"},
            True,
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts("force-push the branch", (), delegated=True),
    )

    assert isinstance(decision, ToolPolicyAskUser)
    assert decision.reason.startswith(
        "A high-risk call that only another session's brief asks for"
    )


@pytest.mark.asyncio
async def test_the_classifier_is_charged_to_the_sessions_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session with a token budget, in Smart Approve mode.
    *Do*: Decide one call.
    *Assert*: The classifier's tokens count against the Session's budget.
    """
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )

    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(
        tmp_path, monkeypatch, process_services, switch=True, max_session_tokens=1000
    )
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    policy = context.derive(_settings()).adapter_config.tool_policy
    assert policy is not None

    await policy.decide(
        ToolPolicyCall(
            "session-1", "t1", "c1", "file_system.bash", {"command": "ls"}, True
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts(None, ()),
    )

    budget = context.completion_budget.budget
    assert budget is not None
    assert budget._total_tokens == 15  # the fake provider's usage


@pytest.mark.asyncio
async def test_a_closing_session_drops_its_own_and_its_subagents_counters_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: Counters for a Session, its registered subagent, and another
        Session sharing the context (a ``/clear`` replacement, say).
    *Do*: Close the first Session's adapter.
    *Assert*: Its counters and its subagent's are gone; the other Session's stay.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    # Prepare
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        context.derive(_settings()),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    adapter._child_states["child-1"] = cast(Any, object())
    sessions = context.smart_approve_sessions
    for session_id in (adapter.session_id, "child-1", "replacement"):
        sessions.state(session_id).streak = 2

    # Do
    adapter._close_smart_approve()

    # Assert
    assert sessions.existing(adapter.session_id) is None
    assert sessions.existing("child-1") is None
    replacement = sessions.existing("replacement")
    assert replacement is not None and replacement.streak == 2


@pytest.mark.asyncio
async def test_the_running_policy_classifies_on_the_derivation_the_session_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session running the policy its first derivation built, then
        adopting a later derivation with a reply cap, as a model switch through
        ``config/write`` does without pushing that derivation's policy.
    *Do*: Decide a call through the first policy.
    *Assert*: The classifier request carries the adopted derivation's cap.
    """
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
    )

    # Prepare
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    first = context.derive(_settings())
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        first,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    adapter._adopt_derivation(
        _derive_recorded(context, UnifiedSessionSettings(max_tokens=321))
    )
    running = first.adapter_config.tool_policy
    assert running is not None

    # Do
    await running.decide(
        ToolPolicyCall(
            "session-1", "t1", "c1", "file_system.bash", {"command": "ls"}, True
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts(None, ()),
    )

    # Assert
    [request] = completion.requests
    assert request.config.max_tokens == 321


@pytest.mark.asyncio
async def test_a_fork_sharing_a_context_does_not_overwrite_its_sources_classifier_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: Two live Sessions A (source) and B (fork) sharing one context
        and root lineage id, with a second model available to switch to.
    *Do*: Switch A's active model (landing a new derivation with a different
        ``session_model`` and reply cap on A), classify on B and A, then close
        B and classify on A again.
    *Assert*: B keeps classifying on its own initial route (original
        ``session_model`` and no cap) while A classifies on its switched route,
        and closing B leaves A's route intact.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
    )
    from vibe.core.config.patch import ReplaceOperationPatch

    # Prepare
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    initial_model = context.config_orchestrator.config.get_active_model()
    other_model = next(
        model
        for model in context.config_orchestrator.config.models.values()
        if model.alias != initial_model.alias and model.name != initial_model.name
    )
    source_session = _RecordingSession()
    source_session.session_id = "source-session"
    fork_session = _RecordingSession()
    fork_session.session_id = "fork-session"
    source_first = context.derive(_settings())
    source = UnifiedHarnessBackendAdapter(
        cast(Any, source_session),
        context,
        source_first,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    fork_first = context.derive(_settings())
    fork = UnifiedHarnessBackendAdapter(
        cast(Any, fork_session),
        context,
        fork_first,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    # Mirror ``_cache_session_lineage``: a fork shares its source's root id.
    source._root_session_id = "source-session"
    fork._root_session_id = "source-session"

    # Do: switch model on A (source) and adopt a capped derivation on A only.
    await context.config_orchestrator.apply_patch(
        [ReplaceOperationPatch(path="/active_model", value=other_model.alias)],
        reason="test",
    )
    source_after_switch = _derive_recorded(
        context, UnifiedSessionSettings(max_tokens=321)
    )
    source._adopt_derivation(source_after_switch)
    await _decide(fork_first)
    await _decide(source_first)
    fork._close_smart_approve()
    await _decide(source_first)

    # Assert
    fork_req, source_req, source_after_fork_close = completion.requests
    assert fork_req.config.max_tokens is None
    assert source_req.config.max_tokens == 321
    assert source_after_fork_close.config.max_tokens == 321
    assert (
        context.classifier_routes.current(
            "fork-session", cast(Any, fork_first.smart_approve.route)
        ).session_model.name
        == initial_model.name
    )
    assert (
        context.classifier_routes.current(
            "source-session", cast(Any, source_first.smart_approve.route)
        ).session_model.name
        == other_model.name
    )


@pytest.mark.asyncio
async def test_a_mid_turn_agent_switch_keeps_the_turns_classifier_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session running its first derivation's policy.
    *Do*: Adopt a later derivation with a reply cap as a mid-turn agent switch
        does (approval policy only), then decide a call.
    *Assert*: The classifier request keeps the turn's settings: no cap.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
    )

    # Prepare
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    first = context.derive(_settings())
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        first,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )

    # Do
    adapter._adopt_derivation(
        _derive_recorded(context, UnifiedSessionSettings(max_tokens=321)),
        turn_settings=False,
    )
    await _decide(first)

    # Assert
    [request] = completion.requests
    assert request.config.max_tokens is None


@pytest.mark.asyncio
async def test_the_classifiers_key_follows_its_route_not_the_model_picked_mid_turn(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session under smart approve in the app server, on the
    Mistral provider, and a model of a second provider with its own key.
    *Do*: Pick that model for the Session the way a pick during a Turn does,
    which the running configuration outlives, then resolve the classifier
    route's credential.
    *Assert*: It is the key of the provider the route is sent to.
    """
    from vibe.app_server._session_model import set_session_active_model_override

    # Prepare
    monkeypatch.setenv("GATEWAY_KEY", "gateway-key")
    add_models(
        config_dir,
        [{"name": "gateway-model", "provider": "gateway", "alias": "gateway"}],
        providers=[
            {
                "name": "gateway",
                "api_base": "https://gateway.test/v1",
                "api_key_env_var": "GATEWAY_KEY",
                "backend": "generic",
                "api_style": "openai",
            }
        ],
    )
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    first = context.derive(_settings())

    # Do
    await set_session_active_model_override(
        context.config_orchestrator, "gateway", reason="test"
    )
    route = cast(Any, first.smart_approve.route)()
    snapshot = await route.credentials.resolve()

    # Assert
    assert snapshot.token == "test-key"


@pytest.mark.asyncio
async def test_a_rebuilt_context_keeps_the_counters_and_the_route_the_policy_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session with a deny streak, running its first policy.
    *Do*: Adopt a context rebuilt for it (a move, say), then a derivation of the
        new context with a reply cap, and decide a call through the first policy.
    *Assert*: The new context holds the streak, and the first policy classifies
        on the derivation adopted last.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
    )

    # Prepare
    completion = FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    first = context.derive(_settings())
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        first,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    context.smart_approve_sessions.state(adapter.session_id).streak = 2
    rebuilt = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert rebuilt.agents is not None
    rebuilt.agents.switch_policy("smart-approve")

    # Do
    await adapter.adopt_context(rebuilt)
    adapter._adopt_derivation(
        _derive_recorded(rebuilt, UnifiedSessionSettings(max_tokens=321))
    )
    await _decide(first)

    # Assert
    kept = rebuilt.smart_approve_sessions.existing(adapter.session_id)
    assert kept is not None and kept.streak == 0  # the safe call reset it
    [request] = completion.requests
    assert request.config.max_tokens == 321


async def _decide(derivation: Any) -> None:
    from mistralai_vibe_local_harness.vibe import (
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )

    policy = derivation.adapter_config.tool_policy
    assert policy is not None
    await policy.decide(
        ToolPolicyCall(
            "session-1", "t1", "c1", "file_system.bash", {"command": "ls"}, True
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts(None, ()),
    )


@pytest.mark.asyncio
async def test_a_mid_turn_switch_into_smart_approve_reports_from_its_first_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session in ask mode with a Turn running, and a provider that
        judges calls safe.
    *Do*: Switch to Smart Approve, and decide a call through the grafted policy
        the moment the runtime is handed it.
    *Assert*: That first classification already reaches the Session's
        telemetry: the derivation's holders were bound before the graft.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.protocol import AgentSwitchParams

    # Prepare
    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    session = _GraftDecidingSession()
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        context.derive(_settings()),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    sent: list[tuple[str, dict[str, Any]]] = []
    adapter._telemetry = cast(Any, _Telemetry(sent))
    session.active_turn_id = "turn-1"

    # Do
    await adapter.switch_agent(
        AgentSwitchParams(session_id=session.session_id, agent_name="smart-approve")
    )
    assert session.decided is not None and session.decided.done()

    # Assert
    assert [name for name, _ in sent] == ["vibe.tool_classification"]


class _GraftDecidingSession(_RecordingSession):
    """Decides a call through a grafted ``tool_policy`` as soon as it lands."""

    def __init__(self) -> None:
        super().__init__()
        self.decided: asyncio.Task[None] | None = None

    def apply_adapter_config(self, adapter_config: object) -> None:
        super().apply_adapter_config(adapter_config)
        policy = cast(Any, adapter_config).tool_policy
        if policy is not None and self.decided is None:
            self.decided = asyncio.get_running_loop().create_task(self._decide(policy))

    async def reconfigure_subagents(self, adapter_config: object) -> None:
        # The switch's first await after the graft: hold it until the call is
        # decided, so the decision runs while the switch is still in flight.
        super_reconfigure = super().reconfigure_subagents(adapter_config)
        if self.decided is not None:
            await self.decided
        await super_reconfigure

    async def _decide(self, policy: Any) -> None:
        from mistralai_vibe_local_harness.vibe import ToolPolicySettlement

        call = _call()
        await policy.decide(call, *_rules_and_facts())
        await policy.settled(call, ToolPolicySettlement("allowed", "policy", None))


def _call() -> Any:
    from mistralai_vibe_local_harness.vibe import ToolPolicyCall

    return ToolPolicyCall(
        "session-1", "turn-1", "c1", "file_system.bash", {"command": "ls"}, True
    )


def _rules_and_facts() -> tuple[Any, Any]:
    from mistralai_vibe_local_harness.vibe import ToolPolicyFacts, ToolPolicyRules

    return ToolPolicyRules(None, (), (), (), ()), ToolPolicyFacts(None, ())


async def _context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    switch: bool,
    max_session_tokens: int | None = None,
):
    from vibe.core.config.patch import AddOperationPatch

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = runtime_module.HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(
            cwd=str(tmp_path),
            approval_policy="ask",
            max_session_tokens=max_session_tokens,
        )
    )
    await context.config_orchestrator.apply_patch(
        [
            AddOperationPatch(path="/smart_approve_available", value=True),
            AddOperationPatch(path="/smart_approve_in_app_server", value=switch),
        ],
        reason="test",
    )
    return context


def _derive_recorded(context: Any, settings: Any = None) -> Any:
    """A derivation that records the remote values its context was built from."""
    from vibe.app_server._unified_harness_backend_adapter import (
        _built_from,
        _remote_values_of,
    )

    return _built_from(
        context.derive(settings if settings is not None else _settings()),
        _remote_values_of(context),
    )


def _settings():
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings

    return UnifiedSessionSettings()


class _Telemetry:
    def __init__(self, sent: list[tuple[str, dict[str, Any]]]) -> None:
        self._sent = sent

    def send_telemetry_event(self, name: str, properties: dict[str, Any]) -> None:
        self._sent.append((name, properties))


def test_the_module_is_reached_only_through_its_contract() -> None:
    """*Prepare*: The approval contract and the Smart Approve module.
    *Do*: Read what each imports.
    *Assert*: The contract imports neither the module nor the gate; the module
        imports the contract, never the gate or the adapter.
    """
    root = Path(__file__).resolve().parents[3] / "vibe" / "app_server"
    contract = (root / "approvals" / "policy.py").read_text()
    module = "\n".join(
        path.read_text() for path in (root / "smart_approve").glob("*.py")
    )

    assert "smart_approve" not in contract
    assert "approvals.gate" not in module
    assert "_unified_harness_backend_adapter" not in module
    assert "vibe.app_server.approvals.policy" in module
