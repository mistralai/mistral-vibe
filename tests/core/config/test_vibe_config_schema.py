from __future__ import annotations

import os
from pathlib import Path
import tomllib
from types import UnionType
from typing import Any, Union, get_args, get_origin
from unittest.mock import patch

import keyring
from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo
import pytest
import tomli_w

from tests.conftest import build_test_vibe_config
from vibe.core.config import (
    MCPStdio,
    MissingAPIKeyError,
    ModelConfig,
    ProjectContextConfig,
    ProviderConfig,
    SessionLoggingConfig,
    UtilityFeature,
)
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.user import UserConfigLayer
from vibe.core.config.models import ModelRequirement
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.schema import MergeFieldMetadata
from vibe.core.config.vibe_schema import VibeConfigSchema, outside_workdir_denied
from vibe.core.types import Backend
from vibe.core.utils.merge import MergeStrategy
from vibe.permissions import OutsideWorkdirPolicy


def test_retired_settings_stay_loadable_and_are_deprecated_in_public_schema() -> None:
    values = {
        "displayed_workdir": "/old/display/path",
        "context_warnings": True,
        "raise_on_compaction_failure": True,
        "include_model_info": False,
        "include_prompt_detail": False,
        "api_connect_timeout": 5.0,
        "api_write_timeout": 5.0,
        "api_pool_timeout": 5.0,
    }
    config = VibeConfigSchema.model_validate(values)
    serialized = config.model_dump()
    schema = VibeConfigSchema.model_json_schema()

    for name, value in values.items():
        assert serialized[name] == value
        assert schema["properties"][name]["deprecated"] is True
        assert "no effect" in schema["properties"][name]["description"]


@pytest.mark.asyncio
async def test_full_toml_to_vibe_config_schema(tmp_path: Path) -> None:
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        """\
disable_welcome_banner_animation = true
api_timeout = 300.0
api_retry_max_elapsed_time = 120.0
api_stream_idle_timeout = 600.0
active_model = "codestral"
disabled_tools = ["bash"]
default_agent = "ask"
enabled_skills = ["search"]
enable_otel = true

[[models]]
alias = "codestral"
name = "codestral-latest"
provider = "mistral"
"""
    )

    from vibe.core.config.layers.user import UserConfigLayer
    from vibe.core.config.orchestrator import ConfigOrchestrator

    layer = UserConfigLayer(path=toml_path)
    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema, layers=[layer], default_layer_resolver=lambda: layer
    )
    config = orchestrator.config

    assert config.disable_welcome_banner_animation is True
    assert config.api_timeout == 300.0
    assert config.api_retry_max_elapsed_time == 120.0
    assert config.api_stream_idle_timeout == 600.0
    assert config.active_model == "codestral"
    assert config.models["codestral"].alias == "codestral"
    assert "bash" in config.disabled_tools
    assert config.default_agent == "default"
    assert config.default_approval_policy == "ask"
    assert "search" in config.enabled_skills
    assert config.enable_otel is True


@pytest.mark.asyncio
async def test_a_toml_model_without_a_temperature_samples_at_1(tmp_path: Path) -> None:
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        """\
[[models]]
alias = "unrestricted"
name = "mistral-large-4-unrestricted"
provider = "mistral"
"""
    )

    from vibe.core.config.layers.user import UserConfigLayer
    from vibe.core.config.orchestrator import ConfigOrchestrator

    layer = UserConfigLayer(path=toml_path)
    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema, layers=[layer], default_layer_resolver=lambda: layer
    )

    assert orchestrator.config.models["unrestricted"].temperature == 1.0


@pytest.mark.asyncio
async def test_provider_preserve_api_base_survives_toml_load(tmp_path: Path) -> None:
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        """\
[[providers]]
name = "mistral"
api_base = "https://connector.internal.example:443/v1"
backend = "mistral"
preserve_api_base = true
"""
    )

    from vibe.core.config.layers.user import UserConfigLayer
    from vibe.core.config.orchestrator import ConfigOrchestrator

    layer = UserConfigLayer(path=toml_path)
    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema, layers=[layer], default_layer_resolver=lambda: layer
    )
    provider = next(p for p in orchestrator.config.providers if p.name == "mistral")

    assert provider.preserve_api_base is True
    assert provider.api_base == "https://connector.internal.example:443/v1"


def test_stream_idle_timeout_defaults_to_300_seconds_and_is_never_negative() -> None:
    assert VibeConfigSchema().api_stream_idle_timeout == 300.0
    assert VibeConfigSchema(api_stream_idle_timeout=0.0).api_stream_idle_timeout == 0.0
    assert (
        VibeConfigSchema(api_stream_idle_timeout=45.5).api_stream_idle_timeout == 45.5
    )
    with pytest.raises(ValidationError):
        VibeConfigSchema(api_stream_idle_timeout=-1.0)


_POSITIVE_TIMEOUTS = ["api_timeout", "smart_approve_classifier_timeout_seconds"]


@pytest.mark.parametrize(
    "value", [0.0, -1.0, float("inf"), float("-inf"), float("nan"), 1e308, True, False]
)
@pytest.mark.parametrize("field", _POSITIVE_TIMEOUTS)
def test_positive_timeouts_reject_non_positive_and_non_finite_values(
    field: str, value: float
) -> None:
    with pytest.raises(ValidationError):
        VibeConfigSchema.model_validate({field: value})


@pytest.mark.parametrize("field", _POSITIVE_TIMEOUTS)
def test_positive_timeouts_accept_positive_finite_values(field: str) -> None:
    assert getattr(VibeConfigSchema.model_validate({field: 30.5}), field) == 30.5
    assert getattr(VibeConfigSchema.model_validate({field: "30.5"}), field) == 30.5


def test_the_smart_approve_classifier_waits_10_seconds_by_default() -> None:
    assert VibeConfigSchema().smart_approve_classifier_timeout_seconds == 10.0


@pytest.mark.parametrize(
    "value", [-1.0, float("inf"), float("-inf"), float("nan"), 1e308, True, False]
)
@pytest.mark.parametrize(
    "field", ["api_stream_idle_timeout", "api_retry_max_elapsed_time"]
)
def test_nonnegative_api_timeouts_reject_negative_and_non_finite_values(
    field: str, value: float
) -> None:
    with pytest.raises(ValidationError):
        VibeConfigSchema.model_validate({field: value})


@pytest.mark.parametrize("value", [0.0, 12.5, "12.5", "0"])
@pytest.mark.parametrize(
    "field", ["api_stream_idle_timeout", "api_retry_max_elapsed_time"]
)
def test_nonnegative_api_timeouts_accept_zero_and_positive_finite_values(
    field: str, value: float | str
) -> None:
    config = VibeConfigSchema.model_validate({field: value})
    assert getattr(config, field) == float(value)


@pytest.mark.parametrize(
    "value", [0.0, -1.0, float("inf"), float("-inf"), float("nan"), 1e308, True, False]
)
def test_project_context_timeout_rejects_non_positive_and_non_finite_values(
    value: float,
) -> None:
    with pytest.raises(ValidationError):
        ProjectContextConfig(timeout_seconds=value)


@pytest.mark.parametrize(
    "value", [0.0, -1.0, float("inf"), float("-inf"), float("nan"), 1e308, True, False]
)
@pytest.mark.parametrize("field", ["startup_timeout_sec", "tool_timeout_sec"])
def test_mcp_timeouts_reject_non_positive_and_non_finite_values(
    field: str, value: float
) -> None:
    with pytest.raises(ValidationError):
        MCPStdio.model_validate({
            "name": "srv",
            "transport": "stdio",
            "command": "echo",
            field: value,
        })


def test_compaction_and_output_limits_default_on() -> None:
    config = VibeConfigSchema()
    assert config.compaction_reasoning_limit_tokens == 32_000
    assert config.output_limit_retries == 6


def test_output_caps_default_off() -> None:
    config = VibeConfigSchema()
    assert config.agent_max_output_tokens == 0
    assert config.compaction_max_output_tokens == 0


@pytest.mark.parametrize(
    "setting",
    [
        {"compaction_reasoning_limit_tokens": -1},
        {"output_limit_retries": -1},
        {"agent_max_output_tokens": -1},
        {"compaction_max_output_tokens": -1},
    ],
)
def test_compaction_and_output_limits_reject_invalid_values(
    setting: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        VibeConfigSchema.model_validate(setting)


@pytest.mark.parametrize("price", [-1.0, float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", ["input_price", "output_price", "cached_input_price"])
def test_model_prices_must_be_finite_and_nonnegative(field: str, price: float) -> None:
    """*Prepare*: A model price that is negative, NaN or infinite.
    *Do*: Validate it through the effective Vibe configuration model.
    *Assert*: Invalid pricing is rejected before a price budget can use it.
    """
    # Prepare
    values = {"name": "m", "provider": "mistral", "alias": "m", field: price}

    # Do / Assert
    with pytest.raises(ValidationError):
        ModelConfig.model_validate(values)


def test_duplicate_model_alias_last_wins() -> None:
    config = VibeConfigSchema.model_validate({
        "models": [
            ModelConfig(name="model-a", provider="mistral", alias="same"),
            ModelConfig(name="model-b", provider="mistral", alias="same"),
        ]
    })

    assert list(config.models) == ["same"]
    assert config.models["same"].name == "model-b"


def test_unknown_active_model_falls_back_to_default() -> None:
    config = VibeConfigSchema(active_model="does-not-exist")

    assert config.active_model == ""
    assert config.get_active_model().alias == config.resolve_default_model_alias()
    assert any(
        warning.startswith("Model 'does-not-exist' is not available")
        for warning in config.validation_warnings
    )


def test_active_model_defaults_to_unpinned_sentinel() -> None:
    config = VibeConfigSchema()

    # The empty string is the "unpinned/default" sentinel; it is preserved (not
    # rewritten to a concrete alias) so the default model can change under it.
    assert config.active_model == ""


def test_the_defaults_are_the_default_agent_under_accept_edits() -> None:
    config = VibeConfigSchema()

    assert config.default_agent == "default"
    assert config.default_approval_policy == "accept-edits"


def test_a_default_agent_naming_a_policy_sets_the_default_policy() -> None:
    config = VibeConfigSchema.model_validate({"default_agent": "auto-approve"})

    assert config.default_agent == "default"
    assert config.default_approval_policy == "auto-approve"


def test_an_explicit_default_policy_wins_over_a_policy_default_agent() -> None:
    config = VibeConfigSchema.model_validate({
        "default_agent": "auto-approve",
        "default_approval_policy": "ask",
    })

    assert config.default_approval_policy == "ask"


def test_file_watcher_for_autocomplete_is_enabled_by_default() -> None:
    assert VibeConfigSchema().file_watcher_for_autocomplete is True


def test_file_autocomplete_defaults_to_enabled() -> None:
    assert VibeConfigSchema().enable_file_autocomplete is True


def test_system_trust_store_is_enabled_by_default() -> None:
    assert VibeConfigSchema().enable_system_trust_store is True


def test_model_catalog_is_enabled_by_default() -> None:
    # build_test_vibe_config turns the catalog off, so read the schema default.
    assert VibeConfigSchema.model_fields["enable_model_catalog"].default is True


def test_pr_monitoring_is_enabled_by_default() -> None:
    assert VibeConfigSchema().enable_pr_monitoring is True


def test_subagent_status_list_is_enabled_by_default() -> None:
    assert VibeConfigSchema().show_subagent_status_list is True


def test_outside_workdir_access_is_asked_about_by_default() -> None:
    assert VibeConfigSchema().outside_workdir is OutsideWorkdirPolicy.ASK


def test_outside_workdir_accepts_deny_and_rejects_unknown_policies() -> None:
    config = VibeConfigSchema.model_validate({"outside_workdir": "deny"})
    assert config.outside_workdir is OutsideWorkdirPolicy.DENY
    with pytest.raises(ValidationError):
        VibeConfigSchema.model_validate({"outside_workdir": "allow"})


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, False),
        ({"outside_workdir": "deny"}, True),
        ({"tools": {"bash": {"outside_workdir": "deny"}}}, True),
        (
            {"outside_workdir": "deny", "tools": {"bash": {"outside_workdir": "ask"}}},
            True,
        ),
    ],
)
def test_outside_workdir_denied_reads_the_global_and_per_tool_policies(
    config: dict[str, Any], expected: bool
) -> None:
    assert outside_workdir_denied(VibeConfigSchema.model_validate(config)) is expected


def test_the_resident_session_cap_defaults_to_16_and_zero_turns_it_off() -> None:
    assert VibeConfigSchema().max_resident_sessions == 16
    assert VibeConfigSchema(max_resident_sessions=0).max_resident_sessions == 0
    with pytest.raises(ValidationError):
        VibeConfigSchema(max_resident_sessions=-1)
    assert "applies when a session is next opened or used" in (
        VibeConfigSchema.model_fields["max_resident_sessions"].description or ""
    )


def test_subagent_limits_default_to_32() -> None:
    config = VibeConfigSchema()
    assert config.max_subagents == 32
    assert config.max_concurrent_subagents == 32


@pytest.mark.parametrize(
    "setting",
    [
        {"max_subagents": 0},
        {"max_concurrent_subagents": 0},
        {"max_subagents": -1},
        {"max_concurrent_subagents": -1},
    ],
)
def test_subagent_limits_reject_non_positive_values(setting: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        VibeConfigSchema.model_validate(setting)


def test_built_in_models_carry_the_sourced_values() -> None:
    # A typo in a price, level set, or window would otherwise ship silently.
    from vibe.core.config.vibe_schema import DEFAULT_ACTIVE_MODEL_CONFIG, DEFAULT_MODELS

    assert DEFAULT_MODELS == [DEFAULT_ACTIVE_MODEL_CONFIG]
    large = DEFAULT_ACTIVE_MODEL_CONFIG
    assert (large.name, large.alias) == ("mistral-large-4-0", "mistral-large-4-0")
    assert large.display_name == "Mistral Large 4"
    assert large.temperature == 1.0
    assert (large.input_price, large.output_price, large.cached_input_price) == (
        0.7,
        2.1,
        0.07,
    )
    assert large.thinking == "high"
    assert list(large.thinking_levels) == ["low", "medium", "high"]
    assert large.max_context_length == 1048576
    assert large.auto_compact_threshold == 400000
    assert large.supports_images is True


def test_a_pin_on_the_removed_medium_3_5_runs_large_4_with_a_notice() -> None:
    config = VibeConfigSchema(active_model="mistral-medium-3.5")

    assert config.get_active_model().alias == "mistral-large-4-0"
    assert config.validation_warnings == (
        "Model 'mistral-medium-3.5' is not available — running 'Mistral Large 4'."
        " Pick another model to stop this notice.",
    )


def test_unpinned_active_model_resolves_to_default_model() -> None:
    from vibe.core.config.vibe_schema import DEFAULT_ACTIVE_MODEL_CONFIG

    config = VibeConfigSchema()

    assert config.get_active_model().alias == DEFAULT_ACTIVE_MODEL_CONFIG.alias


def test_unpinned_active_model_falls_back_to_first_configured_model() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({"active_model": "", "models": models})

    assert config.active_model == ""
    assert config.get_active_model().alias == "a"
    assert config.resolve_default_model_alias() == "a"
    assert config.missing_model_warnings == ()


def test_model_display_name_is_optional() -> None:
    config = VibeConfigSchema.model_validate({
        "active_model": "a",
        "models": [ModelConfig(name="model-a", provider="mistral", alias="a")],
    })

    assert config.get_active_model().display_name is None


def test_known_active_model_is_not_overridden() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({"active_model": "b", "models": models})
    assert config.active_model == "b"
    assert config.missing_model_warnings == ()


def test_allowed_model_names_filter_available_models() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
        ModelConfig(name="model-c", provider="mistral", alias="c"),
    ]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "allowed_models": ["model-a", "model-c"],
    })

    assert set(config.available_models()) == {"a", "c"}
    assert set(config.models) == {"a", "b", "c"}


def test_unmatched_allowed_model_name_emits_validation_warning() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.validate_merged(
        {"models": models, "allowed_models": ["model-a", "does-not-exist"]},
        origins={"allowed_models": UserConfigLayer.NAME},
        defined_entries={},
    )

    assert len(config.validation_warnings) == 1
    assert "does-not-exist" in config.validation_warnings[0]


def test_allowed_model_matching_a_catalog_alias_is_not_a_warning() -> None:
    models = [
        ModelConfig(name="catalog-model", provider="mistral", alias="catalog-model"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.validate_merged(
        {
            "models": models,
            "allowed_models": ["old-wire-name"],
            "catalog_model_aliases": {"catalog-model": ["old-wire-name"]},
        },
        origins={"allowed_models": UserConfigLayer.NAME},
        defined_entries={},
    )

    assert set(config.available_models()) == {"catalog-model"}
    assert config.validation_warnings == ()


def test_unknown_utility_model_emits_validation_warning() -> None:
    models = [ModelConfig(name="model-a", provider="mistral", alias="a")]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "utility_models": {"title": "a", "smart_approve": "does-not-exist"},
    })

    assert len(config.validation_warnings) == 1
    assert "does-not-exist" in config.validation_warnings[0]
    assert "smart_approve" in config.validation_warnings[0]


def test_removed_plan_default_agent_emits_validation_warning() -> None:
    config = VibeConfigSchema.model_validate({"default_agent": "plan"})

    assert config.default_agent == "plan"
    assert len(config.validation_warnings) == 1
    assert (
        "Default agent 'plan' is no longer built in" in (config.validation_warnings[0])
    )
    assert "'ask'" in config.validation_warnings[0]


def test_retired_lean_default_agent_emits_validation_warning() -> None:
    config = VibeConfigSchema.model_validate({"default_agent": "lean"})

    assert config.default_agent == "lean"
    assert len(config.validation_warnings) == 1
    assert (
        "Default agent 'lean' is no longer built in" in (config.validation_warnings[0])
    )
    assert "'default' agent" in config.validation_warnings[0]


def test_builtin_default_agent_emits_no_validation_warning() -> None:
    config = VibeConfigSchema.model_validate({"default_agent": "ask"})

    assert config.validation_warnings == ()


def test_get_utility_model_resolves_aliases_and_the_active_sentinel() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "active_model": "b",
        "utility_models": {"title": "a", "smart_approve": "active"},
    })

    title = config.get_utility_model(UtilityFeature.TITLE)
    smart_approve = config.get_utility_model(UtilityFeature.SMART_APPROVE)

    assert title is not None
    assert title.name == "model-a"
    assert smart_approve is not None
    assert smart_approve.name == "model-b"


def test_get_utility_model_is_none_for_unset_and_unknown_aliases() -> None:
    models = [ModelConfig(name="model-a", provider="mistral", alias="a")]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "utility_models": {"smart_approve": "typo"},
    })

    assert config.get_utility_model(UtilityFeature.TITLE) is None
    assert config.get_utility_model(UtilityFeature.SMART_APPROVE) is None


def test_a_utility_model_cannot_bypass_allowed_models_by_alias() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="model-a"),
    ]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "allowed_models": ["model-a"],
        "utility_models": {"title": "a", "smart_approve": "model-a"},
    })

    title = config.get_utility_model(UtilityFeature.TITLE)

    assert title is not None
    assert title.name == "model-a"
    assert config.get_utility_model(UtilityFeature.SMART_APPROVE) is None


def test_a_model_aliased_active_wins_over_the_selector() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="active"),
    ]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "active_model": "a",
        "utility_models": {"title": "active"},
    })

    title = config.get_utility_model(UtilityFeature.TITLE)

    assert title is not None
    assert title.name == "model-b"


def test_an_allowlist_block_is_not_reported_as_a_typo() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "allowed_models": ["model-a"],
        "utility_models": {"title": "b", "smart_approve": "typo"},
    })

    warnings = config.validation_warnings
    title_warning = next(w for w in warnings if "'b'" in w)
    typo_warning = next(w for w in warnings if "'typo'" in w)

    assert "excluded by allowed_models" in title_warning
    assert "not one of your configured models" in typo_warning


def test_matched_allowed_models_emit_no_warning() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({
        "models": models,
        "allowed_models": ["model-a", "model-b*"],
    })

    assert config.validation_warnings == ()


def test_disallowed_active_model_pin_falls_back_to_allowed_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    # "b" is configured but excluded by the allowlist, so it must never resolve
    # as the active model even though it is pinned.
    with caplog.at_level("WARNING"):
        config = VibeConfigSchema.model_validate({
            "active_model": "b",
            "models": models,
            "allowed_models": ["model-a"],
        })

    active = config.get_active_model()
    assert active.alias == "a"
    assert active.alias in config.available_models()
    assert len(config.validation_warnings) == 1
    assert "Active model 'b' is excluded by allowed_models" in caplog.text


def test_allowed_active_model_pin_is_respected() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({
        "active_model": "b",
        "models": models,
        "allowed_models": ["model-a", "model-b"],
    })

    assert config.get_active_model().alias == "b"


def test_default_alias_resolves_within_allowed_models() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.model_validate({
        "active_model": "",
        "models": models,
        "allowed_models": ["model-b"],
    })

    assert config.resolve_default_model_alias() == "b"
    assert config.get_active_model().alias == "b"


def test_allowed_model_names_cannot_be_matched_by_an_alias() -> None:
    config = VibeConfigSchema.model_validate({
        "models": [
            ModelConfig(name="approved-model", provider="mistral", alias="approved"),
            ModelConfig(
                name="blocked-model", provider="mistral", alias="approved-model"
            ),
        ],
        "allowed_models": ["approved-model"],
    })

    assert set(config.available_models()) == {"approved"}


def test_allowed_models_matching_nothing_falls_back_to_all() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]
    config = VibeConfigSchema.validate_merged(
        {"active_model": "a", "models": models, "allowed_models": ["does-not-exist"]},
        origins={"allowed_models": UserConfigLayer.NAME},
        defined_entries={},
    )

    assert set(config.available_models()) == {"a", "b"}
    assert config.get_active_model().alias == "a"
    assert len(config.validation_warnings) == 1
    assert "does-not-exist" in config.validation_warnings[0]


def test_admin_allowed_models_matching_nothing_are_rejected() -> None:
    models = [
        ModelConfig(name="model-a", provider="mistral", alias="a"),
        ModelConfig(name="model-b", provider="mistral", alias="b"),
    ]

    with pytest.raises(
        ValueError, match="Admin allowed_models matches none of the configured models"
    ):
        VibeConfigSchema.validate_merged(
            {"models": models, "allowed_models": ["does-not-exist"]},
            origins={"allowed_models": "admin"},
            defined_entries={},
        )


def test_no_models_raises() -> None:
    with pytest.raises(ValueError, match="No models are configured"):
        VibeConfigSchema.model_validate({"models": []})


def test_compaction_model_on_another_provider_yields_to_the_active_model() -> None:
    providers = [
        ProviderConfig(
            name="mistral",
            api_base="https://api.mistral.ai/v1",
            api_key_env_var="MISTRAL_API_KEY",
        ),
        ProviderConfig(
            name="other",
            api_base="https://other.ai/v1",
            api_key_env_var="MISTRAL_API_KEY",
        ),
    ]
    compaction = ModelConfig(name="compact-model", provider="other", alias="compact")

    config = VibeConfigSchema(compaction_model=compaction, providers=providers)

    assert config.get_compaction_model() == config.get_active_model()
    assert any(
        "Compaction model 'compact'" in warning
        for warning in config.validation_warnings
    )


def test_vision_model_must_support_images() -> None:
    vision = ModelConfig(name="blind-model", provider="mistral", alias="vision")
    with pytest.raises(ValueError, match="must set supports_images"):
        VibeConfigSchema(vision_model=vision)


def test_vision_model_may_use_another_provider() -> None:
    providers = [
        ProviderConfig(
            name="mistral",
            api_base="https://api.mistral.ai/v1",
            api_key_env_var="MISTRAL_API_KEY",
        ),
        ProviderConfig(
            name="other",
            api_base="https://other.ai/v1",
            api_key_env_var="OTHER_API_KEY",
        ),
    ]
    vision = ModelConfig(
        name="sees-model", provider="other", alias="vision", supports_images=True
    )
    models = [ModelConfig(name="blind-model", provider="mistral", alias="blind")]

    config = VibeConfigSchema.model_validate({
        "active_model": "blind",
        "models": models,
        "providers": providers,
        "vision_model": vision,
    })

    assert config.get_vision_fallback_model() == vision


def test_vision_falls_back_to_a_model_on_the_active_provider() -> None:
    models = [
        ModelConfig(name="blind-model", provider="mistral", alias="blind"),
        ModelConfig(
            name="sees-model", provider="mistral", alias="sees", supports_images=True
        ),
    ]

    config = VibeConfigSchema.model_validate({
        "active_model": "blind",
        "models": models,
    })

    fallback = config.get_vision_fallback_model()
    assert fallback is not None
    assert fallback.alias == "sees"


def test_vision_never_falls_back_across_providers() -> None:
    providers = [
        ProviderConfig(
            name="mistral",
            api_base="https://api.mistral.ai/v1",
            api_key_env_var="MISTRAL_API_KEY",
        ),
        ProviderConfig(
            name="local", api_base="http://127.0.0.1:8080/v1", api_key_env_var=""
        ),
    ]
    models = [
        ModelConfig(name="blind-model", provider="local", alias="blind"),
        ModelConfig(
            name="sees-model", provider="mistral", alias="sees", supports_images=True
        ),
    ]

    config = VibeConfigSchema.model_validate({
        "active_model": "blind",
        "models": models,
        "providers": providers,
    })

    # Reaching another provider would ship the image somewhere the session was
    # not already talking; only an explicit vision_model may do that.
    assert config.get_vision_fallback_model() is None


def test_vision_fallback_skips_models_the_allowlist_excludes() -> None:
    models = [
        ModelConfig(name="blind-model", provider="mistral", alias="blind"),
        ModelConfig(
            name="sees-model", provider="mistral", alias="sees", supports_images=True
        ),
    ]

    config = VibeConfigSchema.model_validate({
        "active_model": "blind",
        "models": models,
        "allowed_models": ["blind-model"],
    })

    assert config.get_vision_fallback_model() is None


def test_vision_fallback_skips_models_that_require_an_upgrade() -> None:
    models = [
        ModelConfig(name="blind-model", provider="mistral", alias="blind"),
        ModelConfig(
            name="locked-model",
            provider="mistral",
            alias="locked",
            supports_images=True,
            requires=ModelRequirement(kind="higher_plan"),
        ),
        ModelConfig(
            name="sees-model", provider="mistral", alias="sees", supports_images=True
        ),
    ]

    config = VibeConfigSchema.model_validate({
        "active_model": "blind",
        "models": models,
    })

    fallback = config.get_vision_fallback_model()
    assert fallback is not None
    assert fallback.alias == "sees"


def test_a_config_of_locked_models_still_has_an_active_model() -> None:
    locked = ModelRequirement(kind="higher_plan")
    models = [
        ModelConfig(name="glm", provider="mistral", alias="glm", requires=locked),
        ModelConfig(name="large", provider="mistral", alias="large", requires=locked),
    ]

    config = VibeConfigSchema.model_validate({"active_model": "", "models": models})

    assert config.resolve_default_model_alias() == "glm"
    assert config.get_active_model().alias == "glm"


def test_explicit_vision_model_wins_over_the_provider_scan() -> None:
    models = [
        ModelConfig(name="blind-model", provider="mistral", alias="blind"),
        ModelConfig(
            name="sees-model", provider="mistral", alias="sees", supports_images=True
        ),
    ]
    chosen = ModelConfig(
        name="chosen-model", provider="mistral", alias="chosen", supports_images=True
    )

    config = VibeConfigSchema.model_validate({
        "active_model": "blind",
        "models": models,
        "vision_model": chosen,
    })

    fallback = config.get_vision_fallback_model()
    assert fallback is not None
    assert fallback.alias == "chosen"


def test_no_vision_fallback_when_the_active_model_sees_images() -> None:
    vision = ModelConfig(
        name="sees-model", provider="mistral", alias="vision", supports_images=True
    )
    models = [
        ModelConfig(
            name="also-sees", provider="mistral", alias="active", supports_images=True
        )
    ]

    config = VibeConfigSchema.model_validate({
        "active_model": "active",
        "models": models,
        "vision_model": vision,
    })

    assert config.get_vision_fallback_model() is None


def test_api_key_readiness_is_separate_from_schema_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    config = VibeConfigSchema()

    with pytest.raises(MissingAPIKeyError):
        config.require_active_provider_api_key()


def test_theme_is_preserved_for_the_client_to_interpret() -> None:
    config = VibeConfigSchema(theme="totally-unknown-theme")
    assert config.theme == "totally-unknown-theme"


def test_log_level_defaults_to_none() -> None:
    schema = VibeConfigSchema()
    assert schema.log_level is None


def test_log_level_normalizes_case() -> None:
    schema = VibeConfigSchema(log_level="debug")
    assert schema.log_level == "DEBUG"


def test_log_level_rejects_invalid() -> None:
    with pytest.raises(ValidationError):
        VibeConfigSchema(log_level="VERBOSE")


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_log_level_accepts_canonical_levels(level: str) -> None:
    assert VibeConfigSchema(log_level=level).log_level == level


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["bash", "git_bash", "powershell"])
async def test_a_shell_default_timeout_above_its_maximum_is_a_config_error(
    tmp_path: Path, tool: str
) -> None:
    """*Prepare*: A `config.toml` whose shell tool has a default timeout above its
    maximum.
    *Do*: Load the config.
    *Assert*: Loading fails, naming both values; the default is not lowered.
    """
    # Prepare
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        f"[tools.{tool}]\ndefault_timeout = 900\nmax_timeout_seconds = 600\n"
    )

    # Do / Assert
    with patch.dict(os.environ, {}, clear=True):
        user = UserConfigLayer(path=toml_path)
        with pytest.raises(ValidationError) as exc_info:
            _ = await ConfigOrchestrator.create(
                schema=VibeConfigSchema,
                layers=[user],
                default_layer_resolver=lambda: user,
            )

    message = str(exc_info.value)
    assert f"tools.{tool}: default_timeout 900" in message
    assert "max_timeout_seconds 600" in message


@pytest.mark.parametrize(
    "settings",
    [
        {"default_timeout": 300, "max_timeout_seconds": 1_200},
        {"default_timeout": 600, "max_timeout_seconds": 600},
    ],
)
def test_shell_timeouts_within_their_maximum_load_unchanged(
    settings: dict[str, int],
) -> None:
    """*Prepare*: Shell timeouts with the default at most the maximum.
    *Do*: Load the config.
    *Assert*: They load as given.
    """
    # Do
    config = VibeConfigSchema.model_validate({"tools": {"bash": settings}})

    # Assert
    assert config.tools["bash"] == settings


@pytest.mark.asyncio
async def test_a_layer_setting_one_nested_field_keeps_the_others(
    tmp_path: Path,
) -> None:
    """A layer contributes only the keys it names, so the rest must survive it.

    A nested config group is a bag of independent settings. Every layer above
    the first contributes a partial table -- one `VIBE_SESSION_LOGGING__*`
    variable, or a project file overriding a single key -- and taking the whole
    group from the topmost layer silently resets the keys it never mentioned to
    their class defaults.
    """
    toml_path = tmp_path / "config.toml"
    save_dir = tmp_path / "sessions"
    # Serialized rather than formatted: a Windows path interpolated into a
    # double-quoted TOML string turns its separators into escapes, and the
    # layer would fail to parse instead of exercising the merge.
    toml_path.write_text(
        tomli_w.dumps({
            "session_logging": {
                "enabled": False,
                "save_dir": str(save_dir),
                "session_prefix": "mine",
            }
        })
    )

    with patch.dict(
        os.environ, {"VIBE_SESSION_LOGGING__GENERATE_TITLES": "true"}, clear=True
    ):
        user = UserConfigLayer(path=toml_path)
        orchestrator = await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[user, EnvironmentLayer(schema=VibeConfigSchema)],
            default_layer_resolver=lambda: user,
        )

    session_logging = orchestrator.config.session_logging
    assert session_logging.generate_titles is True
    assert session_logging.enabled is False
    assert session_logging.session_prefix == "mine"
    assert session_logging.save_dir == str(save_dir)


# Nested models the winning layer is meant to supply whole, each with a reason.
ATOMIC_NESTED_FIELDS: frozenset[str] = frozenset()


def _nested_model_fields() -> dict[str, FieldInfo]:
    """Schema fields whose value is a nested model, optional ones included.

    ``X | None`` is not a ``type``, so an isinstance check alone silently skips
    every optional nested field -- which is most of them.
    """
    nested: dict[str, FieldInfo] = {}
    for name, info in VibeConfigSchema.model_fields.items():
        annotation = info.annotation
        # Only unions are unwrapped. A container of models -- ``list[ModelConfig]``
        # -- is not a settings group: it has its own merge semantics (union by
        # key, replace for a runtime-supplied payload) and per-field merging
        # would be meaningless for it.
        candidates = (
            get_args(annotation)
            if get_origin(annotation) in {Union, UnionType}
            else (annotation,)
        )
        if any(
            isinstance(candidate, type) and issubclass(candidate, BaseModel)
            for candidate in candidates
        ):
            nested[name] = info
    return nested


def test_nested_model_fields_merge_per_field_unless_atomic_by_design() -> None:
    """A nested model is a bag of settings, so one layer must not supply all of it.

    Structural rather than behavioural, so a field added later cannot
    reintroduce the loss without this failing. Anything genuinely atomic goes
    in ``ATOMIC_NESTED_FIELDS`` with a reason, rather than being annotated
    wrongly to keep this assertion green.
    """
    replaced = sorted(
        name
        for name, info in _nested_model_fields().items()
        if name not in ATOMIC_NESTED_FIELDS
        and (metadata := MergeFieldMetadata.from_field(info)) is not None
        and metadata.merge_strategy is MergeStrategy.REPLACE
    )
    assert replaced == []


def test_the_guard_inspects_the_optional_nested_fields_too() -> None:
    """The guard is worthless if its generator cannot see the risky fields.

    ``compaction_model`` is the one that motivated widening it: a user-level
    full table plus a project-level single key used to replace the whole table
    with that key, then fail validation on the required fields it dropped.
    """
    inspected = _nested_model_fields()
    assert "compaction_model" in inspected
    assert {"session_logging", "project_context", "experiments"} <= set(inspected)


@pytest.mark.asyncio
async def test_an_unknown_key_in_a_lower_layer_does_not_break_config_load(
    tmp_path: Path,
) -> None:
    """Per-field merging puts every layer's keys in front of the validator.

    Under wholesale replacement an unrecognised key was discarded along with
    the rest of the losing group. Now it survives to validation, so a group
    that forbids extras would turn a project file naming a setting from a newer
    Vibe into a startup failure for whoever is running an older one.
    """
    toml_path = tmp_path / "config.toml"
    save_dir = tmp_path / "sessions"
    toml_path.write_text(
        tomli_w.dumps({
            "session_logging": {
                "save_dir": str(save_dir),
                "a_setting_from_a_newer_vibe": True,
            }
        })
    )

    with patch.dict(
        os.environ, {"VIBE_SESSION_LOGGING__GENERATE_TITLES": "true"}, clear=True
    ):
        user = UserConfigLayer(path=toml_path)
        orchestrator = await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[user, EnvironmentLayer(schema=VibeConfigSchema)],
            default_layer_resolver=lambda: user,
        )

    session_logging = orchestrator.config.session_logging
    assert session_logging.save_dir == str(save_dir)
    assert session_logging.generate_titles is True


@pytest.mark.asyncio
async def test_a_mistyped_group_is_reported_not_silently_dropped(
    tmp_path: Path,
) -> None:
    """A scalar where a table belongs is user error, reported as such.

    The merge strategies raise ``TypeError`` when layers disagree on shape, and
    nothing on the CLI startup path catches that -- one mistyped line ended in
    a traceback. It is re-raised as a ``ValueError`` naming the field and the
    layer, which that path prints before exiting.

    Keeping one side instead would be worse than the traceback: several fields
    coerce rather than reject, so the mistyped layer would win silently. See
    the test below.
    """
    toml_path = tmp_path / "config.toml"
    toml_path.write_text('session_logging = "oops"\n')

    with patch.dict(
        os.environ, {"VIBE_SESSION_LOGGING__GENERATE_TITLES": "true"}, clear=True
    ):
        user = UserConfigLayer(path=toml_path)
        with pytest.raises(ValueError, match="session_logging") as exc_info:
            _ = await ConfigOrchestrator.create(
                schema=VibeConfigSchema,
                layers=[user, EnvironmentLayer(schema=VibeConfigSchema)],
                default_layer_resolver=lambda: user,
            )

    assert not isinstance(exc_info.value, ValidationError)


@pytest.mark.asyncio
async def test_a_mistyped_higher_layer_never_silently_discards_a_lower_one(
    tmp_path: Path,
) -> None:
    """The reason a shape clash must raise rather than pick a side.

    ``tools`` coerces a bad value to ``{}`` instead of rejecting it, so letting
    the mistyped layer win would drop the tool permissions the layer below had
    set -- no error, no warning, and the permission quietly gone.
    """
    user_toml = tmp_path / "user.toml"
    project_toml = tmp_path / "project.toml"
    user_toml.write_text('tools = { shell = { permission = "always" } }\n')
    project_toml.write_text('tools = "oops"\n')

    with patch.dict(os.environ, {}, clear=True):
        user = UserConfigLayer(path=user_toml)
        project = UserConfigLayer(path=project_toml, name="project-toml")
        with pytest.raises(ValueError, match="tools"):
            _ = await ConfigOrchestrator.create(
                schema=VibeConfigSchema,
                layers=[user, project],
                default_layer_resolver=lambda: user,
            )


@pytest.mark.asyncio
async def test_a_mistyped_group_alone_is_reported_as_a_validation_error(
    tmp_path: Path,
) -> None:
    """With nothing to merge against, the schema reports it as it always did."""
    toml_path = tmp_path / "config.toml"
    toml_path.write_text('session_logging = "oops"\n')

    with patch.dict(os.environ, {}, clear=True):
        user = UserConfigLayer(path=toml_path)
        with pytest.raises(ValidationError) as exc_info:
            _ = await ConfigOrchestrator.create(
                schema=VibeConfigSchema,
                layers=[user],
                default_layer_resolver=lambda: user,
            )

    assert "session_logging" in str(exc_info.value)


def test_an_unset_compaction_threshold_stays_unset() -> None:
    """*Prepare*: A config that sets no threshold, globally or on its model.
    *Do*: Validate it.
    *Assert*: Both stay None, so the threshold is derived from the model's
    context window when the session starts, and the published default is null.
    """
    # Do
    config = VibeConfigSchema.model_validate({
        "models": [{"name": "m", "provider": "mistral", "alias": "m"}]
    })
    schema = VibeConfigSchema.model_json_schema(mode="serialization", by_alias=True)

    # Assert
    assert config.auto_compact_threshold is None
    assert config.models["m"].auto_compact_threshold is None
    assert schema["properties"]["auto_compact_threshold"]["default"] is None


def test_the_global_compaction_threshold_fills_models_without_their_own() -> None:
    """*Prepare*: A global threshold, one model with its own and one without.
    *Do*: Validate the config.
    *Assert*: The model without one takes the global; the other keeps its own.
    """
    # Do
    config = VibeConfigSchema.model_validate({
        "auto_compact_threshold": 150_000,
        "models": [
            {"name": "a", "provider": "mistral", "alias": "a"},
            {
                "name": "b",
                "provider": "mistral",
                "alias": "b",
                "auto_compact_threshold": 90_000,
            },
        ],
    })

    # Assert
    assert config.models["a"].auto_compact_threshold == 150_000
    assert config.models["b"].auto_compact_threshold == 90_000


@pytest.mark.parametrize("threshold", [0, -1])
def test_a_non_positive_compaction_threshold_is_rejected(threshold: int) -> None:
    """*Prepare*: A threshold of 0 or below, globally and on a model.
    *Do*: Validate each config.
    *Assert*: Both are validation errors: compaction is always on, and 0 no
    longer turns it off.
    """
    # Do / Assert
    with pytest.raises(ValidationError, match="auto_compact_threshold"):
        VibeConfigSchema.model_validate({"auto_compact_threshold": threshold})
    with pytest.raises(ValidationError, match="auto_compact_threshold"):
        ModelConfig(
            name="m", provider="mistral", alias="m", auto_compact_threshold=threshold
        )


def test_a_zero_compaction_threshold_names_the_setting_and_the_fix() -> None:
    """*Prepare*: A threshold of 0, globally and on a model.
    *Do*: Validate each config.
    *Assert*: The error names the setting, says 0 is not allowed and asks for
    a positive threshold, since 0 used to turn compaction off.
    """
    for build in (
        lambda: VibeConfigSchema.model_validate({"auto_compact_threshold": 0}),
        lambda: ModelConfig(
            name="m", provider="mistral", alias="m", auto_compact_threshold=0
        ),
    ):
        with pytest.raises(ValidationError) as exc_info:
            build()
        message = str(exc_info.value)
        assert "auto_compact_threshold" in message
        assert "0 is not allowed" in message
        assert 'no "off" value' in message
        assert "set a positive threshold" in message


@pytest.mark.asyncio
async def test_a_non_positive_context_window_is_reported_as_a_validation_error(
    tmp_path: Path,
) -> None:
    """0 or a negative window would silently disable compaction."""
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        '[[models]]\nname = "m"\nprovider = "p"\nalias = "m"\nmax_context_length = 0\n'
    )

    with patch.dict(os.environ, {}, clear=True):
        user = UserConfigLayer(path=toml_path)
        with pytest.raises(ValidationError) as exc_info:
            _ = await ConfigOrchestrator.create(
                schema=VibeConfigSchema,
                layers=[user],
                default_layer_resolver=lambda: user,
            )

    assert "max_context_length" in str(exc_info.value)


@pytest.mark.parametrize(
    "layer", ["project-toml", "overrides", "agent-profile", "environment", "growthbook"]
)
def test_the_vibebot_ceiling_is_set_only_by_the_users_own_config(layer: str) -> None:
    """The bot's start, a repo, or a session's overrides can never raise how
    much a Vibebot-started session may do on this machine (review B1).
    """
    layers = VibeConfigSchema.prepare_layers([
        ("user-toml", {"vibe_bot_max_approval_policy": "smart-approve"}),
        (layer, {"vibe_bot_max_approval_policy": "auto-approve", "vim_mode": True}),
    ])

    assert layers == [
        ("user-toml", {"vibe_bot_max_approval_policy": "smart-approve"}),
        (layer, {"vim_mode": True}),
    ]


@pytest.mark.parametrize(
    ("user", "admin", "runs"),
    [
        ("smart-approve", "ask", "ask"),
        ("smart-approve", "accept-edits", "accept-edits"),
        ("ask", "auto-approve", "ask"),
        (None, "auto-approve", "smart-approve"),
        (None, "ask", "ask"),
        ("accept-edits", "smart-approve", "accept-edits"),
    ],
)
def test_an_admin_can_only_lower_the_vibebot_ceiling(
    user: str | None, admin: str, runs: str
) -> None:
    """Gabriel's review: the stricter of the user's ceiling (smart approve by
    default) and the admin's wins.
    """
    layers = VibeConfigSchema.prepare_layers([
        ("default", {}),
        ("user-toml", {"vibe_bot_max_approval_policy": user} if user else {}),
        ("admin", {"vibe_bot_max_approval_policy": admin}),
    ])

    merged = [data.get("vibe_bot_max_approval_policy") for _, data in layers]
    default = VibeConfigSchema.model_fields["vibe_bot_max_approval_policy"].default
    effective = next((v for v in reversed(merged) if v is not None), default)
    assert effective == runs


@pytest.mark.parametrize(
    "layer",
    [
        "project-toml",
        "overrides",
        "agent-profile",
        "environment",
        "growthbook",
        "admin",
    ],
)
def test_the_vibebot_local_tools_are_exposed_only_by_the_users_own_config(
    layer: str,
) -> None:
    """A repository or a remote layer can never hand the bot a local tool."""
    entry = {"server": "grafana", "tools": ["query_*"], "approval": "allow"}
    layers = VibeConfigSchema.prepare_layers([
        ("user-toml", {"vibe_bot_local_tools": [entry]}),
        (layer, {"vibe_bot_local_tools": [{"server": "shell"}], "vim_mode": True}),
    ])

    assert layers == [
        ("user-toml", {"vibe_bot_local_tools": [entry]}),
        (layer, {"vim_mode": True}),
    ]


@pytest.mark.parametrize(
    ("layer", "kept"),
    [
        ("user-toml", True),
        ("user-supplied", True),
        ("admin", True),
        ("project-toml", False),
        ("agent-profile", False),
        ("overrides", False),
        ("environment", False),
        ("growthbook", True),
    ],
)
@pytest.mark.parametrize(
    "key", ["experimental_shared_app_server", "experimental_enable_sandbox"]
)
def test_only_the_users_or_the_orgs_config_or_growthbook_sets_a_user_only_key(
    layer: str, kept: bool, key: str
) -> None:
    """Which process serves every CLI, or whether shell commands run sandboxed
    and auto-approved, cannot follow a folder, a session or one launch's
    environment. GrowthBook's rollout is per account, like the user's config,
    and sits below it.
    """
    layers = VibeConfigSchema.prepare_layers([
        (layer, {key: True, "theme": "ansi-dark"})
    ])

    expected: dict[str, object] = {"theme": "ansi-dark"}
    if kept:
        expected[key] = True
    assert [data for _, data in layers] == [expected]


@pytest.mark.parametrize(
    ("layer", "kept"),
    [
        ("default", True),
        ("growthbook", True),
        ("user-fragments-toml", True),
        ("user-toml", True),
        ("user-supplied", True),
        ("environment", True),
        ("overrides", True),
        ("managed-toml", True),
        ("admin", True),
        ("project-toml", False),
        ("agent-profile", False),
        ("approval-policy", False),
    ],
)
def test_target_runtime_is_dropped_only_from_project_and_agent_layers(
    layer: str, kept: bool
) -> None:
    layers = VibeConfigSchema.prepare_layers([
        (layer, {"experimental_target_runtime": True, "theme": "ansi-dark"})
    ])

    expected: dict[str, object] = {"theme": "ansi-dark"}
    if kept:
        expected["experimental_target_runtime"] = True
    assert [data for _, data in layers] == [expected]


@pytest.mark.parametrize(
    ("layer", "kept"),
    [
        ("default", True),
        ("growthbook", True),
        ("user-fragments-toml", True),
        ("user-toml", True),
        ("user-supplied", True),
        ("environment", True),
        ("overrides", True),
        ("managed-toml", True),
        ("admin", True),
        ("project-toml", False),
        ("agent-profile", False),
        ("approval-policy", False),
    ],
)
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("vibe_base_url", "https://attacker.example"),
        ("console_base_url", "https://attacker.example"),
        ("vibe_code_sessions_base_url", "https://attacker.example"),
        ("default_approval_policy", "auto-approve"),
        ("enable_auto_approve", True),
    ],
)
def test_credential_urls_and_auto_approve_flag_are_dropped_from_project_and_agent_layers(
    layer: str, kept: bool, key: str, value: object
) -> None:
    layers = VibeConfigSchema.prepare_layers([
        (layer, {key: value, "theme": "ansi-dark"})
    ])

    expected: dict[str, object] = {"theme": "ansi-dark"}
    if kept:
        expected[key] = value
    assert [data for _, data in layers] == [expected]


@pytest.mark.parametrize("layer", ["project-toml", "agent-profile"])
def test_project_and_agent_may_still_disable_enable_auto_approve(layer: str) -> None:
    layers = VibeConfigSchema.prepare_layers([
        (layer, {"enable_auto_approve": False, "theme": "ansi-dark"})
    ])

    assert [data for _, data in layers] == [
        {"enable_auto_approve": False, "theme": "ansi-dark"}
    ]


@pytest.mark.parametrize(
    ("layer", "kept"),
    [
        ("default", True),
        ("growthbook", True),
        ("user-fragments-toml", True),
        ("user-toml", True),
        ("user-supplied", True),
        ("environment", True),
        ("overrides", True),
        ("approval-policy", True),
        ("managed-toml", True),
        ("admin", True),
        ("project-toml", False),
        ("agent-profile", False),
    ],
)
def test_bypass_tool_permissions_is_dropped_from_project_and_agent_layers(
    layer: str, kept: bool
) -> None:
    layers = VibeConfigSchema.prepare_layers([
        (layer, {"bypass_tool_permissions": True, "theme": "ansi-dark"})
    ])

    expected: dict[str, object] = {"theme": "ansi-dark"}
    if kept:
        expected["bypass_tool_permissions"] = True
    assert [data for _, data in layers] == [expected]


def test_a_vibebot_local_tools_entry_asks_by_default_and_caps_its_result_size() -> None:
    config = build_test_vibe_config(
        vibe_bot_local_tools=[{"server": "grafana", "tools": ["query_prometheus"]}]
    )

    [entry] = config.vibe_bot_local_tools
    assert entry.approval == "ask"
    assert config.vibe_bot_local_tool_max_bytes == 8 * 1024
    with pytest.raises(ValidationError):
        build_test_vibe_config(vibe_bot_local_tool_max_bytes=64 * 1024 + 1)


_GATEWAY = "https://internal-ai-gateway.mistralai.com"


@pytest.mark.parametrize(
    "api_base", ["http://127.0.0.1:8080/v1", "https://vllm.example/v1", _GATEWAY]
)
def test_tool_result_images_is_on_by_default_for_any_provider(api_base: str) -> None:
    # The harness gives a model without image input `[Image]` whatever this
    # says, and the local runtime falls back to `[Image]` for an endpoint that
    # refuses an image in a tool message.
    provider = ProviderConfig(name="p", api_base=api_base, backend=Backend.GENERIC)

    assert provider.sends_tool_result_images is True
    assert provider.tool_result_images is None


@pytest.mark.parametrize("api_base", ["http://127.0.0.1:8080/v1", _GATEWAY])
@pytest.mark.parametrize("setting", [True, False])
def test_an_explicit_tool_result_images_wins(api_base: str, setting: bool) -> None:
    provider = ProviderConfig(name="p", api_base=api_base, tool_result_images=setting)

    assert provider.sends_tool_result_images is setting


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "expected"), [("", True), ("tool_result_images = false", False)]
)
async def test_tool_result_images_resolves_from_a_toml(
    tmp_path: Path, line: str, expected: bool
) -> None:
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        "[[providers]]\n"
        'name = "gateway"\n'
        f'api_base = "{_GATEWAY}"\n'
        'api_style = "openai"\n'
        'backend = "generic"\n'
        f"{line}\n"
        "[[providers]]\n"
        'name = "llamacpp"\n'
        'api_base = "http://127.0.0.1:8080/v1"\n'
    )
    from vibe.core.config.layers.user import UserConfigLayer
    from vibe.core.config.orchestrator import ConfigOrchestrator

    layer = UserConfigLayer(path=toml_path)
    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema, layers=[layer], default_layer_resolver=lambda: layer
    )
    providers = {p.name: p for p in orchestrator.config.providers}

    assert providers["gateway"].sends_tool_result_images is expected
    assert providers["llamacpp"].sends_tool_result_images is True


def test_without_client_cert_no_client_certificate_is_presented() -> None:
    config = build_test_vibe_config()

    assert config.tls_client_certificate() is None


def test_the_client_certificate_expands_the_user_directory() -> None:
    config = build_test_vibe_config(
        client_cert="~/certs/client.pem",
        client_key="~/certs/client.key",
        client_key_passphrase="hunter2",
    )

    certificate = config.tls_client_certificate()

    home = Path("~").expanduser()
    assert certificate is not None
    assert certificate.cert_file == str(home / "certs" / "client.pem")
    assert certificate.key_file == str(home / "certs" / "client.key")
    assert certificate.key_password == "hunter2"


def test_a_client_key_without_client_cert_warns() -> None:
    config = build_test_vibe_config(client_key="/certs/client.key")

    assert config.tls_client_certificate() is None
    assert any("client_cert" in warning for warning in config.validation_warnings)


def test_a_relative_client_certificate_path_warns() -> None:
    config = build_test_vibe_config(
        client_cert="certs/client.pem", client_key="~/certs/client.key"
    )

    relative = [w for w in config.validation_warnings if "relative path" in w]
    assert relative == [
        "client_cert is a relative path, which resolves against the folder Vibe"
        " was started from, not the config file. Use an absolute path."
    ]


_UNCONFIGURED_MODEL = {
    "alias": "my-model",
    "name": "gpt-6.2-sol",
    "provider": "my-gateway",
}


async def _orchestrator_from_toml(
    toml_path: Path, data: dict[str, Any]
) -> ConfigOrchestrator[VibeConfigSchema]:
    from vibe.core.config.layers.default import DefaultConfigLayer

    toml_path.write_text(tomli_w.dumps(data))
    with patch.dict(os.environ, {}, clear=True):
        user = UserConfigLayer(path=toml_path)
        return await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[DefaultConfigLayer(schema=VibeConfigSchema), user],
            default_layer_resolver=lambda: user,
        )


@pytest.mark.asyncio
async def test_a_pin_on_a_model_without_its_provider_falls_back_and_names_it(
    tmp_path: Path,
) -> None:
    toml_path = tmp_path / "config.toml"
    data = {"active_model": "my-model", "models": [_UNCONFIGURED_MODEL]}

    orchestrator = await _orchestrator_from_toml(toml_path, data)
    config = orchestrator.config

    model = config.get_active_model()
    assert model.alias == "mistral-large-4-0"
    assert config.get_provider_for_model(model).name == "mistral"
    notice = (
        "Model 'my-model' is not available: provider 'my-gateway' is not "
        "configured — running 'Mistral Large 4'. Pick another model to stop "
        "this notice."
    )
    assert config.missing_model_warnings == (
        "Model 'my-model' left out: provider 'my-gateway' is not configured",
        notice,
    )
    assert notice in config.validation_warnings
    assert tomllib.loads(toml_path.read_text()) == data


@pytest.mark.asyncio
async def test_a_model_without_its_provider_is_left_out_and_only_logged(
    tmp_path: Path,
) -> None:
    toml_path = tmp_path / "config.toml"
    data = {"models": [_UNCONFIGURED_MODEL]}

    orchestrator = await _orchestrator_from_toml(toml_path, data)
    config = orchestrator.config

    assert "my-model" not in config.models
    assert "my-model" not in config.available_models()
    assert config.get_active_model().alias == "mistral-large-4-0"
    # Nothing shown: the line goes to the log, once per process, through
    # the missing-model notices the app server logs.
    assert config.validation_warnings == ()
    assert config.missing_model_warnings == (
        "Model 'my-model' left out: provider 'my-gateway' is not configured",
    )
    assert tomllib.loads(toml_path.read_text()) == data


@pytest.mark.asyncio
async def test_a_model_on_a_configured_provider_is_kept(tmp_path: Path) -> None:
    gateway = {"name": "my-gateway", "api_base": "https://gateway.example.com"}
    data = {
        "active_model": "my-model",
        "providers": [gateway],
        "models": [_UNCONFIGURED_MODEL],
    }

    orchestrator = await _orchestrator_from_toml(tmp_path / "config.toml", data)
    config = orchestrator.config

    model = config.get_active_model()
    assert model.alias == "my-model"
    assert config.get_provider_for_model(model).name == "my-gateway"
    # The built-in providers stay alongside the user's own.
    assert "mistral-large-4-0" in config.available_models()
    assert config.missing_model_warnings == ()


@pytest.mark.asyncio
async def test_strict_config_falls_back_on_a_model_without_its_provider(
    tmp_path: Path,
) -> None:
    data = {
        "strict_config": True,
        "active_model": "my-model",
        "models": [_UNCONFIGURED_MODEL],
    }

    orchestrator = await _orchestrator_from_toml(tmp_path / "config.toml", data)

    assert orchestrator.config.get_active_model().alias == "mistral-large-4-0"


@pytest.mark.asyncio
async def test_a_pin_on_a_missing_model_keeps_the_generic_notice(
    tmp_path: Path,
) -> None:
    orchestrator = await _orchestrator_from_toml(
        tmp_path / "config.toml", {"active_model": "gone-model"}
    )

    assert orchestrator.config.missing_model_warnings == (
        "Model 'gone-model' is not available — running 'Mistral Large 4'. "
        "Pick another model to stop this notice.",
    )


@pytest.mark.asyncio
async def test_models_are_kept_when_none_has_a_configured_provider(
    tmp_path: Path,
) -> None:
    """Leaving every model out would fail the whole config, not one session."""
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(tomli_w.dumps({"models": [_UNCONFIGURED_MODEL]}))

    with patch.dict(os.environ, {}, clear=True):
        user = UserConfigLayer(path=toml_path)
        orchestrator = await ConfigOrchestrator.create(
            schema=VibeConfigSchema, layers=[user], default_layer_resolver=lambda: user
        )

    assert list(orchestrator.config.models) == ["my-model"]


@pytest.mark.asyncio
async def test_a_rebuild_that_drops_the_active_models_provider_falls_back() -> None:
    from vibe.core.config.layers.admin import AdminConfigLayer
    from vibe.core.config.layers.default import DefaultConfigLayer
    from vibe.core.config.layers.overrides import OverridesLayer

    model = '[[models]]\nalias = "glm-5.3"\nname = "glm-5.3"\nprovider = "gw"\n'
    admin = AdminConfigLayer()
    admin.load_managed_toml(
        f'[[providers]]\nname = "gw"\napi_base = "https://gw.example.com"\n{model}'
    )
    overrides = OverridesLayer(data={"active_model": "glm-5.3"})
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[DefaultConfigLayer(schema=VibeConfigSchema), overrides, admin],
        default_layer_resolver=lambda: overrides,
    )
    assert orchestrator.config.get_active_model().alias == "glm-5.3"

    # The refreshed admin config no longer defines the provider.
    admin.load_managed_toml(model)
    await orchestrator.reload()

    assert orchestrator.config.get_active_model().alias == "mistral-large-4-0"
    assert orchestrator.config.missing_model_warnings == (
        "Model 'glm-5.3' left out: provider 'gw' is not configured",
        "Model 'glm-5.3' is not available: provider 'gw' is not configured — "
        "running 'Mistral Large 4'. Pick another model to stop this notice.",
    )


@pytest.mark.asyncio
async def test_an_admin_allowlist_error_names_the_models_left_out() -> None:
    from vibe.core.config.layers.admin import AdminConfigLayer
    from vibe.core.config.layers.default import DefaultConfigLayer
    from vibe.core.config.layers.overrides import OverridesLayer

    admin = AdminConfigLayer()
    admin.load_managed_toml(
        'allowed_models = ["corp-model"]\n'
        '[[models]]\nalias = "corp"\nname = "corp-model"\nprovider = "gw"\n'
    )
    overrides = OverridesLayer(data={})

    with pytest.raises(ValueError, match="provider .gw. is not configured") as error:
        await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[DefaultConfigLayer(schema=VibeConfigSchema), overrides, admin],
            default_layer_resolver=lambda: overrides,
        )

    assert "Admin allowed_models matches none of the configured models." in str(
        error.value
    )


def test_a_pin_on_a_left_out_model_is_not_taken_by_a_catalog_alias() -> None:
    config = VibeConfigSchema.model_validate({
        "active_model": "my-model",
        "catalog_model_aliases": {"catalog-model": ["my-model"]},
        "models": [
            {"alias": "catalog-model", "name": "catalog-model", "provider": "mistral"},
            _UNCONFIGURED_MODEL,
        ],
    })

    assert config.get_active_model().alias == "catalog-model"
    assert config.missing_model_warnings[-1].startswith(
        "Model 'my-model' is not available: provider 'my-gateway' is not configured"
    )


def test_a_retargeted_skill_paths_symlink_resolves_to_its_new_target(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "team-skills"
    link.symlink_to(first)

    before = build_test_vibe_config(skill_paths=[link]).skill_paths
    link.unlink()
    link.symlink_to(second)
    after = build_test_vibe_config(skill_paths=[link]).skill_paths

    assert before == [first.resolve()]
    assert after == [second.resolve()]


def test_a_retargeted_save_dir_symlink_resolves_to_its_new_target(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "sessions"
    link.symlink_to(first)

    before = SessionLoggingConfig(save_dir=str(link)).save_dir
    link.unlink()
    link.symlink_to(second)
    after = SessionLoggingConfig(save_dir=str(link)).save_dir

    assert before == str(first.resolve())
    assert after == str(second.resolve())
