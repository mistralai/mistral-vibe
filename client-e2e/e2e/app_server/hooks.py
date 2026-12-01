"""Hooks-file answers for `/hooks` scenarios."""

from __future__ import annotations

from typing import Any

METHODS = frozenset({"hooks/delete", "hooks/list", "hooks/save"})

PROJECT = "/srv/repo/.vibe/hooks.toml"
USER = "/home/user/.vibe/hooks.toml"


def hook(
    name: str, kind: str, command: str, *, match: str | None = None, **extra: Any
) -> dict[str, Any]:
    """One `[[hooks]]` entry as `hooks/list` returns it."""
    entry: dict[str, Any] = {"name": name, "type": kind, "command": command}
    if match is not None:
        entry["match"] = match
    return {"strict": False, **entry, **extra}


def hook_file(
    scope: str,
    path: str,
    hooks: list[dict[str, Any]],
    *,
    editable: bool = True,
    plugin: str | None = None,
    version: str = "v1",
) -> dict[str, Any]:
    """One file a `hooks/*` answer lists."""
    return {
        "scope": scope,
        "path": path,
        "exists": bool(hooks) or not editable,
        "version": version,
        "editable": editable,
        "problem": None,
        "plugin": plugin,
        "hooks": hooks,
    }


def listing(*files: dict[str, Any], untrusted: str | None = None) -> dict[str, Any]:
    """A `hooks/list`, `hooks/save` or `hooks/delete` answer."""
    return {"files": list(files), "untrustedProjectFile": untrusted}
