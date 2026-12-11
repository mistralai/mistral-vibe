"""Decide a declared subagent's calls under its profile's rules and its session's.

A profile narrows a tool per call: ``[tools.read_file] denylist`` refuses some
paths, ``[tools.bash] allowlist`` runs some commands unattended, ``permission =
"ask"`` prompts for a tool the session runs freely. The Runtime's ceiling holds
one allow/ask/deny per tool, so it cannot carry any of that. The per-call half is
answered here, with the same resolver the session uses, read against the
profile's configuration.

The session's own answer still applies. A profile is a point inside the session's
envelope, as its ceiling is: it can refuse or prompt for what the session allows,
never allow what the session refuses or prompts for. Profiles can come from
plugins, and none of them is a grant.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from mistralai_vibe_local_harness.vibe._permissions import (
    PermissionOutcome,
    PermissionResolver,
)
from vibe.app_server._unified_permissions import (
    _SCOPED_CLIENT_PREFLIGHT_CACHE,
    PermissionConfig,
    UnifiedPermissionResolver,
)
from vibe.core.agents.registry import apply_profile_overrides
from vibe.core.config import VibeConfigSchema
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.tools.manager import ToolManager

type ToolsFactory = Callable[[Callable[[], VibeConfigSchema]], ToolManager]


def narrower(
    session: PermissionOutcome, profile: PermissionOutcome
) -> PermissionOutcome:
    """The stricter of two answers about one call.

    A refusal beats a prompt and a prompt beats a pass. Two prompts become one
    asking for both scopes, so the user's answer covers both sides. A prompt for
    the whole tool already covers any scope, so it is kept as is.
    """
    match session.decision, profile.decision:
        case ("deny", _) | ("ask", "allow"):
            return session
        case (_, "deny") | ("allow", _):
            return profile
        case _:
            return _both_prompts(session, profile)


def _both_prompts(
    session: PermissionOutcome, profile: PermissionOutcome
) -> PermissionOutcome:
    if not session.required_permissions:
        return session
    if not profile.required_permissions:
        return profile
    extra = tuple(
        required
        for required in profile.required_permissions
        if required not in session.required_permissions
    )
    return replace(
        session, required_permissions=(*session.required_permissions, *extra)
    )


class SubagentPermissions:
    """Builds the per-call resolver each declared subagent profile runs under."""

    def __init__(
        self,
        session: UnifiedPermissionResolver,
        config: ConfigOrchestrator[VibeConfigSchema],
        tools_for: ToolsFactory,
        cwd: Callable[[], Path] | None = None,
        web_fetch_source_of: Callable[
            [str | None], Literal["local", "connector", "off"]
        ]
        | None = None,
    ) -> None:
        self._session = session
        self._config = config
        self._tools_for = tools_for
        self._cwd = cwd
        self._web_fetch_source_of = web_fetch_source_of

    def resolver_for(
        self, overrides: Mapping[str, Any], *, session_id: str | None = None
    ) -> PermissionResolver:
        # Built on the first call rather than here: every bind resolves every
        # declared profile, and most of them never spawn a child. Rebuilt once
        # the session's configuration is replaced (a reload, a config write) or
        # the session moves to another directory, so a running child's next
        # call follows the rules and the workdir the session now has.
        built_from: tuple[VibeConfigSchema, Path | None] | None = None
        profile: UnifiedPermissionResolver | None = None
        lock = asyncio.Lock()

        async def resolve(
            builtin: str, arguments: Mapping[str, Any]
        ) -> PermissionOutcome:
            nonlocal built_from, profile
            source = (
                self._web_fetch_source_of(session_id)
                if self._web_fetch_source_of is not None
                else None
            )
            session_resolver = (
                self._session.with_web_fetch_source(source)
                if source is not None
                else self._session
            )
            if session_id is not None:
                session_resolver = session_resolver.for_session(session_id)
            token = _SCOPED_CLIENT_PREFLIGHT_CACHE.set({})
            try:
                outcome = await session_resolver.resolve(builtin, arguments)
                if outcome.decision == "deny":
                    return outcome
                async with lock:
                    current = (
                        self._config.config,
                        None if self._cwd is None else self._cwd(),
                    )
                    if (
                        profile is None
                        or built_from is None
                        or built_from[0] is not current[0]
                        or built_from[1] != current[1]
                    ):
                        profile = await asyncio.to_thread(self._profile, overrides)
                        built_from = current
                scoped_profile = (
                    profile.with_web_fetch_source(source)
                    if source is not None
                    else profile
                )
                if session_id is not None:
                    scoped_profile = scoped_profile.for_session(session_id)
                return narrower(
                    outcome, await scoped_profile.resolve(builtin, arguments)
                )
            finally:
                _SCOPED_CLIENT_PREFLIGHT_CACHE.reset(token)

        return resolve

    def _profile(self, overrides: Mapping[str, Any]) -> UnifiedPermissionResolver:
        config = self._config.copy()
        apply_profile_overrides(config, dict(overrides))
        # An "always" rule written to the config files by hand, through Settings
        # or by another session reaches the profile at once, as the session.
        live = PermissionConfig(config)
        return self._session.under(self._tools_for(lambda: live.config), config, live)


def within_ceiling(
    agent_type: str, ceiling: Mapping[Any, str], resolver: PermissionResolver
) -> PermissionResolver:
    """``resolver``, refusing first a builtin the profile's tool ceiling denies:
    one its ``enabled_tools`` or ``disabled_tools`` leave out, or one it sets
    to ``never``.

    A local child's tool modes are narrowed to the ceiling. A target
    subagent's calls reach the app server's approval gate instead, which asks
    this resolver.
    """

    async def resolve(builtin: str, arguments: Mapping[str, Any]) -> PermissionOutcome:
        if ceiling.get(builtin) == "deny":
            return PermissionOutcome(
                decision="deny",
                reason=f"Tool '{builtin}' is not available to agent '{agent_type}'",
            )
        return await resolver(builtin, dict(arguments))

    return resolve


__all__ = ["SubagentPermissions", "narrower", "within_ceiling"]
