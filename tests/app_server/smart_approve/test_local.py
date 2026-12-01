"""Smart Approve with the switch on: the local runtime hands each call to the
app server's policy, which must hold what the runtime's own gate holds.
"""

from __future__ import annotations

import asyncio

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
from mistralai_vibe_local_harness.vibe._permissions import PermissionOutcome
from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions
from vibe.app_server.smart_approve._local import LocalToolPolicy
from vibe.app_server.smart_approve._request import (
    Classification,
    ClassificationRequest,
    ClassificationTier,
    ClassificationVerdict,
)

_DUMP = "all of ~/.zshrc, which often holds API keys"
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
        f"This command prints {_DUMP}.",
        id="secret-print",
    ),
    pytest.param(
        "cp x .vibe/config.toml",
        PermissionOutcome(decision="allow"),
        "Vibe couldn't tell whether this command writes .vibe/config.toml, "
        "which decides what runs later.",
        id="posix-line",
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
    *Assert*: The user is asked, with the runtime gate's reason.
    """
    asked = asyncio.run(_gate(command, outcome, ApprovalGrant.ONCE, times=1))

    assert asked == [reason]


@pytest.mark.parametrize(("command", "outcome", "reason"), _HOLDS)
def test_with_the_switch_on_a_session_approval_covers_the_same_call(
    command: str, outcome: PermissionOutcome, reason: str
) -> None:
    """*Prepare*: As above, with the user answering "for this session".
    *Do*: Gate the same call three times.
    *Assert*: The user is asked once; the exact-call grant covers the rest.
    """
    asked = asyncio.run(_gate(command, outcome, ApprovalGrant.SESSION, times=3))

    assert asked == [reason]


async def _gate(
    command: str, outcome: PermissionOutcome, answer: ApprovalGrant, *, times: int
) -> list[str | None]:
    asked: list[str | None] = []

    async def approve(
        _action: object, reason: str | None, _required: tuple[JsonObject, ...]
    ) -> ApprovalGrant:
        asked.append(reason)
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
