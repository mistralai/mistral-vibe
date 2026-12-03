from __future__ import annotations

import asyncio
import fnmatch
from typing import NamedTuple

from vibe.core.tools.models import (
    ApprovedRule,
    PermissionContext as PermissionContext,
    PermissionScope as PermissionScope,
    RequiredPermission,
    ToolPermission,
)
from vibe.permissions import (
    PathGrantScope,
    parse_path_grant_pattern,
    path_grant_reads_only,
    path_pattern_matches,
)


def wildcard_match(text: str, pattern: str) -> bool:
    """If pattern ends with " *", trailing args are optional (match with or without)."""
    if fnmatch.fnmatch(text, pattern):
        return True
    if pattern.endswith(" *") and fnmatch.fnmatch(text, pattern[:-2]):
        return True
    return False


def _widened(pattern: str) -> bool:
    """A grant reaching past one file: a secret file under it is still asked about."""
    parsed = parse_path_grant_pattern(pattern)
    return parsed is not None and (
        parsed[0] is PathGrantScope.DIRECTORY_RECURSIVE
        or path_grant_reads_only(pattern)
    )


class ApprovedCall(NamedTuple):
    """A call one session's user approved "for this session" or "always".

    ``args_hash`` names the exact call by the runtime's key; empty, it stands
    for every call of a provided tool, which has no patterns to scope a grant.
    """

    session_id: str
    tool_name: str
    args_hash: str


class PermissionStore:
    def __init__(self) -> None:
        self._rules: list[ApprovedRule] = []
        self._tool_permissions: dict[str, ToolPermission] = {}
        self._approved_calls: set[ApprovedCall] = set()
        self.lock = asyncio.Lock()

    def reset(self) -> None:
        """Drop all session-scoped approvals so they never leak across sessions."""
        self._rules.clear()
        self._tool_permissions.clear()
        self._approved_calls.clear()

    def add_rule(self, rule: ApprovedRule) -> None:
        self._rules.append(rule)

    def remove_rule(self, rule: ApprovedRule) -> None:
        if rule in self._rules:
            self._rules.remove(rule)

    def covers(self, tool_name: str, rp: RequiredPermission) -> bool:
        return self.covering_rule(tool_name, rp) is not None

    def covering_rule(
        self, tool_name: str, rp: RequiredPermission
    ) -> ApprovedRule | None:
        def matches(rule: ApprovedRule) -> bool:
            if rp.scope is PermissionScope.OUTSIDE_DIRECTORY:
                if rp.secret and _widened(rule.session_pattern):
                    return False
                return path_pattern_matches(
                    rp.invocation_pattern, rule.session_pattern
                ) and (rp.reads_only or not path_grant_reads_only(rule.session_pattern))
            if rule.reads_only and not rp.reads_only:
                return False
            if rp.literal or rule.literal:
                return rule.session_pattern == rp.invocation_pattern
            return wildcard_match(rp.invocation_pattern, rule.session_pattern)

        return next(
            (
                rule
                for rule in self._rules
                if rule.tool_name == tool_name
                and rule.scope == rp.scope
                and matches(rule)
            ),
            None,
        )

    def set_tool_permission(self, tool_name: str, permission: ToolPermission) -> None:
        self._tool_permissions[tool_name] = permission

    def clear_tool_permission(self, tool_name: str) -> None:
        self._tool_permissions.pop(tool_name, None)

    def remember_call(self, call: ApprovedCall) -> None:
        self._approved_calls.add(call)

    def forget_call(self, call: ApprovedCall) -> None:
        self._approved_calls.discard(call)

    def sessions_remembering(self, tool_name: str, args_hash: str) -> frozenset[str]:
        """The sessions that approved this call; ``args_hash`` empty: every call
        of the tool.
        """
        return frozenset(
            call.session_id
            for call in self._approved_calls
            if (call.tool_name, call.args_hash) == (tool_name, args_hash)
        )

    def get_tool_permission(self, tool_name: str) -> ToolPermission | None:
        return self._tool_permissions.get(tool_name)
