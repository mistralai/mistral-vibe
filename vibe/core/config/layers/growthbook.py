from __future__ import annotations

from collections.abc import Callable, Mapping
import json
from typing import TYPE_CHECKING, Any, Final

from vibe.core.agents.models import ApprovalPolicyName
from vibe.core.config._catalog_filter import CATALOG_FILTER_KEY, parse_catalog_filter
from vibe.core.config.fingerprint import create_dict_fingerprint
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.types import EMPTY_CONFIG_SNAPSHOT, LayerConfigSnapshot
from vibe.core.experiments.active import ExperimentName

if TYPE_CHECKING:
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.core.config.vibe_schema import VibeConfigSchema

type GrowthbookConfigMapper = Callable[[object], str | bool | dict[str, str] | None]


_ON_TOKENS = frozenset({"on", "true"})  # accept boolean and string authoring

# An experiment never moves a cohort into auto-approve, which skips every
# permission prompt.
_DEFAULT_AGENT_ROLLOUT_MODES: Final = frozenset({
    ApprovalPolicyName.ASK,
    ApprovalPolicyName.ACCEPT_EDITS,
    ApprovalPolicyName.SMART_APPROVE,
})


def _map_on(value: object) -> bool | None:
    """Map a boolean rollout flag to True, or None when off/unset."""
    if value is True:
        return True
    if isinstance(value, str) and value.strip().lower() in _ON_TOKENS:
        return True
    return None


def _map_default_agent(value: object) -> str | None:
    if isinstance(value, str) and value in _DEFAULT_AGENT_ROLLOUT_MODES:
        return value
    return None


def _map_system_prompt_variant(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # Lazy import: keeps vibe.core.prompts off the pre-paint config-stack import.
    from vibe.core.prompts import load_system_prompt

    try:
        load_system_prompt(value)
    except ValueError:
        return None
    return value


def _map_system_prompt_behavior(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _as_json_value(value: object) -> object:
    """Parse a JSON-string value; pass typed (json-feature) values through."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _map_model_system_prompts(value: object) -> dict[str, str] | None:
    parsed = _as_json_value(value)
    if not isinstance(parsed, Mapping):
        return None
    mapped: dict[str, str] = {}
    for raw_key, raw_prompt in parsed.items():
        if not isinstance(raw_key, str) or not isinstance(raw_prompt, str):
            continue
        key = raw_key.strip()
        prompt = raw_prompt.strip()
        if key and prompt:
            mapped[key] = prompt
    return mapped or None


GROWTHBOOK_CONFIG_MAPPINGS: Final[
    dict[ExperimentName, tuple[tuple[str, GrowthbookConfigMapper], ...]]
] = {
    ExperimentName.SYSTEM_PROMPT: (("system_prompt_id", _map_system_prompt_variant),),
    ExperimentName.SYSTEM_PROMPT_BEHAVIOR: (
        ("system_prompt_behavior", _map_system_prompt_behavior),
    ),
    ExperimentName.MODEL_SYSTEM_PROMPTS: (
        ("model_system_prompts", _map_model_system_prompts),
    ),
    ExperimentName.MANAGED_SHELL_TOOLS: (
        (
            "managed_shell_tools_enabled",
            lambda value: (
                True
                if value is True
                or (
                    isinstance(value, str)
                    and value.strip().lower() in {"managed", "true"}
                )
                else None
            ),
        ),
    ),
    ExperimentName.SMART_APPROVE: (("smart_approve_available", _map_on),),
    ExperimentName.SMART_APPROVE_APP_SERVER: (
        ("smart_approve_in_app_server", _map_on),
    ),
    ExperimentName.DEFAULT_AGENT: (("default_agent", _map_default_agent),),
    ExperimentName.REGISTRY_SKILLS: (("experimental_enable_registry_skills", _map_on),),
    ExperimentName.MISTRAL_MCP_CONNECTOR: (
        ("experimental_enable_mistral_mcp_connector", _map_on),
    ),
    ExperimentName.STORAGE_USAGE: (("experimental_enable_storage_usage", _map_on),),
    ExperimentName.PR_AUTO_FIX: (("experimental_enable_pr_auto_fix", _map_on),),
    ExperimentName.PR_AUTO_FIX_NEW_PRS: (("pr_auto_fix_new_prs", _map_on),),
    ExperimentName.TARGET_RUNTIME: (("experimental_target_runtime", _map_on),),
    ExperimentName.FINAL_MESSAGE_GUIDANCE: (
        ("experimental_enable_final_message_guidance", _map_on),
    ),
    ExperimentName.MINIMAL_HARNESS_PROMPT: (
        ("experimental_minimal_harness_prompt", _map_on),
    ),
    ExperimentName.WAKE_ON_PROCESS_END: (("wake_on_process_end", _map_on),),
    ExperimentName.SHARED_APP_SERVER: (("experimental_shared_app_server", _map_on),),
    ExperimentName.SANDBOX: (("experimental_enable_sandbox", _map_on),),
}


class GrowthbookLayer(ConfigLayer[RawConfig]):
    NAME = "growthbook"

    def __init__(self, *, name: str = NAME) -> None:
        super().__init__(name=name)
        self._variants: dict[str, object] = {}
        self._from_cache: bool = False
        self._catalog_filter: dict[str, Any] | None = None

    def set_variants(
        self, variants: Mapping[str, object], *, from_cache: bool = False
    ) -> None:
        """Receive config-scoped variants, not telemetry assignments."""
        self._variants = dict(variants)
        self._from_cache = from_cache
        # Parsed once per variants, not on every config rebuild, so a dropped
        # part is logged once.
        catalog_filter = self._variants.get(ExperimentName.MODEL_CATALOG_FILTER.value)
        self._catalog_filter = (
            None
            if catalog_filter is None
            else parse_catalog_filter(_as_json_value(catalog_filter))
        )

    def mark_live(self) -> None:
        """Mark the currently held variants as confirmed by a live eval."""
        self._from_cache = False

    @property
    def variants(self) -> Mapping[str, object]:
        return self._variants

    @property
    def from_cache(self) -> bool:
        """Whether the held variants came from the on-disk eval cache rather than a live fetch."""
        return self._from_cache

    async def _check_trust(self) -> bool:
        return True

    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        if not self._variants:
            return EMPTY_CONFIG_SNAPSHOT

        data: dict[str, Any] = {}
        for experiment_name, field_mappers in GROWTHBOOK_CONFIG_MAPPINGS.items():
            variant = self._variants.get(experiment_name.value)
            if variant is None:
                continue
            for config_field, map_variant in field_mappers:
                mapped_value = map_variant(variant)
                if mapped_value is not None:
                    data[config_field] = mapped_value

        if self._catalog_filter:
            data[CATALOG_FILTER_KEY] = self._catalog_filter

        if not data:
            return EMPTY_CONFIG_SNAPSHOT

        fingerprint = create_dict_fingerprint(data)

        return LayerConfigSnapshot(data=data, fingerprint=fingerprint)

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError("GrowthbookLayer is read-only")


async def set_variants_and_reload(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    layer: GrowthbookLayer,
    variants: Mapping[str, object],
    *,
    from_cache: bool = False,
) -> None:
    """Rebuild the config on *variants*, re-reading this layer alone. A failed
    rebuild restores the previous variants, so the layer never holds ones the
    config could not be built from.
    """
    previous = dict(layer.variants)
    previous_from_cache = layer.from_cache
    layer.set_variants(variants, from_cache=from_cache)
    try:
        await orchestrator.reload_layer(layer.name)
    except BaseException:
        layer.set_variants(previous, from_cache=previous_from_cache)
        # The reload may have cached the rejected variants before failing; a
        # later non-forcing rebuild would bring them back.
        await layer.invalidate_cache()
        raise
