from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from tests.conftest import build_test_vibe_config
from vibe.app_server._effect_output_cap import (
    EFFECT_OUTPUT_TEXT_MAX_CHARS,
    TRUNCATION_MARKER,
)
from vibe.app_server._history_projection import project_message_history
from vibe.app_server._projection import (
    project_config_view,
    project_installed_skill_summaries,
    project_skill_summaries,
)
from vibe.app_server.models import (
    AgentStatsSnapshot,
    CompletedEffectState,
    PublicEffectEntry,
)
from vibe.core.skills.models import InstalledSkill, SkillInfo, SkillScope, SkillSource
from vibe.core.types import FunctionCall, LLMMessage, Role, ToolCall


def test_persisted_huge_tool_output_is_capped() -> None:
    history = project_message_history(
        "session-1",
        [
            LLMMessage(
                role=Role.assistant,
                content="",
                tool_calls=[
                    ToolCall(
                        id="tool-1", function=FunctionCall(name="task", arguments="{}")
                    )
                ],
            ),
            LLMMessage(
                role=Role.tool,
                name="task",
                tool_call_id="tool-1",
                content="x" * (EFFECT_OUTPUT_TEXT_MAX_CHARS * 2),
            ),
        ],
        None,
    )

    effect = next(entry for entry in history if isinstance(entry, PublicEffectEntry))
    assert isinstance(effect.state, CompletedEffectState)
    assert effect.state.output_text == (
        f"{'x' * EFFECT_OUTPUT_TEXT_MAX_CHARS}{TRUNCATION_MARKER}"
    )


def test_config_view_reports_the_configured_default_agent_and_policy() -> None:
    config = project_config_view(
        build_test_vibe_config(default_agent="reviewer", default_approval_policy="ask")
    )

    wire = config.model_dump(mode="json", by_alias=True)
    assert (config.default_agent, config.default_approval_policy) == ("reviewer", "ask")
    assert (wire["defaultAgent"], wire["defaultApprovalPolicy"]) == ("reviewer", "ask")


@pytest.mark.parametrize(
    ("api_base", "telemetry", "enabled"),
    [
        ("https://api.mistral.ai/v1", True, True),
        ("https://api.customer.mistral.ai/v1", True, True),
        ("https://api.asml.example/v1", True, False),
        ("https://api.mistral.ai/v1", False, False),
    ],
)
def test_config_view_gates_the_rust_crash_reporter(
    api_base: str, telemetry: bool, enabled: bool
) -> None:
    from vibe.core.config import ProviderConfig
    from vibe.core.types import Backend

    config = project_config_view(
        build_test_vibe_config(
            enable_telemetry=telemetry,
            providers=[
                ProviderConfig(
                    name="mistral",
                    api_base=api_base,
                    api_key_env_var="MISTRAL_API_KEY",
                    backend=Backend.MISTRAL,
                )
            ],
        )
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["crashReportsEnabled"] is enabled
    assert "enableTelemetry" not in payload


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_cursor_blink(enabled: bool) -> None:
    config = project_config_view(build_test_vibe_config(cursor_blink=enabled))

    assert config.model_dump(mode="json", by_alias=True)["cursorBlink"] is enabled
    legacy_payload = config.model_dump(mode="json", by_alias=True)
    del legacy_payload["cursorBlink"]
    assert type(config).model_validate(legacy_payload).cursor_blink is True


@pytest.mark.parametrize("disabled", [True, False])
def test_config_view_projects_disable_selection_animation(disabled: bool) -> None:
    config = project_config_view(
        build_test_vibe_config(disable_selection_animation=disabled)
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["disableSelectionAnimation"] is disabled
    del payload["disableSelectionAnimation"]
    assert type(config).model_validate(payload).disable_selection_animation is False


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_vim_keybindings(enabled: bool) -> None:
    config = project_config_view(build_test_vibe_config(vim_keybindings=enabled))

    assert config.model_dump(mode="json", by_alias=True)["vimKeybindings"] is enabled
    legacy_payload = config.model_dump(mode="json", by_alias=True)
    del legacy_payload["vimKeybindings"]
    assert type(config).model_validate(legacy_payload).vim_keybindings is False


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_show_dangerous_directory_warning(enabled: bool) -> None:
    config = project_config_view(
        build_test_vibe_config(show_dangerous_directory_warning=enabled)
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["showDangerousDirectoryWarning"] is enabled
    del payload["showDangerousDirectoryWarning"]
    assert type(config).model_validate(payload).show_dangerous_directory_warning


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_collapse_turn_details(enabled: bool) -> None:
    config = project_config_view(build_test_vibe_config(collapse_turn_details=enabled))

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["collapseTurnDetails"] is enabled
    del payload["collapseTurnDetails"]
    assert type(config).model_validate(payload).collapse_turn_details is False


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_enable_sticky_prompt(enabled: bool) -> None:
    config = project_config_view(build_test_vibe_config(enable_sticky_prompt=enabled))

    assert (
        config.model_dump(mode="json", by_alias=True)["enableStickyPrompt"] is enabled
    )
    legacy_payload = config.model_dump(mode="json", by_alias=True)
    del legacy_payload["enableStickyPrompt"]
    assert type(config).model_validate(legacy_payload).enable_sticky_prompt is True


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_enable_user_hints(enabled: bool) -> None:
    config = project_config_view(build_test_vibe_config(enable_user_hints=enabled))

    assert config.model_dump(mode="json", by_alias=True)["enableUserHints"] is enabled
    legacy_payload = config.model_dump(mode="json", by_alias=True)
    del legacy_payload["enableUserHints"]
    assert type(config).model_validate(legacy_payload).enable_user_hints is True


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_enable_mouse_capture(enabled: bool) -> None:
    config = project_config_view(build_test_vibe_config(enable_mouse_capture=enabled))

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["enableMouseCapture"] is enabled
    del payload["enableMouseCapture"]
    assert type(config).model_validate(payload).enable_mouse_capture is True


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_enable_file_autocomplete(enabled: bool) -> None:
    config = project_config_view(
        build_test_vibe_config(enable_file_autocomplete=enabled)
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["enableFileAutocomplete"] is enabled
    del payload["enableFileAutocomplete"]
    assert type(config).model_validate(payload).enable_file_autocomplete is True


def test_config_view_projects_the_tls_trust_policy() -> None:
    config = project_config_view(build_test_vibe_config(enable_system_trust_store=True))

    assert (
        config.model_dump(mode="json", by_alias=True)["enableSystemTrustStore"] is True
    )


@pytest.mark.parametrize(
    ("source", "scope"),
    [
        (SkillSource.LOCAL, SkillScope.GLOBAL),
        (SkillSource.LOCAL, SkillScope.PROJECT),
        (SkillSource.PLUGIN, SkillScope.GLOBAL),
        (SkillSource.REGISTRY, SkillScope.PROJECT),
        (SkillSource.BUILTIN, SkillScope.BUILTIN),
    ],
)
def test_skill_summaries_carry_the_origin_the_slash_menu_tags(
    source: SkillSource, scope: SkillScope
) -> None:
    skill = SkillInfo(
        name="deploy", description="Ship it.", prompt="", source=source, scope=scope
    )

    [summary] = project_skill_summaries([skill])

    payload = summary.model_dump(mode="json", by_alias=True)
    assert (payload["source"], payload["scope"]) == (source.value, scope.value)
    assert payload["userInvocable"] is True


@pytest.mark.parametrize(
    ("source", "enabled", "disabled", "own", "expected"),
    [
        (SkillSource.LOCAL, [], [], None, (True, False)),
        (SkillSource.PLUGIN, [], ["deploy"], None, (True, True)),
        (SkillSource.LOCAL, ["other"], [], None, (False, True)),
        (SkillSource.LOCAL, ["deploy"], [], None, (True, True)),
        (SkillSource.LOCAL, [], ["dep*"], None, (False, True)),
        (SkillSource.LOCAL, [], ["deploy"], ["deploy"], (False, False)),
        (SkillSource.LOCAL, [], ["deploy"], [], (False, True)),
    ],
    ids=[
        "plain",
        "plugin",
        "outside-the-allowlist",
        "inside-the-allowlist",
        "disabled-by-a-pattern",
        "disabled-by-name-in-the-writable-layer",
        "disabled-by-name-in-another-layer",
    ],
)
def test_installed_rows_are_locked_where_the_browser_cannot_switch_them(
    source: SkillSource,
    enabled: list[str],
    disabled: list[str],
    own: list[str] | None,
    expected: tuple[bool, bool],
) -> None:
    skill = SkillInfo(
        name="deploy",
        description="Ship it.",
        prompt="",
        source=source,
        scope=SkillScope.GLOBAL,
    )
    config = build_test_vibe_config(enabled_skills=enabled, disabled_skills=disabled)

    [row] = project_installed_skill_summaries(
        [InstalledSkill(info=skill, active=True)], config, own
    )

    assert (row.enabled, row.locked) == expected


def test_a_skill_picked_for_the_session_offers_no_toggle() -> None:
    skill = SkillInfo(
        name="deploy",
        description="Ship it.",
        prompt="",
        source=SkillSource.REGISTRY,
        scope=SkillScope.SESSION,
    )

    [row] = project_installed_skill_summaries(
        [InstalledSkill(info=skill, active=True)], build_test_vibe_config()
    )

    assert (row.enabled, row.locked) == (True, True)


def test_snapshot_session_cost_discounts_cached_tokens() -> None:
    snapshot = AgentStatsSnapshot(
        session_prompt_tokens=1_000_000,
        session_completion_tokens=0,
        session_cached_tokens=400_000,
        input_price_per_million=1.0,
        cached_input_price_per_million=0.1,
    )
    # 600k * $1/M + 400k * $0.1/M = $0.64
    assert snapshot.session_cost == pytest.approx(0.64)


def test_snapshot_session_cost_bills_cached_at_input_rate_when_unset() -> None:
    snapshot = AgentStatsSnapshot(
        session_prompt_tokens=1_000_000,
        session_completion_tokens=0,
        session_cached_tokens=400_000,
        input_price_per_million=1.0,
    )
    assert snapshot.session_cost == pytest.approx(1.0)


def test_snapshot_session_cost_never_negative_when_cached_exceeds_prompt() -> None:
    snapshot = AgentStatsSnapshot(
        session_prompt_tokens=100_000,
        session_completion_tokens=0,
        session_cached_tokens=190_000,
        input_price_per_million=1.0,
        cached_input_price_per_million=0.1,
    )
    assert snapshot.session_cost == pytest.approx(0.01)


def test_model_config_view_defaults_thinking_levels_for_older_clients() -> None:
    # A payload from an older server lacks thinkingLevels; the view's default
    # keeps such clients rendering the five (ADR 0014).
    from vibe.app_server.config import DEFAULT_THINKING_LEVELS, ModelConfigView

    view = ModelConfigView.model_validate({
        "name": "model-a",
        "alias": "alpha",
        "thinking": "off",
        "supportsImages": False,
        "displayName": "alpha",
    })

    assert list(view.thinking_levels) == list(DEFAULT_THINKING_LEVELS)
    assert view.auto_compact_threshold is None
    assert view.source is None


def _mistral_model(alias: str) -> dict[str, str]:
    return {"name": alias, "provider": "mistral", "alias": alias}


@pytest.mark.asyncio
async def test_config_view_groups_models_by_their_highest_priority_source(
    config_dir: Path,
) -> None:
    """Admin, catalog (in catalog order), session, then local models.

    A model several layers define is one row, in the group of its highest
    defining layer. A setting without ``name`` and ``provider`` defines
    nothing: a user or admin tweak never moves a catalog model,
    and the thinking level a pick writes for the session never moves the
    picked model. The built-in default model is not listed: the catalog
    provides models, so it is not available anymore (VIBE-5548).
    """
    from vibe.core.config import build_default_orchestrator
    from vibe.core.config.layers.admin import AdminConfigLayer
    from vibe.core.config.layers.model_catalog import apply_model_catalog
    from vibe.core.model_catalog import parse_model_catalog_response

    orchestrator = await build_default_orchestrator({
        "models": [
            _mistral_model("session-model"),
            # What a /model pick writes for the session.
            {"alias": "mistral-medium-latest", "thinking": "off"},
        ]
    })
    admin = orchestrator.get_layer(AdminConfigLayer.NAME)
    assert isinstance(admin, AdminConfigLayer)
    admin.restore({
        "models": [
            _mistral_model("admin-model"),
            {"alias": "zai-glm-5-3", "temperature": 0.1},
        ]
    })
    catalog = parse_model_catalog_response({
        "models": [
            {
                "id": model_id,
                "label": model_id,
                "capabilities": {"function_calling": True},
            }
            for model_id in ("zai-glm-5-3", "mistral-large-3", "mistral-medium-latest")
        ]
    })
    assert catalog is not None
    await apply_model_catalog(orchestrator, catalog)
    config_file = config_dir / "config.toml"
    user_config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    user_config.update(
        active_model="local-model",
        models=[
            _mistral_model("local-model"),
            {"name": "zai-glm-5-3", "temperature": 0.9},
        ],
    )
    config_file.write_text(tomli_w.dumps(user_config), encoding="utf-8")
    await orchestrator.reload()

    config = orchestrator.config
    view = project_config_view(config)

    assert [(model.alias, model.source) for model in view.models] == [
        ("admin-model", "admin"),
        ("zai-glm-5-3", "catalog"),
        ("mistral-large-3", "catalog"),
        ("mistral-medium-latest", "catalog"),
        ("session-model", "project"),
        ("local-model", "local"),
    ]
    # The built-in default is not available while the catalog lists models.
    assert "mistral-medium-3.5" not in config.models
    # Display only: the settings still apply.
    assert config.models["zai-glm-5-3"].temperature == 0.1
    assert config.models["mistral-medium-latest"].thinking == "off"
    assert view.active_model.source == "local"
    serialized = view.model_dump(mode="json", by_alias=True)
    assert serialized["models"][0]["source"] == "admin"


@pytest.mark.asyncio
async def test_config_view_lists_a_host_supplied_user_config_as_local() -> None:
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.builder import ConfigBuilder
    from vibe.core.config.layers.default import DefaultConfigLayer
    from vibe.core.config.layers.user import SuppliedUserConfigLayer

    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=VibeConfigSchema),
        SuppliedUserConfigLayer(data={"models": [_mistral_model("host-model")]}),
    ])

    view = project_config_view(await builder.build())

    assert [(model.alias, model.source) for model in view.models] == [
        ("host-model", "local"),
        ("mistral-large-4-0", "local"),
    ]


def test_config_view_carries_each_model_compaction_threshold() -> None:
    from vibe.core.config import ModelConfig

    models = [
        ModelConfig(
            name="model-a",
            provider="mistral",
            alias="alpha",
            max_context_length=100_000,
        ),
        ModelConfig(
            name="model-b",
            provider="mistral",
            alias="beta",
            max_context_length=100_000,
            auto_compact_threshold=60_000,
        ),
    ]
    config = project_config_view(
        build_test_vibe_config(models=models, active_model="alpha")
    )

    # An unset threshold reports the default for the model's window, the one its
    # sessions compact at, so a client can show usage against it.
    assert config.active_model.auto_compact_threshold == 50_000
    assert {model.alias: model.auto_compact_threshold for model in config.models} == {
        "alpha": 50_000,
        "beta": 60_000,
    }


def test_config_view_offers_the_thinking_levels_the_model_accepts() -> None:
    """*Prepare*: GLM 5.3, which always reasons, and a model with no known facts.
    *Do*: Project the config view.
    *Assert*: GLM offers only its levels, no off; the other keeps the config's.
    The picker used to offer off for GLM, and Core refused it.
    """
    from vibe.core.config import ModelConfig

    models = [
        ModelConfig(name="zai-glm-5-3", provider="mistral", alias="glm"),
        ModelConfig(name="model-a", provider="mistral", alias="alpha"),
    ]

    config = project_config_view(
        build_test_vibe_config(models=models, active_model="glm")
    )

    assert config.active_model.thinking_levels == ["low", "high", "max"]
    assert {model.alias: model.thinking_levels for model in config.models} == {
        "glm": ["low", "high", "max"],
        "alpha": ["off", "low", "medium", "high", "max"],
    }


@pytest.mark.parametrize(
    ("written", "levels", "runs"),
    [(None, None, "low"), ("high", None, "high"), (None, ["low", "high"], "high")],
    ids=["unset", "written", "unset-on-listed-levels"],
)
def test_config_view_reports_the_thinking_level_the_session_runs(
    written: str | None, levels: list[str] | None, runs: str
) -> None:
    """*Prepare*: GLM 5.3, which always reasons at low, high or max, with no level
    written, one of its own, or no level and its config listing low and high.
    *Do*: Project the config view.
    *Assert*: The view reports the level the session runs, one of those offered:
    a listed set starts on its default, high. It used to report the raw config
    value, off, outside the options, so the picker highlighted another level
    than the current one.
    """
    from vibe.acp.utils import make_thinking_response
    from vibe.core.config import ModelConfig

    fields: dict[str, Any] = {"name": "zai-glm-5-3", "provider": "mistral"}
    if written is not None:
        fields["thinking"] = written
    if levels is not None:
        fields["thinking_levels"] = levels
    models = [ModelConfig.model_validate({**fields, "alias": "glm"})]

    config = project_config_view(
        build_test_vibe_config(models=models, active_model="glm")
    )

    assert config.active_model.thinking == runs
    assert config.active_model.thinking in config.active_model.thinking_levels
    assert config.models[0].thinking == runs
    # ACP's thinking option reads the same view.
    option = make_thinking_response(config)
    assert option.current_value == runs
    assert runs in {choice.value for choice in option.options}


def test_config_view_reports_a_listed_default_when_the_facts_do_not_compile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A model listing low, medium and high with no level, whose
    route facts fail to compile.
    *Do*: Project the config view.
    *Assert*: It still reports the level its sessions start on, high, among the
    levels it lists, and offers no off it does not have.
    """
    from vibe.app_server import _completion_facts
    from vibe.core.config import ModelConfig

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise _completion_facts.ModelFactsError("No completion profile fits")

    monkeypatch.setattr(_completion_facts, "compile_agent_route_facts", refuse)
    models = [
        ModelConfig(
            name="model-a",
            provider="mistral",
            alias="alpha",
            thinking_levels=["low", "medium", "high"],
        )
    ]

    config = project_config_view(
        build_test_vibe_config(models=models, active_model="alpha")
    )

    assert config.active_model.thinking == "high"
    assert config.active_model.thinking_levels == ["low", "medium", "high"]


def test_config_view_default_alias_never_follows_the_active_model() -> None:
    """``default_model_alias`` names the configured default, never the pin.

    It used to be read off the active model unless the caller passed
    ``active_model_pinned``, so any projection that omitted the flag -- every
    unified-harness runtime snapshot -- advertised the user's own pinned model
    as the "Default (currently ...)" hint.
    """
    from vibe.core.config import ModelConfig

    models = [
        ModelConfig(name="model-a", provider="mistral", alias="alpha"),
        ModelConfig(name="model-b", provider="mistral", alias="beta"),
    ]
    pinned_config = build_test_vibe_config(models=models, active_model="beta")

    pinned = project_config_view(pinned_config, active_model_pinned=True)
    # A caller that forgets the flag still must not echo the pin back as the
    # default; only ``active_model_pinned`` itself may differ.
    unflagged = project_config_view(pinned_config)
    unpinned = project_config_view(
        build_test_vibe_config(models=models, active_model="")
    )

    assert pinned.active_model.alias == "beta"
    assert pinned.default_model_alias == "alpha"
    assert pinned.default_model_display_name == "alpha"
    assert unflagged.default_model_alias == "alpha"
    assert unpinned.active_model.alias == "alpha"
    assert unpinned.default_model_alias == "alpha"


@pytest.mark.parametrize("active_model", ["text", "vision"])
def test_config_view_reports_file_image_delivery_per_model(active_model: str) -> None:
    from vibe.core.config import ModelConfig

    config = build_test_vibe_config(
        models=[
            ModelConfig(
                name="text-model",
                provider="mistral",
                alias="text",
                supports_images=False,
            ),
            ModelConfig(
                name="vision-model",
                provider="mistral",
                alias="vision",
                supports_images=True,
            ),
        ],
        active_model=active_model,
    )

    view = project_config_view(config, image_fallback=True)
    delivery_by_alias = {model.alias: model.image_delivery for model in view.models}

    assert delivery_by_alias == {"text": "resource_link", "vision": "native"}
    assert view.active_model.image_delivery == delivery_by_alias[active_model]
    serialized = view.model_dump(mode="json", by_alias=True)
    assert serialized["activeModel"]["imageDelivery"] == delivery_by_alias[active_model]
    assert [model["imageDelivery"] for model in serialized["models"]] == [
        "resource_link",
        "native",
    ]


def test_config_view_reports_the_models_that_require_an_upgrade() -> None:
    from vibe.core.config import ModelConfig
    from vibe.core.config.models import ModelRequirement

    config = build_test_vibe_config(
        models=[
            ModelConfig(name="free-model", provider="mistral", alias="free"),
            ModelConfig(
                name="paid-model",
                provider="mistral",
                alias="paid",
                requires=ModelRequirement(kind="higher_plan"),
            ),
        ],
        active_model="free",
    )

    serialized = project_config_view(config).model_dump(mode="json", by_alias=True)

    assert {model["alias"]: model["requires"] for model in serialized["models"]} == {
        "free": None,
        "paid": {"kind": "higher_plan"},
    }


def test_config_view_offers_a_cost_budget_only_on_priced_models() -> None:
    """*Prepare*: An unpriced active model, a model priced by input and output
    rates, and one priced by a cached input rate alone.
    *Do*: Project the config view.
    *Assert*: Only the priced models offer a cost budget, as ``goal/set``
    accepts one on them only.
    """
    from vibe.core.config import ModelConfig

    config = build_test_vibe_config(
        models=[
            ModelConfig(name="local-model", provider="mistral", alias="local"),
            ModelConfig(
                name="large-model",
                provider="mistral",
                alias="large",
                input_price=2.0,
                output_price=6.0,
            ),
            ModelConfig(
                name="cached-model",
                provider="mistral",
                alias="cached",
                cached_input_price=0.2,
            ),
        ],
        active_model="local",
    )

    serialized = project_config_view(config).model_dump(mode="json", by_alias=True)

    assert serialized["activeModel"]["costBudgetAvailable"] is False
    assert {
        model["alias"]: model["costBudgetAvailable"] for model in serialized["models"]
    } == {"local": False, "large": True, "cached": True}


def test_config_view_does_not_advertise_file_delivery_without_runtime_support() -> None:
    from vibe.core.config import ModelConfig

    config = build_test_vibe_config(
        models=[ModelConfig(name="text-model", provider="mistral", alias="text")],
        active_model="text",
    )

    view = project_config_view(config)

    assert view.active_model.image_delivery is None
    assert view.models[0].image_delivery is None


def test_config_view_image_support_widens_for_a_backend_that_can_fall_back() -> None:
    """``images_supported`` gates the send; it is not the model's own vision.

    The unified backend describes an image for a blind model, so it accepts an
    attachment ``active_model.supports_images`` would reject -- but only when a
    describer is actually reachable. Without one the model would get ``[Image]``
    in place of the pixels, so the send is refused instead.
    """
    from vibe.core.config import ModelConfig

    blind = build_test_vibe_config(
        models=[ModelConfig(name="model-a", provider="mistral", alias="blind")],
        active_model="blind",
    )
    describable = build_test_vibe_config(
        models=[
            ModelConfig(name="model-a", provider="mistral", alias="blind"),
            ModelConfig(
                name="model-b", provider="mistral", alias="sees", supports_images=True
            ),
        ],
        active_model="blind",
    )
    sees = build_test_vibe_config(
        models=[
            ModelConfig(
                name="model-b", provider="mistral", alias="sees", supports_images=True
            )
        ],
        active_model="sees",
    )

    assert project_config_view(blind).images_supported is False
    assert project_config_view(blind, image_fallback=True).images_supported is False
    assert (
        project_config_view(describable, image_fallback=True).images_supported is True
    )
    assert project_config_view(sees).images_supported is True


@pytest.mark.asyncio
async def test_apply_cached_experiment_variants_sets_the_cached_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # End-to-end for the warm-cache startup path.
    from vibe.app_server._cached_layers import _apply_cached_experiment_variants
    from vibe.core.config import build_default_orchestrator
    from vibe.core.experiments import cache
    from vibe.core.experiments.active import ExperimentName
    from vibe.core.experiments.models import EvalResponse

    monkeypatch.setattr(
        cache, "_cache_key", lambda _config, _credentials=None: "user-abc"
    )
    orchestrator = await build_default_orchestrator()
    behavior = ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value
    response = EvalResponse.model_validate({
        "features": {behavior: {"rules": [{"force": "Cached behavior."}]}}
    })
    cache.store_cached_eval_response(orchestrator.config, response)
    assert not orchestrator.config.system_prompt_behavior

    await _apply_cached_experiment_variants(orchestrator)

    assert orchestrator.config.system_prompt_behavior == "Cached behavior."


@pytest.mark.asyncio
async def test_apply_cached_experiment_variants_noop_on_cold_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._cached_layers import _apply_cached_experiment_variants
    from vibe.core.config import build_default_orchestrator
    from vibe.core.experiments import cache

    monkeypatch.setattr(
        cache, "_cache_key", lambda _config, _credentials=None: "user-abc"
    )
    orchestrator = await build_default_orchestrator()

    await _apply_cached_experiment_variants(orchestrator)

    assert not orchestrator.config.system_prompt_behavior


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "opt_out",
    [
        {"enable_telemetry": True, "experiments": {"enable": False}},
        {"enable_telemetry": False},
    ],
    ids=["experiments-off", "telemetry-off"],
)
async def test_a_cached_system_prompt_variant_is_not_applied_when_experiments_are_off(
    monkeypatch: pytest.MonkeyPatch, opt_out: dict[str, object]
) -> None:
    """An evaluation run turns experiments off, so a system prompt variant cached
    by an earlier interactive session must not change its prompt.
    """
    from vibe.app_server._cached_layers import _apply_cached_experiment_variants
    from vibe.core.config import build_default_orchestrator
    from vibe.core.experiments import cache
    from vibe.core.experiments.active import ExperimentName
    from vibe.core.experiments.models import EvalResponse

    monkeypatch.setattr(
        "vibe.core.telemetry.send.mistral_credential_cache_key",
        lambda _config, _credentials=None: "user-abc",
    )
    interactive = await build_default_orchestrator({"enable_telemetry": True})
    default_prompt = interactive.config.system_prompt_id
    variant = "cli_2026-08_v3"
    assert variant != default_prompt
    cache.store_cached_eval_response(
        interactive.config,
        EvalResponse.model_validate({
            "features": {
                ExperimentName.SYSTEM_PROMPT.value: {"rules": [{"force": variant}]}
            }
        }),
    )
    await _apply_cached_experiment_variants(interactive)
    assert interactive.config.system_prompt_id == variant

    evaluation = await build_default_orchestrator(opt_out)
    await _apply_cached_experiment_variants(evaluation)

    assert evaluation.config.system_prompt_id == default_prompt


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_sandbox_flag_before_opt_in(enabled: bool) -> None:
    config = project_config_view(
        build_test_vibe_config(experimental_enable_sandbox=enabled)
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload.pop("experimentalEnableSandbox") is enabled
    assert type(config).model_validate(payload).experimental_enable_sandbox is False


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_experimental_enable_storage_usage(enabled: bool) -> None:
    config = project_config_view(
        build_test_vibe_config(experimental_enable_storage_usage=enabled)
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["experimentalEnableStorageUsage"] is enabled
    del payload["experimentalEnableStorageUsage"]
    assert (
        type(config).model_validate(payload).experimental_enable_storage_usage is False
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_config_view_projects_experimental_shared_app_server(enabled: bool) -> None:
    config = project_config_view(
        build_test_vibe_config(experimental_shared_app_server=enabled)
    )

    payload = config.model_dump(mode="json", by_alias=True)
    assert payload["experimentalSharedAppServer"] is enabled
    del payload["experimentalSharedAppServer"]
    assert type(config).model_validate(payload).experimental_shared_app_server is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin", "expected", "enforced"),
    [(None, True, False), (False, False, True), (True, True, True)],
)
async def test_config_view_says_whether_the_org_enforces_the_shared_app_server(
    config_dir: Path, admin: bool | None, expected: bool, enforced: bool
) -> None:
    """The client lets VIBE_EXPERIMENTAL_SHARED_APP_SERVER win only over the
    user's own config, so it must know when the value is the organization's.
    """
    from vibe.core.config import build_default_orchestrator
    from vibe.core.config.layers.admin import AdminConfigLayer

    config_file = config_dir / "config.toml"
    data = tomllib.loads(config_file.read_text(encoding="utf-8"))
    data["experimental_shared_app_server"] = True
    config_file.write_text(tomli_w.dumps(data), encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    if admin is not None:
        orchestrator.replace_or_append_layer(
            AdminConfigLayer.NAME,
            AdminConfigLayer(data={"experimental_shared_app_server": admin}),
        )
        await orchestrator.reload()

    payload = project_config_view(orchestrator.config).model_dump(
        mode="json", by_alias=True
    )

    assert payload["experimentalSharedAppServer"] is expected
    assert payload["experimentalSharedAppServerEnforced"] is enforced


@pytest.mark.asyncio
async def test_config_view_reports_growthbooks_shared_app_server_as_not_enforced(
    config_dir: Path,
) -> None:
    """A GrowthBook rollout is not the organization's: the client's
    VIBE_EXPERIMENTAL_SHARED_APP_SERVER still wins over it.
    """
    from vibe.core.config import build_default_orchestrator
    from vibe.core.config.layers.growthbook import (
        GrowthbookLayer,
        set_variants_and_reload,
    )
    from vibe.core.experiments.active import ExperimentName

    orchestrator = await build_default_orchestrator()
    layer = orchestrator.get_layer(GrowthbookLayer.NAME)
    assert isinstance(layer, GrowthbookLayer)
    await set_variants_and_reload(
        orchestrator, layer, {ExperimentName.SHARED_APP_SERVER.value: True}
    )

    payload = project_config_view(orchestrator.config).model_dump(
        mode="json", by_alias=True
    )

    assert payload["experimentalSharedAppServer"] is True
    assert payload["experimentalSharedAppServerEnforced"] is False
