"""``ApprovalRules`` over Vibe's permission resolver, grants and subagent profiles."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from pydantic import JsonValue

from mistralai_vibe_local_harness.vibe._permissions import (
    PermissionOutcome,
    PermissionResolver,
)
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server.approvals._tools import ProvidedToolModes, ToolMode
from vibe.app_server.approvals.gate import RuleAnswer
from vibe.permissions import RequiredPermission


class ResolverApprovalRules:
    """The rules a Session's local runtime asks today, for the approval gate.

    ``profile_resolver`` gives the resolver a subagent profile's calls go
    through (``SubagentPermissions.resolver_for``), or None for an unknown
    profile, whose calls then follow the root's rules. ``builtin_modes`` and
    ``provided_modes`` are read on every call, so a configuration change applies
    to the next call.
    """

    def __init__(
        self,
        resolver: UnifiedPermissionResolver,
        *,
        profile_resolver: Callable[[str], PermissionResolver | None],
        builtin_modes: Callable[[], Mapping[str, ToolMode]],
        provided_modes: Callable[[], ProvidedToolModes],
        provided_default: Callable[[], ToolMode],
        roots: Callable[[], tuple[tuple[str, ...], tuple[str, ...]]],
    ) -> None:
        self._resolver = resolver
        self._profile_resolver = profile_resolver
        self._builtin_modes = builtin_modes
        self._provided_modes = provided_modes
        self._provided_default = provided_default
        self._roots = roots

    async def decide(
        self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
    ) -> RuleAnswer:
        outcome = await self._resolve(self._resolver.resolve, route, arguments, profile)
        return RuleAnswer(
            decision=outcome.decision,
            reason=outcome.reason,
            required_permissions=tuple(
                cast(Mapping[str, JsonValue], permission)
                for permission in outcome.required_permissions
            ),
            shell_write_paths=tuple(str(path) for path in outcome.shell_write_paths),
            unplaced_shell_writes=outcome.unplaced_shell_writes,
            shell_read_allowlisted=outcome.shell_read_allowlisted,
            secret_dump=outcome.secret_dump,
            powershell=outcome.powershell,
        )

    async def grant(
        self,
        route: str,
        required_permissions: Sequence[Mapping[str, JsonValue]],
        *,
        permanent: bool,
    ) -> None:
        await self._resolver.grant(
            route,
            [
                RequiredPermission.model_validate(permission)
                for permission in required_permissions
            ],
            permanent=permanent,
        )

    def builtin_mode(self, route: str) -> ToolMode:
        return self._builtin_modes().get(route, "ask")

    @property
    def provided_modes(self) -> ProvidedToolModes:
        return self._provided_modes()

    @property
    def provided_default(self) -> ToolMode:
        return self._provided_default()

    @property
    def roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return self._roots()

    async def _resolve(
        self,
        session_resolver: PermissionResolver,
        route: str,
        arguments: Mapping[str, JsonValue],
        profile: str | None,
    ) -> PermissionOutcome:
        resolver = (
            self._profile_resolver(profile) if profile is not None else None
        ) or session_resolver
        return await resolver(route, cast(dict[str, Any], dict(arguments)))


__all__ = ["ResolverApprovalRules"]
