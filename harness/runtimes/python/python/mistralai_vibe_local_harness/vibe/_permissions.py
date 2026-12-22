"""The seam a Host uses to scope one gated tool call's approval.

``tool_modes`` answers a question about a *tool*: may it run at all, and must it
ask first. It cannot answer a question about a *call* — ``npm test`` and
``rm -rf /`` share one ``file_system.bash`` mode between them, so a grant
recorded against the mode is a grant against every command.

A Host that wants finer grain binds a resolver. The Runtime asks it only when
the mode already says ``ask``: catalogue absence and a configured ``deny``
outrank anything a Host would widen, and an ``allow`` has nothing left to
decide. It is asked with the name the call is published under: a builtin's name,
or a provided tool's full route (``group.tool``). With no resolver bound the mode
stands on its own, so the seam is additive.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe._tool_policy import call_key


@dataclass(frozen=True, slots=True)
class GitHold:
    """A git call the Host sends to the user whatever the classifier or a grant says."""

    reason: str
    """The case, as the user reads it in the prompt."""

    can_remember: bool = False
    """Whether the answer may cover a repeat of this exact call for the session."""

    kind: Literal["risky_push", "skipped_hooks"] = "risky_push"
    """What the hold is about, as approval analytics count it."""


@dataclass(frozen=True, slots=True)
class PermissionOutcome:
    """What a Host's resolver says about one gated tool call."""

    decision: Literal["allow", "ask", "deny"]

    required_permissions: tuple[JsonObject, ...] = ()

    reason: str | None = None
    """Why a ``deny`` was refused, surfaced to the model in the tool failure."""

    authorized_path: Path | None = None
    """The resolved path this call was cleared for, for a file tool.

    Execution acts on it rather than resolving the argument again, and honours
    it outside the workspace roots. That is how a Host grant reaches the tool.
    """

    shell_write_paths: tuple[Path, ...] = ()
    """Resolved files a shell command's redirects write, where the Host places them.

    Only targets named from a root whose spelling has one meaning are listed:
    nothing the shell can change before opening them (a ``cd``, ``HOME``, a
    variable) moves those. Under ``classify`` such a write outside the writable
    roots and the temporary directories always goes to the user. A write made by
    the program itself (``cp``, ``tee``) or to a relative target is not in it.
    """

    shell_read_allowlisted: bool = False
    """Whether the Host matched the whole shell line to its read-only
    allowlist (``vibe.core.tools.builtins._shell_read_allowlist``); false
    for any other line. The protected-path guard leaves an allowlisted read to
    the classifier and judges every other line with main's whole-line scan.
    """

    secret_dump: str | None = None
    """Full predicate describing what a shell command prints or changes, or
    what a file read returns, that often holds secrets — completing
    ``"This command ..."`` or ``"This ..."`` (for example ``"prints all of ..."``,
    ``"changes ..."``, ``"reads all of ..."``); ``None`` when nothing.

    Under ``classify`` such a call always goes to the user, whatever the
    classifier or the Host's own rules say.
    """

    powershell: bool = False
    """The shell line is PowerShell, which no reader here parses: it is never
    on the read allowlist, and a line the Host's rules allow runs as on main.
    """

    unplaced_shell_writes: tuple[str, ...] = ()
    """Redirect targets from a root, as written, that the Host cannot place.

    The shell decides where they land only when it runs: the spelling needs
    expanding, names a mapping the Host does not read, or the command is not
    read the way the shell reads it. Under ``classify`` any of them sends the
    call to the user.
    """

    git_hold: GitHold | None = None
    """A git call in this shell call that is asked about even when allowed."""

    allow_source: Literal["rule", "session_grant"] | None = None
    """What cleared an ``allow``: a configured rule, or an answer given earlier
    in the session. Reported to analytics only; it never changes the decision."""

    grant_scope_kind: str | None = None
    """For a ``session_grant`` allow, the kind of call that answer covers, such
    as ``reads_under`` or ``command_prefix``."""

    call_remembered_by: frozenset[str] = frozenset()
    """The sessions whose user approved this exact call earlier, "for this
    session" or "always", by ``exact_call_key``. The Host keeps these answers;
    the runtime keeps none."""

    tool_remembered_by: frozenset[str] = frozenset()
    """The sessions whose user approved every call of this provided tool
    earlier: a provided tool has no patterns to scope a grant to arguments."""


def exact_call_key(tool_name: str, arguments: JsonObject) -> tuple[str, str]:
    """One exact call as the runtime checks it: the published tool name and a
    hash of its arguments, without a bash ``description``, which the model
    writes for the user.
    """
    if tool_name == "file_system.bash" and "description" in arguments:
        arguments = {
            key: value for key, value in arguments.items() if key != "description"
        }
    return call_key(tool_name, arguments)


ALWAYS_ASK = PermissionOutcome(decision="ask")
"""The outcome for an unbound resolver: keep whatever the mode already decided."""


type PermissionResolver = Callable[[str, JsonObject], Awaitable[PermissionOutcome]]
"""Resolve one call, by its published tool name and arguments."""


type RefusalUnderBypass = Callable[[str, JsonObject], Awaitable[str | None]]


def approval_mode[ModeT: str](
    mode: ModeT, *, bypass_approval: bool
) -> ModeT | Literal["allow"]:
    """The mode a gated call runs under once the session's bypass is applied.

    ``bypass_approval`` turns an ``ask`` into ``allow``; any other mode stands.
    The resolver refines only what is still ``ask``.
    """
    if mode == "ask" and bypass_approval:
        return "allow"
    return mode


__all__ = [
    "ALWAYS_ASK",
    "GitHold",
    "PermissionOutcome",
    "PermissionResolver",
    "RefusalUnderBypass",
    "approval_mode",
    "exact_call_key",
]
