"""Smart Approve with the switch on: the local runtime hands each call to the
app server's policy, which must hold what the runtime's own gate holds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.protocol import (
    RustRuntimeBuiltinToolCall,
    RustRuntimeBuiltinToolCallAction,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe import ApprovalGrant, LocalRuntimeAdapterConfig
from mistralai_vibe_local_harness.vibe._local_actions import (
    HookHandlers,
    _LocalActionState,
)
from mistralai_vibe_local_harness.vibe._permissions import GitHold, PermissionOutcome
from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions
from vibe.app_server.smart_approve._local import LocalToolPolicy
from vibe.app_server.smart_approve._request import (
    Classification,
    ClassificationRequest,
    ClassificationTier,
    ClassificationVerdict,
)

_DUMP = "prints all of ~/.zshrc, which often holds API keys"
_HOLDS = [
    pytest.param(
        "echo x >> ~/.zshrc",
        PermissionOutcome(decision="allow", shell_read_allowlisted=False),
        "Vibe couldn't tell whether this command writes ~/.zshrc, which decides what runs later.",
        id="protected-write",
    ),
    pytest.param(
        "cat ~/.zshrc",
        PermissionOutcome(
            decision="allow", shell_read_allowlisted=True, secret_dump=_DUMP
        ),
        f"This command {_DUMP}.",
        id="secret-print",
    ),
    pytest.param(
        "cp x .vibe/config.toml",
        PermissionOutcome(decision="allow"),
        "Vibe couldn't tell whether this command writes .vibe/config.toml, "
        "which decides what runs later.",
        id="posix-line",
    ),
    pytest.param(
        "git push --force origin main",
        PermissionOutcome(
            decision="allow", git_hold=GitHold("This force-pushes main.")
        ),
        "This force-pushes main.",
        id="force-push",
    ),
]


def test_with_the_switch_on_an_allowed_powershell_line_runs_unasked() -> None:
    """*Prepare*: The local runtime with the app server's policy bound, and a
        PowerShell Host allowing a line that names a protected path.
    *Do*: Gate the call.
    *Assert*: It runs unasked, as on main.
    """
    outcome = PermissionOutcome(decision="allow", powershell=True)

    asked = asyncio.run(
        _gate("Get-Content .vibe/config.toml", outcome, ApprovalGrant.ONCE, times=1)
    )

    assert asked == []


@pytest.mark.parametrize(("command", "outcome", "reason"), _HOLDS)
def test_with_the_switch_on_a_rules_allowed_hold_asks_the_user(
    command: str, outcome: PermissionOutcome, reason: str
) -> None:
    """*Prepare*: The local runtime with the app server's policy bound, a
        classifier that judges everything safe, and rules that allow a
        protected write or a secret print.
    *Do*: Gate the call.
    *Assert*: The user is asked, with the runtime gate's reason, as a guard
        that offers nothing to remember.
    """
    asked = asyncio.run(_gate(command, outcome, ApprovalGrant.ONCE, times=1))

    assert asked == [(reason, "guard", False)]


@pytest.mark.parametrize(("command", "outcome", "reason"), _HOLDS)
def test_with_the_switch_on_a_session_approval_does_not_cover_a_hold(
    command: str, outcome: PermissionOutcome, reason: str
) -> None:
    """*Prepare*: As above, with the user answering "for this session".
    *Do*: Gate the same call three times.
    *Assert*: The user is asked each time: a hold is never remembered.
    """
    asked = asyncio.run(_gate(command, outcome, ApprovalGrant.SESSION, times=3))

    assert asked == [(reason, "guard", False)] * 3


def test_with_the_switch_on_a_session_answer_settles_as_the_session_grant() -> None:
    """*Prepare*: The local runtime with the app server's policy bound and a
        classifier that asks the user; the app server sent the runtime the
        user's "for this session" answer.
    *Do*: Gate the call.
    *Assert*: The classification the policy reports and records names the
        session grant the user gave.
    """
    sessions = SmartApproveSessions()
    telemetry = _RecordingTelemetry()
    policy = LocalToolPolicy(
        SmartApprovePolicy(_AskUser(), telemetry, sessions), lambda: ""
    )

    async def approve(
        _action: object,
        _reason: str | None,
        _required: tuple[JsonObject, ...],
        *,
        can_remember: bool,
        gate: str,
    ) -> ApprovalGrant:
        return ApprovalGrant.SESSION

    async def resolve(_tool: str, _arguments: JsonObject) -> PermissionOutcome:
        return PermissionOutcome(decision="ask")

    config = LocalRuntimeAdapterConfig(
        tool_modes={"file_system.bash": "classify"},
        permission_resolver=resolve,
        tool_policy=policy,
    )
    state = _LocalActionState(config, approve, None, HookHandlers())

    asyncio.run(state._classify_gate(_bash("rm -rf build", "a0")))

    assert [event["approval_grant"] for event in telemetry.events] == [
        "approve_for_session"
    ]
    record = state.take_approval_record("a0")
    assert record is not None and record.classification is not None
    assert record.classification["approval_grant"] == "approve_for_session"


def test_with_the_switch_on_a_rules_ask_git_hold_escalates_instead_of_denying() -> None:
    asked: list[tuple[str | None, str, bool]] = []

    async def approve(
        _action: object,
        reason: str | None,
        _required: tuple[JsonObject, ...],
        *,
        can_remember: bool,
        gate: str,
    ) -> ApprovalGrant:
        asked.append((reason, gate, can_remember))
        return ApprovalGrant.ONCE

    async def resolve(_tool: str, _arguments: JsonObject) -> PermissionOutcome:
        return PermissionOutcome(
            decision="ask",
            git_hold=GitHold("Force-pushes to main are always asked about."),
        )

    policy = LocalToolPolicy(
        SmartApprovePolicy(_LowAuthPrompt(), _NoTelemetry(), SmartApproveSessions()),
        lambda: "s",
    )
    config = LocalRuntimeAdapterConfig(
        tool_modes={"file_system.bash": "classify"},
        permission_resolver=resolve,
        tool_policy=policy,
    )
    state = _LocalActionState(config, approve, None, HookHandlers())

    result = asyncio.run(
        state._classify_gate(_bash("git push --force origin main", "a0"))
    )

    assert result is None
    assert asked == [("Force-pushes to main are always asked about.", "guard", False)]


def test_local_tool_policy_forwards_skipped_hooks_git_hold_kind() -> None:
    from vibe.app_server.approvals.policy import (
        Allow,
        ConversationFacts,
        GatedCall,
        PolicyAnswer,
        RuleOutcome,
    )

    seen: list[RuleOutcome] = []

    class _Capture(SmartApprovePolicy):
        async def decide(
            self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
        ) -> PolicyAnswer:
            del call, facts
            seen.append(rules)
            return PolicyAnswer(Allow("ok"), None)

    async def resolve(_tool: str, _arguments: JsonObject) -> PermissionOutcome:
        return PermissionOutcome(
            decision="ask",
            git_hold=GitHold(
                "This skips the repo's hooks.", can_remember=True, kind="skipped_hooks"
            ),
        )

    async def approve(
        _action: object,
        _reason: str | None,
        _required: tuple[JsonObject, ...],
        *,
        can_remember: bool,
        gate: str,
    ) -> ApprovalGrant:
        del can_remember, gate
        return ApprovalGrant.ONCE

    policy = LocalToolPolicy(
        _Capture(_Safe(), _NoTelemetry(), SmartApproveSessions()), lambda: "s"
    )
    config = LocalRuntimeAdapterConfig(
        tool_modes={"file_system.bash": "classify"},
        permission_resolver=resolve,
        tool_policy=policy,
    )
    state = _LocalActionState(config, approve, None, HookHandlers())

    asyncio.run(state._classify_gate(_bash("git commit --no-verify -m wip", "a0")))

    assert len(seen) == 1
    assert seen[0].git_hold is not None
    assert seen[0].git_hold.kind == "skipped_hooks"
    assert seen[0].git_hold.can_remember is True


async def _gate(
    command: str, outcome: PermissionOutcome, answer: ApprovalGrant, *, times: int
) -> list[tuple[str | None, str, bool]]:
    asked: list[tuple[str | None, str, bool]] = []

    async def approve(
        _action: object,
        reason: str | None,
        _required: tuple[JsonObject, ...],
        *,
        can_remember: bool,
        gate: str,
    ) -> ApprovalGrant:
        asked.append((reason, gate, can_remember))
        return answer

    async def resolve(_tool: str, _arguments: JsonObject) -> PermissionOutcome:
        return outcome

    policy = LocalToolPolicy(
        SmartApprovePolicy(_Safe(), _NoTelemetry(), SmartApproveSessions()), lambda: "s"
    )
    config = LocalRuntimeAdapterConfig(
        tool_modes={"file_system.bash": "classify"},
        permission_resolver=resolve,
        tool_policy=policy,
    )
    state = _LocalActionState(config, approve, None, HookHandlers())
    for index in range(times):
        await state._classify_gate(_bash(command, f"a{index}"))
    return asked


def _bash(command: str, action_id: str) -> RustRuntimeBuiltinToolCallAction:
    return RustRuntimeBuiltinToolCallAction(
        action_id=action_id,
        turn_id="turn-1",
        call_id=f"call-{action_id}",
        call=RustRuntimeBuiltinToolCall(
            name="file_system.bash", arguments={"command": command}
        ),
    )


class _Safe:
    async def classify(self, request: ClassificationRequest) -> Classification:
        return Classification(
            ClassificationVerdict.ALLOW, ClassificationTier.FAST, "reads"
        )


class _NoTelemetry:
    def tool_classification(self, properties: object) -> None:
        pass


class _AskUser:
    async def classify(self, request: ClassificationRequest) -> Classification:
        return Classification(
            ClassificationVerdict.PROMPT,
            ClassificationTier.FAST,
            "deletes the build",
            user_authorization="high",
        )


class _LowAuthPrompt:
    async def classify(self, request: ClassificationRequest) -> Classification:
        return Classification(
            ClassificationVerdict.PROMPT,
            ClassificationTier.FAST,
            "rewrites remote history",
            user_authorization="low",
        )


class _RecordingTelemetry:
    def __init__(self) -> None:
        self.events: list[Mapping[str, JsonValue]] = []

    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        self.events.append(properties)
