"""The seam a Host uses to decide ``classify`` tool calls itself.

A tool whose mode is ``"classify"`` is decided per call rather than by a fixed
mode. When a Host binds a ``ToolPolicy``, the policy makes that decision and the
Runtime keeps everything around it: the permission resolver runs first, a
resolver ``deny`` never reaches the policy, the Runtime asks the human when the
policy says so, keeps the human's session grants, and writes the outcome onto
the tool result.

The Runtime calls ``decide`` for every call the resolver does not deny, then
``settled`` once the call is allowed or denied. A ``decide`` the Turn interrupts
is cancelled and gets no ``settled``. An exception from ``decide`` asks the
human; no failure path runs the tool without someone deciding it may.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Literal, Protocol

from mistralai_vibe_local_harness.protocol import (
    RustMessage,
    RustTextContentBlock,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject


@dataclass(frozen=True, slots=True)
class ToolPolicyCall:
    """One call the policy decides."""

    session_id: str
    turn_id: str
    call_id: str
    tool_name: str
    """The name the call is published under: a builtin's name, or ``group.tool``."""
    arguments: JsonObject
    can_ask_user: bool
    """False when no responder can answer a prompt."""


@dataclass(frozen=True, slots=True)
class ToolPolicyRules:
    """What the resolver and the human's session grants said about the call."""

    allowed_by: Literal["rules", "session_grant"] | None
    """``None`` when the resolver said ``ask`` and no session grant covers the call."""
    shell_write_paths: tuple[str, ...]
    """Files a shell command's redirects write outside the writable roots and the
    temporary directories."""
    unplaced_shell_writes: tuple[str, ...]
    """Redirect targets the Host cannot place before the shell runs."""
    writable_roots: tuple[str, ...]
    project_roots: tuple[str, ...]
    """The writable roots that are source checkouts."""
    shell_read_allowlisted: bool = False
    """Whether the Host matched the shell line to its read-only allowlist."""
    secret_dump: str | None = None
    """What the call prints, or a file read returns, whole that often holds
    secrets; ``None`` when nothing."""
    powershell: bool = False
    """The shell line is PowerShell, which main's whole-line scan cannot read."""


@dataclass(frozen=True, slots=True)
class ToolPolicyFacts:
    """What the policy may read of the conversation, nothing more."""

    last_user_message: str | None
    answers_since_user_message: tuple[str, ...]
    """Answers to ``ask_user_question`` since the last user message."""


@dataclass(frozen=True, slots=True)
class ToolPolicyAllow:
    note: str | None
    """Shown with the call's result; never sent to the model."""


@dataclass(frozen=True, slots=True)
class ToolPolicyDeny:
    reason: str
    """What the model reads in place of the call's result."""


@dataclass(frozen=True, slots=True)
class ToolPolicyAskUser:
    reason: str
    """Shown in the approval prompt, and read by the model if the human denies."""
    approved_note: str | None
    """Shown with the call's result if the human approves."""


type ToolPolicyDecision = ToolPolicyAllow | ToolPolicyDeny | ToolPolicyAskUser


@dataclass(frozen=True, slots=True)
class ToolPolicySettlement:
    decision: Literal["allowed", "denied"]
    by: Literal["policy", "user", "headless"]
    grant: Literal["once", "session", "always"] | None
    """The human's approval scope; None when the human did not approve."""


class ToolPolicy(Protocol):
    async def decide(
        self, call: ToolPolicyCall, rules: ToolPolicyRules, facts: ToolPolicyFacts
    ) -> ToolPolicyDecision: ...

    async def settled(
        self, call: ToolPolicyCall, settlement: ToolPolicySettlement
    ) -> JsonObject | None:
        """Return the record to keep on the tool result, if any."""
        ...


def call_key(tool_name: str, arguments: JsonObject) -> tuple[str, str]:
    """One exact call: the tool and a hash of its arguments.

    It scopes what a human's session grant covers to the arguments they saw.
    """
    payload = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    return tool_name, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def conversation_facts(messages: Sequence[RustMessage]) -> ToolPolicyFacts:
    return ToolPolicyFacts(
        last_user_message=recent_user_message(messages),
        answers_since_user_message=tuple(recent_clarifications(messages)),
    )


_CLARIFICATION_TOOL_NAME = "ask_user_question"


def recent_user_message(messages: Sequence[RustMessage]) -> str | None:
    for message in reversed(messages):
        if isinstance(message, RustUserMessage):
            return _content_text(message.content) or None
    return None


def recent_clarifications(messages: Sequence[RustMessage]) -> list[str]:
    """Clarification answers the user gave since the last user message.

    Only answers to the clarification tool are included; arbitrary tool results
    and assistant free text never are.
    """
    answers: list[str] = []
    for message in messages:
        if isinstance(message, RustUserMessage):
            answers = []
        elif (
            isinstance(message, RustToolMessage)
            and message.name == _CLARIFICATION_TOOL_NAME
        ):
            if text := _content_text(message.content):
                answers.append(text)
    return answers


def _content_text(content: Sequence[object]) -> str:
    return "\n".join(
        block.text for block in content if isinstance(block, RustTextContentBlock)
    )


__all__ = [
    "ToolPolicy",
    "ToolPolicyAllow",
    "ToolPolicyAskUser",
    "ToolPolicyCall",
    "ToolPolicyDecision",
    "ToolPolicyDeny",
    "ToolPolicyFacts",
    "ToolPolicyRules",
    "ToolPolicySettlement",
    "call_key",
    "conversation_facts",
    "recent_clarifications",
    "recent_user_message",
]
