"""The gate remembers an approved call in the Session's permission store."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from pydantic import JsonValue
import pytest

from tests.app_server.approvals.test_gate import (
    ROOT,
    FakePolicy,
    FakePrompts,
    FakeTransport,
    approval,
    settle,
)
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server.approvals import (
    ApprovalGate,
    ApprovalLine,
    SessionMode,
    UserAnswer,
)
from vibe.app_server.approvals.policy import (
    Allow,
    AskUser,
    ConversationFacts,
    GatedCall,
    PolicyAnswer,
    RuleOutcome,
    Settlement,
)
from vibe.app_server.models import GrantScope, GrantScopeKind
from vibe.app_server.protocol import RememberedApprovalLifetime
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe._permissions import exact_call_key
from vibe.app_server._remembered_approvals import RememberedApprovals
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server.approvals._rules import ResolverApprovalRules


@dataclass
class _Memory:
    gate: ApprovalGate
    remembered: RememberedApprovals
    prompts: FakePrompts
    transport: FakeTransport
    store: PermissionStore


def _memory(tmp_path: Path, policy: object, replies: list[UserAnswer]) -> _Memory:
    """The Session API gate with smart approve on, over the Session's rules,
    permission store and remembered approvals.
    """
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    prompts = FakePrompts(replies=replies)
    transport = FakeTransport()

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=transport,
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("do it", ()),
        policy=cast(Any, policy),
    )
    return _Memory(gate, remembered, prompts, transport, store)


@pytest.mark.asyncio
async def test_a_revoke_ends_the_session_grant_of_a_call_the_gate_remembered(
    tmp_path: Path,
) -> None:
    """*Prepare*: The Session API gate with smart approve on, over the
        Session's rules and permission store; a policy that asks about every
        call, and a user who approves the first call for the session.
    *Do*: Gate the same call again; revoke the session's answers; gate it once
        more.
    *Assert*: The repeat reaches the policy as a session grant, and after the
        revoke it no longer does.
    """
    # Prepare
    policy = FakePolicy(decision=AskUser("held"))
    memory = _memory(
        tmp_path, policy, [UserAnswer("approve_for_session"), UserAnswer("approve")]
    )

    # Do
    await settle(memory.gate, approval(number=1))
    await settle(memory.gate, approval(number=2))
    await memory.remembered.revoke(lifetime=RememberedApprovalLifetime.SESSION)
    await settle(memory.gate, approval(number=3))

    # Assert
    allowed_by = [outcome.allowed_by for _, outcome in policy.decided]
    assert allowed_by[1] == "session_grant"
    assert allowed_by[2] != "session_grant"


class _AllowsWhatTheRulesAllow:
    """A policy that lets every call the rules allow run, and asks otherwise."""

    async def decide(
        self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
    ) -> PolicyAnswer:
        if rules.allowed_by is not None:
            return PolicyAnswer(Allow(None), None)
        return PolicyAnswer(AskUser("held"), None)

    async def settled(self, call: GatedCall, settlement: Settlement) -> None:
        return None

    def close_session(self, session_id: str) -> None:
        return None


@pytest.mark.asyncio
async def test_a_revoke_ends_the_grant_a_session_answer_saved_in_the_gate(
    tmp_path: Path,
) -> None:
    """*Prepare*: The Session API gate with smart approve on, and a user who
        approves ``npm test`` for the session, which saves a command grant.
    *Do*: List the remembered approvals; gate ``npm test --watch``, which the
        grant covers; revoke the session's answers; gate it again.
    *Assert*: The answer is listed as one entry; the covered call runs unasked
        until the revoke, and is asked about after it.
    """
    # Prepare
    memory = _memory(
        tmp_path,
        _AllowsWhatTheRulesAllow(),
        [UserAnswer("approve_for_session"), UserAnswer("approve")],
    )
    watch = {"command": "npm test --watch"}
    await settle(memory.gate, approval(number=1))

    # Do
    listed = await memory.remembered.list()
    await settle(memory.gate, approval(number=2, arguments=watch))
    await memory.remembered.revoke(lifetime=RememberedApprovalLifetime.SESSION)
    await settle(memory.gate, approval(number=3, arguments=watch))

    # Assert
    assert len(listed) == 1
    assert [callback for callback, _, _ in memory.prompts.shown] == [
        "callback-1",
        "callback-3",
    ]


@pytest.mark.asyncio
async def test_a_call_whose_answer_failed_is_listed_alone_and_revocable(
    tmp_path: Path,
) -> None:
    """*Prepare*: The Session API gate with smart approve on, and a user who
        approves ``npm test`` for the session, whose answer fails to reach the
        runtime; the gate had already remembered the call.
    *Do*: List the remembered approvals; answer ``npm run lint`` for the
        session, which reaches the runtime; revoke the first entry.
    *Assert*: The failed answer's call is listed on its own, the later answer
        does not carry it, and the revoke forgets it.
    """
    # Prepare
    memory = _memory(
        tmp_path,
        _AllowsWhatTheRulesAllow(),
        [UserAnswer("approve_for_session"), UserAnswer("approve_for_session")],
    )
    memory.transport.answer_error = RuntimeError("the runtime went away")
    await settle(memory.gate, approval(number=1))
    memory.transport.answer_error = None

    # Do
    after_failure = await memory.remembered.list()
    await settle(memory.gate, approval(number=2, arguments={"command": "npm run lint"}))
    after_second = await memory.remembered.list()
    await memory.remembered.revoke(ids=[entry.id for entry in after_failure])

    # Assert
    assert len(after_failure) == 1
    assert len(after_second) == 2
    assert (
        memory.store.sessions_remembering(
            *exact_call_key("file_system.bash", {"command": "npm test"})
        )
        == frozenset()
    )
    assert memory.store.sessions_remembering(
        *exact_call_key("file_system.bash", {"command": "npm run lint"})
    ) == {ROOT}


@pytest.mark.asyncio
async def test_a_permanent_answer_in_the_gate_lists_its_saved_rule_scope(
    tmp_path: Path,
) -> None:
    """*Prepare*: The Session API gate with smart approve on, and a user who
        approves ``npm test`` permanently, which saves an allowlist rule to
        config.
    *Do*: List the remembered approvals.
    *Assert*: The permanent entry carries the saved rule's permission scope,
        not ``exact_command``.
    """
    memory = _memory(
        tmp_path, _AllowsWhatTheRulesAllow(), [UserAnswer("approve_permanently")]
    )

    await settle(memory.gate, approval(number=1))
    listed = await memory.remembered.list()

    assert len(listed) == 1
    assert listed[0].lifetime is RememberedApprovalLifetime.PERMANENT
    assert listed[0].scopes == [
        GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm test")
    ]


class _SafeClassifier:
    def __init__(self) -> None:
        self.calls = 0

    async def classify(self, request: Any) -> Any:
        from vibe.app_server.smart_approve._request import (
            Classification,
            ClassificationTier,
            ClassificationVerdict,
        )

        del request
        self.calls += 1
        return Classification(
            verdict=ClassificationVerdict.ALLOW,
            tier=ClassificationTier.FAST,
            reason="safe",
            risk_level="low",
            user_authorization="high",
            model="test",
            latency_ms=1.0,
        )


class _SilentTelemetry:
    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        del properties


@pytest.mark.asyncio
async def test_allowlisted_force_push_holds_and_never_remembers_in_gate(
    tmp_path: Path,
) -> None:
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )
    from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions

    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(tools={"bash": {"allowlist": ["git push"]}})
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    offered: list[tuple[list[str] | None, str | None]] = []

    def show(_session_id: str, callback_id: str) -> None:
        shown = prompts.shown(callback_id)
        assert shown is not None
        offered.append((shown.choices, shown.gate))
        prompts.answer(
            callback_id,
            ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)
            ),
        )

    prompts = ApprovalPrompts(show)

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=FakeTransport(),
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("push it", ()),
        policy=SmartApprovePolicy(
            _SafeClassifier(), _SilentTelemetry(), SmartApproveSessions()
        ),
    )
    force_push = {"command": "git push --force origin main"}

    await settle(gate, approval(number=1, arguments=force_push))
    await settle(gate, approval(number=2, arguments=force_push))

    assert len(offered) == 2
    for choices, gate_name in offered:
        assert gate_name == "guard"
        assert choices is not None
        assert "approve_for_session" not in choices
        assert "approve_permanently" not in choices
    assert await remembered.list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("allowlisted", [True, False], ids=["allowlisted", "ask"])
async def test_memorable_lease_push_covers_only_its_exact_repeat_until_revoked_in_gate(
    tmp_path: Path, allowlisted: bool
) -> None:
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )
    from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions

    tools = {"bash": {"allowlist": ["git push"]}} if allowlisted else {}
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config(tools=tools))
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    shown_ids: list[str] = []
    offered: list[tuple[list[str] | None, str | None]] = []

    def show(_session_id: str, callback_id: str) -> None:
        shown = prompts.shown(callback_id)
        assert shown is not None
        shown_ids.append(callback_id)
        offered.append((shown.choices, shown.gate))
        prompts.answer(
            callback_id,
            ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)
            ),
        )

    prompts = ApprovalPrompts(show)

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=FakeTransport(),
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("push feat", ()),
        policy=SmartApprovePolicy(
            _SafeClassifier(), _SilentTelemetry(), SmartApproveSessions()
        ),
    )
    feat = {"command": "git push --force-with-lease origin feat:feat"}
    other = {"command": "git push --force-with-lease origin other:other"}

    await settle(gate, approval(number=1, arguments=feat))
    await settle(gate, approval(number=2, arguments=feat))
    await settle(gate, approval(number=3, arguments=other))
    await remembered.revoke(lifetime=RememberedApprovalLifetime.SESSION)
    await settle(gate, approval(number=4, arguments=feat))

    assert shown_ids == ["callback-1", "callback-3", "callback-4"]
    assert offered[0][1] == "guard"
    assert offered[0][0] is not None
    assert "approve_for_session" in offered[0][0]
    assert "approve_permanently" not in offered[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_policy", [False, True], ids=["no-policy", "with-policy"])
async def test_plain_ask_mode_ignores_git_hold_and_never_uses_policy(
    tmp_path: Path, with_policy: bool
) -> None:
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )
    from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions

    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    offered: list[tuple[list[str] | None, str | None]] = []

    def show(_session_id: str, callback_id: str) -> None:
        shown = prompts.shown(callback_id)
        assert shown is not None
        offered.append((shown.choices, shown.gate))
        prompts.answer(
            callback_id,
            ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)
            ),
        )

    prompts = ApprovalPrompts(show)
    classifier = _SafeClassifier()
    transport = FakeTransport()

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=transport,
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: False, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("push it", ()),
        policy=(
            SmartApprovePolicy(classifier, _SilentTelemetry(), SmartApproveSessions())
            if with_policy
            else None
        ),
    )

    await settle(
        gate, approval(number=1, arguments={"command": "git push --force origin main"})
    )
    assert len(await remembered.list()) == 1
    await remembered.revoke(lifetime=RememberedApprovalLifetime.SESSION)

    lease = {"command": "git push --force-with-lease origin feat:feat"}
    await settle(gate, approval(number=2, arguments=lease))
    await settle(gate, approval(number=3, arguments=lease))

    assert len(transport.answers) == 3
    assert classifier.calls == 0
    assert offered == [(None, None), (None, None)]
    assert len(await remembered.list()) == 1


@pytest.mark.asyncio
async def test_plain_ask_mode_does_not_crash_after_a_failed_grant(
    tmp_path: Path,
) -> None:
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )

    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    shown_ids: list[str] = []

    def show(_session_id: str, callback_id: str) -> None:
        shown_ids.append(callback_id)
        prompts.answer(
            callback_id,
            ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)
            ),
        )

    prompts = ApprovalPrompts(show)
    transport = FakeTransport()

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=transport,
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: False, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("test", ()),
        policy=None,
    )

    orig_grant = rules.grant

    async def failing_grant(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("boom")

    rules.grant = failing_grant  # type: ignore[method-assign]
    await settle(gate, approval(number=1))
    rules.grant = orig_grant  # type: ignore[method-assign]
    await settle(gate, approval(number=2))

    assert len(transport.answers) == 2
    assert shown_ids == ["callback-1", "callback-2"]


@pytest.mark.asyncio
async def test_parallel_allowlisted_memorable_git_hold_prompts_once(
    tmp_path: Path,
) -> None:
    import asyncio

    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )
    from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions

    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(tools={"bash": {"allowlist": ["git push"]}})
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    first_shown = asyncio.Event()
    shown_ids: list[str] = []

    def show(_session_id: str, callback_id: str) -> None:
        shown_ids.append(callback_id)
        if len(shown_ids) == 1:
            first_shown.set()
        else:
            prompts.answer(
                callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(
                        type=ApprovalDecisionType.APPROVE_FOR_SESSION
                    )
                ),
            )

    prompts = ApprovalPrompts(show)

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=FakeTransport(),
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("push feat", ()),
        policy=SmartApprovePolicy(
            _SafeClassifier(), _SilentTelemetry(), SmartApproveSessions()
        ),
    )
    lease = {"command": "git push --force-with-lease origin feat:feat"}

    task1 = asyncio.create_task(settle(gate, approval(number=1, arguments=lease)))
    await first_shown.wait()
    task2 = asyncio.create_task(settle(gate, approval(number=2, arguments=lease)))
    await asyncio.sleep(0.05)
    prompts.answer(
        "callback-1",
        ApprovalCallbackOutput(
            decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)
        ),
    )
    await asyncio.gather(task1, task2)

    assert shown_ids == ["callback-1"]


@pytest.mark.asyncio
async def test_gate_remembers_literal_skipped_hooks_but_not_wrapped(
    tmp_path: Path,
) -> None:
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server.models import (
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
    )
    from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions

    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(tools={"bash": {"allowlist": ["git commit", "bash"]}})
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1,
        tool_defaults=resolver.default_tool_config,
    )
    rules = ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda _: None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        remembered_approvals=lambda: remembered,
    )
    shown: list[tuple[str, list[str] | None]] = []

    def on_show(_session_id: str, callback_id: str) -> None:
        item = prompts.shown(callback_id)
        assert item is not None
        shown.append((callback_id, item.choices))
        prompts.answer(
            callback_id,
            ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)
            ),
        )

    prompts = ApprovalPrompts(on_show)

    async def record(_line: ApprovalLine) -> None:
        return None

    gate = ApprovalGate(
        root_session_id=ROOT,
        transport=FakeTransport(),
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts("commit changes", ()),
        policy=SmartApprovePolicy(
            _SafeClassifier(), _SilentTelemetry(), SmartApproveSessions()
        ),
    )

    literal = {"command": "git commit --no-verify -m wip"}
    await settle(gate, approval(number=1, arguments=literal))
    await settle(gate, approval(number=2, arguments=literal))

    wrapped = {"command": "bash -c 'git commit -n -m wip'"}
    await settle(gate, approval(number=3, arguments=wrapped))
    await settle(gate, approval(number=4, arguments=wrapped))

    assert [cid for cid, _ in shown] == ["callback-1", "callback-3", "callback-4"]
    assert ApprovalDecisionType.APPROVE_FOR_SESSION.value in (shown[0][1] or [])
    assert ApprovalDecisionType.APPROVE_FOR_SESSION.value not in (shown[1][1] or [])
