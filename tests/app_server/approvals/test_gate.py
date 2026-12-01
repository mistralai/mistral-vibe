"""The approval gate answers the target runtime's approvals the way Vibe answers today."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import JsonValue
import pytest

from vibe.app_server.approvals import (
    AnswerRejectedError,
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

    async def decide(
        self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
    ) -> RuleAnswer:
        if self.raises:
            raise RuntimeError("the rules failed")
        if any(granted_route == route for granted_route, _, _ in self.granted):
            return RuleAnswer("allow")
        return self.answers.get(
            (route, profile),
            self.answers.get(
                (route, None),
                RuleAnswer("ask", required_permissions=(COMMAND_PERMISSION,)),
            ),
        )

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


@dataclass
class FakePrompts:
    """Answers prompts from a queue; records what was shown."""

    replies: list[UserAnswer] = field(default_factory=list)
    shown: list[tuple[str, str | None, tuple[Mapping[str, JsonValue], ...]]] = field(
        default_factory=list
    )
    hold: asyncio.Event | None = None

    async def ask(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> UserAnswer:
        self.shown.append((approval.callback_id, reason, rules.required_permissions))
        if self.hold is not None:
            await self.hold.wait()
        return self.replies.pop(0)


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
        return PolicyAnswer(self.decision, {"verdict": "x"})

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
        )


def approval(
    tool_id: str = "file_system.bash",
    *,
    number: int = 1,
    session_id: str = ROOT,
    arguments: Mapping[str, JsonValue] | None = None,
    builtin: bool | None = None,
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
        ApprovalLine(ROOT, "call-1", "execute", "ask", "user", grant=line_grant)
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
    assert harness.lines == [ApprovalLine(ROOT, "call-1", "skip", "ask", "user")]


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
        ApprovalLine(ROOT, "call-1", "skip", "ask", "user", grant="cancel_turn")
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
async def test_a_provided_group_in_allow_mode_runs_with_no_prompt() -> None:
    """Client tools are registered in ``allow`` mode, as today."""
    harness = Harness()
    harness.rules.provided["client"] = "allow"

    await settle(harness.gate(), approval("client.read_buffer", arguments={}))

    assert harness.prompts.shown == []
    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]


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
async def test_a_session_approval_of_an_allowlisted_secret_print_covers_it_again() -> (
    None
):
    """*Prepare*: Rules that allow ``cat .git/config`` and report it prints a
        secret file whole, a policy that holds it, and a user who approves it
        for the session.
    *Do*: Gate the same call three times.
    *Assert*: The repeats reach the policy as granted, which lets them run.
    """
    policy = FakePolicy(decision=AskUser("held"))
    prompts = FakePrompts(replies=[UserAnswer("approve_for_session")])
    harness = Harness(policy=policy, smart=True, prompts=prompts)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "allow", secret_dump="all of .git/config"
    )
    gate = harness.gate()
    command = {"command": "cat .git/config"}

    for number in (1, 2, 3):
        await settle(gate, approval(number=number, arguments=command))

    assert [rules.allowed_by for _, rules in policy.decided] == [
        "rules",
        "session_grant",
        "session_grant",
    ]


@pytest.mark.asyncio
async def test_a_tool_wide_grant_reaches_the_policy_as_rules_for_another_secret_print() -> (
    None
):
    """*Prepare*: A user who approved one secret print for the session, with a
        grant that widens the rules to the whole tool.
    *Do*: Gate another call that prints a secret file whole.
    *Assert*: The policy sees it allowed by the rules, not granted, so it holds
        the secret print.
    """
    policy = FakePolicy(decision=AskUser("held"))
    prompts = FakePrompts(
        replies=[UserAnswer("approve_for_session"), UserAnswer("approve")]
    )
    harness = Harness(policy=policy, smart=True, prompts=prompts)
    harness.rules.answers[("file_system.bash", None)] = RuleAnswer(
        "ask", secret_dump="all of ~/.zshrc"
    )
    gate = harness.gate()

    await settle(gate, approval(number=1, arguments={"command": "cat ~/.zshrc"}))
    await settle(gate, approval(number=2, arguments={"command": "cat ~/.bashrc"}))

    assert [rules.allowed_by for _, rules in policy.decided] == [None, "rules"]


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
        "ask", shell_read_allowlisted=True, secret_dump="all of ~/.zshrc"
    )

    await settle(harness.gate(), approval())

    [(_, rules)] = policy.decided
    assert rules.shell_read_allowlisted
    assert rules.secret_dump == "all of ~/.zshrc"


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


_ZSHRC_DUMP = "all of ~/.zshrc, which often holds API keys"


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
            RuleAnswer("ask", secret_dump=_ZSHRC_DUMP),
            f"This reads {_ZSHRC_DUMP}.",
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
                    secret_dump="lines of ~/.git-credentials",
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
