"""The approval gate against a real target-runtime Session, through its Session API.

The target Session starts with ``permission_policy = {default: "ask"}``, as the
app server will start every target Session, so the runtime opens an approval
for each permission-checked call and the gate answers it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
import json
from pathlib import Path
from typing import Any

import httpx
from mistralai.vibe.harness.app_server.session import (
    PermissionPolicy,
    procedures as target_procedures,
)
from mistralai.vibe.harness.app_server.session.transport import (
    SessionCallbackRejectedError as TargetCallbackRejectedError,
    SessionTurnConflictError as TargetTurnConflictError,
)
from pydantic import JsonValue
import pytest
import pytest_asyncio
import respx

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    SessionModel,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionCallbackRejectedError,
    SessionTurnConflictError,
)
from tests.app_server.target_session_bridge import (
    TARGET_WRITE_TOOL,
    TargetRuntime,
    TargetSession,
)
from vibe.app_server.approvals import (
    TARGET_PERMISSION_POLICY,
    ApprovalGate,
    ApprovalLine,
    OpenApproval,
    RuleAnswer,
    SessionMode,
    UserAnswer,
)
from vibe.app_server.approvals._tools import GatedTool, ProvidedToolModes, ToolMode
from vibe.app_server.approvals.gate import USER_DENIAL_REASON
from vibe.app_server.approvals.policy import ConversationFacts
from vibe.app_server.approvals.session_api import (
    SessionApiApprovalTransport,
    open_approval,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.one_path]

ASK_EVERYTHING = PermissionPolicy.model_validate(TARGET_PERMISSION_POLICY)


class TargetRequester:
    """The gate's Session API requests, sent to a target Session.

    Vibe holds the local runtime's copy of the Session API models; the target
    takes its own classes, so each request goes through its JSON.
    """

    def __init__(self, target: TargetSession) -> None:
        self._target = target

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        target_params = getattr(target_procedures, type(params).__name__)
        target_result = getattr(target_procedures, result_type.__name__)
        try:
            result = await self._target.attachment.request(
                method,
                target_params.model_validate(
                    params.model_dump(mode="json", by_alias=True)
                ),
                target_result,
            )
        except TargetCallbackRejectedError as exc:
            raise SessionCallbackRejectedError(str(exc)) from exc
        except TargetTurnConflictError as exc:
            raise SessionTurnConflictError(str(exc)) from exc
        return result_type.model_validate(result.model_dump(mode="json", by_alias=True))


class ScriptedRules:
    """Vibe's rules for the write tool: ask, then allow what a grant covers."""

    def __init__(self) -> None:
        self.granted = False
        self.grants: list[bool] = []

    async def decide(
        self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
    ) -> RuleAnswer:
        if self.granted:
            return RuleAnswer("allow")
        return RuleAnswer(
            "ask",
            required_permissions=(
                {
                    "scope": "file_pattern",
                    "invocationPattern": str(arguments.get("path")),
                    "sessionPattern": "*.txt",
                    "label": "*.txt",
                },
            ),
        )

    async def grant(
        self, route: str, required_permissions: Any, *, permanent: bool
    ) -> None:
        self.granted = True
        self.grants.append(permanent)

    async def remember_call(
        self, session_id: str, route: str, arguments: Any, *, grant_follows: bool
    ) -> None:
        """Unused: no policy reads a remembered call here."""

    def builtin_mode(self, route: str) -> ToolMode:
        return "ask"

    @property
    def provided_modes(self) -> ProvidedToolModes:
        return {}

    @property
    def provided_default(self) -> ToolMode:
        return "ask"

    @property
    def roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return ((), ())


class QueuedPrompts:
    def __init__(self, *replies: UserAnswer) -> None:
        self.replies = list(replies)
        self.shown: list[str] = []

    async def ask(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> UserAnswer:
        self.shown.append(approval.callback_id)
        return self.replies.pop(0)


def _write(build: Callable[..., httpx.Response], *names: str) -> httpx.Response:
    return build(
        "",
        tool_calls=[
            {
                "id": f"call_{index}",
                "index": index,
                "type": "function",
                "function": {
                    "name": TARGET_WRITE_TOOL,
                    "arguments": json.dumps({
                        "path": name,
                        "content": "from the model",
                    }),
                },
            }
            for index, name in enumerate(names)
        ],
    )


@pytest_asyncio.fixture
async def target_runtime(tmp_path: Path) -> AsyncIterator[TargetRuntime]:
    runtime = TargetRuntime(tmp_path / "target", permission_policy=ASK_EVERYTHING)
    try:
        yield runtime
    finally:
        await runtime.close()


async def _gate_until_idle(
    target: TargetSession, gate: ApprovalGate, *, timeout: float = 10.0
) -> None:
    """Feed the gate every approval the Session opens until its Turn ends."""
    async with asyncio.timeout(timeout):
        seen: set[str] = set()
        while (await target.read())["state"]["activeTurnId"] is not None:
            for approval in await gate.transport.open_approvals(target.session_id):
                if approval.callback_id not in seen:
                    seen.add(approval.callback_id)
                    gate.opened(approval)
            await gate.wait_idle()
            await asyncio.sleep(0.02)


def _gate(
    target: TargetSession,
    rules: ScriptedRules,
    prompts: QueuedPrompts,
    lines: list[ApprovalLine],
) -> ApprovalGate:
    async def record(line: ApprovalLine) -> None:
        lines.append(line)

    return ApprovalGate(
        root_session_id=target.session_id,
        transport=SessionApiApprovalTransport(TargetRequester(target)),
        rules=rules,
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: False, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts(None, ()),
    )


async def _resolutions(target: TargetSession) -> list[Any]:
    return [
        event["outcome"]
        for event in await target.stored_events()
        if event["type"] == "callback_resolved"
    ]


async def test_a_session_grant_covers_the_next_call_and_the_runtime_keeps_none(
    target_runtime: TargetRuntime,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session where every call asks; the model writes two files.
    *Do*: The user approves the first write for this Session.
    *Assert*: One prompt; both files are written; the runtime only ever got
      "allow once", so its own Session grants stay empty.
    """
    target_model.mock(
        side_effect=[
            _write(backend_contract_mistral_response, "a.txt"),
            _write(backend_contract_mistral_response, "b.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    target = await target_runtime.start_session()
    rules = ScriptedRules()
    prompts = QueuedPrompts(UserAnswer("approve_for_session"))
    lines: list[ApprovalLine] = []
    gate = _gate(target, rules, prompts, lines)

    await target.start_turn("write two files")
    await _gate_until_idle(target, gate)

    assert len(prompts.shown) == 1
    assert rules.grants == [False]
    assert (target_runtime.workspace / "a.txt").read_text() == "from the model"
    assert (target_runtime.workspace / "b.txt").read_text() == "from the model"
    assert await _resolutions(target) == [
        {"outcome": "answered", "output": {"decision": "allow", "scope": "once"}},
        {"outcome": "answered", "output": {"decision": "allow", "scope": "once"}},
    ]
    assert [(line.source, line.grant) for line in lines] == [
        ("user", "session"),
        ("config", None),
    ]


async def test_a_deny_skips_the_call_and_the_turn_goes_on(
    target_runtime: TargetRuntime,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target_model.mock(
        side_effect=[
            _write(backend_contract_mistral_response, "a.txt"),
            backend_contract_mistral_response("Fine, I will not"),
        ]
    )
    target = await target_runtime.start_session()
    gate = _gate(target, ScriptedRules(), QueuedPrompts(UserAnswer("deny")), [])

    await target.start_turn("write it")
    await _gate_until_idle(target, gate)

    assert not (target_runtime.workspace / "a.txt").exists()
    assert await _resolutions(target) == [
        {
            "outcome": "answered",
            "output": {"decision": "deny", "reason": USER_DENIAL_REASON},
        }
    ]
    assert target_model.call_count == 2


async def test_cancel_the_turn_closes_the_approval_and_no_model_call_follows(
    target_runtime: TargetRuntime,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Turn waits for the approval of a write.
    *Do*: The user answers "cancel the Turn".
    *Assert*: The approval closes unanswered, the file is not written, the Turn
      ends cancelled with the user's reason, and the model is not called again.
    """
    target_model.mock(
        side_effect=[
            _write(backend_contract_mistral_response, "a.txt"),
            backend_contract_mistral_response("should never be asked"),
        ]
    )
    target = await target_runtime.start_session()
    gate = _gate(target, ScriptedRules(), QueuedPrompts(UserAnswer("cancel_turn")), [])

    await target.start_turn("write it")
    await _gate_until_idle(target, gate)

    events = await target.stored_events()
    assert not (target_runtime.workspace / "a.txt").exists()
    assert [
        event["outcome"]["outcome"]
        for event in events
        if event["type"] == "callback_resolved"
    ] == ["cancelled"]
    assert target_model.call_count == 1
    termination = next(
        event["turn"]["termination"]
        for event in events
        if event["type"] == "turn_terminated"
    )
    assert termination["outcome"] == "cancelled"
    assert termination["reason"] == "approval cancel_turn"


async def test_parallel_writes_ask_once_and_the_grant_clears_the_rest(
    target_runtime: TargetRuntime,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target_model.mock(
        side_effect=[
            _write(backend_contract_mistral_response, "a.txt", "b.txt", "c.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    target = await target_runtime.start_session()
    prompts = QueuedPrompts(UserAnswer("approve_for_session"))
    gate = _gate(target, ScriptedRules(), prompts, [])

    await target.start_turn("write three files")
    await _gate_until_idle(target, gate)

    assert len(prompts.shown) == 1
    for name in ("a.txt", "b.txt", "c.txt"):
        assert (target_runtime.workspace / name).exists()


async def test_open_approvals_come_back_from_the_callback_tree(
    target_runtime: TargetRuntime,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target_model.mock(
        side_effect=[
            _write(backend_contract_mistral_response, "a.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    target = await target_runtime.start_session()
    transport = SessionApiApprovalTransport(TargetRequester(target))

    await target.start_turn("write it")
    await target.open_callback_id()
    approvals = await transport.open_approvals(target.session_id)

    assert [(a.tool_id, a.arguments.get("path")) for a in approvals] == [
        (f"file_system.{TARGET_WRITE_TOOL}", "a.txt")
    ]
    assert open_approval(target.session_id, object()) is None
