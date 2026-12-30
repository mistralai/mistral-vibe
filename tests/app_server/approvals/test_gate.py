"""The approval gate answers the target runtime's approvals the way Vibe answers today."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import json
import logging
from typing import Any
from unittest.mock import Mock

from pydantic import JsonValue
import pytest

from vibe.app_server.approvals import (
    USER_DENIAL_REASON,
    AnswerRejectedError,
    ApprovalClosedError,
    ApprovalGate,
    ApprovalLine,
    ListedSubagent,
    OpenApproval,
    RuleAnswer,
    SessionMode,
    SubagentLookup,
    TurnEndedError,
    UnlistedSubagent,
    UserAnswer,
)
from vibe.app_server.approvals._tools import GatedTool, ProvidedToolModes, ToolMode
from vibe.app_server.approvals.policy import (
    Allow,
    AskUser,
    ConversationFacts,
    Deny,
    GatedCall,
    GitHold,
    PolicyAnswer,
    RuleOutcome,
    Settlement,
)

ROOT = "root-session"
COMMAND_PERMISSION: Mapping[str, JsonValue] = {
    "scope": "command_pattern",
    "invocationPattern": "npm test",
    "sessionPattern": "npm test",
    "label": "npm test",
}


@dataclass
class FakeTransport:
    answers: list[tuple[str, str, Mapping[str, JsonValue]]] = field(
        default_factory=list
    )
    interrupts: list[tuple[str, str, str]] = field(default_factory=list)
    open: list[OpenApproval] = field(default_factory=list)
    profiles: dict[str, str | None] = field(default_factory=dict)
    profile_reads: list[str] = field(default_factory=list)
    profile_error: Exception | None = None
    refuse_reason: bool = False
    answer_error: Exception | None = None
    interrupt_error: Exception | None = None
    on_answer: Any = None

    async def answer(
        self, session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        if self.answer_error is not None:
            raise self.answer_error
        if self.refuse_reason and "reason" in output:
            raise AnswerRejectedError("unknown field reason")
        self.answers.append((session_id, callback_id, dict(output)))
        if self.on_answer is not None:
            self.on_answer(callback_id)

    async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
        if self.interrupt_error is not None:
            raise self.interrupt_error
        self.interrupts.append((session_id, turn_id, reason))
        if self.on_answer is not None:
            self.on_answer(turn_id)

    async def open_approvals(self, root_session_id: str) -> Sequence[OpenApproval]:
        return list(self.open)

    async def subagent_profile(
        self, root_session_id: str, session_id: str
    ) -> SubagentLookup:
        self.profile_reads.append(session_id)
        if self.profile_error is not None:
            raise self.profile_error
        if session_id not in self.profiles:
            return UnlistedSubagent()
        return ListedSubagent(self.profiles[session_id])


@dataclass
class FakeRules:
    """Rules keyed by (route, profile); a grant makes later calls of the route allowed."""

    answers: dict[tuple[str, str | None], RuleAnswer] = field(default_factory=dict)
    builtin_modes: dict[str, ToolMode] = field(default_factory=dict)
    provided: dict[str, Any] = field(default_factory=dict)
    granted: list[tuple[str, tuple[Mapping[str, JsonValue], ...], bool]] = field(
        default_factory=list
    )
    raises: bool = False
    remembered: set[tuple[str, str, str]] = field(default_factory=set)
    """(session, route, arguments) of each call a user approved."""

    async def decide(
        self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
    ) -> RuleAnswer:
        if self.raises:
            raise RuntimeError("the rules failed")
        remembered_by = frozenset(
            session
            for session, remembered_route, call in self.remembered
            if (remembered_route, call) == (route, _call(arguments))
        )
        if any(granted_route == route for granted_route, _, _ in self.granted):
            return RuleAnswer("allow", remembered_by=remembered_by)
        answer = self.answers.get(
            (route, profile),
            self.answers.get(
                (route, None),
                RuleAnswer("ask", required_permissions=(COMMAND_PERMISSION,)),
            ),
        )
        return replace(answer, remembered_by=remembered_by)

    async def remember_call(
        self,
        session_id: str,
        route: str,
        arguments: Mapping[str, JsonValue],
        *,
        grant_follows: bool,
    ) -> None:
        self.remembered.add((session_id, route, _call(arguments)))

    async def grant(
        self,
        route: str,
        required_permissions: Sequence[Mapping[str, JsonValue]],
        *,
        permanent: bool,
    ) -> None:
        self.granted.append((route, tuple(required_permissions), permanent))

    def builtin_mode(self, route: str) -> ToolMode:
        return self.builtin_modes.get(route, "ask")

    @property
    def provided_modes(self) -> ProvidedToolModes:
        return self.provided

    @property
    def provided_default(self) -> ToolMode:
        return "ask"

    @property
    def roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return (("/work",), ("/work",))


def _call(arguments: Mapping[str, JsonValue]) -> str:
    return json.dumps(dict(arguments), sort_keys=True)


@dataclass
class FakePrompts:
    """Answers prompts from a queue; records what was shown."""

    replies: list[UserAnswer] = field(default_factory=list)
    shown: list[tuple[str, str | None, tuple[Mapping[str, JsonValue], ...]]] = field(
        default_factory=list
    )
    expired: list[tuple[str, str]] = field(default_factory=list)
    hold: asyncio.Event | None = None
    held_reasons: list[str | None] = field(default_factory=list)

    async def ask(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> UserAnswer:
        self.shown.append((approval.callback_id, reason, rules.required_permissions))
        self.held_reasons.append(rules.held_reason)
        if self.hold is not None:
            await self.hold.wait()
        return self.replies.pop(0)

    def mark_expired(self, callback_id: str, reason: str) -> None:
        self.expired.append((callback_id, reason))


@dataclass
class FakePolicy:
    decision: Any = None
    raises: bool = False
    settle_raises: bool = False
    decided: list[tuple[GatedCall, RuleOutcome]] = field(default_factory=list)
    settled_calls: list[tuple[str, Settlement]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)

    async def decide(
        self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
    ) -> PolicyAnswer:
        self.decided.append((call, rules))
        if self.raises:
            raise RuntimeError("classifier down")
        decision: Any = (
            self.decision(rules) if callable(self.decision) else self.decision
        )
        return PolicyAnswer(decision, {"verdict": "x"})

    async def settled(self, call: GatedCall, settlement: Settlement) -> None:
        if self.settle_raises:
            raise RuntimeError("could not save the classification")
        self.settled_calls.append((call.tool_call_id, settlement))

    def close_session(self, session_id: str) -> None:
        self.closed.append(session_id)


@dataclass
class Harness:
    transport: FakeTransport = field(default_factory=FakeTransport)
    rules: FakeRules = field(default_factory=FakeRules)
    prompts: FakePrompts = field(default_factory=FakePrompts)
    lines: list[ApprovalLine] = field(default_factory=list)
    bypass: bool = False
    smart: bool = False
    headless: bool = False
    policy: FakePolicy | None = None
    timeouts: Any = None
    on_timeout: Any = None
    headless_denials: list[tuple[str, bool]] = field(default_factory=list)

    def gate(self) -> ApprovalGate:
        async def record(line: ApprovalLine) -> None:
            self.lines.append(line)

        return ApprovalGate(
            root_session_id=ROOT,
            transport=self.transport,
            rules=self.rules,
            prompts=self.prompts,
            mode=SessionMode(
                bypass=lambda: self.bypass,
                smart_approve=lambda: self.smart,
                can_ask_user=lambda: not self.headless,
            ),
            record=record,
            facts=lambda _: ConversationFacts("do it", ()),
            policy=self.policy,
            timeouts=self.timeouts,
            on_timeout=self.on_timeout,
            on_headless_deny=lambda approval, remembers: self.headless_denials.append((
                approval.callback_id,
                remembers,
            )),
        )


def approval(
    tool_id: str = "file_system.bash",
    *,
    number: int = 1,
    session_id: str = ROOT,
    arguments: Mapping[str, JsonValue] | None = None,
    builtin: bool | None = None,
    opened_at_ms: int | None = None,
    outside_default_scope: bool = False,
) -> OpenApproval:
    """``builtin`` defaults to whether ``tool_id`` is in a runtime namespace."""
    namespace = tool_id.partition(".")[0]
    return OpenApproval(
        callback_id=f"callback-{number}",
        session_id=session_id,
        turn_id="turn-1",
        tool_call_id=f"call-{number}",
        tool_id=tool_id,
        arguments=arguments if arguments is not None else {"command": "npm test"},
        builtin=(
            builtin
            if builtin is not None
            else namespace in {"file_system", "process", "skill", "agents", "self"}
        ),
        opened_at_ms=opened_at_ms,
        outside_default_scope=outside_default_scope,
    )


async def settle(gate: ApprovalGate, *approvals: OpenApproval) -> None:
    for item in approvals:
        gate.opened(item)
    await gate.wait_idle()


ALLOW_ONCE = {"decision": "allow", "scope": "once"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "granted", "line_grant"),
    [
        ("approve", [], "once"),
        (
            "approve_for_session",
            [("file_system.bash", (COMMAND_PERMISSION,), False)],
            "session",
        ),
        (
            "approve_permanently",
            [("file_system.bash", (COMMAND_PERMISSION,), True)],
            "always",
        ),
    ],
)
async def test_an_approval_answers_the_runtime_allow_once_and_keeps_the_grant(
    choice: Any, granted: list[Any], line_grant: Any
) -> None:
    """*Prepare*: The rules ask about a shell command.
    *Do*: The user answers once, for this Session or always.
    *Assert*: The runtime only ever gets "allow once"; the gate keeps the grant,
      scoped to the call, and records the user's answer.
    """
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer(choice)]))

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.rules.granted == granted
    assert harness.lines == [
        ApprovalLine(
            ROOT,
            "call-1",
            "execute",
            "ask",
            "user",
            grant=line_grant,
            reason="plain_ask",
        )
    ]


@pytest.mark.asyncio
async def test_a_deny_reaches_the_model_with_the_text_the_headless_cli_reads() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("deny")]))

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [
        (
            ROOT,
            "callback-1",
            {
                "decision": "deny",
                "reason": "Tool execution denied by approval callback",
            },
        )
    ]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "skip", "ask", "user", reason="plain_ask")
    ]


@pytest.mark.asyncio
async def test_a_deny_with_custom_feedback_reaches_the_model_without_approval_note() -> (
    None
):
    harness = Harness(
        prompts=FakePrompts(
            replies=[UserAnswer("deny", feedback="  QA_CUSTOM_DENY_NOTE_7788  ")]
        )
    )

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": "QA_CUSTOM_DENY_NOTE_7788"})
    ]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "skip", "ask", "user", reason="plain_ask")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("feedback", [None, "", "   \t\n  "])
async def test_a_deny_with_blank_feedback_falls_back_to_user_denial_reason(
    feedback: str | None,
) -> None:
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("deny", feedback=feedback)])
    )

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [
        (
            ROOT,
            "callback-1",
            {
                "decision": "deny",
                "reason": "Tool execution denied by approval callback",
            },
        )
    ]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "skip", "ask", "user", reason="plain_ask")
    ]


@pytest.mark.asyncio
async def test_a_deny_reason_an_older_runtime_refuses_is_sent_again_without_it() -> (
    None
):
    harness = Harness(
        transport=FakeTransport(refuse_reason=True),
        prompts=FakePrompts(replies=[UserAnswer("deny")]),
    )

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [(ROOT, "callback-1", {"decision": "deny"})]


@pytest.mark.asyncio
async def test_cancel_the_turn_interrupts_without_answering() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("cancel_turn")]))

    await settle(harness.gate(), approval())

    assert harness.transport.answers == []
    assert harness.transport.interrupts == [(ROOT, "turn-1", "approval cancel_turn")]
    assert harness.lines == [
        ApprovalLine(
            ROOT,
            "call-1",
            "skip",
            "ask",
            "user",
            grant="cancel_turn",
            reason="plain_ask",
        )
    ]


@pytest.mark.asyncio
async def test_cancel_the_turn_denies_the_call_when_its_turn_has_ended() -> None:
    harness = Harness(
        transport=FakeTransport(interrupt_error=TurnEndedError("no active Turn")),
        prompts=FakePrompts(replies=[UserAnswer("cancel_turn")]),
    )

    await settle(harness.gate(), approval())

    assert [output["decision"] for _, _, output in harness.transport.answers] == [
        "deny"
    ]


@pytest.mark.asyncio
async def test_cancel_the_turn_leaves_the_approval_open_when_the_interrupt_fails() -> (
    None
):
    """A deny would let a model call follow; an open approval runs nothing."""
    harness = Harness(
        transport=FakeTransport(interrupt_error=RuntimeError("connection lost")),
        prompts=FakePrompts(replies=[UserAnswer("cancel_turn")]),
    )

    await settle(harness.gate(), approval())

    assert harness.transport.answers == []
    assert harness.lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["approve", "cancel_turn"])
async def test_the_runtime_closing_an_approval_the_gate_answers_keeps_its_record(
    choice: Any,
) -> None:
    """*Prepare*: The runtime reports the approval closed as soon as it gets the
      gate's answer or interrupt.
    *Do*: The user answers.
    *Assert*: The line and the policy's settlement still follow.
    """
    policy = FakePolicy(decision=AskUser("Risky"))
    harness = Harness(
        policy=policy, smart=True, prompts=FakePrompts(replies=[UserAnswer(choice)])
    )
    gate = harness.gate()
    harness.transport.on_answer = lambda _: gate.resolved("callback-1")

    await settle(gate, approval())

    assert len(harness.lines) == 1
    assert len(policy.settled_calls) == 1


@pytest.mark.asyncio
async def test_a_call_the_rules_allow_or_refuse_never_reaches_the_user() -> None:
    harness = Harness()
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer("allow")
    harness.rules.answers[("file_system.edit", None)] = RuleAnswer(
        "deny", reason="outside the working directory"
    )

    await settle(
        harness.gate(),
        approval("file_system.read_file", number=1, arguments={"path": "a"}),
        approval("file_system.edit", number=2, arguments={"path": "/etc/x"}),
    )

    assert harness.prompts.shown == []
    assert sorted(harness.transport.answers) == [
        (ROOT, "callback-1", ALLOW_ONCE),
        (
            ROOT,
            "callback-2",
            {"decision": "deny", "reason": "outside the working directory"},
        ),
    ]


@pytest.mark.asyncio
async def test_a_disabled_builtin_is_denied_by_its_live_mode() -> None:
    harness = Harness()
    harness.rules.builtin_modes["file_system.bash"] = "deny"

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == []
    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_auto_approve_answers_every_gated_call_without_a_prompt() -> None:
    harness = Harness(bypass=True)

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "execute", "always", "bypass")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_id",
    ["process.output", "process.stop", "agents.spawn", "ui.ask_user_question"],
)
async def test_a_tool_vibe_never_gates_runs_with_no_prompt_and_no_line(
    tool_id: str,
) -> None:
    harness = Harness()

    await settle(harness.gate(), approval(tool_id, arguments={}))

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_id", ["process.output", "process.list", "process.stop"])
@pytest.mark.parametrize("bypass", [False, True])
async def test_a_process_read_or_stop_is_denied_when_its_live_mode_denies_it(
    tool_id: str, bypass: bool
) -> None:
    """*Prepare*: A Session whose tools leave no shell (``--disabled-tools bash``),
    so the process family's live mode is ``deny``.
    *Do*: The model reads, lists or stops a process.
    *Assert*: Denied without a prompt, also in auto-approve, as the local
    runtime's mode denies it.
    """
    harness = Harness(bypass=bypass)
    harness.rules.builtin_modes[tool_id] = "deny"

    await settle(harness.gate(), approval(tool_id, arguments={}))

    assert harness.prompts.shown == []
    assert harness.transport.answers == [
        (
            ROOT,
            "callback-1",
            {"decision": "deny", "reason": f"Tool '{tool_id}' is disabled"},
        )
    ]


@pytest.mark.asyncio
async def test_a_provided_group_in_allow_mode_runs_with_no_prompt() -> None:
    """Client tools are registered in ``allow`` mode, as today."""
    harness = Harness()
    harness.rules.provided["client"] = "allow"

    await settle(harness.gate(), approval("client.read_buffer", arguments={}))

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_mixed_client_tool_group_allows_unasked_and_gates_ask_tools() -> None:
    """In a mixed client group, ``"always"`` tools bypass prompts and Smart Approve,
    while ``"ask"`` tools omitted from ``provided_modes`` follow ``provided_default``.
    """
    ask_harness = Harness(prompts=FakePrompts(replies=[UserAnswer("deny")]))
    ask_harness.rules.provided["browser"] = {"open": "allow"}
    ask_harness.rules.answers[("browser.click", None)] = RuleAnswer(
        "ask", reason='Click button "Submit" on https://github.com'
    )

    await settle(
        ask_harness.gate(),
        approval("browser.open", arguments={}, builtin=False, number=1),
    )
    await settle(
        ask_harness.gate(),
        approval("browser.click", arguments={"ref": "e1"}, builtin=False, number=2),
    )

    assert [callback_id for callback_id, _, _ in ask_harness.prompts.shown] == [
        "callback-2"
    ]
    assert (
        ask_harness.prompts.shown[0][1] == 'Click button "Submit" on https://github.com'
    )
    assert ask_harness.transport.answers[0] == (ROOT, "callback-1", ALLOW_ONCE)
    assert ask_harness.transport.answers[1][2]["decision"] == "deny"

    policy = FakePolicy(decision=Allow(note="safe click"))
    smart_harness = Harness(policy=policy, smart=True)
    smart_harness.rules.provided["browser"] = {"open": "allow"}

    await settle(
        smart_harness.gate(),
        approval("browser.open", arguments={}, builtin=False, number=1),
    )
    await settle(
        smart_harness.gate(),
        approval("browser.click", arguments={"ref": "e1"}, builtin=False, number=2),
    )

    assert [call.tool_id for call, _ in policy.decided] == ["browser.click"]
    assert smart_harness.transport.answers == [
        (ROOT, "callback-1", ALLOW_ONCE),
        (ROOT, "callback-2", ALLOW_ONCE),
    ]

    # Origin-scoped client tools pinned to "ask" bypass Smart Approve and
    # refresh rules.reason after waiting behind _prompt_lock.
    origin_policy = FakePolicy(decision=Allow(note="should not run"))
    origin_prompts = FakePrompts(replies=[UserAnswer("deny")])
    origin_harness = Harness(prompts=origin_prompts, policy=origin_policy, smart=True)
    origin_harness.rules.provided["browser"] = {"open": "allow", "click": "ask"}
    origin_harness.rules.answers[("browser.click", None)] = RuleAnswer(
        "ask", reason='Click button "Submit" on https://github.com'
    )
    await settle(
        origin_harness.gate(),
        approval("browser.click", arguments={"ref": "e1"}, builtin=False, number=1),
    )
    assert origin_policy.decided == []
    assert origin_prompts.shown[0][1] == 'Click button "Submit" on https://github.com'

    # Waiting behind _prompt_lock refreshes rules.reason via _recheck_rules.
    hold = asyncio.Event()
    queued_prompts = FakePrompts(
        replies=[UserAnswer("approve"), UserAnswer("deny")], hold=hold
    )
    queued_harness = Harness(prompts=queued_prompts)
    queued_harness.rules.provided["browser"] = {"click": "ask"}
    queued_harness.rules.answers[("browser.click", None)] = RuleAnswer(
        "ask", reason='Click button "Old" on https://github.com'
    )
    gate = queued_harness.gate()
    gate.opened(
        approval("browser.click", arguments={"ref": "e1"}, builtin=False, number=1)
    )
    gate.opened(
        approval("browser.click", arguments={"ref": "e2"}, builtin=False, number=2)
    )
    await asyncio.sleep(0)
    queued_harness.rules.answers[("browser.click", None)] = RuleAnswer(
        "ask", reason='Click button "Refreshed" on https://bank.com'
    )
    hold.set()
    await gate.wait_idle()
    assert queued_prompts.shown[1][1] == 'Click button "Refreshed" on https://bank.com'


@pytest.mark.asyncio
async def test_an_unknown_builtin_asks_the_user_and_grants_nothing() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve_for_session")]))

    await settle(harness.gate(), approval("file_system.delete_tree", arguments={}))

    assert len(harness.prompts.shown) == 1
    assert harness.prompts.shown[0][1] is not None
    assert harness.rules.granted == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_the_edit_alias_is_gated_as_an_edit() -> None:
    harness = Harness()
    harness.rules.answers[("file_system.edit", None)] = RuleAnswer("deny", reason="no")

    await settle(harness.gate(), approval("file_system.search_replace", arguments={}))

    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_parallel_calls_ask_once_when_the_first_answer_grants_the_others() -> (
    None
):
    """*Prepare*: Three parallel shell calls the rules ask about.
    *Do*: The user approves the first for this Session.
    *Assert*: One prompt in all; the other two are allowed by the new grant.
    """
    hold = asyncio.Event()
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve_for_session")], hold=hold)
    )
    gate = harness.gate()
    for number in (1, 2, 3):
        gate.opened(approval(number=number))
    await asyncio.sleep(0)
    hold.set()
    await gate.wait_idle()

    assert len(harness.prompts.shown) == 1
    assert sorted(callback for _, callback, _ in harness.transport.answers) == [
        "callback-1",
        "callback-2",
        "callback-3",
    ]
    assert {str(output["decision"]) for _, _, output in harness.transport.answers} == {
        "allow"
    }


@pytest.mark.asyncio
async def test_a_provided_tool_named_like_a_builtin_is_still_gated() -> None:
    """An MCP group named ``agents`` is not the runtime's agent tools."""
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("deny")]))

    await settle(harness.gate(), approval("agents.spawn", arguments={}, builtin=False))

    assert len(harness.prompts.shown) == 1
    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_a_subagent_profile_can_refuse_a_tool_the_session_allows() -> None:
    """*Prepare*: The session's mode allows bash; the reviewer profile refuses it.
    *Do*: The subagent runs bash.
    *Assert*: The profile's refusal wins, as on the local runtime.
    """
    harness = Harness()
    harness.rules.builtin_modes["file_system.bash"] = "allow"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("allow")
    harness.transport.profiles["child-1"] = "reviewer"
    harness.rules.answers[("file_system.bash", "reviewer")] = RuleAnswer(
        "deny", reason="the reviewer profile cannot run commands"
    )

    await settle(
        harness.gate(), approval(number=1, session_id="child-1"), approval(number=2)
    )

    assert sorted(
        (callback, str(output["decision"]))
        for _, callback, output in harness.transport.answers
    ) == [("callback-1", "deny"), ("callback-2", "allow")]


@pytest.mark.asyncio
async def test_a_headless_session_denies_what_it_would_ask() -> None:
    harness = Harness(headless=True)

    await settle(
        harness.gate(),
        approval(number=1),
        approval("file_system.delete_tree", number=2, arguments={}),
    )

    assert harness.prompts.shown == []
    assert {
        (callback, str(output["decision"]))
        for _, callback, output in harness.transport.answers
    } == {("callback-1", "deny"), ("callback-2", "deny")}
    # The local runtime asks the headless client, which denies: a plain ask.
    assert {(line.decision, line.source, line.reason) for line in harness.lines} == {
        ("skip", "user", "plain_ask")
    }
    # And reports that denial as the user's, from a prompt that could remember.
    assert sorted(harness.headless_denials) == [
        ("callback-1", True),
        ("callback-2", True),
    ]


@pytest.mark.asyncio
async def test_a_headless_denial_reports_the_answers_the_prompt_would_offer() -> None:
    """*Prepare*: A headless Session with no tool call policy, whose rules hold
        a push that cannot be remembered.
    *Do*: Settle the call the rules ask about.
    *Assert*: The denial reports a prompt that could remember: the gate drops
        the hold before such a prompt, which offers every answer.
    """
    harness = Harness(headless=True)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", git_hold=GitHold("Pushes to main")
    )

    await settle(harness.gate(), approval())

    assert harness.headless_denials == [("callback-1", True)]


@pytest.mark.asyncio
async def test_a_subagent_follows_its_profile_read_from_the_subagent_list() -> None:
    """*Prepare*: A subagent whose profile refuses what the root allows.
    *Do*: Its first call reaches the gate before the app server knew about it.
    *Assert*: The gate reads its profile once and denies the call.
    """
    harness = Harness()
    harness.transport.profiles["child-1"] = "reviewer"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("allow")
    harness.rules.answers[("file_system.bash", "reviewer")] = RuleAnswer(
        "deny", reason="the reviewer profile cannot run commands"
    )

    await settle(
        harness.gate(),
        approval(number=1, session_id="child-1"),
        approval(number=2, session_id="child-1"),
    )

    assert harness.transport.profile_reads == ["child-1"]
    assert {str(output["decision"]) for _, _, output in harness.transport.answers} == {
        "deny"
    }


@pytest.mark.asyncio
async def test_attach_picks_up_the_approvals_still_open() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve")]))
    harness.transport.open = [approval()]
    gate = harness.gate()

    await gate.attach()
    await gate.wait_idle()

    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [ROOT, "child-1"])
async def test_attach_defers_until_opened_at_lookup_is_ready(session_id: str) -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve")]))
    harness.transport.open = [approval(session_id=session_id)]
    harness.transport.profiles["child-1"] = None
    gate = harness.gate()
    lookup = Mock(side_effect=[None, 0, 0])
    gate.opened_at_lookup = lookup

    await gate.attach()
    await gate.wait_idle()

    lookup.assert_called_once_with(session_id, "callback-1")
    assert not gate._tasks
    assert harness.prompts.shown == []
    assert harness.transport.answers == []
    assert harness.lines == []

    await gate.attach()
    await gate.attach()
    await gate.wait_idle()

    assert lookup.call_count == 3
    assert len(harness.prompts.shown) == 1
    assert harness.transport.answers == [(session_id, "callback-1", ALLOW_ONCE)]
    assert len(harness.lines) == 1


@pytest.mark.asyncio
async def test_attach_keeps_supplied_opened_at_without_consulting_lookup() -> None:
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")]),
        timeouts=ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: 0),
    )
    harness.transport.open = [approval(opened_at_ms=0)]
    gate = harness.gate()
    lookup = Mock(return_value=-60_000)
    gate.opened_at_lookup = lookup

    await gate.attach()
    await gate.wait_idle()

    lookup.assert_not_called()
    assert len(harness.prompts.shown) == 1
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_a_closed_approval_stops_waiting_for_the_user() -> None:
    hold = asyncio.Event()
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve")], hold=hold))
    gate = harness.gate()
    gate.opened(approval())
    await asyncio.sleep(0)

    gate.resolved("callback-1")
    await gate.wait_idle()

    assert harness.transport.answers == []
    assert harness.lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "permanent"),
    [("approve_for_session", False), ("approve_permanently", True)],
)
async def test_a_provided_tool_with_no_call_scope_is_granted_whole(
    choice: Any, permanent: bool
) -> None:
    """MCP and connector tools have no call scope: the rules grant the tool, as today."""
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer(choice)]))
    harness.rules.answers[("github.create_issue", None)] = RuleAnswer("ask")

    await settle(harness.gate(), approval("github.create_issue", arguments={}))

    assert harness.rules.granted == [("github.create_issue", (), permanent)]


@pytest.mark.asyncio
async def test_failing_rules_ask_the_user_with_nothing_to_grant() -> None:
    harness = Harness(
        rules=FakeRules(raises=True),
        prompts=FakePrompts(replies=[UserAnswer("approve_for_session")]),
    )

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == [("callback-1", None, ())]
    assert harness.rules.granted == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_the_policy_is_consulted_only_in_smart_approve_mode() -> None:
    policy = FakePolicy(decision=Allow("safe"))
    harness = Harness(
        policy=policy, prompts=FakePrompts(replies=[UserAnswer("approve")])
    )

    await settle(harness.gate(), approval())

    assert policy.decided == []
    assert len(harness.prompts.shown) == 1


@pytest.mark.asyncio
async def test_a_policy_allow_runs_the_call_and_records_its_note() -> None:
    policy = FakePolicy(decision=Allow("Read-only command"))
    harness = Harness(policy=policy, smart=True)

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.lines == [
        ApprovalLine(
            ROOT, "call-1", "execute", "always", "smart", note="Read-only command"
        )
    ]
    assert policy.settled_calls == [("call-1", Settlement("allowed", "policy", None))]
    call, outcome = policy.decided[0]
    assert call.tool_name == "bash"
    assert outcome.allowed_by is None


@pytest.mark.asyncio
async def test_a_policy_deny_reaches_the_model_with_its_reason() -> None:
    policy = FakePolicy(decision=Deny("Deletes files"))
    harness = Harness(policy=policy, smart=True)

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": "Deletes files"})
    ]


@pytest.mark.asyncio
async def test_a_policy_ask_shows_its_reason_or_denies_when_headless() -> None:
    asked = Harness(
        policy=FakePolicy(decision=AskUser("Risky")),
        smart=True,
        prompts=FakePrompts(replies=[UserAnswer("approve")]),
    )
    headless = Harness(
        policy=FakePolicy(decision=AskUser("Risky")), smart=True, headless=True
    )

    await settle(asked.gate(), approval())
    await settle(headless.gate(), approval())

    assert asked.prompts.shown[0][1] == "Risky"
    assert headless.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": "Risky"})
    ]


@pytest.mark.asyncio
async def test_a_failing_policy_asks_the_user() -> None:
    harness = Harness(
        policy=FakePolicy(raises=True),
        smart=True,
        prompts=FakePrompts(replies=[UserAnswer("approve")]),
    )

    await settle(harness.gate(), approval())

    assert (
        harness.prompts.shown[0][1]
        == "Smart approve could not confirm this call is safe."
    )


@pytest.mark.asyncio
async def test_a_rule_deny_never_reaches_the_policy() -> None:
    policy = FakePolicy(decision=Allow(None))
    harness = Harness(policy=policy, smart=True)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("deny", reason="no")

    await settle(harness.gate(), approval())

    assert policy.decided == []


@pytest.mark.asyncio
async def test_a_call_a_resolver_grant_allows_reaches_the_policy_as_rules() -> None:
    """*Prepare*: A grant in the rules, which may cover more than one call.
    *Do*: Gate a call it allows.
    *Assert*: The policy sees it allowed by the rules, so it still applies the
        holds the rules know nothing of.
    """
    policy = FakePolicy(decision=Allow(None))
    harness = Harness(policy=policy, smart=True)
    harness.rules.granted.append(("file_system.bash", (), False))

    await settle(harness.gate(), approval())

    assert policy.decided[0][1].allowed_by == "rules"


@pytest.mark.asyncio
async def test_a_call_the_user_approved_for_the_session_reaches_the_policy_as_granted() -> (
    None
):
    """*Prepare*: A policy that asks about every call, and a user who approves
        the first one for the session.
    *Do*: Gate the same call again, then another call.
    *Assert*: The policy sees the same call granted by the session, the other
        one allowed by the rules the answer widened.
    """
    policy = FakePolicy(decision=AskUser("held"))
    harness = Harness(
        policy=policy,
        smart=True,
        prompts=FakePrompts(
            replies=[UserAnswer("approve_for_session"), UserAnswer("approve")]
        ),
    )
    gate = harness.gate()

    await settle(gate, approval(number=1))
    await settle(gate, approval(number=2))
    await settle(gate, approval(number=3, arguments={"command": "npm run lint"}))

    assert [rules.allowed_by for _, rules in policy.decided] == [
        None,
        "session_grant",
        "rules",
    ]


@pytest.mark.asyncio
async def test_a_session_answer_to_an_allowlisted_secret_print_counts_once() -> None:
    """*Prepare*: Rules that allow ``cat .git/config`` and report it prints a
        secret file whole, a policy that holds it, and a user who approves it
        for the session every time.
    *Do*: Gate the same call three times.
    *Assert*: Each repeat reaches the policy as allowed by the rules, never as
        granted, and is put to the user again: nothing is remembered or granted.
    """
    policy = FakePolicy(decision=AskUser("held"))
    prompts = FakePrompts(replies=[UserAnswer("approve_for_session")] * 3)
    harness = Harness(policy=policy, smart=True, prompts=prompts)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "allow", shell_read_allowlisted=True, secret_dump="prints all of .git/config"
    )
    gate = harness.gate()
    command = {"command": "cat .git/config"}

    for number in (1, 2, 3):
        await settle(gate, approval(number=number, arguments=command))

    assert [rules.allowed_by for _, rules in policy.decided] == ["rules"] * 3
    assert prompts.held_reasons == ["This command prints all of .git/config."] * 3
    assert harness.rules.remembered == set()
    assert harness.rules.granted == []
    assert [line.grant for line in harness.lines] == ["once"] * 3


@pytest.mark.asyncio
async def test_a_tool_wide_grant_reaches_the_policy_as_rules_for_a_secret_print() -> (
    None
):
    """*Prepare*: A user who approved ``npm test`` for the session, with a grant
        that widens the rules to the whole tool.
    *Do*: Gate a call that prints a secret file whole.
    *Assert*: The policy sees it allowed by the rules, not granted, and the
        user is asked again, with no remember choices.
    """

    class Rules(FakeRules):
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            base = await super().decide(route, arguments, profile=profile)
            if "bashrc" in str(arguments.get("command")):
                return replace(
                    base,
                    shell_read_allowlisted=True,
                    secret_dump="prints all of ~/.bashrc",
                )
            return base

    policy = FakePolicy(decision=AskUser("held"))
    prompts = FakePrompts(
        replies=[UserAnswer("approve_for_session"), UserAnswer("approve")]
    )
    harness = Harness(rules=Rules(), policy=policy, smart=True, prompts=prompts)
    gate = harness.gate()

    await settle(gate, approval(number=1, arguments={"command": "npm test"}))
    await settle(gate, approval(number=2, arguments={"command": "cat ~/.bashrc"}))

    assert [rules.allowed_by for _, rules in policy.decided] == [None, "rules"]
    assert prompts.held_reasons == [None, "This command prints all of ~/.bashrc."]


@pytest.mark.asyncio
async def test_the_policy_sees_the_allowlist_match_and_the_secret_print() -> None:
    """*Prepare*: Rules reporting a command as an allowlisted read that prints
        a secret.
    *Do*: Gate the call.
    *Assert*: The policy sees both.
    """
    policy = FakePolicy(decision=Allow(None))
    harness = Harness(policy=policy, smart=True)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", shell_read_allowlisted=True, secret_dump="prints all of ~/.zshrc"
    )

    await settle(harness.gate(), approval())

    [(_, rules)] = policy.decided
    assert rules.shell_read_allowlisted
    assert rules.secret_dump == "prints all of ~/.zshrc"


@pytest.mark.asyncio
async def test_the_policy_sees_a_powershell_line() -> None:
    """*Prepare*: Rules reporting a PowerShell line.
    *Do*: Gate the call.
    *Assert*: The policy sees it is PowerShell.
    """
    policy = FakePolicy(decision=Allow(None))
    harness = Harness(policy=policy, smart=True)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "allow", powershell=True
    )

    await settle(harness.gate(), approval())

    [(_, rules)] = policy.decided
    assert rules.powershell


@pytest.mark.asyncio
async def test_close_closes_the_policy_sessions() -> None:
    policy = FakePolicy(decision=Allow(None))
    harness = Harness(policy=policy, smart=True)
    harness.transport.profiles["child-1"] = None
    gate = harness.gate()
    await settle(gate, approval(session_id="child-1"))

    await gate.close()

    assert sorted(policy.closed) == ["child-1", ROOT]


OUTSIDE_PERMISSION: Mapping[str, JsonValue] = {
    "scope": "outside_directory",
    "invocationPattern": "/data/raw",
    "sessionPattern": "vibe-path:exact:/data/raw",
    "label": "outside workdir (/data/raw)",
    "pathScopeRoot": "/data/raw",
}
"""``ls /data/raw``: a folder outside the workspace, so the folder scope is offered."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path_scope", "granted_pattern"),
    [
        ("directory_recursive", "vibe-path:directory_recursive:/data/raw"),
        (None, "vibe-path:exact:/data/raw"),
        ("everything", "vibe-path:exact:/data/raw"),
    ],
)
async def test_a_folder_grant_widens_to_the_scope_the_user_chose(
    path_scope: str | None, granted_pattern: str
) -> None:
    """*Prepare*: The rules ask about a folder outside the workspace.
    *Do*: The user approves for this Session, with or without the folder scope.
    *Assert*: The grant covers the folder and below, or only that exact path,
      also for a scope the prompt never offered.
    """
    harness = Harness(
        prompts=FakePrompts(
            replies=[UserAnswer("approve_for_session", path_scope=path_scope)]
        )
    )
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", required_permissions=(OUTSIDE_PERMISSION,)
    )

    await settle(harness.gate(), approval(arguments={"command": "ls /data/raw"}))

    ((_, permissions, _),) = harness.rules.granted
    assert [permission["sessionPattern"] for permission in permissions] == [
        granted_pattern
    ]


@pytest.mark.asyncio
async def test_a_failing_settlement_keeps_the_answer_and_the_record() -> None:
    policy = FakePolicy(decision=Allow("safe"), settle_raises=True)
    harness = Harness(policy=policy, smart=True)
    gate = harness.gate()
    gate.opened(approval())
    task = gate._tasks["callback-1"]

    await gate.wait_idle()

    assert task.exception() is None
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert len(harness.lines) == 1


@pytest.mark.asyncio
async def test_auto_approve_still_denies_a_disabled_tool_mode() -> None:
    """Bypass only lifts ask to allow; a live-mode deny still refuses."""
    harness = Harness(bypass=True)
    harness.rules.builtin_modes["file_system.bash"] = "deny"
    harness.rules.provided["github"] = "deny"

    await settle(
        harness.gate(),
        approval("file_system.bash", number=1),
        approval("github.create_issue", number=2, arguments={}, builtin=False),
    )

    assert harness.prompts.shown == []
    assert sorted(
        (callback, str(output["decision"]))
        for _, callback, output in harness.transport.answers
    ) == [("callback-1", "deny"), ("callback-2", "deny")]


@pytest.mark.asyncio
async def test_auto_approve_still_denies_a_rule_or_subagent_profile_refusal() -> None:
    """Bypass never overrides a rule or subagent profile deny."""
    harness = Harness(bypass=True)
    harness.transport.profiles["child-1"] = "reviewer"
    harness.rules.answers[("file_system.edit", None)] = RuleAnswer(
        "deny", reason="blocked by rule"
    )
    harness.rules.answers[("file_system.bash", "reviewer")] = RuleAnswer(
        "deny", reason="blocked by reviewer profile"
    )

    await settle(
        harness.gate(),
        approval("file_system.edit", number=1, arguments={"path": "/etc/x"}),
        approval("file_system.bash", number=2, session_id="child-1"),
    )

    assert harness.prompts.shown == []
    assert sorted(
        (callback, output) for _, callback, output in harness.transport.answers
    ) == [
        ("callback-1", {"decision": "deny", "reason": "blocked by rule"}),
        ("callback-2", {"decision": "deny", "reason": "blocked by reviewer profile"}),
    ]


@pytest.mark.asyncio
async def test_an_unlisted_subagent_fails_closed_and_is_not_cached() -> None:
    """*Prepare*: Root allows bash; a subagent is not yet in ``subagents/list``.
    *Do*: The subagent calls bash twice; before the second call it appears in
      ``subagents/list`` with the ``reviewer`` profile that denies bash.
    *Assert*: The first call asks the user instead of taking the root allow
      shortcut, and the miss is not cached so the second call loads ``reviewer``
      and is denied.
    """
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve")]))
    harness.rules.builtin_modes["file_system.bash"] = "allow"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("allow")
    harness.rules.answers[("file_system.bash", "reviewer")] = RuleAnswer(
        "deny", reason="the reviewer profile cannot run commands"
    )
    gate = harness.gate()

    await settle(gate, approval(number=1, session_id="child-1"))

    assert len(harness.prompts.shown) == 1
    assert harness.transport.answers == [("child-1", "callback-1", ALLOW_ONCE)]

    harness.transport.profiles["child-1"] = "reviewer"
    await settle(gate, approval(number=2, session_id="child-1"))

    assert harness.transport.profile_reads == ["child-1", "child-1"]
    assert harness.transport.answers[1] == (
        "child-1",
        "callback-2",
        {"decision": "deny", "reason": "the reviewer profile cannot run commands"},
    )


@pytest.mark.asyncio
async def test_an_unlisted_subagent_is_denied_in_headless_mode() -> None:
    harness = Harness(headless=True)
    harness.rules.builtin_modes["file_system.bash"] = "allow"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("allow")

    await settle(harness.gate(), approval(number=1, session_id="child-1"))

    assert harness.prompts.shown == []
    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_a_rejected_answer_grants_nothing() -> None:
    """*Prepare*: The user picks ``approve_permanently``, but the runtime rejects
      ``callback/result``.
    *Do*: Settle the approval.
    *Assert*: Nothing is granted and no approval line is recorded.
    """
    harness = Harness(
        transport=FakeTransport(
            answer_error=AnswerRejectedError("callback already closed")
        ),
        prompts=FakePrompts(replies=[UserAnswer("approve_permanently")]),
    )

    await settle(harness.gate(), approval())

    assert harness.rules.granted == []
    assert harness.lines == []


@pytest.mark.asyncio
async def test_an_answer_to_an_approval_the_runtime_closed_logs_no_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: The runtime closed the approval (a Turn interrupt) before the
      user's ``approve_permanently`` reached it.
    *Do*: Settle the approval.
    *Assert*: Nothing is granted, no line is written, and no error is logged.
    """
    caplog.set_level(logging.INFO, logger="vibe.app_server.approvals.gate")
    harness = Harness(
        transport=FakeTransport(answer_error=ApprovalClosedError("no longer pending")),
        prompts=FakePrompts(replies=[UserAnswer("approve_permanently")]),
    )

    await settle(harness.gate(), approval())

    assert harness.rules.granted == []
    assert harness.lines == []
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("INFO", "Approval callback-1 was already closed")
    ]


@pytest.mark.asyncio
async def test_a_timeout_denial_of_an_approval_the_runtime_closed_is_not_retried() -> (
    None
):
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    attempts = 0
    timeouts = ApprovalTimeoutState(lambda: 0.01)
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        timeouts=timeouts,
    )

    async def closed(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        nonlocal attempts
        attempts += 1
        raise ApprovalClosedError("no longer pending")

    harness.transport.answer = closed  # type: ignore[method-assign]
    gate = harness.gate()
    gate.timeout_retry_delay_s = 0.01

    await settle(gate, approval())

    assert attempts == 1
    assert timeouts.consecutive_timeouts == 0


@pytest.mark.asyncio
async def test_the_session_api_transport_names_a_settled_callback_closed() -> None:
    pytest.importorskip("mistralai_vibe_local_harness.session_api")
    from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
        SessionCallbackSettledError,
    )
    from vibe.app_server.approvals.session_api import SessionApiApprovalTransport

    class SettledRequester:
        async def request(
            self, method: str, params: Any, result_type: type[Any]
        ) -> Any:
            raise SessionCallbackSettledError("no longer pending")

    transport = SessionApiApprovalTransport(SettledRequester())

    with pytest.raises(ApprovalClosedError):
        await transport.answer(ROOT, "callback-1", {"decision": "deny"})


@pytest.mark.asyncio
async def test_a_listed_subagent_with_no_profile_uses_root_rules_and_is_cached() -> (
    None
):
    """``ListedSubagent(None)`` is distinct from an unlisted subagent."""
    harness = Harness()
    harness.rules.builtin_modes["file_system.bash"] = "allow"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("allow")
    harness.transport.profiles["child-1"] = None

    await settle(
        harness.gate(),
        approval(number=1, session_id="child-1"),
        approval(number=2, session_id="child-1"),
    )

    assert harness.prompts.shown == []
    assert harness.transport.profile_reads == ["child-1"]
    assert sorted(
        (callback, output) for _, callback, output in harness.transport.answers
    ) == [("callback-1", ALLOW_ONCE), ("callback-2", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_allow_mode_builtin_still_runs_per_call_rules() -> None:
    """Builtin live mode ``allow`` still goes through denylists and per-call rules."""
    harness = Harness()
    harness.rules.builtin_modes["file_system.bash"] = "allow"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "deny", reason="command is denylisted"
    )

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": "command is denylisted"})
    ]


@pytest.mark.asyncio
async def test_failing_profile_lookup_fails_closed_instead_of_hanging() -> None:
    harness = Harness(
        transport=FakeTransport(profile_error=RuntimeError("subagents/list down")),
        prompts=FakePrompts(replies=[UserAnswer("approve")]),
    )
    harness.rules.builtin_modes["file_system.bash"] = "allow"
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer("allow")

    await settle(harness.gate(), approval(session_id="child-1"))

    assert len(harness.prompts.shown) == 1
    assert harness.transport.answers == [("child-1", "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_parallel_smart_approve_recheck_still_settles_policy() -> None:
    """When a queued Smart Approve call is cleared by an earlier grant, the policy
    decides it again as a call the rules allow, and policy.settled still fires.
    """

    @dataclass
    class AllowsWhatTheRulesAllow(FakePolicy):
        async def decide(
            self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
        ) -> PolicyAnswer:
            await super().decide(call, rules, facts)
            decision = Allow(None) if rules.allowed_by else AskUser("Risky")
            return PolicyAnswer(decision, {"verdict": "x"})

    hold = asyncio.Event()
    policy = AllowsWhatTheRulesAllow()
    harness = Harness(
        policy=policy,
        smart=True,
        prompts=FakePrompts(replies=[UserAnswer("approve_for_session")], hold=hold),
    )
    gate = harness.gate()
    gate.opened(approval(number=1))
    gate.opened(approval(number=2))
    await asyncio.sleep(0)
    hold.set()
    await gate.wait_idle()

    assert len(harness.prompts.shown) == 1
    assert sorted(policy.settled_calls) == [
        ("call-1", Settlement("allowed", "user", "session")),
        ("call-2", Settlement("allowed", "policy", None)),
    ]


@pytest.mark.asyncio
async def test_session_api_subagent_profile_walks_nested_subagents() -> None:
    """``subagents/list`` lists direct children, so the transport walks nested levels."""
    pytest.importorskip("mistralai_vibe_local_harness.session_api")
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        SubagentsListParams,
        SubagentsListResponse,
    )
    from vibe.app_server.approvals.session_api import SessionApiApprovalTransport

    def _entry(session_id: str, config_name: str | None) -> dict[str, Any]:
        return {
            "session": {
                "id": session_id,
                "rootSessionId": ROOT,
                "status": "running",
                "createdAt": 0,
                "updatedAt": 0,
            },
            "name": session_id,
            "configName": config_name,
            "agentPath": f"/root/{session_id}",
        }

    children: dict[str, list[dict[str, Any]]] = {
        ROOT: [_entry("child-1", "worker")],
        "child-1": [_entry("grandchild-1", "reviewer"), _entry("grandchild-2", None)],
        "grandchild-1": [],
        "grandchild-2": [],
    }

    class FakeRequester:
        async def request(
            self, method: str, params: Any, result_type: type[Any]
        ) -> Any:
            assert method == "app_server/subagents/list"
            assert isinstance(params, SubagentsListParams)
            assert result_type is SubagentsListResponse
            return SubagentsListResponse.model_validate({
                "items": children.get(params.parent_session_id, []),
                "nextCursor": None,
            })

    transport = SessionApiApprovalTransport(FakeRequester())

    assert await transport.subagent_profile(ROOT, "grandchild-1") == ListedSubagent(
        "reviewer"
    )
    assert await transport.subagent_profile(ROOT, "grandchild-2") == ListedSubagent(
        None
    )
    assert await transport.subagent_profile(ROOT, "unknown") == UnlistedSubagent()


class _SafeClassifier:
    async def classify(self, request: Any) -> Any:
        from vibe.app_server.smart_approve._request import (
            Classification,
            ClassificationTier,
            ClassificationVerdict,
        )

        return Classification(ClassificationVerdict.ALLOW, ClassificationTier.FAST, "")


class _DownClassifier:
    async def classify(self, request: Any) -> Any:
        from vibe.app_server.smart_approve._request import (
            Classification,
            ClassificationTier,
            ClassificationVerdict,
        )

        return Classification(
            ClassificationVerdict.ERROR, ClassificationTier.FAST, "classifier down"
        )


class _NoTelemetry:
    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None:
        pass


def _smart_policy(classifier: Any) -> Any:
    from vibe.app_server.smart_approve import SmartApprovePolicy, SmartApproveSessions

    return SmartApprovePolicy(classifier, _NoTelemetry(), SmartApproveSessions())


_ZSHRC_READ_DUMP = "reads all of ~/.zshrc, which often holds API keys"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_id", "arguments", "answer", "reason"),
    [
        (
            "file_system.write_file",
            {"path": "/work/.vibe/hooks.toml", "content": "x"},
            RuleAnswer("ask"),
            "This writes /work/.vibe/hooks.toml, which decides what runs later.",
        ),
        (
            "file_system.edit",
            {
                "file_path": "/work/.vibe/hooks.toml",
                "old_string": "a",
                "new_string": "b",
            },
            RuleAnswer("ask"),
            "This writes /work/.vibe/hooks.toml, which decides what runs later.",
        ),
        (
            "file_system.bash",
            {"command": "echo x >> ~/.zshrc"},
            RuleAnswer("ask", shell_read_allowlisted=False),
            "Vibe couldn't tell whether this command writes ~/.zshrc, which decides what runs later.",
        ),
        (
            "file_system.read_file",
            {"path": "/home/me/.zshrc"},
            RuleAnswer("ask", secret_dump=_ZSHRC_READ_DUMP),
            f"This {_ZSHRC_READ_DUMP}.",
        ),
    ],
)
async def test_the_real_policy_holds_a_guarded_call_the_gate_asks_about(
    tool_id: str, arguments: dict[str, JsonValue], answer: RuleAnswer, reason: str
) -> None:
    """*Prepare*: The gate with Smart Approve's own policy and a classifier that
        calls everything safe; rules reporting a protected write or a secret
        print.
    *Do*: Gate the call.
    *Assert*: The user is asked with the guard's reason: the policy matches the
        runtime's tool IDs, not the names the classifier reads.
    """
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()),
        smart=True,
        prompts=FakePrompts(replies=[UserAnswer("approve")]),
    )
    harness.rules.answers[(tool_id, None)] = answer

    await settle(harness.gate(), approval(tool_id, arguments=arguments))

    assert [shown for _, shown, _ in harness.prompts.shown] == [reason]


@pytest.mark.asyncio
async def test_a_held_call_released_by_another_grant_still_meets_the_policy() -> None:
    """*Prepare*: Two calls at once under the real policy, a classifier that is
        down: ``npm test``, which the user approves for the session (a grant
        on the whole tool here), and a secret print queued behind its prompt.
    *Do*: Release the prompt and let both settle.
    *Assert*: The secret print is still put to the user: the grant made the
        rules allow it, and the policy holds a secret print the rules allow.
    """

    class Rules(FakeRules):
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            base = await super().decide(route, arguments, profile=profile)
            if "credentials" in str(arguments.get("command")):
                return RuleAnswer(
                    base.decision,
                    required_permissions=base.required_permissions,
                    shell_read_allowlisted=True,
                    secret_dump="prints lines of ~/.git-credentials",
                )
            return base

    hold = asyncio.Event()
    harness = Harness(
        rules=Rules(),
        smart=True,
        policy=_smart_policy(_DownClassifier()),
        prompts=FakePrompts(
            replies=[UserAnswer("approve_for_session"), UserAnswer("deny")], hold=hold
        ),
    )
    gate = harness.gate()
    gate.opened(approval(number=1, arguments={"command": "npm test"}))
    gate.opened(approval(number=2, arguments={"command": "cat ~/.git-credentials"}))
    await asyncio.sleep(0.05)
    hold.set()
    await gate.wait_idle()

    assert len(harness.prompts.shown) == 2


@pytest.mark.asyncio
async def test_gate_times_out_unanswered_prompt_and_settles_policy() -> None:
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    hold = asyncio.Event()
    timed_out: list[tuple[str, bool]] = []
    policy = FakePolicy(decision=AskUser("Risky command"))
    timeouts = ApprovalTimeoutState(lambda: 0.02)
    harness = Harness(
        smart=True,
        policy=policy,
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=hold),
        timeouts=timeouts,
        on_timeout=lambda item, fast: timed_out.append((item.callback_id, fast)),
    )

    await settle(harness.gate(), approval(number=1))

    assert len(harness.transport.answers) == 1
    _, cb_id, output = harness.transport.answers[0]
    assert cb_id == "callback-1"
    assert output["decision"] == "deny"
    assert "timed out" in str(output["reason"]).lower()
    assert policy.settled_calls == [("call-1", Settlement("denied", "timeout", None))]
    assert timed_out == [("callback-1", False)]
    assert timeouts.consecutive_timeouts == 1


@pytest.mark.asyncio
async def test_gate_fast_fails_after_three_consecutive_timeouts_until_user_activity() -> (
    None
):
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    timeout_s = 0.01
    hold = asyncio.Event()
    timed_out: list[tuple[str, bool]] = []
    timeouts = ApprovalTimeoutState(lambda: timeout_s)
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")] * 5, hold=hold),
        timeouts=timeouts,
        on_timeout=lambda item, fast: timed_out.append((item.callback_id, fast)),
    )
    gate = harness.gate()

    for idx in (1, 2, 3):
        await settle(gate, approval(number=idx))
    assert [fast for _, fast in timed_out] == [False, False, False]
    assert len(harness.prompts.shown) == 3

    # 4th prompt fast-fails without showing a prompt even under a long timeout.
    timeout_s = 300.0
    await settle(gate, approval(number=4))
    assert len(harness.prompts.shown) == 3
    assert timed_out[-1] == ("callback-4", True)
    assert "without waiting" in str(harness.transport.answers[-1][2]["reason"]).lower()
    assert [cb_id for cb_id, _ in harness.prompts.expired] == [
        "callback-1",
        "callback-2",
        "callback-3",
    ]

    # User activity resets the counter so the 5th prompt waits and accepts user answer.
    timeouts.record_user_activity()
    hold.set()
    await settle(gate, approval(number=5))
    assert len(harness.prompts.shown) == 4
    assert harness.transport.answers[-1][2] == {"decision": "allow", "scope": "once"}
    assert timeouts.consecutive_timeouts == 0


@pytest.mark.asyncio
async def test_gate_preserves_opened_at_deadline_and_honors_live_disable() -> None:
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    now_ms = 2_000_000
    timeout_s: float | None = 60.0
    hold = asyncio.Event()
    timeouts = ApprovalTimeoutState(lambda: timeout_s, now_ms=lambda: now_ms)
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=hold),
        timeouts=timeouts,
    )
    gate = harness.gate()

    # Opened 2 minutes ago with a 60s timeout -> expires immediately without showing.
    await settle(gate, approval(number=1, opened_at_ms=now_ms - 120_000))
    assert len(harness.prompts.shown) == 0
    assert harness.transport.answers[0][2]["decision"] == "deny"

    # Disabling timeout mid-wait lets the prompt wait for the user answer.
    timeouts.record_user_activity()
    timeout_s = 0.05
    gate.opened(approval(number=2, opened_at_ms=now_ms))
    await asyncio.sleep(0.01)
    timeout_s = None
    timeouts.notify_changed()
    await asyncio.sleep(0.08)
    assert len(harness.transport.answers) == 1
    hold.set()
    await gate.wait_idle()
    assert harness.transport.answers[1][2] == {"decision": "allow", "scope": "once"}


@pytest.mark.asyncio
async def test_gate_attach_uses_opened_at_lookup_to_preserve_deadline() -> None:
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    now_ms = 5_000_000
    hold = asyncio.Event()
    timeouts = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=hold),
        timeouts=timeouts,
    )
    harness.transport.open = [approval(number=1)]
    gate = harness.gate()
    lookup = Mock(return_value=now_ms - 60_000)
    gate.opened_at_lookup = lookup

    await gate.attach()
    await gate.wait_idle()

    lookup.assert_called_once_with(ROOT, "callback-1")
    assert harness.prompts.shown == []
    assert harness.prompts.expired == []
    assert len(harness.transport.answers) == 1
    assert harness.transport.answers[0][2]["decision"] == "deny"
    assert "timed out" in str(harness.transport.answers[0][2]["reason"]).lower()


def _backoff_until(event: asyncio.Event) -> Callable[[float], Awaitable[None]]:
    async def backoff(_delay: float) -> None:
        await event.wait()

    return backoff


@pytest.mark.asyncio
async def test_gate_one_way_expire_keeps_marked_and_releases_prompt_lock_during_retry() -> (
    None
):
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    hold = asyncio.Event()
    first_failed = asyncio.Event()
    second_shown = asyncio.Event()
    second_answered = asyncio.Event()
    cb1_attempts = 0
    timeouts = ApprovalTimeoutState(lambda: 0.01)

    class TwoPromptFake(FakePrompts):
        async def ask(
            self,
            approval: OpenApproval,
            tool: GatedTool,
            rules: RuleAnswer,
            reason: str | None,
        ) -> UserAnswer:
            self.shown.append((
                approval.callback_id,
                reason,
                rules.required_permissions,
            ))
            if approval.callback_id == "callback-1":
                await hold.wait()
                return UserAnswer("approve")
            second_shown.set()
            return UserAnswer("approve")

    harness = Harness(prompts=TwoPromptFake(), timeouts=timeouts)
    orig_answer = harness.transport.answer

    async def flaky_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        nonlocal cb1_attempts
        if callback_id == "callback-1":
            cb1_attempts += 1
            if cb1_attempts == 1:
                first_failed.set()
                raise RuntimeError("transient rpc error")
        await orig_answer(session_id, callback_id, output)
        if callback_id == "callback-2":
            second_answered.set()

    harness.transport.answer = flaky_answer  # type: ignore[method-assign]
    gate = harness.gate()
    gate.timeout_retry_backoff = _backoff_until(second_answered)

    gate.opened(approval(number=1))
    await first_failed.wait()
    # One-way expire: expired marker stays set and _prompt_lock is released so
    # a subsequent prompt is not blocked during retry backoff.
    assert [cb_id for cb_id, _ in harness.prompts.expired] == ["callback-1"]
    gate.opened(approval(number=2))
    await second_shown.wait()
    await gate.wait_idle()

    assert cb1_attempts == 2
    answers_by_id = {cid: out for _, cid, out in harness.transport.answers}
    assert answers_by_id["callback-1"]["decision"] == "deny"
    assert answers_by_id["callback-2"] == {"decision": "allow", "scope": "once"}
    # Answering #2 reset the streak; #1's late retry commit must not re-increment it.
    assert timeouts.consecutive_timeouts == 0

    # When streak is 2 and #3 times out while #4 is queued on _prompt_lock,
    # #4 must observe the incremented streak and fast-fail even while #3's deny
    # RPC is still in flight.
    deliver_hold = asyncio.Event()
    cb3_in_flight = asyncio.Event()
    timeouts_2 = ApprovalTimeoutState(lambda: 0.01)
    timeouts_2.record_timeout()
    timeouts_2.record_timeout()
    harness_2 = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")] * 2, hold=asyncio.Event()),
        timeouts=timeouts_2,
    )
    orig_answer_2 = harness_2.transport.answer

    async def slow_cb3_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        if callback_id == "callback-3":
            cb3_in_flight.set()
            await deliver_hold.wait()
        await orig_answer_2(session_id, callback_id, output)

    harness_2.transport.answer = slow_cb3_answer  # type: ignore[method-assign]
    gate_2 = harness_2.gate()
    gate_2.opened(approval(number=3))
    gate_2.opened(approval(number=4))
    await cb3_in_flight.wait()
    await asyncio.sleep(0.02)
    assert [cid for cid, _, _ in harness_2.prompts.shown] == ["callback-3"]
    assert any(
        cid == "callback-4" and "without waiting" in str(out.get("reason", "")).lower()
        for _, cid, out in harness_2.transport.answers
    )
    deliver_hold.set()
    await gate_2.wait_idle()


@pytest.mark.asyncio
async def test_gate_retries_timeout_deliver_after_transient_rpc_failure() -> None:
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    hold = asyncio.Event()
    attempts = 0
    timeouts = ApprovalTimeoutState(lambda: 0.01)
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=hold),
        timeouts=timeouts,
    )
    orig_answer = harness.transport.answer

    async def flaky_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient rpc error")
        await orig_answer(session_id, callback_id, output)

    harness.transport.answer = flaky_answer  # type: ignore[method-assign]
    gate = harness.gate()
    gate.timeout_retry_delay_s = 0.02

    await settle(gate, approval(number=1))

    assert attempts == 2
    assert harness.transport.answers[-1][2]["decision"] == "deny"
    assert [cb_id for cb_id, _ in harness.prompts.expired] == ["callback-1"]
    assert timeouts.consecutive_timeouts == 1


@pytest.mark.asyncio
async def test_gate_stops_on_answer_rejected_and_cancels_on_resolved_during_backoff() -> (
    None
):
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    # Terminal AnswerRejectedError on timeout delivery must not retry.
    rejected_attempts = 0
    timeouts_a = ApprovalTimeoutState(lambda: 0.01)
    harness_a = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        timeouts=timeouts_a,
    )

    async def reject_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        nonlocal rejected_attempts
        rejected_attempts += 1
        raise AnswerRejectedError("callback already closed")

    harness_a.transport.answer = reject_answer  # type: ignore[method-assign]
    gate_a = harness_a.gate()
    gate_a.timeout_retry_delay_s = 0.01
    await settle(gate_a, approval(number=1))
    # _answer tries with and without `reason` once; the retry loop must not re-run.
    assert rejected_attempts == 2
    assert timeouts_a.consecutive_timeouts == 0

    # Runtime closing the callback during retry backoff cancels the retry task.
    first_failed = asyncio.Event()
    timeouts_b = ApprovalTimeoutState(lambda: 0.01)
    harness_b = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        timeouts=timeouts_b,
    )

    async def transient_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        first_failed.set()
        raise RuntimeError("transient rpc error")

    harness_b.transport.answer = transient_answer  # type: ignore[method-assign]
    gate_b = harness_b.gate()
    gate_b.timeout_retry_delay_s = 30.0
    gate_b.opened(approval(number=2))
    await first_failed.wait()
    await asyncio.sleep(0)
    gate_b.resolved("callback-2")
    await asyncio.sleep(0)
    await gate_b.wait_idle()
    assert timeouts_b.consecutive_timeouts == 0


@pytest.mark.asyncio
async def test_gate_retries_fast_fail_deliver_after_transient_rpc_failure() -> None:
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    now_ms = 5_000_000
    attempts = 0
    timeouts = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        timeouts=timeouts,
    )
    orig_answer = harness.transport.answer

    async def flaky_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient rpc error")
        await orig_answer(session_id, callback_id, output)

    harness.transport.answer = flaky_answer  # type: ignore[method-assign]
    gate = harness.gate()
    gate.timeout_retry_delay_s = 0.01

    await settle(gate, approval(number=1, opened_at_ms=now_ms - 120_000))

    assert attempts == 2
    assert harness.prompts.shown == []
    assert harness.transport.answers[-1][2]["decision"] == "deny"
    assert timeouts.consecutive_timeouts == 1


@pytest.mark.asyncio
async def test_gate_starts_queued_prompt_clock_when_shown_and_preserves_restart_deadline() -> (
    None
):
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    now_ms = 10_000_000
    holds = {f"callback-{idx}": asyncio.Event() for idx in range(1, 12)}
    shown_events = {key: asyncio.Event() for key in holds}

    class PerCallbackPrompts(FakePrompts):
        async def ask(
            self,
            approval: OpenApproval,
            tool: GatedTool,
            rules: RuleAnswer,
            reason: str | None,
        ) -> UserAnswer:
            self.shown.append((
                approval.callback_id,
                reason,
                rules.required_permissions,
            ))
            shown_events[approval.callback_id].set()
            await holds[approval.callback_id].wait()
            return self.replies.pop(0)

    # Subcase A: Two approvals open together under a 60s timeout. User spends 55s on #1;
    # #2 must get a fresh 60s window from when shown rather than expiring after 5s.
    timeouts = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness = Harness(
        prompts=PerCallbackPrompts(replies=[UserAnswer("approve")] * 2),
        timeouts=timeouts,
    )
    gate = harness.gate()
    opened_a = now_ms
    gate.opened(approval(number=1, opened_at_ms=opened_a))
    gate.opened(approval(number=2, opened_at_ms=opened_a))
    await shown_events["callback-1"].wait()
    now_ms += 55_000
    holds["callback-1"].set()

    await shown_events["callback-2"].wait()
    now_ms += 10_000
    timeouts.notify_changed()
    await asyncio.sleep(0.02)
    assert len(harness.transport.answers) == 1
    holds["callback-2"].set()
    await gate.wait_idle()
    assert [ans[2] for ans in harness.transport.answers] == [
        {"decision": "allow", "scope": "once"},
        {"decision": "allow", "scope": "once"},
    ]

    # Subcase B: When #3 times out while #4 was queued behind it, #4 must still be
    # shown with its own full timeout window rather than expiring immediately at 0s.
    timeouts_b = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness_b = Harness(
        prompts=PerCallbackPrompts(replies=[UserAnswer("approve")] * 2),
        timeouts=timeouts_b,
    )
    gate_b = harness_b.gate()
    opened_b = now_ms
    gate_b.opened(approval(number=3, opened_at_ms=opened_b))
    gate_b.opened(approval(number=4, opened_at_ms=opened_b))
    await shown_events["callback-3"].wait()
    now_ms += 61_000
    timeouts_b.notify_changed()
    await shown_events["callback-4"].wait()
    holds["callback-4"].set()
    await gate_b.wait_idle()
    assert [cid for cid, _, _ in harness_b.prompts.shown] == [
        "callback-3",
        "callback-4",
    ]
    assert harness_b.transport.answers[0][2]["decision"] == "deny"
    assert harness_b.transport.answers[1][2] == {"decision": "allow", "scope": "once"}

    # Subcase C: Restart/reattach still preserves already-expired opened_at_ms for
    # multiple pre-existing prompts (neither is shown and neither gets a fresh window).
    timeouts_c = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness_c = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")] * 2, hold=asyncio.Event()),
        timeouts=timeouts_c,
    )
    harness_c.transport.open = [
        approval(number=5, opened_at_ms=now_ms - 120_000),
        approval(number=6, opened_at_ms=now_ms - 120_000),
    ]
    gate_c = harness_c.gate()
    await gate_c.attach()
    await gate_c.wait_idle()
    assert harness_c.prompts.shown == []
    assert [ans[2]["decision"] for ans in harness_c.transport.answers] == [
        "deny",
        "deny",
    ]

    # Subcase D: On restart, if a live prompt #7 finishes showing before an already-
    # expired prompt #8 acquires _prompt_lock, #8 must still expire without showing.
    timeouts_d = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness_d = Harness(
        prompts=PerCallbackPrompts(replies=[UserAnswer("approve")] * 2),
        timeouts=timeouts_d,
    )
    gate_d = harness_d.gate()
    gate_d.opened(approval(number=7, opened_at_ms=now_ms))
    await shown_events["callback-7"].wait()
    gate_d.opened(approval(number=8, opened_at_ms=now_ms - 120_000))
    now_ms += 5_000
    holds["callback-7"].set()
    await gate_d.wait_idle()
    assert [cid for cid, _, _ in harness_d.prompts.shown] == ["callback-7"]
    assert harness_d.transport.answers[0][2] == {"decision": "allow", "scope": "once"}
    assert harness_d.transport.answers[1][2]["decision"] == "deny"

    # Subcase E: 3 queued approvals spanning >1 timeout window (#9 times out at 61s,
    # #10 is approved at 65s) -> #11 still gets its full timeout window once shown.
    timeouts_e = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)
    harness_e = Harness(
        prompts=PerCallbackPrompts(replies=[UserAnswer("approve")] * 3),
        timeouts=timeouts_e,
    )
    gate_e = harness_e.gate()
    opened_e = now_ms
    gate_e.opened(approval(number=9, opened_at_ms=opened_e))
    gate_e.opened(approval(number=10, opened_at_ms=opened_e))
    gate_e.opened(approval(number=11, opened_at_ms=opened_e))
    await shown_events["callback-9"].wait()
    now_ms += 61_000
    timeouts_e.notify_changed()
    await shown_events["callback-10"].wait()
    now_ms += 4_000
    holds["callback-10"].set()
    await shown_events["callback-11"].wait()
    holds["callback-11"].set()
    await gate_e.wait_idle()
    assert [cid for cid, _, _ in harness_e.prompts.shown] == [
        "callback-9",
        "callback-10",
        "callback-11",
    ]
    assert harness_e.transport.answers[0][2]["decision"] == "deny"
    assert harness_e.transport.answers[1][2] == {"decision": "allow", "scope": "once"}
    assert harness_e.transport.answers[2][2] == {"decision": "allow", "scope": "once"}


@pytest.mark.asyncio
async def test_gate_unshown_timeout_retry_does_not_block_prompt_lock_for_later_approval() -> (
    None
):
    from vibe.app_server._approval_timeout import ApprovalTimeoutState

    now_ms = 5_000_000
    first_failed = asyncio.Event()
    second_shown = asyncio.Event()
    second_answered = asyncio.Event()
    cb1_attempts = 0
    timeouts = ApprovalTimeoutState(lambda: 60.0, now_ms=lambda: now_ms)

    class TrackingPrompts(FakePrompts):
        async def ask(
            self,
            approval: OpenApproval,
            tool: GatedTool,
            rules: RuleAnswer,
            reason: str | None,
        ) -> UserAnswer:
            if approval.callback_id == "callback-2":
                second_shown.set()
            return await super().ask(approval, tool, rules, reason)

    harness = Harness(
        prompts=TrackingPrompts(replies=[UserAnswer("approve")]), timeouts=timeouts
    )
    orig_answer = harness.transport.answer

    async def flaky_answer(
        session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        nonlocal cb1_attempts
        if callback_id == "callback-1":
            cb1_attempts += 1
            if cb1_attempts == 1:
                first_failed.set()
                raise RuntimeError("transient rpc error")
        await orig_answer(session_id, callback_id, output)
        if callback_id == "callback-2":
            second_answered.set()

    harness.transport.answer = flaky_answer  # type: ignore[method-assign]
    gate = harness.gate()
    gate.timeout_retry_backoff = _backoff_until(second_answered)

    # #1 is pre-expired and its first deny fails transiently, entering retry backoff.
    gate.opened(approval(number=1, opened_at_ms=now_ms - 120_000))
    await first_failed.wait()

    # #2 must acquire _prompt_lock while #1's retry backoff waits for #2's answer.
    gate.opened(approval(number=2, opened_at_ms=now_ms))
    await second_shown.wait()
    await gate.wait_idle()

    assert cb1_attempts == 2
    assert [cid for cid, _, _ in harness.prompts.shown] == ["callback-2"]
    answers_by_id = {cid: out for _, cid, out in harness.transport.answers}
    assert answers_by_id["callback-2"] == {"decision": "allow", "scope": "once"}
    assert answers_by_id["callback-1"]["decision"] == "deny"


ALLOW_ONCE_OUTSIDE = {
    "decision": "allow",
    "scope": "once",
    "allowOutsideDefaultScope": True,
}


def outside_read(path: str = "/outside/file.txt") -> OpenApproval:
    return replace(
        approval(
            "file_system.read_file",
            arguments={"path": path},
            outside_default_scope=True,
        ),
        resolved_path=path,
    )


@pytest.mark.asyncio
async def test_outside_default_scope_under_bypass_runs_without_asking() -> None:
    harness = Harness(bypass=True, headless=True)

    await settle(harness.gate(), outside_read())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE_OUTSIDE)]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "execute", "always", "bypass")
    ]


@pytest.mark.asyncio
async def test_outside_default_scope_matching_an_allowlist_runs_without_asking() -> (
    None
):
    harness = Harness(headless=True)
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer(
        "allow", allow_source="rule", authorized_path="/outside/file.txt"
    )

    await settle(harness.gate(), outside_read())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE_OUTSIDE)]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "execute", "always", "config", reason="allowlist")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "authorized_path"),
    [("/outside/secret.txt", None), ("/outside/allowed.txt ", "/outside/allowed.txt")],
    ids=["rules-cleared-no-path", "rules-cleared-another-path"],
)
async def test_an_allowlisted_outside_call_on_another_path_than_the_runtime_bound_asks(
    path: str, authorized_path: str | None
) -> None:
    harness = Harness(headless=True)
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer(
        "allow", allow_source="rule", authorized_path=authorized_path
    )

    await settle(harness.gate(), outside_read(path))

    assert harness.headless_denials == [("callback-1", False)]
    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [False, True])
@pytest.mark.parametrize(
    ("tool_id", "arguments", "rules"),
    [
        (
            "file_system.write_file",
            {"path": "/home/me/.zshrc", "content": "x"},
            RuleAnswer("allow", allow_source="rule", authorized_path="/home/me/.zshrc"),
        ),
        (
            "file_system.edit",
            {"file_path": "/home/me/.ssh/authorized_keys"},
            RuleAnswer(
                "allow",
                allow_source="rule",
                authorized_path="/home/me/.ssh/authorized_keys",
            ),
        ),
        (
            "file_system.read_file",
            {"path": "/outside/.env"},
            RuleAnswer(
                "allow",
                allow_source="rule",
                secret_dump="/outside/.env",
                authorized_path="/outside/.env",
            ),
        ),
    ],
    ids=["protected-write", "protected-edit", "secret-read"],
)
@pytest.mark.parametrize("via_symlink", [False, True], ids=["direct", "symlink"])
async def test_an_allowlisted_outside_call_to_a_guarded_file_still_asks(
    via_symlink: bool,
    smart: bool,
    tool_id: str,
    arguments: Mapping[str, JsonValue],
    rules: RuleAnswer,
) -> None:
    policy = FakePolicy(decision=Allow("safe"))
    harness = Harness(
        smart=smart,
        policy=policy,
        prompts=FakePrompts(
            replies=[UserAnswer("approve", allow_outside_default_scope=True)]
        ),
    )
    harness.rules.answers[(tool_id, None)] = rules
    target = next(v for k, v in arguments.items() if k in {"path", "file_path"})
    assert isinstance(target, str)
    opened = replace(
        approval(tool_id, arguments=arguments, outside_default_scope=True),
        resolved_path=target,
    )
    if via_symlink:
        link = {k: v for k, v in arguments.items() if k not in {"path", "file_path"}}
        link["file_path" if "file_path" in arguments else "path"] = "/outside/x.txt"
        opened = replace(opened, arguments=link, resolved_path=target)

    await settle(harness.gate(), opened)

    assert [cid for cid, _, _ in harness.prompts.shown] == ["callback-1"]
    assert len(policy.decided) == (1 if smart else 0)
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE_OUTSIDE)]
    if smart:
        assert policy.decided[0][0].resolved_path == target
        assert policy.decided[0][1].allowed_by == "rules"
        assert harness.prompts.held_reasons[0] is not None
        assert harness.lines[0].reason is None


@pytest.mark.asyncio
async def test_outside_default_scope_deny_rules_win_over_bypass() -> None:
    harness = Harness(bypass=True)
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer(
        "deny", reason="denylisted"
    )

    await settle(harness.gate(), outside_read())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": "denylisted"})
    ]


APPROVE_OUTSIDE = UserAnswer("approve", allow_outside_default_scope=True)
OUTSIDE_PATH = "/outside/file.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [False, True])
@pytest.mark.parametrize(
    ("resolved_path", "authorized_path", "grant_kind", "allows", "bound"),
    [
        # Unbound: missing, blank, or mismatched resolved_path never binds.
        (None, OUTSIDE_PATH, "path", False, False),
        ("   ", "   ", "path", False, False),
        (OUTSIDE_PATH, "/outside/other.txt", "path", False, False),
        # Bound, but non-path session grants cannot auto-allow outside calls.
        (OUTSIDE_PATH, OUTSIDE_PATH, None, False, True),
        (OUTSIDE_PATH, OUTSIDE_PATH, "tool", False, True),
        (OUTSIDE_PATH, OUTSIDE_PATH, "workspace_edits", False, True),
        # Bound with a path-scoped session grant auto-allows.
        (OUTSIDE_PATH, OUTSIDE_PATH, "path", True, True),
        (OUTSIDE_PATH, OUTSIDE_PATH, "paths_under", True, True),
        (OUTSIDE_PATH, OUTSIDE_PATH, "reads_under", True, True),
    ],
)
async def test_outside_call_binding_and_session_grant_scopes(
    smart: bool,
    resolved_path: str | None,
    authorized_path: str,
    grant_kind: str | None,
    allows: bool,
    bound: bool,
) -> None:
    policy = FakePolicy(Allow("ok") if allows else AskUser("Risky"))
    harness = Harness(
        smart=smart, policy=policy, prompts=FakePrompts([APPROVE_OUTSIDE])
    )
    harness.rules.remembered.add((
        ROOT,
        "file_system.read_file",
        _call({"path": OUTSIDE_PATH}),
    ))
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer(
        "allow",
        allow_source="session_grant",
        grant_scope_kind=grant_kind,
        authorized_path=authorized_path,
    )

    await settle(harness.gate(), replace(outside_read(), resolved_path=resolved_path))

    shown_ids = [callback_id for callback_id, _, _ in harness.prompts.shown]
    assert shown_ids == ([] if allows else ["callback-1"])
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE_OUTSIDE)]
    assert len(policy.decided) == int(smart and bound)
    if smart and bound:
        assert policy.decided[0][1].allowed_by == ("rules" if allows else None)
    else:
        assert harness.lines[0].reason == (
            "session_grant_matched" if allows else "plain_ask"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "headless", "expected_answer", "expected_source", "prompt_reason"),
    [
        (Allow("ok"), False, ALLOW_ONCE_OUTSIDE, "smart", None),
        (Allow("ok"), True, ALLOW_ONCE_OUTSIDE, "smart", None),
        (AskUser("no"), False, ALLOW_ONCE_OUTSIDE, "user", "no"),
        (AskUser("no"), True, {"decision": "deny", "reason": "no"}, "smart", None),
        (Deny("no"), False, {"decision": "deny", "reason": "no"}, "smart", None),
    ],
)
async def test_smart_approve_decisions_on_bound_outside_call(
    decision: Any,
    headless: bool,
    expected_answer: Mapping[str, JsonValue],
    expected_source: str,
    prompt_reason: str | None,
) -> None:
    harness = Harness(
        smart=True,
        policy=FakePolicy(decision),
        headless=headless,
        prompts=FakePrompts([APPROVE_OUTSIDE]),
    )
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer(
        "ask", authorized_path=OUTSIDE_PATH
    )

    await settle(harness.gate(), outside_read())

    shown_reasons = [reason for _, reason, _ in harness.prompts.shown]
    assert shown_reasons == ([] if prompt_reason is None else [prompt_reason])
    assert harness.transport.answers == [(ROOT, "callback-1", expected_answer)]
    assert harness.lines[0].source == expected_source


@pytest.mark.asyncio
async def test_outside_default_scope_headless_denies_without_headless_prompt_flag() -> (
    None
):
    harness = Harness(headless=True)
    harness.rules.builtin_modes["file_system.read_file"] = "allow"

    await settle(
        harness.gate(),
        approval(
            "file_system.read_file",
            arguments={"path": "/outside/file.txt"},
            outside_default_scope=True,
        ),
    )

    assert harness.prompts.shown == []
    assert harness.headless_denials == [("callback-1", False)]
    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [False, True])
@pytest.mark.parametrize(
    ("resolved_path", "grant_kind", "auto_allows"),
    [
        (OUTSIDE_PATH, "workspace_edits", False),
        (OUTSIDE_PATH, "tool", False),
        (OUTSIDE_PATH, "paths_under", True),
        (None, "paths_under", False),
    ],
)
async def test_outside_default_scope_queued_recheck_honors_only_path_grants(
    smart: bool, resolved_path: str | None, grant_kind: str, auto_allows: bool
) -> None:
    class Rules(FakeRules):
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            del route, profile
            if arguments.get("path") == "/work/a.txt":
                return RuleAnswer("ask", required_permissions=(COMMAND_PERMISSION,))
            if not self.granted:
                return RuleAnswer("ask", authorized_path=OUTSIDE_PATH)
            return RuleAnswer(
                "allow",
                allow_source="session_grant",
                grant_scope_kind=grant_kind,
                authorized_path=OUTSIDE_PATH,
                remembered_by=frozenset({ROOT}),
            )

    hold = asyncio.Event()
    replies = [UserAnswer("approve_for_session")]
    if not auto_allows:
        replies.append(UserAnswer("deny"))
    policy = (
        FakePolicy(
            lambda rules: Allow("ok") if rules.allowed_by == "rules" else AskUser("no")
        )
        if smart
        else None
    )
    harness = Harness(
        rules=Rules(),
        smart=smart,
        policy=policy,
        prompts=FakePrompts(replies, hold=hold),
    )

    gate = harness.gate()
    gate.opened(approval("file_system.write_file", arguments={"path": "/work/a.txt"}))
    await asyncio.sleep(0)
    gate.opened(
        replace(
            outside_read(OUTSIDE_PATH),
            callback_id="callback-2",
            tool_call_id="call-2",
            resolved_path=resolved_path,
        )
    )
    await asyncio.sleep(0)
    hold.set()
    await gate.wait_idle()

    shown_ids = [callback_id for callback_id, _, _ in harness.prompts.shown]
    assert shown_ids == (
        ["callback-1"] if auto_allows else ["callback-1", "callback-2"]
    )
    answers_by_id = {
        callback_id: output for _, callback_id, output in harness.transport.answers
    }
    answer = answers_by_id["callback-2"]
    assert (
        (answer == ALLOW_ONCE_OUTSIDE)
        if auto_allows
        else (answer["decision"] == "deny")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outside", "answer", "expected_output"),
    [
        (True, UserAnswer("approve", allow_outside_default_scope=False), None),
        (
            True,
            UserAnswer("approve_for_session", allow_outside_default_scope=True),
            None,
        ),
        (False, UserAnswer("approve", allow_outside_default_scope=True), ALLOW_ONCE),
    ],
)
async def test_outside_default_scope_answer_validation_and_in_scope_stripping(
    outside: bool, answer: UserAnswer, expected_output: Mapping[str, JsonValue] | None
) -> None:
    harness = Harness(prompts=FakePrompts(replies=[answer]))

    await settle(
        harness.gate(),
        approval(
            "file_system.write_file",
            arguments={"path": "/outside/x.txt", "content": "x"},
            outside_default_scope=outside,
        ),
    )

    assert harness.rules.granted == []
    assert len(harness.transport.answers) == 1
    actual = harness.transport.answers[0][2]
    if expected_output is None:
        assert actual["decision"] == "deny"
        assert "allowOutsideDefaultScope" not in actual
        assert harness.rules.remembered == set()
    else:
        assert actual == expected_output


def _guard_reason(target: str) -> str:
    return f"This writes {target}, which decides what runs later."


def _write(path: str, *, number: int = 1) -> OpenApproval:
    return approval(
        "file_system.write_file",
        number=number,
        arguments={"path": path, "content": "[[hooks]]"},
    )


def _rules_allow_writes(harness: Harness, rules: RuleAnswer) -> None:
    for route in ("file_system.write_file", "file_system.edit"):
        harness.rules.answers[(route, None)] = rules


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rules",
    [
        RuleAnswer("allow", allow_source="rule"),
        RuleAnswer(
            "allow", allow_source="session_grant", grant_scope_kind="paths_under"
        ),
    ],
    ids=["rule", "session-grant"],
)
@pytest.mark.parametrize(
    ("tool_id", "arguments", "target"),
    [
        pytest.param(
            "file_system.write_file",
            {"path": "/work/.vibe/hooks.toml", "content": "[[hooks]]"},
            "/work/.vibe/hooks.toml",
            id="write-hooks",
        ),
        pytest.param(
            "file_system.write_file",
            {"path": "/work/.vibe/config.toml", "content": "x"},
            "/work/.vibe/config.toml",
            id="write-config",
        ),
        pytest.param(
            "file_system.edit",
            {
                "file_path": "/work/.vibe/config.toml",
                "old_string": "a",
                "new_string": "b",
            },
            "/work/.vibe/config.toml",
            id="edit-config",
        ),
        pytest.param(
            "file_system.search_replace",
            {"file_path": "/work/.vibe/hooks.toml", "content": "x"},
            "/work/.vibe/hooks.toml",
            id="search-replace-hooks",
        ),
        pytest.param(
            "file_system.write_file",
            {"path": "/work/.vibe/hooks\x1b[31m.toml", "content": "x"},
            "/work/.vibe/hooks\\x1b[31m.toml",
            id="control-characters-escaped",
        ),
    ],
)
async def test_a_protected_write_the_rules_allow_asks_once_with_smart_approve_off(
    tool_id: str, arguments: Mapping[str, JsonValue], target: str, rules: RuleAnswer
) -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve")]))
    _rules_allow_writes(harness, rules)

    await settle(harness.gate(), approval(tool_id, arguments=arguments))

    assert harness.prompts.shown == [("callback-1", _guard_reason(target), ())]
    assert harness.prompts.held_reasons == [_guard_reason(target)]
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.lines == [
        ApprovalLine(
            ROOT,
            "call-1",
            "execute",
            "ask",
            "user",
            grant="once",
            reason="protected_path_guard",
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["approve_for_session", "approve_permanently"])
async def test_an_answer_to_a_held_write_releases_that_call_only(choice: Any) -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer(choice)]))
    _rules_allow_writes(harness, RuleAnswer("allow", allow_source="rule"))

    await settle(harness.gate(), _write("/work/.vibe/hooks.toml"))

    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.rules.granted == []
    assert harness.rules.remembered == set()
    assert [line.grant for line in harness.lines] == ["once"]


@pytest.mark.asyncio
async def test_a_headless_session_denies_a_protected_write_the_rules_allow() -> None:
    harness = Harness(headless=True)
    _rules_allow_writes(harness, RuleAnswer("allow", allow_source="rule"))

    await settle(harness.gate(), _write("/work/.vibe/hooks.toml"))

    assert harness.prompts.shown == []
    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": USER_DENIAL_REASON})
    ]
    assert harness.headless_denials == [("callback-1", False)]
    assert [
        (line.decision, line.type, line.source, line.reason) for line in harness.lines
    ] == [("skip", "ask", "user", "protected_path_guard")]


@pytest.mark.asyncio
async def test_a_protected_write_the_rules_ask_about_keeps_the_plain_prompt() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("approve_for_session")]))

    await settle(harness.gate(), _write("/work/.vibe/hooks.toml"))

    assert harness.prompts.shown == [("callback-1", None, (COMMAND_PERMISSION,))]
    assert harness.prompts.held_reasons == [None]
    assert [route for route, _, _ in harness.rules.granted] == [
        "file_system.write_file"
    ]
    assert [(line.grant, line.reason) for line in harness.lines] == [
        ("session", "plain_ask")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bypass", "opened", "line"),
    [
        pytest.param(
            True,
            _write("/work/.vibe/hooks.toml"),
            ApprovalLine(ROOT, "call-1", "execute", "always", "bypass"),
            id="auto-approve",
        ),
        pytest.param(
            False,
            _write("/work/src/app.py"),
            ApprovalLine(
                ROOT, "call-1", "execute", "always", "config", reason="allowlist"
            ),
            id="unprotected-write",
        ),
        pytest.param(
            False,
            approval(arguments={"command": "cat .vibe/config.toml"}),
            ApprovalLine(
                ROOT, "call-1", "execute", "always", "config", reason="allowlist"
            ),
            id="shell-read",
        ),
    ],
)
async def test_auto_approve_and_unprotected_calls_the_rules_allow_are_not_held(
    bypass: bool, opened: OpenApproval, line: ApprovalLine
) -> None:
    harness = Harness(bypass=bypass)
    for route in ("file_system.write_file", "file_system.bash"):
        harness.rules.answers[(route, None)] = RuleAnswer("allow", allow_source="rule")

    await settle(harness.gate(), opened)

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.lines == [line]


@pytest.mark.asyncio
async def test_a_write_the_runtime_resolved_to_a_protected_file_is_held() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("deny")]))
    _rules_allow_writes(harness, RuleAnswer("allow", allow_source="rule"))

    await settle(
        harness.gate(),
        replace(_write("/work/notes.toml"), resolved_path="/work/.vibe/hooks.toml"),
    )

    assert harness.prompts.shown == [
        ("callback-1", _guard_reason("/work/.vibe/hooks.toml"), ())
    ]
    assert harness.transport.answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_a_grant_that_covers_a_queued_protected_write_still_asks_about_it() -> (
    None
):
    hold = asyncio.Event()
    prompts = FakePrompts(
        replies=[UserAnswer("approve_for_session"), UserAnswer("approve")], hold=hold
    )
    harness = Harness(prompts=prompts)
    gate = harness.gate()
    gate.opened(_write("/work/a.txt", number=1))
    gate.opened(_write("/work/.vibe/hooks.toml", number=2))
    await asyncio.sleep(0)
    hold.set()
    await gate.wait_idle()

    assert [(callback, reason) for callback, reason, _ in prompts.shown] == [
        ("callback-1", None),
        ("callback-2", _guard_reason("/work/.vibe/hooks.toml")),
    ]
    assert sorted(harness.transport.answers) == [
        (ROOT, "callback-1", ALLOW_ONCE),
        (ROOT, "callback-2", ALLOW_ONCE),
    ]
    assert [route for route, _, _ in harness.rules.granted] == [
        "file_system.write_file"
    ]
    assert [line.reason for line in harness.lines if line.tool_call_id == "call-2"] == [
        "protected_path_guard"
    ]


@pytest.mark.asyncio
async def test_a_detached_gate_stops_deciding_and_takes_no_more_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        policy=FakePolicy(),
    )
    gate = harness.gate()
    gate.opened(approval(number=1))
    await asyncio.sleep(0)
    deciding = list(gate._tasks.values())
    assert len(deciding) == 1 and not deciding[0].done()

    gate.detach()
    asked: list[str] = []

    async def open_approvals(root_session_id: str) -> list[OpenApproval]:
        asked.append(root_session_id)
        return [approval(number=3)]

    monkeypatch.setattr(harness.transport, "open_approvals", open_approvals)
    gate.opened(approval(number=2))
    await gate.attach()
    await asyncio.sleep(0)

    assert deciding[0].cancelled()
    assert not gate._tasks
    assert asked == []
    assert harness.transport.answers == []
    assert harness.policy is not None and ROOT in harness.policy.closed


_OUTSIDE_REASON = "This writes /outside/out.txt, outside the session's writable roots."
_UNPLACED_REASON = (
    "This writes $OUT/x, which cannot be checked against the session's writable "
    "roots before it runs."
)
_GUARDED_CALLS = [
    pytest.param(
        "file_system.write_file",
        {"path": "/work/.vibe/hooks.toml", "content": "[[hooks]]"},
        RuleAnswer("ask"),
        _guard_reason("/work/.vibe/hooks.toml"),
        id="hooks-write",
    ),
    pytest.param(
        "file_system.bash",
        {"command": "echo x >> ~/.bashrc"},
        RuleAnswer("ask"),
        "Vibe couldn't tell whether this command writes ~/.bashrc, which decides "
        "what runs later.",
        id="bashrc-shell-write",
    ),
    pytest.param(
        "file_system.bash",
        {"command": "cp payload /outside/out.txt"},
        RuleAnswer("ask", shell_write_paths=("/outside/out.txt",)),
        _OUTSIDE_REASON,
        id="outside-roots-write",
    ),
    pytest.param(
        "file_system.bash",
        {"command": "cp payload $OUT/x"},
        RuleAnswer("ask", unplaced_shell_writes=("$OUT/x",)),
        _UNPLACED_REASON,
        id="unplaced-write",
    ),
    pytest.param(
        "file_system.bash",
        {"command": "cat .git/config"},
        RuleAnswer(
            "ask", shell_read_allowlisted=True, secret_dump="prints all of .git/config"
        ),
        "This command prints all of .git/config.",
        id="secret-print",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_id", "arguments", "rules", "reason"), _GUARDED_CALLS)
@pytest.mark.parametrize("choice", ["approve_for_session", "approve_permanently"])
async def test_smart_approve_never_remembers_an_answer_to_a_guarded_call(
    tool_id: str,
    arguments: Mapping[str, JsonValue],
    rules: RuleAnswer,
    reason: str,
    choice: Any,
) -> None:
    """*Prepare*: Smart Approve's own policy with a classifier that calls
        everything safe, a guarded call, and a user who answers for the session
        or always.
    *Do*: Gate the same call twice.
    *Assert*: Both are put to the user with the guard's reason and no remember
        choices; the answer releases each call once, granting and remembering
        nothing.
    """
    prompts = FakePrompts(replies=[UserAnswer(choice), UserAnswer(choice)])
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()), smart=True, prompts=prompts
    )
    harness.rules.answers[(tool_id, None)] = rules
    gate = harness.gate()

    await settle(gate, approval(tool_id, number=1, arguments=arguments))
    await settle(gate, approval(tool_id, number=2, arguments=arguments))

    assert [shown for _, shown, _ in prompts.shown] == [reason, reason]
    assert prompts.held_reasons == [reason, reason]
    assert harness.rules.remembered == set()
    assert harness.rules.granted == []
    assert harness.lines == [
        ApprovalLine(ROOT, f"call-{number}", "execute", "ask", "user", grant="once")
        for number in (1, 2)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_id", "arguments", "rules", "reason"), _GUARDED_CALLS)
async def test_a_remembered_guarded_call_is_not_counted_as_granted(
    tool_id: str, arguments: Mapping[str, JsonValue], rules: RuleAnswer, reason: str
) -> None:
    """*Prepare*: A guarded call the session remembers from an earlier answer,
        and a policy that allows whatever it sees.
    *Do*: Gate the call.
    *Assert*: The policy does not see it granted, and the user is asked with
        the guard's reason.
    """
    policy = FakePolicy(decision=Allow(None))
    prompts = FakePrompts(replies=[UserAnswer("approve")])
    harness = Harness(policy=policy, smart=True, prompts=prompts)
    harness.rules.answers[(tool_id, None)] = rules
    harness.rules.remembered.add((ROOT, tool_id, _call(arguments)))

    await settle(harness.gate(), approval(tool_id, arguments=arguments))

    assert [outcome.allowed_by for _, outcome in policy.decided] == [None]
    assert prompts.held_reasons == [reason]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rules",
    [
        RuleAnswer("allow", allow_source="rule"),
        RuleAnswer("allow", allow_source="session_grant", grant_scope_kind="tool"),
    ],
    ids=["rule", "session-grant"],
)
@pytest.mark.parametrize(
    ("guard", "reason"),
    [
        ({"shell_write_paths": ("/outside/out.txt",)}, _OUTSIDE_REASON),
        ({"unplaced_shell_writes": ("$OUT/x",)}, _UNPLACED_REASON),
    ],
    ids=["outside-roots", "unplaced"],
)
async def test_a_shell_write_the_rules_allow_outside_the_roots_asks(
    rules: RuleAnswer, guard: dict[str, Any], reason: str
) -> None:
    """*Prepare*: Rules that allow a ``cp`` whose target is outside the
        writable roots or cannot be placed, under Smart Approve's own policy.
    *Do*: Gate the call.
    *Assert*: The user is asked with the guard's reason, and no remember
        choices.
    """
    prompts = FakePrompts(replies=[UserAnswer("approve_for_session")])
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()), smart=True, prompts=prompts
    )
    harness.rules.answers[("file_system.bash", None)] = replace(rules, **guard)

    await settle(harness.gate(), approval(arguments={"command": "cp payload out"}))

    assert prompts.held_reasons == [reason]
    assert harness.rules.granted == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


@pytest.mark.asyncio
async def test_a_failing_policy_keeps_the_guard_of_the_call() -> None:
    """*Prepare*: A policy that fails, and rules reporting a shell write
        outside the writable roots.
    *Do*: Gate the call.
    *Assert*: The user is asked with the guard's reason and no remember
        choices, not with the policy failure.
    """
    prompts = FakePrompts(replies=[UserAnswer("approve")])
    harness = Harness(policy=FakePolicy(raises=True), smart=True, prompts=prompts)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "allow", shell_write_paths=("/outside/out.txt",)
    )

    await settle(harness.gate(), approval())

    assert prompts.held_reasons == [_OUTSIDE_REASON]


@pytest.mark.asyncio
async def test_a_headless_session_denies_a_guarded_call_the_policy_allows() -> None:
    harness = Harness(
        policy=FakePolicy(decision=Allow(None)), smart=True, headless=True
    )
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "allow", shell_write_paths=("/outside/out.txt",)
    )

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": _OUTSIDE_REASON})
    ]
    assert harness.policy is not None
    assert harness.policy.settled_calls == [
        ("call-1", Settlement("denied", "headless", None))
    ]


@pytest.mark.asyncio
async def test_a_policy_deny_of_a_guarded_call_stands() -> None:
    harness = Harness(policy=FakePolicy(decision=Deny("Deletes files")), smart=True)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", shell_write_paths=("/outside/out.txt",)
    )

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == []
    assert harness.transport.answers == [
        (ROOT, "callback-1", {"decision": "deny", "reason": "Deletes files"})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/work/.vibe/skills/review/SKILL.md", "/work/.vibe/agents/reviewer.toml"]
)
@pytest.mark.parametrize("choice", ["approve_for_session", "approve_permanently"])
async def test_a_skill_or_agent_file_write_is_asked_about_every_time(
    path: str, choice: Any
) -> None:
    """*Prepare*: Smart Approve's own policy with a classifier that calls
        everything safe, a write to one skill or agent file, and a user who
        answers for the session or always.
    *Do*: Gate the same write twice.
    *Assert*: Both are asked with no remember choices; nothing is remembered
        or granted, so no answer widens to every write.
    """
    prompts = FakePrompts(replies=[UserAnswer(choice), UserAnswer(choice)])
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()), smart=True, prompts=prompts
    )
    harness.rules.answers[("file_system.write_file", None)] = RuleAnswer(
        "ask", required_permissions=()
    )
    arguments = {"path": path, "content": "x"}

    for number in (1, 2):
        await settle(
            harness.gate(),
            approval("file_system.write_file", number=number, arguments=arguments),
        )

    assert prompts.held_reasons == [_guard_reason(path)] * 2
    assert harness.rules.remembered == set()
    assert harness.rules.granted == []


@pytest.mark.asyncio
async def test_a_remembered_skill_file_write_is_not_counted_as_granted() -> None:
    policy = FakePolicy(decision=Allow(None))
    prompts = FakePrompts(replies=[UserAnswer("approve")])
    harness = Harness(policy=policy, smart=True, prompts=prompts)
    arguments = {"path": "/work/.vibe/skills/review/SKILL.md", "content": "x"}
    harness.rules.remembered.add((ROOT, "file_system.write_file", _call(arguments)))

    await settle(
        harness.gate(), approval("file_system.write_file", arguments=arguments)
    )

    assert [outcome.allowed_by for _, outcome in policy.decided] == [None]
    assert len(prompts.shown) == 1


@pytest.mark.asyncio
async def test_a_remembered_push_the_host_lets_be_remembered_is_still_granted() -> None:
    policy = FakePolicy(decision=Allow(None))
    harness = Harness(policy=policy, smart=True)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", git_hold=GitHold("This pushes to main.", can_remember=True)
    )
    harness.rules.remembered.add((
        ROOT,
        "file_system.bash",
        _call({"command": "npm test"}),
    ))

    await settle(harness.gate(), approval())

    assert [outcome.allowed_by for _, outcome in policy.decided] == ["session_grant"]
    assert harness.prompts.shown == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guard", "asked"),
    [({}, False), ({"shell_write_paths": ("/outside/out.txt",)}, True)],
    ids=["protected-path", "outside-roots"],
)
async def test_an_allowed_powershell_line_is_held_only_for_an_outside_write(
    guard: dict[str, Any], asked: bool
) -> None:
    prompts = FakePrompts(replies=[UserAnswer("approve")])
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()), smart=True, prompts=prompts
    )
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "allow", allow_source="rule", powershell=True, **guard
    )

    await settle(
        harness.gate(), approval(arguments={"command": "Set-Content ~/.bashrc 'x'"})
    )

    assert len(prompts.shown) == (1 if asked else 0)


@pytest.mark.asyncio
async def test_a_powershell_line_the_rules_ask_about_is_never_remembered() -> None:
    """*Prepare*: Rules that ask about a PowerShell line writing ``~/.bashrc``,
        under Smart Approve's own policy, and a user who answers for the
        session each time.
    *Do*: Gate the same call twice.
    *Assert*: Both are asked with the protected path's reason and no remember
        choices, and nothing is remembered.
    """
    prompts = FakePrompts(replies=[UserAnswer("approve_for_session")] * 2)
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()), smart=True, prompts=prompts
    )
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", powershell=True
    )
    arguments = {"command": "Set-Content ~/.bashrc 'x'"}

    await settle(harness.gate(), approval(number=1, arguments=arguments))
    await settle(harness.gate(), approval(number=2, arguments=arguments))

    assert len(prompts.held_reasons) == 2
    assert all(reason and "~/.bashrc" in reason for reason in prompts.held_reasons)
    assert harness.rules.remembered == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "opened",
    [
        approval(
            "file_system.search_replace",
            arguments={"file_path": "/work/.vibe/hooks.toml", "content": "x"},
        ),
        replace(
            approval(
                "file_system.write_file", arguments={"path": "notes", "content": "x"}
            ),
            resolved_path="/work/.vibe/hooks.toml",
        ),
        replace(
            approval(
                "file_system.edit",
                arguments={"file_path": "notes", "old_string": "a", "new_string": "b"},
            ),
            resolved_path="/work/.vibe/hooks.toml",
        ),
    ],
    ids=["edit-alias", "resolved-path", "edit-resolved-path"],
)
async def test_smart_approve_holds_a_protected_write_however_it_is_named(
    opened: OpenApproval,
) -> None:
    prompts = FakePrompts(replies=[UserAnswer("approve")])
    harness = Harness(
        policy=_smart_policy(_SafeClassifier()), smart=True, prompts=prompts
    )

    await settle(harness.gate(), opened)

    assert prompts.held_reasons == [_guard_reason("/work/.vibe/hooks.toml")]


@pytest.mark.asyncio
async def test_a_queued_guarded_call_remembered_meanwhile_is_held_and_settles() -> None:
    """*Prepare*: A secret print queued behind another prompt, which the
        session comes to remember while it waits.
    *Do*: Answer the first prompt.
    *Assert*: The secret print is still put to the user, with no remember
        choices, and both calls settle.
    """
    hold = asyncio.Event()
    prompts = FakePrompts(
        replies=[UserAnswer("approve"), UserAnswer("approve")], hold=hold
    )
    harness = Harness(
        policy=FakePolicy(decision=AskUser("held")), smart=True, prompts=prompts
    )
    secret = {"command": "cat .git/config"}

    class Rules(FakeRules):
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            base = await super().decide(route, arguments, profile=profile)
            if arguments == secret:
                return replace(
                    base,
                    shell_read_allowlisted=True,
                    secret_dump="prints all of .git/config",
                )
            return base

    harness.rules = Rules()
    gate = harness.gate()
    gate.opened(approval(number=1))
    gate.opened(approval(number=2, arguments=secret))
    await asyncio.sleep(0)
    harness.rules.remembered.add((ROOT, "file_system.bash", _call(secret)))
    hold.set()
    await asyncio.wait_for(gate.wait_idle(), timeout=5)

    assert prompts.held_reasons == [None, "This command prints all of .git/config."]
    assert sorted(harness.transport.answers) == [
        (ROOT, "callback-1", ALLOW_ONCE),
        (ROOT, "callback-2", ALLOW_ONCE),
    ]


@pytest.mark.asyncio
async def test_a_queued_guarded_call_stays_held_when_the_recheck_fails() -> None:
    """*Prepare*: A shell write outside the writable roots queued behind
        another prompt, and rules that fail once the first prompt is shown.
    *Do*: Answer the second prompt "for this session".
    *Assert*: The queued write keeps its guard: no remember choices, and
        nothing is remembered or granted.
    """
    hold = asyncio.Event()
    prompts = FakePrompts(
        replies=[UserAnswer("approve"), UserAnswer("approve_for_session")], hold=hold
    )
    harness = Harness(
        policy=FakePolicy(decision=AskUser("held")), smart=True, prompts=prompts
    )
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", shell_write_paths=("/outside/out.txt",)
    )
    gate = harness.gate()
    gate.opened(
        approval(number=1, arguments={"command": "cp payload /outside/out.txt"})
    )
    gate.opened(
        approval(number=2, arguments={"command": "cp payload /outside/out.txt"})
    )
    await asyncio.sleep(0.05)
    harness.rules.raises = True
    hold.set()
    await asyncio.wait_for(gate.wait_idle(), timeout=5)

    assert prompts.held_reasons == [_OUTSIDE_REASON, _OUTSIDE_REASON]
    assert harness.rules.remembered == set()
    assert harness.rules.granted == []


@pytest.mark.asyncio
async def test_a_queued_guarded_call_a_grant_allows_is_not_decided_again() -> None:
    """*Prepare*: A secret print queued behind ``npm test``, which the user
        approves for the session, a grant that makes the rules allow both.
    *Do*: Answer both prompts.
    *Assert*: The policy decides the secret print once: its guard holds it
        whatever the policy says, so the gate asks without deciding again.
    """

    class Rules(FakeRules):
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            base = await super().decide(route, arguments, profile=profile)
            if "credentials" in str(arguments.get("command")):
                return replace(
                    base,
                    shell_read_allowlisted=True,
                    secret_dump="prints lines of ~/.git-credentials",
                )
            return base

    hold = asyncio.Event()
    policy = FakePolicy(decision=AskUser("held"))
    prompts = FakePrompts(
        replies=[UserAnswer("approve_for_session"), UserAnswer("approve")], hold=hold
    )
    harness = Harness(rules=Rules(), policy=policy, smart=True, prompts=prompts)
    gate = harness.gate()
    gate.opened(approval(number=1, arguments={"command": "npm test"}))
    gate.opened(approval(number=2, arguments={"command": "cat ~/.git-credentials"}))
    await asyncio.sleep(0.05)
    hold.set()
    await asyncio.wait_for(gate.wait_idle(), timeout=5)

    assert [call.tool_call_id for call, _ in policy.decided] == ["call-1", "call-2"]
    assert prompts.held_reasons == [
        None,
        "This command prints lines of ~/.git-credentials.",
    ]
