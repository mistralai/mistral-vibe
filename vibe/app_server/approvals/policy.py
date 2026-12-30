"""The contract between the approval gate and a tool call policy such as Smart Approve.

Types only, no policy. The gate (target runtime) or the local adapter (local
runtime) runs Vibe's permission rules and grants first, then consults the
Session's ``ToolCallPolicy`` when its mode asks for one. Neither side imports
the other: the Session's wiring injects the policy.

What the caller guarantees to a policy:

- A rule ``deny`` settles the call without ``decide``.
- ``decide`` is called only while the Session's current mode uses the policy,
  read again on every call.
- ``Allow`` answers the runtime "allow once", ``Deny`` denies with its reason,
  ``AskUser`` asks the user with its reason, or denies with it when
  ``GatedCall.can_ask_user`` is False.
- ``settled`` is called once: after the runtime accepted the answer, or after
  the user's "cancel the Turn" interrupted the Turn (``denied`` by ``user``).
- ``decide`` is cancelled when the runtime closes the approval first (a Turn
  interrupt, a timeout); no ``settled`` follows.
- An exception from ``decide`` is treated as ``AskUser``.
- The caller keeps the "for this Session" and "always" grants.
- ``close_session`` is called, for the root and every subagent Session the
  caller saw, when the root Session closes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import JsonValue


@dataclass(frozen=True, slots=True)
class GatedCall:
    """One tool call waiting for an approval decision."""

    session_id: str
    """The root or subagent Session that made the call."""
    root_session_id: str
    turn_id: str
    tool_call_id: str
    """The model's call ID, the key of the call's ``tool-calls.jsonl`` line."""
    tool_name: str
    """The name the classifier sees: ``bash``, ``write_file``, ``server.tool`` for MCP.

    Derived from the runtime's stable tool ID, since builtin approvals carry no
    model-visible name.
    """
    tool_id: str
    """The runtime's stable tool ID (``file_system.write_file``): what the
    guards on protected paths and secret prints know a tool by."""
    arguments: Mapping[str, JsonValue]
    can_ask_user: bool
    """False for headless runs, where nobody can answer a prompt."""
    resolved_path: str | None = None
    """Canonical path opened by a file tool, when the runtime resolved one."""


@dataclass(frozen=True, slots=True)
class GitHold:
    reason: str
    can_remember: bool = False
    kind: Literal["risky_push", "skipped_hooks"] = "risky_push"


@dataclass(frozen=True, slots=True)
class RuleOutcome:
    """What Vibe's permission rules and grants said, before any policy."""

    allowed_by: Literal["rules", "session_grant"] | None
    """``None`` when the rules say "ask"."""
    shell_write_paths: tuple[str, ...]
    """Files a shell command's redirects write, where Vibe can place them,
    outside the writable roots and the temporary directories: the rules have
    already dropped the others."""
    unplaced_shell_writes: tuple[str, ...]
    """Redirect targets Vibe cannot place before the shell runs."""
    writable_roots: tuple[str, ...]
    project_roots: tuple[str, ...]
    shell_read_allowlisted: bool = False
    """Whether Vibe matched the shell line to its read-only allowlist."""
    secret_dump: str | None = None
    """Full predicate describing what the call prints, changes, or reads that
    often holds secrets — completing ``"This command ..."`` or ``"This ..."``
    (for example ``"prints all of ..."``, ``"changes ..."``,
    ``"reads all of ..."``); ``None`` when nothing."""
    powershell: bool = False
    """The shell line is PowerShell, which main's whole-line scan cannot read."""
    git_hold: GitHold | None = None


@dataclass(frozen=True, slots=True)
class ConversationFacts:
    """What a policy may read of the conversation, nothing more."""

    last_user_message: str | None
    """The last user message; for a subagent, its task message."""
    answers_since_user_message: tuple[str, ...]
    """The user's answers to ``ask_user_question`` since that message."""
    delegated: bool = False
    """The request is a brief a parent or starter session wrote for its user."""


@dataclass(frozen=True, slots=True)
class Allow:
    note: str | None
    """The approval note shown with the call; None shows nothing."""


@dataclass(frozen=True, slots=True)
class Deny:
    reason: str
    """What the model reads in place of the call's result."""


@dataclass(frozen=True, slots=True)
class AskUser:
    reason: str
    """Shown in the approval prompt."""


type PolicyDecision = Allow | Deny | AskUser


@dataclass(frozen=True, slots=True)
class PolicyAnswer:
    decision: PolicyDecision
    record: Mapping[str, JsonValue] | None
    """The policy's own per-call value, or None when it recorded nothing."""


@dataclass(frozen=True, slots=True)
class Settlement:
    """What finally happened to a call, once the runtime accepted the answer."""

    decision: Literal["allowed", "denied"]
    by: Literal["policy", "user", "headless", "timeout"]
    grant: Literal["once", "session", "always"] | None
    """The user's approval scope; None when the user did not approve."""


class ToolCallPolicy(Protocol):
    async def decide(
        self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
    ) -> PolicyAnswer: ...

    async def settled(self, call: GatedCall, settlement: Settlement) -> None: ...

    def close_session(self, session_id: str) -> None: ...


__all__ = [
    "Allow",
    "AskUser",
    "ConversationFacts",
    "Deny",
    "GatedCall",
    "GitHold",
    "PolicyAnswer",
    "PolicyDecision",
    "RuleOutcome",
    "Settlement",
    "ToolCallPolicy",
]
