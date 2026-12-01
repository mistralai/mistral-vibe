"""Whether a plugin is on, and whether a toggle may change that.

``disabled_plugins`` turns a plugin off; ``enabled_plugins`` turns it on. The
highest config layer that lists a plugin in either decides it (Vibe's order:
admin, environment, project, user, then lower ones), and within one layer an
``off`` wins. A plugin no layer lists keeps its own default. Which layer
listed each name comes from the built config (``ConfigSchema.entry_origins``).

A toggle writes the user's own layer, so it can only change what no layer
above the user's decides.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from vibe.core.skills.models import SkillScope

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator, FieldsMutation
    from vibe.core.plugins._native import PluginDescriptor

# Vibe's own plugins: the skills that tell the agent what Vibe is (`vibe`) and
# what the app it runs in supports (`vibe-cli` in the CLI, `desktop` in
# Desktop, which the Desktop prompt tells the model to load).
_REQUIRED_BUILTIN_PLUGINS = frozenset({"vibe", "vibe-cli", "desktop"})
# The layers a toggle writes: the user's config file, or the user config an
# embedding host supplies in its place (``vibe.core.config.layers.user``).
USER_LAYER_NAMES = frozenset({"user-toml", "user-supplied"})


class PluginSwitchShadowedError(Exception):
    """A toggle would be written but change nothing: another layer decides."""

    def __init__(self, name: str) -> None:
        super().__init__(f"another config layer decides whether {name!r} is on")
        self.name = name


def is_required_plugin(plugin: PluginDescriptor) -> bool:
    """Vibe's own built-in plugins carry the product's skills and stay on."""
    return (
        plugin.scope is SkillScope.BUILTIN and plugin.name in _REQUIRED_BUILTIN_PLUGINS
    )


def is_plugin_enabled(plugin: PluginDescriptor, config: VibeConfigSchema) -> bool:
    if is_required_plugin(plugin):
        return True
    if plugin.scope is SkillScope.REMOTE:
        # le-chat holds the user's switch for a library plugin (only those
        # that are on are synced), so the user's own lists do not apply to
        # it; another layer's ``off`` still does.
        return not _listed_off_beyond_user(config, plugin.name)
    decided = _decided(config, plugin.name)
    return plugin.default_enabled if decided is None else decided


def _decided(
    config: VibeConfigSchema, name: str, *, below: int | None = None
) -> bool | None:
    """On or off as the highest layer that lists *name* says; None if none does.

    ``below``: only the layers under that rank count.
    """

    def ranks(field: str) -> list[int]:
        found = (
            config.layer_rank(layer)
            for layer in config.entry_origins(field).get(name, ())
        )
        return [rank for rank in found if below is None or rank < below]

    off, on = ranks("disabled_plugins"), ranks("enabled_plugins")
    if off or on:
        # Within one layer, an ``off`` wins.
        return max(on, default=-1) > max(off, default=-1)
    if (
        below is not None
        or config.entry_origins("disabled_plugins")
        or (config.entry_origins("enabled_plugins"))
    ):
        return None
    # A config built without its layers (tests, a pinned set): only the
    # merged lists, where an ``off`` wins.
    if name in config.disabled_plugins:
        return False
    if name in config.enabled_plugins:
        return True
    return None


def _user_rank(config: VibeConfigSchema) -> int:
    return max(config.layer_rank(name) for name in USER_LAYER_NAMES)


def _listed_above_user(config: VibeConfigSchema, name: str) -> bool:
    """A layer above the user's lists it, so the user's switch cannot decide it."""
    user = _user_rank(config)
    return any(
        config.layer_rank(layer) > user
        for field in ("disabled_plugins", "enabled_plugins")
        for layer in config.entry_origins(field).get(name, ())
    )


def _listed_off_beyond_user(config: VibeConfigSchema, name: str) -> bool:
    return any(
        layer not in USER_LAYER_NAMES
        for layer in config.entry_origins("disabled_plugins").get(name, ())
    )


def is_library_switch_locked(config: VibeConfigSchema, name: str) -> bool:
    """A layer other than the user's turns this library plugin off, so its
    switch in le-chat cannot turn it on here.
    """
    return _listed_off_beyond_user(config, name)


@dataclass(frozen=True, slots=True)
class PluginToggles:
    config: VibeConfigSchema

    def locked(self, plugin: PluginDescriptor) -> bool:
        """The user's switch cannot change whether it is on: Vibe's own
        plugin, or a layer above the user's decides it.
        """
        if is_required_plugin(plugin):
            return True
        if plugin.scope is SkillScope.REMOTE:
            return is_library_switch_locked(self.config, plugin.name)
        return _listed_above_user(self.config, plugin.name)


def user_layer_name(orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> str:
    """The user's own layer in this stack: the one a toggle writes."""
    for layer in orchestrator.layers:
        if layer.name in USER_LAYER_NAMES:
            return layer.name
    raise KeyError("No user config layer to write the plugin switch to")


async def set_plugin_enabled(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    plugin: PluginDescriptor,
    enabled: bool,
    *,
    turn_off: Sequence[PluginDescriptor] = (),
) -> FieldsMutation:
    """Write the user's switch for ``plugin``, and turn ``turn_off`` off with it.

    The user layer only ever holds what changes the plugin from what the
    layers below it give: an ``on`` for one that would be off there, an
    ``off`` for one that would be on. So turning off an off-by-default
    plugin only removes the user's ``on``. Both lists are written together.
    Refused with ``PluginSwitchShadowedError``, before anything is written,
    when the result would not be what was asked.
    """
    config = orchestrator.config
    user = _user_rank(config)

    def below_user(target: PluginDescriptor) -> bool:
        """On or off from the layers under the user's alone."""
        decided = _decided(config, target.name, below=user)
        return target.default_enabled if decided is None else decided

    wanted = {plugin.name: enabled, **{p.name: False for p in turn_off}}
    targets = {plugin.name: plugin, **{p.name: p for p in turn_off}}
    add_on = {n for n, on in wanted.items() if on and not below_user(targets[n])}
    add_off = [n for n, on in wanted.items() if not on and below_user(targets[n])]

    def disabled(current: Any) -> list[str]:
        kept = [str(entry) for entry in current or [] if str(entry) not in wanted]
        return [*kept, *add_off]

    def enabled_list(current: Any) -> list[str]:
        kept = [str(entry) for entry in current or [] if str(entry) not in wanted]
        return [*kept, *sorted(add_on)]

    async def preflight(candidate: VibeConfigSchema) -> None:
        if is_plugin_enabled(plugin, candidate) is not enabled:
            raise PluginSwitchShadowedError(plugin.name)
        for rival in turn_off:
            if is_plugin_enabled(rival, candidate):
                raise PluginSwitchShadowedError(rival.name)

    mutations: dict[str, Callable[[Any], Any]] = {
        "/disabled_plugins": disabled,
        "/enabled_plugins": enabled_list,
    }
    checked: Callable[[VibeConfigSchema], Awaitable[None]] = preflight
    return await orchestrator.mutate_fields(
        mutations,
        reason="toggle a local plugin from the Plugins page",
        default=[],
        target_layer=user_layer_name(orchestrator),
        preflight=checked,
    )
