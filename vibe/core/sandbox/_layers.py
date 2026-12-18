from __future__ import annotations

from typing import Any, cast

from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
from vibe.core.config.layers.managed import LocalManagedConfigLayer
from vibe.core.config.layers.project import ProjectConfigLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer, UserConfigLayer
from vibe.core.config.models import SandboxFilesystemAccess
from vibe.core.config.orchestrator import ConfigOrchestrator

# Path rules come only from config files (lowest first: config.d, user, project,
# managed file, admin); switches, defaults and lists come from the full merge.
_RULE_LAYERS = (
    UserConfigFragmentsLayer,
    UserConfigLayer,
    SuppliedUserConfigLayer,
    ProjectConfigLayer,
    LocalManagedConfigLayer,
    AdminConfigLayer,
)


def sandbox_rule_layers(
    orchestrator: ConfigOrchestrator[Any],
) -> tuple[dict[str, SandboxFilesystemAccess], ...]:
    # Each trusted layer's own [sandbox.filesystem] rules, lowest first, one per file of a
    # layer read from several (config.d); an untrusted layer has no cached data.
    layers = (
        _rules(document)
        for layer in orchestrator.layers
        if isinstance(layer, _RULE_LAYERS) and layer.cached_data is not None
        for document in layer.merge_documents(layer.cached_data.model_dump())
    )
    return tuple(rules for rules in layers if rules)


def _rules(document: Any) -> dict[str, SandboxFilesystemAccess]:
    rules = _table(_table(_table(document, "sandbox"), "filesystem"), "rules")
    return {
        str(path): SandboxFilesystemAccess(access)
        for path, access in rules.items()
        if access in SandboxFilesystemAccess
    }


def _table(section: Any, name: str) -> dict[str, Any]:
    if not isinstance(section, dict):
        return {}
    table = cast(dict[str, Any], section).get(name)
    return cast(dict[str, Any], table) if isinstance(table, dict) else {}
