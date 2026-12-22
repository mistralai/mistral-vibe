from __future__ import annotations

from collections.abc import Iterable, Sequence, Set as AbstractSet
from typing import Any, TypeGuard

from vibe.core.agents.models import ApprovalPolicyName
from vibe.core.config._defaults import SHELL_TOOLS
from vibe.core.config._retry import retry_on_conflict
from vibe.core.config.layer import (
    ConfigLayer,
    EmptyLayerError,
    LayerNotLoadedError,
    RawConfig,
    UntrustedLayerError,
)
from vibe.core.config.layers._base import BaseTomlConfigLayer
from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer, UserConfigLayer
from vibe.core.config.models import merge_model_payloads
from vibe.core.config.patch import ConfigPatch, ReplaceOperationPatch
from vibe.core.config.types import ConcurrencyConflictError
from vibe.core.utils import name_matches

# One-shot id: syncs an existing bash allowlist up to the current default
# read-only commands once, so users keep the ability to remove any of them.
BASH_READ_ONLY_MIGRATION = "bash_read_only_defaults_v1"

# Every default shell allowlist Vibe has shipped (POSIX, then Windows). Until
# allowlist_extra, "Always allow" wrote the whole default into the user config,
# which froze it there: a configured allowlist replaces the defaults. Append the
# new default here whenever a shell's default allowlist changes.
HISTORICAL_SHELL_DEFAULT_ALLOWLISTS: tuple[frozenset[str], ...] = tuple(
    frozenset(commands)
    for commands in (
        [
            "cat", "echo", "file", "find", "git diff", "git log", "git status",
            "head", "ls", "pwd", "stat", "tail", "tree", "uname", "wc", "which",
            "whoami",
        ],
        [
            "cat", "echo", "file", "git diff", "git log", "git status", "head",
            "ls", "pwd", "stat", "tail", "tree", "uname", "wc", "which", "whoami",
        ],
        [
            "cat", "cd", "echo", "file", "git diff", "git log", "git status",
            "head", "ls", "pwd", "stat", "tail", "tree", "uname", "wc", "which",
            "whoami",
        ],
        [
            "cat", "cd", "echo", "file", "find", "git diff", "git log",
            "git status", "head", "ls", "pwd", "stat", "tail", "tree", "uname",
            "wc", "which", "whoami",
        ],
        [
            "basename", "cat", "cd", "comm", "cut", "date", "diff", "dirname",
            "du", "echo", "file", "find", "fmt", "fold", "git diff", "git log",
            "git status", "grep", "head", "join", "less", "ls", "md5sum", "more",
            "nl", "od", "paste", "pwd", "readlink", "sha1sum", "sha256sum",
            "shasum", "sort", "stat", "sum", "tac", "tail", "tr", "tree", "uname",
            "uniq", "wc", "which", "whoami",
        ],
        [
            "basename", "cat", "cd", "comm", "cut", "date", "diff", "dirname",
            "du", "echo", "file", "find", "fmt", "fold", "git diff", "git log",
            "git status", "grep", "head", "join", "jq", "less", "ls", "md5sum",
            "more", "nl", "od", "paste", "pwd", "readlink", "sha1sum",
            "sha256sum", "shasum", "sort", "stat", "sum", "tac", "tail", "tr",
            "tree", "uname", "uniq", "wc", "which", "whoami",
        ],
        [
            "dir", "echo", "find", "findstr", "git diff", "git log", "git status",
            "more", "tree", "type", "ver", "where", "whoami",
        ],
        [
            "dir", "echo", "findstr", "git diff", "git log", "git status", "more",
            "tree", "type", "ver", "where", "whoami",
        ],
        [
            "cd", "dir", "echo", "findstr", "git diff", "git log", "git status",
            "more", "tree", "type", "ver", "where", "whoami",
        ],
    )
)  # fmt: skip

# Old tool name -> new tool name. The new tools replaced these in-place, so
# existing user configs keyed by the old names need their settings moved over.
RENAMED_TOOLS: dict[str, str] = {"read": "read_file", "search_replace": "edit"}

_LARGE_4 = "mistral-large-4-0"
_LARGE_4_OLD_NAME = "mistral-large-4-0-3"

# The value older versions wrote for an unset ``auto_compact_threshold``.
UNSET_AUTO_COMPACT_THRESHOLD = -1

# Options on the old tool that have no equivalent on the new one; dropped on migrate.
DROPPED_TOOL_OPTIONS: dict[str, tuple[str, ...]] = {
    "edit": ("max_content_size", "create_backup")
}

# Until July 2026 Vibe's first run wrote every tool default into config.toml,
# which left `[tools.bash] default_timeout = 300` without a maximum. A shell
# timeout set without its maximum is now a config error, so that seeded value
# is dropped and the shell keeps Vibe's own default and maximum. Only the user
# config was seeded, and a 300 that another file pairs with a maximum is kept.
SEEDED_SHELL_DEFAULT_TIMEOUT = 300


async def migrate_config_layers(layers: Iterable[ConfigLayer[RawConfig]]) -> None:
    loaded: list[
        tuple[BaseTomlConfigLayer | SuppliedUserConfigLayer, dict[str, Any]]
    ] = []
    # Fragments migrate themselves in memory on every read and are never
    # rewritten; they are read here only for their complete model aliases.
    read_only: list[dict[str, Any]] = []
    for layer in layers:
        if not isinstance(
            layer,
            BaseTomlConfigLayer | SuppliedUserConfigLayer | UserConfigFragmentsLayer,
        ):
            continue

        try:
            data = (await layer.load()).model_dump()
        except (EmptyLayerError, UntrustedLayerError):
            continue
        if isinstance(layer, UserConfigFragmentsLayer):
            read_only.append(data)
        else:
            loaded.append((layer, data))

    # A complete entry in any file fills same-alias sparse entries at merge
    # time; stamping identity here would shadow it in a higher-precedence file.
    complete_aliases = complete_model_aliases([
        *read_only,
        *(data for _, data in loaded),
    ])
    # Only the user file was seeded, and a 300 that any file pairs with a
    # maximum is a real setting: the merge sets both.
    shells_with_max = shells_setting_maximum([
        *read_only,
        *(data for _, data in loaded),
    ])

    for layer, _ in loaded:
        user_layer = isinstance(layer, (UserConfigLayer, SuppliedUserConfigLayer))
        seeded_shells = (
            frozenset[str](SHELL_TOOLS) - shells_with_max if user_layer else frozenset()
        )
        await _migrate_layer(
            layer,
            complete_aliases=complete_aliases,
            seeded_shells=seeded_shells,
            user_layer=user_layer,
        )


async def _migrate_layer(
    layer: BaseTomlConfigLayer | SuppliedUserConfigLayer,
    *,
    complete_aliases: AbstractSet[str],
    seeded_shells: AbstractSet[str],
    user_layer: bool,
) -> None:
    async def write() -> list[BaseException]:
        try:
            data = (await layer.load()).model_dump()
        except (EmptyLayerError, UntrustedLayerError):
            return []
        if not migrate_config(
            data,
            complete_aliases=complete_aliases,
            seeded_shells=seeded_shells,
            user_layer=user_layer,
        ):
            return []
        fingerprint = layer.fingerprint
        if fingerprint is None:
            raise LayerNotLoadedError(layer.name)
        try:
            await layer.apply(
                ConfigPatch(
                    ReplaceOperationPatch(path="", value=data),
                    fingerprint=fingerprint,
                    reason="config migration",
                )
            )
        except ConcurrencyConflictError as exc:
            # Another session saved since the load: the next attempt migrates what it wrote.
            await layer.refresh()
            return [exc]
        return []

    await retry_on_conflict(write, description=f"migrating {layer.name}")


def migrate_config(
    data: dict[str, Any],
    *,
    complete_aliases: AbstractSet[str] = frozenset(),
    seeded_shells: AbstractSet[str] = frozenset(),
    user_layer: bool = False,
) -> bool:
    """Apply every config migration in order, mutating ``data`` in place.

    Returns whether anything changed, so the caller can decide to persist.
    ``complete_aliases`` lists model aliases that some config file defines
    completely; the migrations of removed models must not stamp or drop those
    (see ``_migrate_removed_local``). ``seeded_shells`` lists the shell tools
    whose ``default_timeout = 300`` alone is the first run's seeded value
    (see ``_migrate_seeded_shell_default_timeout``). ``user_layer`` says
    ``data`` is a user config: frozen shell allowlists are only unfrozen there,
    since a project file is shared and its list may be deliberate.
    """
    changed = False
    changed |= _migrate_bash_allowlist(data)
    changed |= _migrate_bash_read_only(data)
    if user_layer:
        changed |= _migrate_frozen_shell_allowlists(data)
    changed |= _migrate_model_renames(data)
    changed |= _migrate_large_4_old_name(data)
    changed |= _migrate_removed_devstral_small(data, complete_aliases=complete_aliases)
    changed |= _migrate_removed_local(data, complete_aliases=complete_aliases)
    changed |= _migrate_renamed_tools(data)
    changed |= _migrate_renamed_agents(data)
    changed |= _migrate_seeded_shell_default_timeout(data, seeded_shells)
    changed |= _migrate_unset_auto_compact_threshold(data)
    changed |= _migrate_removed_tool_paths(data)
    changed |= _migrate_renamed_worktree_copy_on_write(data)
    changed |= _migrate_renamed_enable_model_catalog(data)
    return changed


def complete_model_aliases(documents: Iterable[dict[str, Any]]) -> set[str]:
    """The model aliases some document defines completely, with a ``name``
    and a ``provider``: the ``complete_aliases`` of ``migrate_config``.
    """
    return {
        key
        for data in documents
        for key, model in _model_entries(data)
        if key and model.get("name") and model.get("provider")
    }


def complete_aliases_per_file(documents: Sequence[dict[str, Any]]) -> list[set[str]]:
    """The ``complete_aliases`` of each of the files one layer merges, lowest
    priority first.

    An alias the files define completely between them is complete in each. A
    ``local`` they leave incomplete is completed in the first file that holds
    it only: the files after it override what that file is stamped with, so a
    ``name`` or ``provider`` a later file sets still wins the merge.

    ``devstral-small`` counts as complete in each: the merge sets aside a
    sparse entry no layer completes, while dropping it here would lose a tweak
    on the model ``config.toml`` defines, which these files cannot see.
    """
    complete = {*_jointly_complete_model_aliases(documents), "devstral-small"}
    per_file: list[set[str]] = []
    stamped = False
    for data in documents:
        per_file.append({*complete, "local"} if stamped else set(complete))
        stamped |= any(
            _resolved_alias(key, model) == "local"
            for key, model in _model_entries(data)
        )
    return per_file


def _jointly_complete_model_aliases(documents: Iterable[dict[str, Any]]) -> set[str]:
    """The model aliases the documents define completely between them: a
    ``name`` in one and a ``provider`` in another make a complete entry once
    they merge, as the files of one layer do.
    """
    found: dict[str, set[str]] = {}
    for data in documents:
        for key, model in _model_entries(data):
            if key:
                found.setdefault(key, set()).update(
                    field for field in ("name", "provider") if model.get(field)
                )
    return {key for key, fields in found.items() if {"name", "provider"} <= fields}


def shells_setting_maximum(documents: Iterable[dict[str, Any]]) -> set[str]:
    """The shell tools whose ``max_timeout_seconds`` some document sets."""
    return {
        name
        for data in documents
        for name in SHELL_TOOLS
        if _sets_shell_maximum(data, name)
    }


def _model_entries(data: dict[str, Any]) -> list[tuple[str | None, dict[str, Any]]]:
    """Model entries as ``(alias key, payload)`` pairs.

    Layers normalize ``models`` into an alias map on load; the list shape only
    appears in malformed files and is keyed by each entry's own ``alias``.
    """
    models = data.get("models")
    if isinstance(models, dict):
        return [
            (key, model) for key, model in models.items() if isinstance(model, dict)
        ]
    if isinstance(models, list):
        return [
            (model.get("alias"), model) for model in models if isinstance(model, dict)
        ]
    return []


def _resolved_alias(key: str | None, model: dict[str, Any]) -> str | None:
    """A model entry's merge key: its map key, or its own ``alias``."""
    return key or model.get("alias")


def _shell_section(data: dict[str, Any], name: str) -> dict[str, Any]:
    """The ``[tools.<name>]`` table, or an empty dict when it is not a table.

    A misshapen section is left for the config merge to report.
    """
    tools = data.get("tools")
    section = tools.get(name) if isinstance(tools, dict) else None
    return section if isinstance(section, dict) else {}


def _is_str_list(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _migrate_bash_allowlist(data: dict[str, Any]) -> bool:
    """Add 'find' to the bash allowlist and strip any trailing wildcards."""
    bash_tools = _shell_section(data, "bash")
    allowlist = bash_tools.get("allowlist")
    if not _is_str_list(allowlist):
        return False

    changed = False
    if "find" not in allowlist:
        allowlist.append("find")
        allowlist.sort()
        changed = True

    if any(p.endswith(" *") for p in allowlist):
        stripped = [p[:-2] if p.endswith(" *") else p for p in allowlist]
        bash_tools["allowlist"] = sorted(set(stripped))
        changed = True

    return changed


def _migrate_bash_read_only(data: dict[str, Any]) -> bool:
    """Add the default read-only commands to the bash allowlist once."""
    bash_tools = _shell_section(data, "bash")
    allowlist = bash_tools.get("allowlist")
    if not _is_str_list(allowlist):
        return False

    applied: list[str] = data.get("applied_migrations", [])
    if not isinstance(applied, list) or BASH_READ_ONLY_MIGRATION in applied:
        return False

    from vibe.core.tools.builtins.bash import default_read_only_commands

    bash_tools["allowlist"] = sorted(set(allowlist) | set(default_read_only_commands()))
    data["applied_migrations"] = [*applied, BASH_READ_ONLY_MIGRATION]
    return True


def _migrate_frozen_shell_allowlists(data: dict[str, Any]) -> bool:
    """Turn a shell allowlist that holds the whole current default into the
    user's additions.

    A list missing a current entry is the user's own and stays, so this never
    allows anything the list did not. Entries of any past default are dropped
    rather than kept as additions. Safe to repeat, since an older build may
    freeze a list again.
    """
    changed = False
    for name, current in _current_shell_default_allowlists().items():
        section = _shell_section(data, name)
        if not _is_str_list(section.get("allowlist")) or not _is_str_list(
            section.get("allowlist_extra", [])
        ):
            continue
        listed = set(section["allowlist"])
        if not set(current) <= listed:
            continue
        past = [d for d in HISTORICAL_SHELL_DEFAULT_ALLOWLISTS if d <= listed]
        added = listed - set().union(*past) - set(current)
        del section["allowlist"]
        if extra := sorted({*section.get("allowlist_extra", []), *added}):
            section["allowlist_extra"] = extra
        changed = True
    return changed


def _current_shell_default_allowlists() -> dict[str, list[str]]:
    from vibe.core.tools.builtins import experimental_bash
    from vibe.core.tools.builtins.bash import _get_default_allowlist

    return {
        "bash": _get_default_allowlist(),
        "git_bash": experimental_bash.posix_shell_default_allowlist(),
        "powershell": experimental_bash._get_default_allowlist(),
    }


def _migrate_model_renames(data: dict[str, Any]) -> bool:
    """Rename devstral-2 to mistral-medium-3.5 and update its config."""
    changed = False
    models = data.get("models")

    for _, model in _model_entries(data):
        if (
            model.get("name") == "mistral-vibe-cli-latest"
            and model.get("alias") == "devstral-2"
        ):
            model["alias"] = "mistral-medium-3.5"
            model["temperature"] = 1.0
            model["input_price"] = 1.5
            model["output_price"] = 7.5
            model["thinking"] = "high"
            changed = True

            if isinstance(models, dict):
                _rekey_model_entry(
                    models, old_alias="devstral-2", new_alias="mistral-medium-3.5"
                )

        if (
            model.get("name") == "mistral-vibe-cli-latest"
            and model.get("alias") == "mistral-medium-3.5"
            and "supports_images" not in model
        ):
            model["supports_images"] = True
            changed = True

    if data.get("active_model") == "devstral-2":
        data["active_model"] = "mistral-medium-3.5"
        changed = True

    return changed


def _migrate_large_4_old_name(data: dict[str, Any]) -> bool:
    """Name Mistral Large 4 by its ID, not the name the old GrowthBook flags gave it.

    Older versions saved a whole entry under that name, without a display name.
    Once no other layer defined the name, the entry showed as a second Large 4
    in the model pickers. Its settings move to the model's ID, which the
    built-in model and the catalog define. Any entry under the old name is
    taken for Large 4, whatever its ``name`` or ``provider``.
    """
    models = data.get("models")
    old = models.get(_LARGE_4_OLD_NAME) if isinstance(models, dict) else None

    pin_renamed = data.get("active_model") == _LARGE_4_OLD_NAME
    if pin_renamed:
        data["active_model"] = _LARGE_4
    if not isinstance(models, dict) or not isinstance(old, dict):
        return pin_renamed

    del models[_LARGE_4_OLD_NAME]
    settings = {
        key: value
        for key, value in old.items()
        if key not in {"name", "provider", "alias"}
    }
    if settings or _LARGE_4 in models:
        models[_LARGE_4] = merge_model_payloads(
            {**settings, "alias": _LARGE_4}, models.get(_LARGE_4, {})
        )
    return True


def _migrate_removed_devstral_small(
    data: dict[str, Any], *, complete_aliases: AbstractSet[str]
) -> bool:
    """Drop incomplete ``devstral-small`` overrides left behind by its removal.

    Sparse entries (missing ``name``/``provider``) relied on the default layer
    to fill in identity; without it they fail validation on load. Complete
    entries are kept, and so are sparse ones under an alias another file
    defines completely: the merge fills them from that definition. Pins are
    left to the load-time fallback, which warns and resolves unknown pins.
    """
    alias = "devstral-small"
    name = "devstral-small-latest"

    def is_devstral_small(model: dict[str, Any], *, key: str | None = None) -> bool:
        resolved = _resolved_alias(key, model)
        return resolved == alias or model.get("name") == name

    models = data.get("models")
    dropped = False
    for key, model in _model_entries(data):
        if not is_devstral_small(model, key=key) or not _is_sparse_model(model):
            continue
        if _resolved_alias(key, model) in complete_aliases:
            continue
        dropped = True
        if isinstance(models, dict):
            del models[key]
        elif isinstance(models, list):
            models.remove(model)

    if dropped and not models:
        del data["models"]
    return dropped


def _migrate_removed_local(
    data: dict[str, Any], *, complete_aliases: AbstractSet[str]
) -> bool:
    """Complete sparse ``local`` overrides into standalone user models.

    The built-in is gone from the defaults but the model still runs through
    llamacpp, so a sparse override (missing ``name``/``provider``) — which
    would fail validation without the default layer — is completed with the
    built-in's identity instead of dropping the user's settings. Entries keyed
    ``local`` are skipped when another file defines that alias completely: the
    merge fills them from that definition, and stamping a higher-precedence
    file would shadow it. Entries under other aliases are always completed:
    the guard covers only the removed built-in's alias, and shadowing between
    custom aliases is out of scope for this removal.

    Pins are never cleared: layers migrate one file at a time, so this file
    cannot see whether another layer still defines ``local``. The load-time
    fallback handles unknown pins.
    """
    changed = False
    for key, model in _model_entries(data):
        if not _is_local_entry(model, key=key):
            continue
        if _resolved_alias(key, model) == "local" and "local" in complete_aliases:
            continue
        if not model.get("name"):
            model["name"] = "devstral"
            changed = True
        if not model.get("provider"):
            model["provider"] = "llamacpp"
            changed = True

    return changed


def _is_local_entry(model: Any, *, key: str | None = None) -> bool:
    """Match the removed built-in: keyed/aliased ``local``, or named devstral."""
    if not isinstance(model, dict):
        return False
    return _resolved_alias(key, model) == "local" or model.get("name") == "devstral"


def _is_sparse_model(model: Any) -> bool:
    """A model entry missing name or provider; cannot stand alone without defaults."""
    return isinstance(model, dict) and not (model.get("name") and model.get("provider"))


def _rekey_model_entry(
    models: dict[str, Any], *, old_alias: str, new_alias: str
) -> None:
    if old_alias not in models or old_alias == new_alias:
        return
    models[new_alias] = models.pop(old_alias)


def _migrate_unset_auto_compact_threshold(data: dict[str, Any]) -> bool:
    """Drop the old ``auto_compact_threshold = -1`` "unset" marker.

    Older versions wrote ``-1`` to mean "no threshold"; removing the key keeps
    that meaning: each model's default threshold. ``0`` meant "compaction off",
    which no longer exists, so it stays in the file and fails validation with
    an error that names the setting.
    """
    changed = _drop_unset_threshold(data)
    for _, model in _model_entries(data):
        changed |= _drop_unset_threshold(model)
    return changed


def _drop_unset_threshold(entry: dict[str, Any]) -> bool:
    value = entry.get("auto_compact_threshold")
    if isinstance(value, bool) or value != UNSET_AUTO_COMPACT_THRESHOLD:
        return False
    del entry["auto_compact_threshold"]
    return True


def _migrate_removed_tool_paths(data: dict[str, Any]) -> bool:
    """Drop ``tool_paths``, which only listed custom Python tools.

    Vibe no longer loads custom Python tools. The folders it listed stay on
    disk, so their tools can still be migrated to skills.
    """
    return data.pop("tool_paths", None) is not None


def _migrate_renamed_worktree_copy_on_write(data: dict[str, Any]) -> bool:
    """Rename ``experimental_worktree_copy_on_write`` and keep its value.

    The setting is now on by default, so an old ``false`` is kept as an opt-out.
    """
    if "experimental_worktree_copy_on_write" not in data:
        return False
    value = data.pop("experimental_worktree_copy_on_write")
    data.setdefault("worktree_copy_on_write", value)
    return True


def _migrate_renamed_enable_model_catalog(data: dict[str, Any]) -> bool:
    """Rename ``experimental_enable_model_catalog``, keeping only an opt-out.

    The catalog is now on by default, so an old ``true`` asks for nothing.
    """
    if "experimental_enable_model_catalog" not in data:
        return False
    value = data.pop("experimental_enable_model_catalog")
    if value is False:
        data.setdefault("enable_model_catalog", False)
    return True


def _migrate_renamed_tools(data: dict[str, Any]) -> bool:
    """Move config from old tool names to new ones, and rename them in lists."""
    changed = False

    tools = data.get("tools")
    if isinstance(tools, dict):
        for old, new in RENAMED_TOOLS.items():
            if old not in tools:
                continue
            old_config = tools.pop(old)
            changed = True
            # Prefer an already-present new key; don't clobber it.
            if new not in tools:
                if isinstance(old_config, dict):
                    for dropped in DROPPED_TOOL_OPTIONS.get(new, ()):
                        old_config.pop(dropped, None)
                tools[new] = old_config

    for list_key in ("enabled_tools", "disabled_tools"):
        names = data.get(list_key)
        if not isinstance(names, list):
            continue
        renamed = [RENAMED_TOOLS.get(name, name) for name in names]
        if renamed != names:
            data[list_key] = renamed
            changed = True

    return changed


def _migrate_renamed_agents(data: dict[str, Any]) -> bool:
    # A config excluding accept-edits, the default policy, starts on ask. It is
    # written as default_agent, which builds from before agents and policies
    # split read too.
    if "default_agent" in data or "default_approval_policy" in data:
        return False
    if _agent_filters_exclude(
        data, ApprovalPolicyName.ACCEPT_EDITS
    ) and not _agent_filters_exclude(data, ApprovalPolicyName.ASK):
        data["default_agent"] = ApprovalPolicyName.ASK.value
        return True
    return False


def _agent_filters_exclude(data: dict[str, Any], agent: str) -> bool:
    enabled = data.get("enabled_agents")
    if isinstance(enabled, list) and enabled:
        return not name_matches(agent, enabled)
    disabled = data.get("disabled_agents")
    if isinstance(disabled, list):
        return name_matches(agent, disabled)
    return False


def _sets_shell_maximum(data: dict[str, Any], name: str) -> bool:
    """Whether this file sets the shell tool's ``max_timeout_seconds``."""
    tools = data.get("tools")
    shell = tools.get(name) if isinstance(tools, dict) else None
    return isinstance(shell, dict) and shell.get("max_timeout_seconds") is not None


def _migrate_seeded_shell_default_timeout(
    data: dict[str, Any], seeded_shells: AbstractSet[str]
) -> bool:
    """Drop the seeded ``default_timeout = 300`` of each shell in ``seeded_shells``."""
    tools = data.get("tools")
    if not isinstance(tools, dict):
        return False

    changed = False
    for name in seeded_shells:
        shell = tools.get(name)
        if (
            isinstance(shell, dict)
            and shell.get("default_timeout") == SEEDED_SHELL_DEFAULT_TIMEOUT
            and shell.get("max_timeout_seconds") is None
        ):
            del shell["default_timeout"]
            changed = True
    return changed
