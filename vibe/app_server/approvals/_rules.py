"""``ApprovalRules`` over Vibe's permission resolver, grants and subagent profiles."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import tempfile
from typing import Any, cast

from pydantic import JsonValue

from mistralai_vibe_local_harness.vibe import SessionWorkspace
from mistralai_vibe_local_harness.vibe._permissions import (
    PermissionOutcome,
    PermissionResolver,
)
from vibe.app_server._approval_permissions import (
    escaped_subject,
    exact_call_scopes,
    remembered_scope_kind,
    tool_grant_kind,
)
from vibe.app_server._remembered_approvals import RememberedApprovals, saved_rule_scope
from vibe.app_server._unified_permissions import (
    GrantRecord,
    UnifiedPermissionResolver,
    approved_calls,
)
from vibe.app_server.approvals._tools import ProvidedToolModes, ToolMode
from vibe.app_server.approvals.gate import RuleAnswer
from vibe.app_server.approvals.policy import GitHold
from vibe.app_server.models import GrantScope
from vibe.core.tools.permissions import ApprovedCall
from vibe.permissions import RequiredPermission
from vibe.utils.platform import is_windows


def outside_writable_roots(
    paths: Sequence[Path], workspace: SessionWorkspace
) -> tuple[Path, ...]:
    """The ``paths`` outside ``workspace``'s roots and the temporary directories.

    The local runtime's rule (``_LocalActionState._outside_writable_roots``); a
    test holds the two equal while both exist. The temporary directories are
    the ones a command writes scratch output to (``/tmp``, the per-user
    ``TMPDIR``); nothing there decides what runs later.
    """
    match workspace.path_space:
        case "host":
            temporary = Path(tempfile.gettempdir()).resolve()
            allowed = (
                *(root.expanduser().resolve() for root in workspace.roots),
                # On Windows ``/tmp`` resolves to ``\tmp`` on the current drive,
                # which is no temporary directory; Git Bash's ``/tmp`` arrives as
                # the real temp dir already.
                *(
                    (temporary,)
                    if is_windows()
                    else (Path("/tmp").resolve(), temporary)
                ),
            )
        case "sandbox":
            # Already canonical: resolving them against this host's file system
            # would follow the host's links instead.
            allowed = (*workspace.roots, Path("/tmp"))
    return tuple(
        path for path in paths if not any(path.is_relative_to(root) for root in allowed)
    )


class ResolverApprovalRules:
    """The rules a Session's local runtime asks today, for the approval gate.

    ``profile_resolver`` gives the resolver a subagent profile's calls go
    through (``SubagentPermissions.resolver_for``), or None to have them
    follow the root's rules. A target Session's gate never answers None for a
    named profile: it refuses the calls of a type it cannot read the rules of,
    rather than run them on the root's. ``builtin_modes`` and
    ``provided_modes`` are read on every call, so a configuration change applies
    to the next call; ``resolver`` too, so the next call after a move to another
    folder is judged against the new folder. A call the user approved, and the
    grant the answer saved, are kept in the resolver's permission store and
    listed in ``remembered_approvals`` as one entry, so a revoke ends both.
    ``workspace`` gives the Session's workspace, read on every call: a shell
    write inside it or a temporary directory is dropped from the answer's
    ``shell_write_paths``, as the local runtime drops it.
    """

    def __init__(
        self,
        resolver: Callable[[], UnifiedPermissionResolver],
        *,
        profile_resolver: Callable[[str], PermissionResolver | None],
        builtin_modes: Callable[[], Mapping[str, ToolMode]],
        provided_modes: Callable[[], ProvidedToolModes],
        provided_default: Callable[[], ToolMode],
        roots: Callable[[], tuple[tuple[str, ...], tuple[str, ...]]],
        remembered_approvals: Callable[[], RememberedApprovals] | None = None,
        workspace: Callable[[], SessionWorkspace | None] | None = None,
    ) -> None:
        self._resolver = resolver
        self._profile_resolver = profile_resolver
        self._builtin_modes = builtin_modes
        self._provided_modes = provided_modes
        self._provided_default = provided_default
        self._roots = roots
        self._remembered_approvals = remembered_approvals
        self._workspace = workspace
        # The calls an answer remembered, listed with the grant that follows.
        self._calls_awaiting_grant: dict[
            str, tuple[tuple[ApprovedCall, ...], list[GrantScope]]
        ] = {}

    async def decide(
        self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
    ) -> RuleAnswer:
        outcome = await self._resolve(
            self._resolver().resolve, route, arguments, profile
        )
        workspace = self._workspace() if self._workspace is not None else None
        writes = (
            outcome.shell_write_paths
            if workspace is None
            else outside_writable_roots(outcome.shell_write_paths, workspace)
        )
        return RuleAnswer(
            decision=outcome.decision,
            reason=outcome.reason,
            required_permissions=tuple(
                cast(Mapping[str, JsonValue], permission)
                for permission in outcome.required_permissions
            ),
            shell_write_paths=tuple(str(path) for path in writes),
            unplaced_shell_writes=outcome.unplaced_shell_writes,
            shell_read_allowlisted=outcome.shell_read_allowlisted,
            secret_dump=outcome.secret_dump,
            powershell=outcome.powershell,
            git_hold=(
                GitHold(
                    outcome.git_hold.reason,
                    outcome.git_hold.can_remember,
                    outcome.git_hold.kind,
                )
                if outcome.git_hold is not None
                else None
            ),
            remembered_by=outcome.call_remembered_by | outcome.tool_remembered_by,
            allow_source=outcome.allow_source,
            grant_scope_kind=outcome.grant_scope_kind,
            authorized_path=(
                str(outcome.authorized_path)
                if outcome.authorized_path is not None
                else None
            ),
        )

    async def grant(
        self,
        route: str,
        required_permissions: Sequence[Mapping[str, JsonValue]],
        *,
        permanent: bool,
    ) -> None:
        calls, call_scopes = self._calls_awaiting_grant.pop(route, ((), []))
        try:
            record = await self._resolver().grant(
                route,
                [
                    RequiredPermission.model_validate(permission)
                    for permission in required_permissions
                ],
                permanent=permanent,
            )
        except Exception:
            # The call stays remembered, so it stays listed for a revoke.
            await self._list(GrantRecord(calls=calls), route, call_scopes)
            raise
        scopes = [
            *(saved_rule_scope(rule) for rule in record.saved),
            *(
                GrantScope(
                    kind=remembered_scope_kind(rule),
                    subject=escaped_subject(rule.session_pattern),
                )
                for rule in record.rules
            ),
            *(
                GrantScope(kind=tool_grant_kind(name))
                for name in record.tool_permissions
            ),
        ]
        await self._list(
            record.merged(GrantRecord(calls=calls)),
            route,
            scopes or call_scopes or self._scopes(route),
        )

    async def remember_call(
        self,
        session_id: str,
        route: str,
        arguments: Mapping[str, JsonValue],
        *,
        grant_follows: bool,
    ) -> None:
        if self._resolver().provided_names.is_origin_scoped_client(route):
            # Origin-scoped client tools use explicit per-origin ApprovedRule
            # grants; recording an origin-less ApprovedCall would bypass origin
            # isolation for identical arguments (e.g. `{}` or `{"ref": "e1"}`).
            return
        calls = approved_calls(session_id, route, arguments)
        store = self._resolver().store
        for call in calls:
            store.remember_call(call)
        scopes = exact_call_scopes(route, arguments, home=Path.home())
        # A call whose answer never reached its grant is listed on its own, not
        # under a later answer's grant.
        stale = self._calls_awaiting_grant.pop(route, None)
        if stale is not None and stale[0] != calls:
            await self._list(GrantRecord(calls=stale[0]), route, stale[1])
        if grant_follows:
            self._calls_awaiting_grant[route] = (calls, scopes)
            return
        await self._list(GrantRecord(calls=calls), route, scopes)

    async def _list(
        self, record: GrantRecord, route: str, scopes: list[GrantScope]
    ) -> None:
        if self._remembered_approvals is not None:
            await self._remembered_approvals().remember(
                record, tool_name=route, scopes=scopes
            )

    @staticmethod
    def _scopes(route: str) -> list[GrantScope]:
        return [GrantScope(kind=tool_grant_kind(route))]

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
