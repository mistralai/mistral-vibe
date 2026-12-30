from __future__ import annotations

from dataclasses import dataclass

from vibe.app_server.approvals.policy import GatedCall, RuleOutcome
from vibe.app_server.smart_approve._protected_paths import (
    protected_target,
    protected_write_reason,
)

_FILE_WRITE_TOOLS = frozenset({"file_system.write_file", "file_system.edit"})


@dataclass(frozen=True, slots=True)
class Guard:
    reason: str
    can_remember: bool = False


def guard_of(call: GatedCall, rules: RuleOutcome) -> Guard | None:
    held = _held_change(call, rules)
    if rules.secret_dump is None:
        return held
    dump = secret_dump_reason(call.tool_id, rules.secret_dump)
    if held is None:
        return Guard(dump)
    return Guard(f"{held.reason} {dump}")


def secret_dump_reason(tool_id: str, dump: str) -> str:
    text = printable(dump)
    if tool_id == "file_system.read_file":
        return f"This {text}."
    return f"This command {text}."


def printable(value: object) -> str:
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in str(value)
    )


def _held_change(call: GatedCall, rules: RuleOutcome) -> Guard | None:
    protected = protected_target_of(call, rules)
    if protected is not None:
        return Guard(protected_write_reason(call.tool_id, printable(protected)))
    if rules.shell_write_paths:
        outside = printable(rules.shell_write_paths[0])
        return Guard(f"This writes {outside}, outside the session's writable roots.")
    if rules.unplaced_shell_writes:
        unplaced = printable(rules.unplaced_shell_writes[0])
        return Guard(
            f"This writes {unplaced}, which cannot be checked against the "
            "session's writable roots before it runs."
        )
    if rules.git_hold is not None:
        return Guard(
            printable(rules.git_hold.reason), can_remember=rules.git_hold.can_remember
        )
    return None


def protected_target_of(call: GatedCall, rules: RuleOutcome) -> str | None:
    if rules.allowed_by == "rules" and rules.powershell:
        return None
    named = protected_target(
        call.tool_id,
        call.arguments,
        shell_read_allowlisted=rules.shell_read_allowlisted,
    )
    if named is not None or call.resolved_path is None:
        return named
    if call.tool_id not in _FILE_WRITE_TOOLS:
        return None
    return protected_target(call.tool_id, {"path": call.resolved_path})


__all__ = [
    "Guard",
    "guard_of",
    "printable",
    "protected_target_of",
    "secret_dump_reason",
]
