"""Smart Approve as a ``ToolCallPolicy``: classify a call, then decide it.

A safe call runs on its own and shows why. A risky call the user did not ask for
fails back to the model with the reason, so it can try something safer
(deny-and-continue). It goes to the user instead when the user asked for it,
when it touches a path that decides what runs later or writes outside the
writable roots, when the model repeats a call already denied in this Session,
or after 3 denials in a row or 20 in a Turn. A call the classifier cannot judge
goes to the user right away.

State is per Session and in memory: the deny streak and the Turn's total, reset
on a new Turn, and the calls already denied, kept for the Session. Concurrent
calls classify in parallel; only the short synchronous state update runs under
the Session lock, so the counters stay exact without serialising model calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
import logging
from typing import Final, Protocol

from pydantic import JsonValue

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
from vibe.app_server.smart_approve._classifier import Classifier
from vibe.app_server.smart_approve._prompt import CLASSIFIER_PROMPT_VERSION
from vibe.app_server.smart_approve._protected_paths import (
    protected_target,
    protected_write_reason,
)
from vibe.app_server.smart_approve._request import (
    Classification,
    ClassificationRequest,
    ClassificationTier,
    ClassificationVerdict,
    under_delegation,
)

logger = logging.getLogger(__name__)

DENY_STREAK_LIMIT = 3
DENY_TURN_LIMIT = 20
DENY_CONTINUE_HINT = (
    " If a genuinely safer alternative exists, try it. If none does, repeat this "
    "action -- a repeat asks the user to confirm it, rather than being blocked again."
)
NO_REASON = "Smart approve could not confirm this call is safe."
BROWSER_APPROVAL_REASON = (
    "Browser access uses your logged-in session and requires domain approval."
)
RULES_NOTE = "Auto-approved: allowed by your permission rules"
SESSION_GRANT_NOTE = "Approved earlier this session"
# Process calls that only observe or revoke processes the Session started under
# the ``process.start`` gate; the rules clear them by policy.
_PROCESS_READS = frozenset({"process.output", "process.list", "process.stop"})

AUTO_APPROVED = "auto_approved"
DENY_AND_CONTINUE = "deny_and_continue"
ESCALATED_APPROVED = "escalated_approved"
ESCALATED_DENIED = "escalated_denied"
ESCALATED_TIMED_OUT = "escalated_timed_out"
ESCALATED_HEADLESS_DENIED = "escalated_headless_denied"

_GRANT_NAMES = {
    "once": "approve",
    "session": "approve_for_session",
    "always": "approve_permanently",
}


def _grant_name(settlement: Settlement) -> str | None:
    """The user's answer, as classifications have always named it; None if not asked."""
    if settlement.by != "user":
        return None
    if settlement.decision == "denied":
        return "deny"
    return _GRANT_NAMES.get(settlement.grant) if settlement.grant else None


class ClassificationTelemetry(Protocol):
    def tool_classification(self, properties: Mapping[str, JsonValue]) -> None: ...


type ClassificationRecorder = Callable[
    [GatedCall, Mapping[str, JsonValue]], Awaitable[None]
]
"""Persist a settled call's classification record."""

SMART_APPROVE_FIELD: Final = "smart_approve"
"""The ``tool-calls.jsonl`` field holding a call's classification record, the
key a local Session's tool result carries it under (``_meta``)."""


class SmartApprovePolicy:
    """The ``ToolCallPolicy`` a Session in Smart Approve mode is decided by."""

    def __init__(
        self,
        classifier: Classifier,
        telemetry: ClassificationTelemetry,
        sessions: SmartApproveSessions,
        record: ClassificationRecorder | None = None,
    ) -> None:
        self._classifier = classifier
        self._telemetry = telemetry
        self._sessions = sessions
        self._record = record

    async def decide(
        self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
    ) -> PolicyAnswer:
        state = self._sessions.state(call.session_id)
        if rules.allowed_by == "rules" and call.tool_id in _PROCESS_READS:
            # A process read guards nothing, so it needs no state update, shows
            # no note, and never waits on the lock.
            return PolicyAnswer(Allow(None), None)
        # A call the rules allow that prints a secret file whole is classified
        # like any other, so the guard below sends it to the user.
        held_secret = rules.allowed_by == "rules" and rules.secret_dump is not None
        if rules.allowed_by is not None and not held_secret:
            async with state.lock:
                state.start_turn(call.turn_id)
                pending = self._decide_allowed(state, call, rules)
                return self._finish(state, call, pending)
        if _requires_browser_domain_approval(call):
            # Browser tools share the user's logged-in cookies and sessions,
            # and the classifier does not see the resolved page origin or
            # element labels. Always escalate ungranted browser calls once per
            # domain; once granted, subsequent calls hit `rules.allowed_by`.
            async with state.lock:
                state.start_turn(call.turn_id)
                return self._finish(
                    state,
                    call,
                    _Pending(AskUser(BROWSER_APPROVAL_REASON), classification=None),
                )
        result = await self._classifier.classify(
            ClassificationRequest(
                tool_name=call.tool_name,
                args=call.arguments,
                user_message=facts.last_user_message,
                recent_answers=facts.answers_since_user_message,
                writable_roots=rules.writable_roots,
                project_roots=rules.project_roots,
                delegated=facts.delegated,
            )
        )
        if facts.delegated:
            result = under_delegation(result)
        async with state.lock:
            state.start_turn(call.turn_id)
            pending = self._decide_classified(state, call, rules, result)
            return self._finish(state, call, pending)

    async def settled(self, call: GatedCall, settlement: Settlement) -> None:
        record = await self.settle(call, settlement)
        if record is None or self._record is None:
            return
        try:
            await self._record(call, record)
        except Exception:  # the call is decided; only its record is lost
            logger.warning(
                "Classification of %s not recorded", call.tool_call_id, exc_info=True
            )

    async def settle(
        self, call: GatedCall, settlement: Settlement
    ) -> Mapping[str, JsonValue] | None:
        """``settled``, returning the call's final classification record.

        The record from ``decide`` cannot know how a call sent to the user ended;
        a caller that writes the record after the call ended takes it from here.
        """
        state = self._sessions.existing(call.session_id)
        if state is None:
            return None
        async with state.lock:
            pending = state.pending.pop(call.tool_call_id, None)
            timed_out = call.tool_call_id in state.timed_out_calls
            state.timed_out_calls.discard(call.tool_call_id)
            if pending is None:
                return None
            if (
                timed_out
                and settlement.decision == "denied"
                and settlement.by == "user"
            ):
                settlement = Settlement("denied", "timeout", None)
            if (settlement.by == "user" and settlement.decision == "allowed") or (
                settlement.by == "timeout"
            ):
                state.streak = 0
        if pending.classification is None:
            return None
        outcome = pending.outcome(settlement)
        grant = _grant_name(settlement)
        try:
            self._telemetry.tool_classification(
                pending.telemetry(call, outcome=outcome, grant=grant)
            )
        except Exception:  # telemetry is best-effort
            logger.warning(
                "Failed to publish tool classification telemetry", exc_info=True
            )
        return pending.record(outcome, grant)

    def close_session(self, session_id: str) -> None:
        self._sessions.close(session_id)

    def _finish(
        self, state: _SessionState, call: GatedCall, pending: _Pending
    ) -> PolicyAnswer:
        state.pending[call.tool_call_id] = pending
        return PolicyAnswer(
            pending.decision, pending.record(pending.decided_outcome, None)
        )

    def _decide_allowed(
        self, state: _SessionState, call: GatedCall, rules: RuleOutcome
    ) -> _Pending:
        if rules.allowed_by == "rules":
            protected = _allowed_protected_target(call, rules)
            if protected is not None:
                return _Pending(
                    AskUser(
                        protected_write_reason(call.tool_id, _printable(protected))
                    ),
                    classification=None,
                )
            if rules.git_hold is not None:
                return _Pending(
                    AskUser(_printable(rules.git_hold.reason)), classification=None
                )
            state.streak = 0
            return _Pending(Allow(RULES_NOTE), classification=None)
        if rules.git_hold is not None and not rules.git_hold.can_remember:
            return _Pending(
                AskUser(_printable(rules.git_hold.reason)), classification=None
            )
        state.streak = 0
        granted = Classification(
            verdict=ClassificationVerdict.ALLOW,
            tier=ClassificationTier.SESSION,
            reason="",
        )
        return _Pending(Allow(SESSION_GRANT_NOTE), classification=granted)

    def _decide_classified(
        self,
        state: _SessionState,
        call: GatedCall,
        rules: RuleOutcome,
        result: Classification,
    ) -> _Pending:
        guarded = _guarded_reason(call, rules)
        if guarded is not None and result.verdict == ClassificationVerdict.ALLOW:
            result = replace(
                result, verdict=ClassificationVerdict.PROMPT, reason=guarded
            )
        if result.verdict == ClassificationVerdict.ALLOW:
            state.streak = 0
            note = f"Auto-approved: {result.reason}" if result.reason else None
            return _Pending(Allow(note), classification=result)
        reason = result.reason or NO_REASON
        if guarded is not None and reason != guarded:
            reason = _also(reason, guarded)
        if result.verdict == ClassificationVerdict.ERROR:
            return _Pending(AskUser(reason), classification=result)
        state.streak += 1
        state.turn_total += 1
        key = _call_key(call)
        repeat = key in state.denied
        state.denied.add(key)
        if (
            guarded is not None
            or result.user_authorized
            or repeat
            or state.streak >= DENY_STREAK_LIMIT
            or state.turn_total >= DENY_TURN_LIMIT
        ):
            return _Pending(AskUser(reason), classification=result)
        return _Pending(
            Deny(f"Smart approve blocked this action: {reason}.{DENY_CONTINUE_HINT}"),
            classification=result,
        )


class SmartApproveSessions:
    """The per-Session state, shared by every policy built for one Session tree.

    A Session's config is derived again on every change (a mode switch, say),
    and each derivation builds its own policy; the counters must outlive them.
    """

    def __init__(self) -> None:
        self._states: dict[str, _SessionState] = {}

    def share(self, other: SmartApproveSessions) -> None:
        """Keep the same counters as ``other``: a context rebuilt for a live Session."""
        self._states = other._states

    def state(self, session_id: str) -> _SessionState:
        return self._states.setdefault(session_id, _SessionState())

    def existing(self, session_id: str) -> _SessionState | None:
        return self._states.get(session_id)

    def close(self, session_id: str) -> None:
        self._states.pop(session_id, None)

    def mark_timed_out(self, session_id: str, tool_call_id: str) -> None:
        state = self._states.get(session_id)
        if state is not None:
            state.timed_out_calls.add(tool_call_id)

    def unmark_timed_out(self, session_id: str, tool_call_id: str) -> None:
        state = self._states.get(session_id)
        if state is not None:
            state.timed_out_calls.discard(tool_call_id)


@dataclass
class _SessionState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn_id: str | None = None
    streak: int = 0
    turn_total: int = 0
    denied: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    pending: dict[str, _Pending] = field(default_factory=dict[str, "_Pending"])
    timed_out_calls: set[str] = field(default_factory=set[str])

    def start_turn(self, turn_id: str) -> None:
        if turn_id == self.turn_id:
            return
        self.turn_id = turn_id
        self.streak = 0
        self.turn_total = 0
        # A call of an earlier Turn that never settled (its Turn was interrupted
        # while the user was asked) never will.
        self.pending.clear()
        self.timed_out_calls.clear()


@dataclass(frozen=True, slots=True)
class _Pending:
    decision: Allow | Deny | AskUser
    classification: Classification | None

    @property
    def decided_outcome(self) -> str | None:
        """The outcome known at decision time; a call sent to the user has none yet."""
        match self.decision:
            case Allow():
                return AUTO_APPROVED
            case Deny():
                return DENY_AND_CONTINUE
            case AskUser():
                return None

    def outcome(self, settlement: Settlement) -> str:
        if isinstance(self.decision, Allow):
            return AUTO_APPROVED
        if isinstance(self.decision, Deny):
            return DENY_AND_CONTINUE
        if settlement.by == "headless":
            return ESCALATED_HEADLESS_DENIED
        if settlement.by == "timeout":
            return ESCALATED_TIMED_OUT
        if settlement.decision == "allowed":
            return ESCALATED_APPROVED
        return ESCALATED_DENIED

    def record(
        self, outcome: str | None, grant: str | None
    ) -> Mapping[str, JsonValue] | None:
        result = self.classification
        if result is None:
            return None
        return {
            "verdict": result.verdict.value,
            "outcome": outcome,
            "reason": result.reason,
            "error": result.error,
            "risk_level": result.risk_level,
            "user_authorization": result.user_authorization,
            "approval_grant": grant,
            "tier": result.tier.value,
            "classifier_model": result.model,
            "classifier_prompt_version": CLASSIFIER_PROMPT_VERSION,
            "latency_ms": round(result.latency_ms, 1),
        }

    def telemetry(
        self, call: GatedCall, *, outcome: str, grant: str | None
    ) -> Mapping[str, JsonValue]:
        result = self.classification
        assert result is not None
        properties: dict[str, JsonValue] = {
            "tool_name": call.tool_name,
            "verdict": result.verdict.value,
            "tier": result.tier.value,
            # An error's reason quotes the provider; analytics takes error_type only.
            "reason": ""
            if result.verdict == ClassificationVerdict.ERROR
            else result.reason[:200],
            "outcome": outcome,
            "escalated": outcome.startswith("escalated"),
            "latency_ms": result.latency_ms,
            "classifier_model": result.model,
            "classifier_prompt_version": CLASSIFIER_PROMPT_VERSION,
            "risk_level": result.risk_level,
            "user_authorization": result.user_authorization,
            "approval_grant": grant,
            "error_type": result.error_type,
            "turn_id": call.turn_id,
            "call_id": call.tool_call_id,
        }
        return {key: value for key, value in properties.items() if value is not None}


def _requires_browser_domain_approval(call: GatedCall) -> bool:
    return call.tool_name.startswith("browser.") or call.tool_id.startswith("browser.")


def _guarded_reason(call: GatedCall, rules: RuleOutcome) -> str | None:
    """Why this call must reach the user whatever the classifier says, if it must.

    A path that decides what runs later turns one approved call into arbitrary
    future execution. A shell write outside the writable roots goes to the user
    as a file-tool write there would: the classifier reads a command as text. So
    does a write the Host cannot place before the command runs.
    """
    write_guard = _write_guard(call, rules)
    # Held for a write, the user still learns the call prints secrets.
    dump_guard = (
        _secret_dump_reason(call.tool_id, rules.secret_dump)
        if rules.secret_dump is not None
        else None
    )
    return " ".join(reason for reason in (write_guard, dump_guard) if reason) or None


def _write_guard(call: GatedCall, rules: RuleOutcome) -> str | None:
    protected = protected_target(
        call.tool_id,
        call.arguments,
        shell_read_allowlisted=rules.shell_read_allowlisted,
    )
    if protected is not None:
        return protected_write_reason(call.tool_id, _printable(protected))
    if rules.shell_write_paths:
        outside = rules.shell_write_paths[0]
        return (
            f"This writes {_printable(outside)}, outside the session's writable roots."
        )
    if rules.unplaced_shell_writes:
        unplaced = rules.unplaced_shell_writes[0]
        return (
            f"This writes {_printable(unplaced)}, which cannot be checked against "
            "the session's writable roots before it runs."
        )
    if rules.git_hold is not None:
        return _printable(rules.git_hold.reason)
    return None


def _allowed_protected_target(call: GatedCall, rules: RuleOutcome) -> str | None:
    """What a call the rules allow writes that decides what runs later. A POSIX
    line off the read allowlist goes through main's whole-line scan; PowerShell
    runs as on main, which never guarded an allowed call.
    """
    if rules.powershell:
        return None
    return protected_target(
        call.tool_id,
        call.arguments,
        shell_read_allowlisted=rules.shell_read_allowlisted,
    )


def _also(reason: str, guarded: str) -> str:
    """The classifier's reason, then a guard's that holds the call too."""
    lead = reason.rstrip()
    if not lead.endswith((".", "!", "?")):
        lead += "."
    if guarded.startswith("This "):
        guarded = "t" + guarded[1:]
    return f"{lead} Also: {guarded}"


def _secret_dump_reason(tool_name: str, dump: str) -> str:
    """Why a call touching ``dump`` goes to the user."""
    text = _printable(dump)
    if tool_name == "file_system.read_file":
        return f"This {text}."
    return f"This command {text}."


def _printable(value: object) -> str:
    """``value`` with control characters escaped, so it cannot drive a terminal."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in str(value)
    )


def _call_key(call: GatedCall) -> tuple[str, str]:
    """One exact call, byte for byte: a rephrased retry is not a repeat."""
    payload = json.dumps(dict(call.arguments), sort_keys=True, ensure_ascii=False)
    return call.tool_name, hashlib.sha256(payload.encode("utf-8")).hexdigest()


__all__ = [
    "BROWSER_APPROVAL_REASON",
    "SMART_APPROVE_FIELD",
    "ClassificationRecorder",
    "ClassificationTelemetry",
    "SmartApprovePolicy",
    "SmartApproveSessions",
]
