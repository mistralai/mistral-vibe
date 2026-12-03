from __future__ import annotations

from collections.abc import Iterable

from vibe.app_server.models import GrantScope, GrantScopeKind

_FIXED = {
    GrantScopeKind.EXACT_COMMAND: "this exact command",
    GrantScopeKind.WORKSPACE_EDITS: "edits inside this workspace",
}
_TEMPLATES = {
    GrantScopeKind.READS_UNDER: "reading files under {}",
    GrantScopeKind.PATHS_UNDER: "files under {}",
    GrantScopeKind.COMMAND_PREFIX: 'commands starting with "{}"',
    GrantScopeKind.EXACT_CALL: "this exact change to {}",
    GrantScopeKind.TOOL: "every {} call",
}


def grant_scope_text(scopes: Iterable[GrantScope]) -> str:
    return ", ".join(text for scope in scopes if (text := _scope_text(scope)))


def _scope_text(scope: GrantScope) -> str | None:
    if fixed := _FIXED.get(scope.kind):
        return fixed
    if not scope.subject:
        return None
    if template := _TEMPLATES.get(scope.kind):
        return template.format(scope.subject)
    return scope.subject
