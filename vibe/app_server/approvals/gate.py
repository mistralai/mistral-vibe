"""The approval gate: Vibe's approval decisions for a Session on the target runtime.

The target runtime serves any product, so it knows none of Vibe's approval
rules. The app server starts each target Session with ``permission_policy =
{default: "ask"}``: the runtime then opens an ``ApprovalCallback`` for every
permission-checked call, and waits. The gate decides each one:

- calls Vibe never gates, calls its rules or grants allow, and every call in
  auto-approve mode are answered "allow once", without a prompt;
- calls the rules refuse are denied with the rule's reason;
- with Smart Approve on, the Session's ``ToolCallPolicy`` decides what the
  rules leave to the user;
- the rest go to the user, one prompt at a time per root Session.

The runtime only ever receives "allow once" or "deny": the gate keeps the "for
this Session" and "always" grants itself, so the runtime's own Session grants
stay empty and every call reaches the gate. "Cancel the Turn" interrupts the
Turn without answering, which closes the approval.

The gate reaches the runtime only through ``ApprovalTransport`` (Session API
procedures), and the rest of the app server only through the ports below.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import logging
import os
from typing import Literal, Protocol

from pydantic import JsonValue

from vibe.app_server._approval_permissions import available_path_scopes, escaped_subject
from vibe.app_server._approval_timeout import (
    ApprovalTimeoutState,
    approval_timeout_reason,
)
from vibe.app_server._unified_goal import APPROVAL_CANCEL_TURN_REASON
from vibe.app_server.approvals._tools import (
    GatedTool,
    ProvidedToolModes,
    ToolGate,
    ToolMode,
    gated_tool,
    pinned_provided_mode,
    provided_tool_mode,
    vibe_tool_name,
)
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
    ToolCallPolicy,
)
from vibe.app_server.smart_approve._guards import Guard, guard_of
from vibe.app_server.smart_approve._protected_paths import (
    protected_target,
    protected_write_reason,
    writes_protected_file,
)
from vibe.permissions import (
    PathGrantScope,
    RequiredPermission,
    scope_required_permissions,
)

logger = logging.getLogger(__name__)

USER_DENIAL_REASON = "Tool execution denied by approval callback"
"""What the model reads for a user's deny, as on the local runtime
(``_local_actions.py``); the headless CLI recognizes it (``headless_output.rs``),
and so does a target Session's projection, to tell a user's denial from a refusal."""
POLICY_FAILURE_REASON = "Smart approve could not confirm this call is safe."
UNKNOWN_TOOL_REASON = "Vibe does not know this tool, so it asks before running it."
UNLISTED_SUBAGENT_REASON = (
    "Vibe could not resolve this subagent's profile, so it asks before running it."
)

TARGET_PERMISSION_POLICY: Mapping[str, JsonValue] = {"default": "ask", "rules": []}
"""The ``AgentHarnessState.permission_policy`` every target Session starts with."""


class AnswerRejectedError(Exception):
    """The runtime refused an approval answer; the approval stays open."""


class ApprovalClosedError(Exception):
    """The runtime had already closed the approval (a Turn interrupt, its
    deadline), so the answer changed nothing.
    """


class TurnEndedError(Exception):
    """The runtime refused an interrupt: the Turn already ended, or another one runs."""


type RuleDecision = Literal["allow", "ask", "deny"]
type ApprovalReason = Literal[
    "plain_ask",
    "allowlist",
    "session_grant_matched",
    "policy_deny",
    "protected_path_guard",
]
type UserChoice = Literal[
    "approve", "approve_for_session", "approve_permanently", "deny", "cancel_turn"
]


@dataclass(frozen=True, slots=True)
class ListedSubagent:
    """A subagent returned by ``subagents/list``, with its optional profile name."""

    profile: str | None


@dataclass(frozen=True, slots=True)
class UnlistedSubagent:
    """A non-root session that ``subagents/list`` did not return."""


type SubagentLookup = ListedSubagent | UnlistedSubagent


@dataclass(frozen=True, slots=True)
class OpenApproval:
    """One approval callback the runtime opened, as the gate needs it."""

    callback_id: str
    session_id: str
    turn_id: str
    tool_call_id: str
    tool_id: str
    arguments: Mapping[str, JsonValue]
    builtin: bool
    """Whether the runtime runs the tool itself, from the callback's ``tool_kind``."""
    opened_at_ms: int | None = None
    outside_default_scope: bool = False
    resolved_path: str | None = None


@dataclass(frozen=True, slots=True)
class RuleAnswer:
    """What Vibe's permission rules say about one call."""

    decision: RuleDecision
    reason: str | None = None
    """Why a ``deny`` refused; the model reads it."""
    required_permissions: tuple[Mapping[str, JsonValue], ...] = ()
    """What a "for this Session" or "always" answer would grant, scoped to the call."""
    shell_write_paths: tuple[str, ...] = ()
    unplaced_shell_writes: tuple[str, ...] = ()
    shell_read_allowlisted: bool = False
    secret_dump: str | None = None
    powershell: bool = False
    git_hold: GitHold | None = None
    grantable: bool = True
    """False when nothing the rules said can scope a grant: the rules failed, or
    the tool is unknown. A "for this Session" or "always" answer then releases
    this call only."""
    remembered_by: frozenset[str] = frozenset()
    """The sessions whose user approved this exact call earlier, as the
    Session's permission store keeps them, where a revoke reaches them."""
    allow_source: Literal["rule", "session_grant"] | None = None
    """What made an ``allow``: a permission rule, or a "for this Session" grant."""
    grant_scope_kind: str | None = None
    """The kinds of the session grants that made an ``allow``."""
    authorized_path: str | None = None
    """The path the rules cleared, resolved as the file tool will open it."""
    held_reason: str | None = None


@dataclass(frozen=True, slots=True)
class UserAnswer:
    choice: UserChoice
    path_scope: str | None = None
    """``exact`` or ``directory_recursive``, among the scopes the prompt offered."""
    feedback: str | None = None
    """Optional note the user gave when denying the call."""
    allow_outside_default_scope: bool = False


@dataclass(frozen=True, slots=True)
class ApprovalLine:
    """The ``approval`` value of a call's ``tool-calls.jsonl`` line.

    Field names follow the Session data store; values follow today's tool display.
    """

    session_id: str
    tool_call_id: str
    decision: Literal["execute", "skip"]
    type: Literal["always", "ask", "never"]
    source: Literal["config", "user", "bypass", "smart", "never"]
    note: str | None = None
    grant: Literal["once", "session", "always", "cancel_turn"] | None = None
    path_scope: str | None = None
    reason: ApprovalReason | None = None
    """Why the gate decided, in the local runtime's ``approval_reason``
    vocabulary, for telemetry only: None where the local runtime's gate reports
    none (a tool mode's allow, a bypass)."""
    grant_scope_kind: str | None = None
    """The kinds of the session grants a ``session_grant_matched`` matched."""


class ApprovalTransport(Protocol):
    """The Session API procedures the gate sends to the runtime."""

    async def answer(
        self, session_id: str, callback_id: str, output: Mapping[str, JsonValue]
    ) -> None:
        """``callback/result``; ``AnswerRejectedError`` when the runtime refuses it."""
        ...

    async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
        """``turn/interrupt``; ``TurnEndedError`` when that Turn is not the active one."""
        ...

    async def open_approvals(self, root_session_id: str) -> Sequence[OpenApproval]:
        """The approvals ``callbacks/tree`` lists open, for the root and its subagents."""
        ...

    async def subagent_profile(
        self, root_session_id: str, session_id: str
    ) -> SubagentLookup:
        """Whether ``subagents/list`` lists ``session_id`` and, if so, its configuration name."""
        ...


class ApprovalRules(Protocol):
    """Vibe's permission rules and grants, for one root Session."""

    async def decide(
        self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
    ) -> RuleAnswer:
        """The rules and grants, under a subagent's ``profile`` when it has one."""
        ...

    async def grant(
        self,
        route: str,
        required_permissions: Sequence[Mapping[str, JsonValue]],
        *,
        permanent: bool,
    ) -> None:
        """Keep a "for this Session" grant, or write an "always" one to the config."""
        ...

    async def remember_call(
        self,
        session_id: str,
        route: str,
        arguments: Mapping[str, JsonValue],
        *,
        grant_follows: bool,
    ) -> None:
        """Remember the exact call ``session_id``'s user approved for the session
        or for good, so later rules name the session in ``remembered_by``. With
        ``grant_follows``, the answer's ``grant`` comes next, and the call is
        listed with it as one remembered approval.
        """
        ...

    def builtin_mode(self, route: str) -> ToolMode:
        """The live mode of a builtin, from the Session's tool permissions."""
        ...

    @property
    def provided_modes(self) -> ProvidedToolModes: ...

    @property
    def provided_default(self) -> ToolMode: ...

    @property
    def roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The writable roots and the project roots."""
        ...


class ApprovalPrompts(Protocol):
    """Shows one approval to the user and returns the answer."""

    async def ask(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> UserAnswer:
        """Publish the prompt under ``approval.callback_id`` and wait for the answer."""
        ...


type ApprovalRecorder = Callable[[ApprovalLine], Awaitable[None]]
type FactsReader = Callable[[str], ConversationFacts]


@dataclass(slots=True)
class SessionMode:
    """The live approval mode of the root Session, read on every call."""

    bypass: Callable[[], bool]
    smart_approve: Callable[[], bool]
    can_ask_user: Callable[[], bool]


@dataclass(frozen=True, slots=True)
class _PendingGrant:
    route: str
    required_permissions: list[Mapping[str, JsonValue]]
    permanent: bool


@dataclass(slots=True)
class _Decided:
    output: Mapping[str, JsonValue] | None
    line: ApprovalLine | None
    """None for a call Vibe never gates, which records nothing, as today."""
    settlement: Settlement | None = None
    interrupt_turn: bool = False
    grant: _PendingGrant | None = None
    headless_prompt: bool | None = None
    """For a prompt denied because nobody can answer it: whether it would have
    offered an answer that outlives the call. None for any other decision."""


@dataclass(slots=True)
class ApprovalGate:
    """Decides the approvals of one root Session on the target runtime."""

    root_session_id: str
    transport: ApprovalTransport
    rules: ApprovalRules
    prompts: ApprovalPrompts
    mode: SessionMode
    record: ApprovalRecorder
    facts: FactsReader
    policy: ToolCallPolicy | None = None
    timeouts: ApprovalTimeoutState | None = None
    on_timeout: Callable[[OpenApproval, bool], None] | None = None
    on_headless_deny: Callable[[OpenApproval, bool], None] | None = None
    """Told of a prompt denied because nobody can answer it, once the runtime
    took the denial, with whether it would have offered an answer that
    outlives the call: the local runtime reports it as the user's denial."""
    opened_at_lookup: Callable[[str, str], int | None] | None = None
    timeout_retry_delay_s: float = 5.0
    timeout_retry_backoff: Callable[[float], Awaitable[None]] = asyncio.sleep
    _prompt_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _profiles: dict[str, ListedSubagent] = field(default_factory=dict)
    _tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    _answering: set[str] = field(default_factory=set)
    """Approvals whose answer or interrupt is on its way: the runtime closes
    them as a result, and their record and settlement must still follow."""
    _sessions: set[str] = field(default_factory=set)
    _closed: bool = False

    def opened(self, approval: OpenApproval) -> None:
        """Take one approval the runtime opened; decide it in the background."""
        if self._closed or approval.callback_id in self._tasks:
            return
        self._sessions.add(approval.session_id)
        task = asyncio.create_task(self._settle(approval))
        self._tasks[approval.callback_id] = task
        task.add_done_callback(lambda _: self._forget(approval.callback_id))

    def _forget(self, callback_id: str) -> None:
        self._tasks.pop(callback_id, None)
        self._answering.discard(callback_id)

    def resolved(self, callback_id: str) -> None:
        """The runtime closed an approval: stop deciding it (a Turn interrupt, a timeout).

        An approval the gate is answering is left alone: the runtime closes it
        because of that answer.
        """
        if callback_id in self._answering:
            return
        task = self._tasks.pop(callback_id, None)
        if task is not None:
            task.cancel()

    async def attach(self) -> None:
        """Pick up open approvals ready for reconciliation."""
        if self._closed:
            return
        for approval in await self.transport.open_approvals(self.root_session_id):
            if approval.opened_at_ms is None and self.opened_at_lookup is not None:
                opened_at = self.opened_at_lookup(
                    approval.session_id, approval.callback_id
                )
                if opened_at is None:
                    # A retained baseline may predate this tree callback.
                    continue
                approval = replace(approval, opened_at_ms=opened_at)
            self.opened(approval)

    def _cancel_tasks(self) -> list[asyncio.Task[None]]:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        return tasks

    def detach(self) -> None:
        """Cancel the deciding tasks and close the policy sessions, without waiting.

        Safe in a ``finally`` that runs under cancellation, where ``close`` cannot
        be awaited. The gate takes no approval after it.
        """
        self._closed = True
        self._cancel_tasks()
        self._tasks.clear()
        self._close_policy_sessions()

    async def close(self) -> None:
        self._closed = True
        tasks = self._cancel_tasks()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._close_policy_sessions()

    def _close_policy_sessions(self) -> None:
        if self.policy is not None:
            for session_id in {self.root_session_id, *self._sessions}:
                self.policy.close_session(session_id)

    async def wait_idle(self) -> None:
        """Wait until every approval taken so far is settled (for tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    async def _settle(self, approval: OpenApproval) -> None:
        # An answer or interrupt that fails for another reason is logged and
        # left to the runtime's deadline: the approval stays open, unprompted.
        try:
            decided = await self._decide(approval)
            if decided is None:
                return
            await self._deliver(approval, decided)
        except asyncio.CancelledError:
            raise
        except ApprovalClosedError:
            # The runtime closed it (a Turn interrupt, its deadline): nothing
            # to record or grant.
            logger.info("Approval %s was already closed", approval.callback_id)
            return
        except Exception:
            # The approval stays open: the runtime never runs a call nobody allowed.
            logger.exception("Approval %s could not be settled", approval.callback_id)
            return
        if decided.headless_prompt is not None and self.on_headless_deny is not None:
            try:
                self.on_headless_deny(approval, decided.headless_prompt)
            except Exception:
                logger.warning(
                    "Headless denial of %s not reported",
                    approval.tool_call_id,
                    exc_info=True,
                )
        await self._finish(approval, decided)

    async def _deliver(self, approval: OpenApproval, decided: _Decided) -> None:
        self._answering.add(approval.callback_id)
        try:
            if decided.interrupt_turn:
                await self._cancel_turn(approval)
            elif decided.output is not None:
                await self._answer(approval, decided.output)
        except BaseException:
            self._answering.discard(approval.callback_id)
            raise
        if decided.grant is not None:
            try:
                await self.rules.grant(
                    decided.grant.route,
                    decided.grant.required_permissions,
                    permanent=decided.grant.permanent,
                )
            except Exception:
                # The answer already reached the runtime; keep the record and
                # settlement, and let the next call ask again.
                logger.warning(
                    "Grant for %s not saved", approval.tool_call_id, exc_info=True
                )

    async def _remember_call(
        self, approval: OpenApproval, tool: GatedTool, *, grant_follows: bool
    ) -> None:
        try:
            await self.rules.remember_call(
                approval.session_id,
                tool.route,
                approval.arguments,
                grant_follows=grant_follows,
            )
        except Exception:
            # The answer still reaches the runtime; the next call asks again.
            logger.warning(
                "Approved call %s not remembered", approval.tool_call_id, exc_info=True
            )

    async def _finish(self, approval: OpenApproval, decided: _Decided) -> None:
        if decided.line is not None:
            await self._write(decided.line)
        if self.policy is not None and decided.settlement is not None:
            try:
                await self.policy.settled(
                    self._gated_call(approval), decided.settlement
                )
            except Exception:
                # The answer already reached the runtime; only the policy's
                # bookkeeping is lost.
                logger.warning(
                    "Settlement of %s not delivered to the tool call policy",
                    approval.tool_call_id,
                    exc_info=True,
                )

    async def _answer(
        self, approval: OpenApproval, output: Mapping[str, JsonValue]
    ) -> None:
        try:
            await self.transport.answer(
                approval.session_id, approval.callback_id, output
            )
        except AnswerRejectedError:
            if "reason" not in output:
                raise
            # A runtime older than the deny reason refuses the field.
            await self.transport.answer(
                approval.session_id, approval.callback_id, {"decision": "deny"}
            )

    async def _cancel_turn(self, approval: OpenApproval) -> None:
        try:
            await self.transport.interrupt(
                approval.session_id, approval.turn_id, APPROVAL_CANCEL_TURN_REASON
            )
        except TurnEndedError:
            # Deny rather than interrupt a Turn the user did not cancel. Any
            # other failure leaves the approval open, so the call never runs.
            logger.info(
                "The Turn of approval %s is not running; denying the call",
                approval.callback_id,
            )
            await self._answer(approval, _deny(USER_DENIAL_REASON))

    async def _decide(self, approval: OpenApproval) -> _Decided | None:  # noqa: PLR0911 - one return per outcome
        tool = gated_tool(approval.tool_id, builtin=approval.builtin)
        line = _LineFor(approval)
        if tool.gate is ToolGate.NEVER and not (
            # A process read or stop follows its family's live mode, as on the
            # local runtime: tool flags that leave no shell refuse it.
            approval.builtin and self.rules.builtin_mode(tool.route) == "deny"
        ):
            return _Decided(_ALLOW_ONCE, None)
        if tool.gate is ToolGate.UNKNOWN:
            return await self._ask_user(
                approval, tool, RuleAnswer("ask", grantable=False), UNKNOWN_TOOL_REASON
            )
        mode = self._mode_of(tool)
        if mode == "deny":
            return _Decided(
                _deny(f"Tool '{tool.route}' is disabled"),
                line.make("skip", "never", "never", reason="policy_deny"),
            )
        subagent = await self._profile(approval.session_id)
        if isinstance(subagent, UnlistedSubagent):
            return await self._ask_user(
                approval,
                tool,
                RuleAnswer("ask", grantable=False),
                UNLISTED_SUBAGENT_REASON,
            )
        profile = subagent.profile if subagent is not None else None
        if tool.gate is ToolGate.PROVIDED and mode == "allow" and profile is None:
            return _Decided(_ALLOW_ONCE, line.make("execute", "always", "config"))
        # Builtins always consult the per-call rules (denylists, .env, path/command
        # rules), and a subagent's profile may ask about or refuse what the session
        # allows.
        rules = await self._rules(tool, approval, profile)
        if rules.decision == "deny":
            return _Decided(
                _deny(rules.reason or "Tool execution denied by approval policy"),
                line.make("skip", "never", "never", reason="policy_deny"),
            )
        allow_once = _allow_once_for(approval)
        if self.mode.bypass():
            return _Decided(allow_once, line.make("execute", "always", "bypass"))
        if not self._uses_policy_for(tool, approval, rules):
            held = _held(tool, approval, rules)
            if held is not None:
                return await self._ask_user(approval, tool, held, None)
            if rules.decision == "allow" and (
                not approval.outside_default_scope or rules.secret_dump is None
            ):
                # The local runtime asks its rules only in the ``ask`` mode:
                # an ``allow`` mode's call reports no reason there.
                return _Decided(
                    allow_once,
                    line.make("execute", "always", "config")
                    if mode == "allow" and not approval.outside_default_scope
                    else line.allowed(rules),
                )
            return await self._ask_user(
                approval,
                tool,
                rules,
                rules.reason if tool.gate is ToolGate.PROVIDED else None,
            )
        return await self._decide_with_policy(approval, tool, rules, profile)

    async def _decide_with_policy(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        profile: str | None,
    ) -> _Decided | None:
        assert self.policy is not None
        call = self._gated_call(approval)
        guard = self._guard(approval, rules)
        allowed_by: Literal["rules", "session_grant"] | None = None
        if _remembers(approval, rules, guard):
            allowed_by = "session_grant"
        elif rules.decision == "allow":
            allowed_by = "rules"
        outcome = self._rule_outcome(rules, allowed_by)
        try:
            answer = await self.policy.decide(
                call, outcome, self.facts(approval.session_id)
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "The tool call policy failed; asking the user", exc_info=True
            )
            answer = PolicyAnswer(AskUser(POLICY_FAILURE_REASON), None)
        line = _LineFor(approval)
        if guard is not None and (
            isinstance(answer.decision, AskUser)
            or (isinstance(answer.decision, Allow) and allowed_by != "session_grant")
        ):
            if not call.can_ask_user:
                return _Decided(
                    _deny(guard.reason),
                    line.make("skip", "ask", "smart"),
                    Settlement("denied", "headless", None),
                )
            return await self._ask_user(
                approval, tool, _hold(rules, guard), guard.reason
            )
        match answer.decision:
            case Allow(note=note):
                return _Decided(
                    _allow_once_for(approval),
                    line.make("execute", "always", "smart", note=note),
                    Settlement("allowed", "policy", None),
                )
            case Deny(reason=reason):
                return _Decided(
                    _deny(reason),
                    line.make("skip", "never", "smart"),
                    Settlement("denied", "policy", None),
                )
            case AskUser(reason=reason):
                if not call.can_ask_user:
                    return _Decided(
                        _deny(reason),
                        line.make("skip", "ask", "smart"),
                        Settlement("denied", "headless", None),
                    )
                return await self._ask_user(approval, tool, rules, reason)

    async def _ask_user(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> _Decided | None:
        # A tool call policy's prompt has reasons of its own (a classifier's,
        # a guard's), which the gate does not report yet.
        policy_asks = self._uses_policy_for(tool, approval, rules)
        line = _LineFor(approval, None if policy_asks else _asked_reason(rules))
        if not self.mode.can_ask_user():
            # Nobody can answer a headless prompt; deny as the headless CLI does.
            # The local runtime asks the headless client, which denies, so its
            # line keeps the prompt's reason.
            return _Decided(
                _deny(USER_DENIAL_REASON),
                line.make("skip", "ask", "user"),
                Settlement("denied", "headless", None),
                # The prompt's answers, as ``ApprovalPrompts.ask`` would offer
                # them: a git hold limits them only when a policy asks, as the
                # gate drops it before any other prompt.
                headless_prompt=(
                    not approval.outside_default_scope
                    and rules.held_reason is None
                    and (
                        not policy_asks
                        or rules.git_hold is None
                        or rules.git_hold.can_remember
                    )
                ),
            )
        # Rules an earlier answer turned to "allow" while this call waited.
        allowed: tuple[RuleAnswer, str | None] | None = None
        decided: _Decided | None = None
        pending_timeout: tuple[int | None, tuple[str, bool] | None, int] | None = None
        wait_started_ms = self.timeouts.now_ms() if self.timeouts is not None else None
        async with self._prompt_lock:
            waited_ms = (
                max(0, self.timeouts.now_ms() - wait_started_ms)
                if self.timeouts is not None and wait_started_ms is not None
                else 0
            )
            uses_policy = self._uses_policy_for(tool, approval, rules)
            early, allowed, rules = await self._recheck_rules(
                approval, tool, rules, line, uses_policy=uses_policy
            )
            if early is not None:
                return early
            if rules.held_reason is not None and not uses_policy:
                line = _LineFor(approval, _asked_reason(rules))
            if allowed is None:
                if not uses_policy and rules.git_hold is not None:
                    rules = replace(rules, git_hold=None)
                effective_opened_at_ms = (
                    approval.opened_at_ms + waited_ms
                    if approval.opened_at_ms is not None
                    else None
                )
                plan = (
                    self.timeouts.remaining_for(effective_opened_at_ms)
                    if self.timeouts is not None
                    else None
                )
                if plan is not None and plan[0] <= 0.0:
                    assert self.timeouts is not None
                    generation = self.timeouts.activity_generation
                    self.timeouts.record_timeout()
                    pending_timeout = (effective_opened_at_ms, None, generation)
                else:
                    prompt_reason = rules.held_reason or (
                        rules.reason
                        if not uses_policy and tool.gate is ToolGate.PROVIDED
                        else reason
                    )
                    decided, expired = await self._prompt_for_answer(
                        approval,
                        tool,
                        rules,
                        prompt_reason,
                        line,
                        effective_opened_at_ms=effective_opened_at_ms,
                    )
                    if expired is not None:
                        assert self.timeouts is not None
                        self._mark_expired(approval.callback_id, expired[0])
                        generation = self.timeouts.activity_generation
                        self.timeouts.record_timeout()
                        pending_timeout = (effective_opened_at_ms, expired, generation)
                    elif self.timeouts is not None:
                        self.timeouts.record_user_activity()
        if pending_timeout is not None:
            return await self._deliver_timeout(
                approval, tool, rules, reason, line, *pending_timeout
            )
        if allowed is not None:
            # The rules allow it now, which the policy still guards (a
            # protected write, a secret print): it decides again, outside the
            # lock, as for any call the rules allow.
            return await self._decide_with_policy(approval, tool, *allowed)
        if decided is not None:
            await self._finish(approval, decided)
        return None

    async def _deliver_timeout(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
        line: _LineFor,
        opened_at_ms: int | None,
        fixed_timeout: tuple[str, bool] | None,
        generation: int,
    ) -> _Decided | None:
        assert self.timeouts is not None
        committed = False
        try:
            while True:
                if fixed_timeout is not None:
                    timeout_reason, fast_failed = fixed_timeout
                else:
                    plan = self.timeouts.remaining_for(opened_at_ms)
                    if plan is None or plan[0] > 0.0:
                        self.timeouts.undo_timeout(generation)
                        committed = True
                        return await self._ask_user(approval, tool, rules, reason)
                    _, timeout, fast_failed = plan
                    timeout_reason = approval_timeout_reason(
                        timeout, fast_failed=fast_failed
                    )
                decided = _Decided(
                    _deny(timeout_reason),
                    line.make("skip", "ask", "user"),
                    Settlement("denied", "timeout", None),
                )
                try:
                    await self._deliver(approval, decided)
                except (AnswerRejectedError, ApprovalClosedError):
                    raise
                except Exception:
                    logger.warning(
                        "Approval timeout delivery failed for %s; retrying",
                        approval.callback_id,
                        exc_info=True,
                    )
                    await self.timeout_retry_backoff(self.timeout_retry_delay_s)
                    continue
                committed = True
                if self.on_timeout is not None:
                    self.on_timeout(approval, fast_failed)
                await self._finish(approval, decided)
                return None
        finally:
            if not committed:
                self.timeouts.undo_timeout(generation)

    async def _recheck_rules(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        line: _LineFor,
        *,
        uses_policy: bool,
    ) -> tuple[_Decided | None, tuple[RuleAnswer, str | None] | None, RuleAnswer]:
        recheck_memorable_allow = (
            uses_policy
            and rules.decision == "allow"
            and (guard := self._guard(approval, rules)) is not None
            and guard.can_remember
        )
        if tool.gate is ToolGate.UNKNOWN or not (
            (rules.decision == "ask" and rules.grantable) or recheck_memorable_allow
        ):
            return None, None, rules
        subagent = await self._profile(approval.session_id)
        if isinstance(subagent, UnlistedSubagent):
            return None, None, rules
        profile = subagent.profile if subagent is not None else None
        again = await self._rules(tool, approval, profile)
        if again.decision == "deny":
            early = _Decided(
                _deny(again.reason or "Tool execution denied by approval policy"),
                line.make("skip", "never", "never", reason="policy_deny"),
                Settlement("denied", "policy", None),
            )
            return early, None, rules
        if not uses_policy:
            held = _held(tool, approval, again)
            early = (
                _Decided(
                    _allow_once_for(approval),
                    line.allowed(again),
                    Settlement("allowed", "user", None),
                )
                if again.decision == "allow"
                and held is None
                and (not approval.outside_default_scope or again.secret_dump is None)
                else None
            )
            return early, None, again if held is None else held
        guard = self._guard(approval, again)
        allowed = (
            (again, profile)
            if _remembers(approval, again, guard)
            or (guard is None and rules.decision == "ask" and again.decision == "allow")
            else None
        )
        held = _hold(again, guard)
        if held.held_reason is None and rules.held_reason is not None:
            held = replace(held, held_reason=rules.held_reason)
        return None, allowed, held

    async def _deliver_user_answer(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        answer: UserAnswer,
        line: _LineFor,
    ) -> _Decided:
        decided = self._from_user_answer(
            tool,
            rules,
            answer,
            line,
            outside_default_scope=approval.outside_default_scope,
        )
        grant = None if decided.settlement is None else decided.settlement.grant
        remembers = (
            False
            if approval.outside_default_scope
            else (
                grant in {"session", "always"}
                if rules.git_hold is None
                else rules.git_hold.can_remember and grant == "session"
            )
        )
        if remembers:
            await self._remember_call(
                approval, tool, grant_follows=decided.grant is not None
            )
        # Answer the runtime and save any grant while holding the prompt
        # lock: a refused answer grants nothing, and parallel calls waiting
        # on the lock re-check the rules only after the grant is saved.
        try:
            await self._deliver(approval, decided)
        except BaseException:
            if remembers and decided.grant is not None:
                # No grant follows: the remembered call is listed alone,
                # so a revoke still reaches it.
                await self._remember_call(approval, tool, grant_follows=False)
            raise
        return decided

    async def _prompt_for_answer(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
        line: _LineFor,
        *,
        effective_opened_at_ms: int | None = None,
    ) -> tuple[_Decided | None, tuple[str, bool] | None]:
        if self.timeouts is None:
            answer = await self.prompts.ask(approval, tool, rules, reason)
            decided = await self._deliver_user_answer(
                approval, tool, rules, answer, line
            )
            return decided, None
        outcome = await self.timeouts.wait_for_answer(
            self.prompts.ask(approval, tool, rules, reason),
            opened_at_ms=effective_opened_at_ms,
        )
        if outcome[0] == "answered":
            decided = await self._deliver_user_answer(
                approval, tool, rules, outcome[1], line
            )
            return decided, None
        _, timeout_reason, fast_failed = outcome
        return None, (timeout_reason, fast_failed)

    def _mark_expired(self, callback_id: str, reason: str) -> None:
        mark_expired = getattr(self.prompts, "mark_expired", None)
        if callable(mark_expired):
            mark_expired(callback_id, reason)

    def _from_user_answer(
        self,
        tool: GatedTool,
        rules: RuleAnswer,
        answer: UserAnswer,
        line: _LineFor,
        *,
        outside_default_scope: bool = False,
    ) -> _Decided:
        match answer.choice:
            case "cancel_turn":
                return _Decided(
                    None,
                    line.make("skip", "ask", "user", grant="cancel_turn"),
                    Settlement("denied", "user", None),
                    interrupt_turn=True,
                )
            case "deny":
                feedback = answer.feedback.strip() if answer.feedback else ""
                return _Decided(
                    _deny(feedback or USER_DENIAL_REASON),
                    line.make("skip", "ask", "user"),
                    Settlement("denied", "user", None),
                )
            case "approve":
                grant: Literal["once", "session", "always"] = "once"
            case "approve_for_session":
                grant = "session"
            case "approve_permanently":
                grant = "always"
        if outside_default_scope:
            if grant != "once" or not answer.allow_outside_default_scope:
                return _Decided(
                    _deny(
                        "Outside-workspace file approval requires explicit one-time confirmation."
                    ),
                    line.make("skip", "ask", "user"),
                    Settlement("denied", "user", None),
                )
            return _Decided(
                _ALLOW_ONCE_OUTSIDE_DEFAULT_SCOPE,
                line.make("execute", "ask", "user", grant="once"),
                Settlement("allowed", "user", "once"),
            )
        if rules.held_reason is not None:
            return _Decided(
                _ALLOW_ONCE,
                line.make("execute", "ask", "user", grant="once"),
                Settlement("allowed", "user", "once"),
            )
        # The rules decide how wide a grant may be: an MCP tool with no
        # call scope is granted whole, a scoped builtin never is.
        pending_grant = (
            _PendingGrant(
                tool.route,
                scoped_permissions(rules.required_permissions, answer.path_scope),
                permanent=grant == "always",
            )
            if grant != "once" and rules.grantable and rules.git_hold is None
            else None
        )
        return _Decided(
            _ALLOW_ONCE,
            line.make(
                "execute", "ask", "user", grant=grant, path_scope=answer.path_scope
            ),
            Settlement("allowed", "user", grant),
            grant=pending_grant,
        )

    async def _rules(
        self, tool: GatedTool, approval: OpenApproval, profile: str | None
    ) -> RuleAnswer:
        try:
            answer = await self.rules.decide(
                tool.route, approval.arguments, profile=profile
            )
        except Exception:
            logger.warning("Permission rules failed; asking the user", exc_info=True)
            return RuleAnswer("ask", grantable=False)
        return _normalize_outside_rules(approval, answer)

    def _mode_of(self, tool: GatedTool) -> ToolMode:
        if tool.gate in {ToolGate.BUILTIN, ToolGate.NEVER}:
            return self.rules.builtin_mode(tool.route)
        return provided_tool_mode(
            tool.route, self.rules.provided_modes, self.rules.provided_default
        )

    async def _profile(self, session_id: str) -> SubagentLookup | None:
        if session_id == self.root_session_id:
            return None
        cached = self._profiles.get(session_id)
        if cached is not None:
            return cached
        # The runtime starts subagents itself, so their first approval can
        # come before the app server has heard of them; do not cache a miss.
        try:
            lookup = await self.transport.subagent_profile(
                self.root_session_id, session_id
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Subagent profile lookup for %s failed; failing closed",
                session_id,
                exc_info=True,
            )
            return UnlistedSubagent()
        if isinstance(lookup, ListedSubagent):
            self._profiles[session_id] = lookup
        return lookup

    def _uses_policy(self) -> bool:
        return self.policy is not None and self.mode.smart_approve()

    def _uses_policy_for(
        self, tool: GatedTool, approval: OpenApproval, rules: RuleAnswer
    ) -> bool:
        if not self._uses_policy() or (
            approval.outside_default_scope and rules.authorized_path is None
        ):
            return False
        # Provided tools explicitly pinned to "ask" route through Vibe's
        # permission resolver and prompt the user directly, never Smart Approve.
        return not (
            tool.gate is ToolGate.PROVIDED
            and pinned_provided_mode(tool.route, self.rules.provided_modes) == "ask"
        )

    def _guard(self, approval: OpenApproval, rules: RuleAnswer) -> Guard | None:
        return guard_of(
            self._gated_call(approval),
            self._rule_outcome(rules, "rules" if rules.decision == "allow" else None),
        )

    def _rule_outcome(
        self, rules: RuleAnswer, allowed_by: Literal["rules", "session_grant"] | None
    ) -> RuleOutcome:
        writable, project = self.rules.roots
        return RuleOutcome(
            allowed_by=allowed_by,
            shell_write_paths=rules.shell_write_paths,
            unplaced_shell_writes=rules.unplaced_shell_writes,
            writable_roots=writable,
            project_roots=project,
            shell_read_allowlisted=rules.shell_read_allowlisted,
            secret_dump=rules.secret_dump,
            powershell=rules.powershell,
            git_hold=rules.git_hold,
        )

    def _gated_call(self, approval: OpenApproval) -> GatedCall:
        return GatedCall(
            session_id=approval.session_id,
            root_session_id=self.root_session_id,
            turn_id=approval.turn_id,
            tool_call_id=approval.tool_call_id,
            tool_name=vibe_tool_name(approval.tool_id),
            tool_id=gated_tool(approval.tool_id, builtin=approval.builtin).route,
            arguments=approval.arguments,
            can_ask_user=self.mode.can_ask_user(),
            resolved_path=approval.resolved_path,
        )

    async def _write(self, line: ApprovalLine) -> None:
        try:
            await self.record(line)
        except Exception:
            logger.warning(
                "Approval of %s not recorded", line.tool_call_id, exc_info=True
            )


_ALLOW_ONCE: Mapping[str, JsonValue] = {"decision": "allow", "scope": "once"}
_ALLOW_ONCE_OUTSIDE_DEFAULT_SCOPE: Mapping[str, JsonValue] = {
    "decision": "allow",
    "scope": "once",
    "allowOutsideDefaultScope": True,
}


def scoped_permissions(
    required_permissions: Sequence[Mapping[str, JsonValue]], path_scope: str | None
) -> list[Mapping[str, JsonValue]]:
    """What a grant covers: the call's permissions, widened to the user's folder scope.

    Only a scope the prompt offered counts (``available_path_scopes``); any
    other falls back to the exact path, so a grant never reaches further than
    what the user was shown.
    """
    permissions = [RequiredPermission.model_validate(p) for p in required_permissions]
    offered = available_path_scopes(permissions)
    if not offered:
        return list(required_permissions)
    scope = next(
        (offer for offer in offered if offer.value == path_scope), PathGrantScope.EXACT
    )
    return [
        p.model_dump(mode="json", by_alias=True)
        for p in scope_required_permissions(permissions, scope)
    ]


_PATH_GRANT_KINDS = frozenset({"path", "paths_under", "reads_under"})


def _allow_once_for(approval: OpenApproval) -> Mapping[str, JsonValue]:
    return (
        _ALLOW_ONCE_OUTSIDE_DEFAULT_SCOPE
        if approval.outside_default_scope
        else _ALLOW_ONCE
    )


def _normalize_outside_rules(approval: OpenApproval, rules: RuleAnswer) -> RuleAnswer:
    if not approval.outside_default_scope or rules.decision == "deny":
        return rules
    resolved_path = approval.resolved_path
    if (
        not resolved_path
        or not resolved_path.strip()
        or rules.authorized_path is None
        or os.path.normcase(rules.authorized_path) != os.path.normcase(resolved_path)
    ):
        return replace(
            rules,
            decision="ask",
            grantable=False,
            authorized_path=None,
            remembered_by=frozenset(),
        )
    normalized = replace(rules, remembered_by=frozenset())
    if normalized.decision == "allow" and not (
        normalized.allow_source == "rule"
        or (
            normalized.allow_source == "session_grant"
            and _PATH_GRANT_KINDS.intersection(
                (normalized.grant_scope_kind or "").split(",")
            )
        )
    ):
        return replace(
            normalized, decision="ask", allow_source=None, grant_scope_kind=None
        )
    return normalized


def _remembers(approval: OpenApproval, rules: RuleAnswer, guard: Guard | None) -> bool:
    return approval.session_id in rules.remembered_by and (
        guard is None or guard.can_remember
    )


def _hold(rules: RuleAnswer, guard: Guard | None) -> RuleAnswer:
    if guard is None or guard.can_remember:
        return rules
    return replace(rules, held_reason=guard.reason)


def _held(
    tool: GatedTool, approval: OpenApproval, rules: RuleAnswer
) -> RuleAnswer | None:
    if rules.decision != "allow":
        return None
    target = _protected_write(tool, approval)
    if target is None:
        return None
    return replace(
        rules, held_reason=protected_write_reason(tool.route, escaped_subject(target))
    )


def _protected_write(tool: GatedTool, approval: OpenApproval) -> str | None:
    return next(
        (
            protected_target(tool.route, arguments)
            for arguments in (approval.arguments, {"path": approval.resolved_path})
            if writes_protected_file(tool.route, arguments)
        ),
        None,
    )


def _asked_reason(rules: RuleAnswer) -> ApprovalReason:
    return "plain_ask" if rules.held_reason is None else "protected_path_guard"


def _deny(reason: str) -> Mapping[str, JsonValue]:
    return {"decision": "deny", "reason": reason}


@dataclass(frozen=True, slots=True)
class _LineFor:
    approval: OpenApproval
    reason: ApprovalReason | None = None
    """The reason of every line made without one: a prompt's, once asked."""

    def make(
        self,
        decision: Literal["execute", "skip"],
        type_: Literal["always", "ask", "never"],
        source: Literal["config", "user", "bypass", "smart", "never"],
        *,
        note: str | None = None,
        grant: Literal["once", "session", "always", "cancel_turn"] | None = None,
        path_scope: str | None = None,
        reason: ApprovalReason | None = None,
        grant_scope_kind: str | None = None,
    ) -> ApprovalLine:
        return ApprovalLine(
            session_id=self.approval.session_id,
            tool_call_id=self.approval.tool_call_id,
            decision=decision,
            type=type_,
            source=source,
            note=note,
            grant=grant,
            path_scope=path_scope,
            reason=reason or self.reason,
            grant_scope_kind=grant_scope_kind,
        )

    def allowed(self, rules: RuleAnswer) -> ApprovalLine:
        """The line of a call the rules allow, with the local runtime's reason."""
        if rules.allow_source == "session_grant":
            return self.make(
                "execute",
                "always",
                "config",
                reason="session_grant_matched",
                grant_scope_kind=rules.grant_scope_kind,
            )
        return self.make("execute", "always", "config", reason="allowlist")


__all__ = [
    "TARGET_PERMISSION_POLICY",
    "USER_DENIAL_REASON",
    "AnswerRejectedError",
    "ApprovalClosedError",
    "ApprovalGate",
    "ApprovalLine",
    "ApprovalPrompts",
    "ApprovalReason",
    "ApprovalRecorder",
    "ApprovalRules",
    "ApprovalTransport",
    "ListedSubagent",
    "OpenApproval",
    "RuleAnswer",
    "SessionMode",
    "SubagentLookup",
    "TurnEndedError",
    "UnlistedSubagent",
    "UserAnswer",
    "vibe_tool_name",
]
