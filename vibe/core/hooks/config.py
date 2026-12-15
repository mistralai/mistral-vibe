from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vibe.core.config.harness_files import (
    HarnessFilesManager,
    get_harness_files_manager,
)
from vibe.core.hooks.models import (
    HookConfig,
    HookConfigIssue,
    HookConfigResult,
    HookFileScope,
)
from vibe.utils.io import read_safe


class _HooksTomlRoot(BaseModel):
    model_config = ConfigDict(extra="ignore")
    hooks: list[Any] = Field(default_factory=list)


class _StrictHooksTomlRoot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hooks: list[Any] = Field(default_factory=list)


class StrictHookConfig(HookConfig):
    model_config = ConfigDict(extra="forbid")


def format_validation_error(err: ValidationError, *, root_label: str = "config") -> str:
    """Single-line, human-readable summary (avoids pydantic's multi-line str(err) dump)."""
    parts: list[str] = []
    for item in err.errors():
        loc = item.get("loc") or ()
        loc_s = ".".join(str(x) for x in loc) if loc else root_label
        parts.append(f"{loc_s}: {item.get('msg', 'invalid')}")
    return " ; ".join(parts)


def _hook_entry_label(entry: Any, index: int) -> str:
    if isinstance(entry, dict) and (name := entry.get("name")):
        return str(name)
    return f"hooks[{index}]"


def load_hooks_file(path: Path, *, strict: bool = False) -> HookConfigResult:
    hooks: list[HookConfig] = []
    issues: list[HookConfigIssue] = []

    if not path.is_file():
        return HookConfigResult(hooks=hooks, issues=issues)

    try:
        text = read_safe(path).text
        data = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as e:
        issues.append(HookConfigIssue(file=path, message=f"Failed to parse: {e}"))
        return HookConfigResult(hooks=hooks, issues=issues)

    try:
        root = (
            _StrictHooksTomlRoot.model_validate(data)
            if strict
            else _HooksTomlRoot.model_validate(data)
        )
    except ValidationError as e:
        issues.append(
            HookConfigIssue(
                file=path, message=format_validation_error(e, root_label="hooks file")
            )
        )
        return HookConfigResult(hooks=hooks, issues=issues)

    for i, entry in enumerate(root.hooks):
        try:
            hook_model = StrictHookConfig if strict else HookConfig
            hooks.append(hook_model.model_validate(entry))
        except ValidationError as e:
            label = _hook_entry_label(entry, i)
            issues.append(
                HookConfigIssue(
                    file=path,
                    message=f"{label} - {format_validation_error(e, root_label='hook')}",
                )
            )
            continue

    return HookConfigResult(hooks=hooks, issues=issues)


def load_hooks_from_fs(
    *, harness_files: HarnessFilesManager | None = None
) -> HookConfigResult:
    all_hooks: list[HookConfig] = []
    all_issues: list[HookConfigIssue] = []
    scopes: dict[str, HookFileScope] = {}
    mgr = harness_files or get_harness_files_manager()
    user_file = mgr.user_hook_file
    scoped_files = [
        *((HookFileScope.MANAGED, path) for path in mgr.managed_hook_files),
        *((HookFileScope.PROJECT, path) for path in mgr.project_hook_files),
        *([(HookFileScope.USER, user_file)] if user_file is not None else []),
    ]

    for scope, path in scoped_files:
        result = load_hooks_file(path)
        all_issues.extend(result.issues)
        for hook in result.hooks:
            if hook.name in scopes:
                all_issues.append(
                    HookConfigIssue(
                        file=path, message=f"Duplicate hook name: {hook.name!r}"
                    )
                )
                continue
            scopes[hook.name] = scope
            all_hooks.append(hook)

    return HookConfigResult(hooks=all_hooks, issues=all_issues, scopes=scopes)
