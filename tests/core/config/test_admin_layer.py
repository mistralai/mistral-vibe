from __future__ import annotations

import pytest

from vibe.core.config.layers.admin import AdminConfigLayer, defines_provider
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema


@pytest.mark.asyncio
async def test_empty_by_default() -> None:
    layer = AdminConfigLayer()
    result = await layer.load()
    assert result.model_extra == {}


@pytest.mark.asyncio
async def test_always_trusted() -> None:
    assert await AdminConfigLayer().resolve_trust() is True


@pytest.mark.asyncio
async def test_name() -> None:
    assert AdminConfigLayer().name == "admin"


@pytest.mark.asyncio
async def test_load_managed_toml_sets_data() -> None:
    layer = AdminConfigLayer()
    layer.load_managed_toml('active_model = "enforced"\napi_timeout = 12.0\n')
    result = await layer.load(force=True)
    assert result.model_extra == {"active_model": "enforced", "api_timeout": 12.0}


@pytest.mark.asyncio
async def test_load_managed_toml_normalizes_model_arrays() -> None:
    layer = AdminConfigLayer()
    layer.load_managed_toml('[[models]]\nalias = "m1"\nname = "n1"\nprovider = "p"\n')
    result = await layer.load(force=True)
    assert result.model_extra is not None
    assert isinstance(result.model_extra["models"], dict)
    assert "m1" in result.model_extra["models"]


@pytest.mark.asyncio
async def test_save_to_store_raises() -> None:
    layer = AdminConfigLayer()
    with pytest.raises(NotImplementedError):
        await layer._save_to_store(layer.output_schema())


@pytest.mark.asyncio
async def test_admin_layer_shadows_lower_layers() -> None:
    overrides = OverridesLayer(data={"api_timeout": 10.0})
    admin = AdminConfigLayer()

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[overrides, admin],
        default_layer_resolver=lambda: overrides,
    )
    assert orchestrator.config.api_timeout == 10.0

    admin.load_managed_toml("api_timeout = 99.0\n")
    await orchestrator.reload()

    assert orchestrator.config.api_timeout == 99.0


@pytest.mark.asyncio
async def test_write_to_lower_layer_stays_shadowed() -> None:
    overrides = OverridesLayer(data={"api_timeout": 10.0})
    admin = AdminConfigLayer()
    admin.load_managed_toml("api_timeout = 99.0\n")

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[overrides, admin],
        default_layer_resolver=lambda: overrides,
    )
    assert orchestrator.config.api_timeout == 99.0

    await orchestrator.set_field("/api_timeout", 20.0)

    # The write lands in the overrides layer but admin still wins the merge.
    assert orchestrator.config.api_timeout == 99.0


@pytest.mark.asyncio
async def test_a_users_model_threshold_wins_over_an_admin_global() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(
        data={
            "models": {"custom": {"name": "custom", "provider": "mistral"}},
            "active_model": "custom",
        }
    )
    admin = AdminConfigLayer(data={"auto_compact_threshold": 50_000})

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    # The admin global fills a model without a threshold of its own.
    assert orchestrator.config.get_active_model().auto_compact_threshold == 50_000
    alias = orchestrator.config.get_active_model().alias

    failures = await orchestrator.set_field(
        f"/models/{alias}/auto_compact_threshold", 120_000
    )

    assert failures == []
    assert orchestrator.config.get_active_model().auto_compact_threshold == 120_000


@pytest.mark.asyncio
async def test_an_admin_model_threshold_wins_over_the_users() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(data={})
    admin = AdminConfigLayer()

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )
    model = orchestrator.config.get_active_model()
    alias = model.alias
    admin.load_managed_toml(
        f'[[models]]\nalias = "{alias}"\nname = "{model.name}"\n'
        f'provider = "{model.provider}"\nauto_compact_threshold = 300000\n'
    )
    await orchestrator.reload()

    failures = await orchestrator.set_field(
        f"/models/{alias}/auto_compact_threshold", 120_000
    )

    assert failures == []
    assert orchestrator.config.get_active_model().auto_compact_threshold == 300_000


@pytest.mark.asyncio
async def test_admin_global_compaction_threshold_overrides_a_declared_window() -> None:
    # A context window is not a threshold of the model's own: the admin
    # global wins over the default the window would derive.
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(
        data={
            "active_model": "m",
            "models": [
                {
                    "name": "m",
                    "provider": "mistral",
                    "alias": "m",
                    "max_context_length": 262_144,
                }
            ],
        }
    )
    admin = AdminConfigLayer(data={"auto_compact_threshold": 50_000})

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert orchestrator.config.get_active_model().auto_compact_threshold == 50_000


@pytest.mark.asyncio
async def test_admin_allowed_model_names_cannot_be_bypassed_by_a_user_alias() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(
        data={
            "models": [
                {
                    "name": "unapproved-model",
                    "provider": "mistral",
                    "alias": "approved-model",
                }
            ]
        }
    )
    admin = AdminConfigLayer(
        data={"allowed_models": ["mistral-large-4-0", "approved-model"]}
    )

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert set(orchestrator.config.available_models()) == {"mistral-large-4-0"}


@pytest.mark.asyncio
async def test_admin_enable_auto_approve_false_shadows_lower_layers() -> None:
    overrides = OverridesLayer(data={"enable_auto_approve": True})
    admin = AdminConfigLayer()
    admin.load_managed_toml("enable_auto_approve = false\n")

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert orchestrator.config.enable_auto_approve is False

    # A lower-layer write cannot re-enable the mode.
    await orchestrator.set_field("/enable_auto_approve", True)
    assert orchestrator.config.enable_auto_approve is False


@pytest.mark.asyncio
async def test_admin_enable_pr_monitoring_false_shadows_lower_layers() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(data={"enable_pr_monitoring": True})
    admin = AdminConfigLayer()
    admin.load_managed_toml("enable_pr_monitoring = false\n")

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert orchestrator.config.enable_pr_monitoring is False

    # A lower-layer write cannot turn monitoring back on.
    await orchestrator.set_field("/enable_pr_monitoring", True)
    assert orchestrator.config.enable_pr_monitoring is False


@pytest.mark.asyncio
async def test_admin_enable_model_catalog_false_shadows_lower_layers() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(data={"enable_model_catalog": True})
    admin = AdminConfigLayer()
    admin.load_managed_toml("enable_model_catalog = false\n")

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert orchestrator.config.enable_model_catalog is False

    await orchestrator.set_field("/enable_model_catalog", True)
    assert orchestrator.config.enable_model_catalog is False


@pytest.mark.asyncio
async def test_unmatched_admin_allowed_model_names_fail_closed() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(data={})
    admin = AdminConfigLayer(data={"allowed_models": ["missing-model"]})

    with pytest.raises(
        ValueError, match="Admin allowed_models matches none of the configured models"
    ):
        await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[defaults, overrides, admin],
            default_layer_resolver=lambda: overrides,
        )


@pytest.mark.asyncio
async def test_admin_allowed_model_without_a_configured_model_is_not_a_warning() -> (
    None
):
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(data={})
    admin = AdminConfigLayer(
        data={"allowed_models": ["mistral-large-4-0", "undefined-model-*"]}
    )

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert orchestrator.config.validation_warnings == ()


@pytest.mark.asyncio
async def test_admin_allowed_models_replace_a_user_list_without_warning() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(data={"allowed_models": ["typo-*"]})
    admin = AdminConfigLayer(data={"allowed_models": ["mistral-large-4-0"]})

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert orchestrator.config.allowed_models == ["mistral-large-4-0"]
    assert orchestrator.config.validation_warnings == ()


@pytest.mark.asyncio
async def test_user_allowed_model_without_a_configured_model_is_a_warning() -> None:
    defaults = DefaultConfigLayer(schema=VibeConfigSchema)
    overrides = OverridesLayer(
        data={"allowed_models": ["mistral-large-4-0", "undefined-model-*"]}
    )

    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[defaults, overrides],
        default_layer_resolver=lambda: overrides,
    )

    assert (
        "Allowed model 'undefined-model-*' matches none of your configured models."
        in orchestrator.config.validation_warnings
    )


@pytest.mark.asyncio
async def test_defines_provider_names_only_the_org_config_providers() -> None:
    overrides = OverridesLayer(
        data={"providers": [{"name": "local", "api_base": "https://local.example"}]}
    )
    admin = AdminConfigLayer()
    admin.load_managed_toml(
        '[[providers]]\nname = "corp"\napi_base = "https://corp.example"\n'
    )
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[overrides, admin],
        default_layer_resolver=lambda: overrides,
    )

    assert defines_provider(orchestrator, "corp")
    assert not defines_provider(orchestrator, "local")
    assert not defines_provider(orchestrator, "mistral")
