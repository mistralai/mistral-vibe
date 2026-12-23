from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vibe.core.config import ConfigLayer, RawConfig, build_default_orchestrator
from vibe.core.config.layers.growthbook import GrowthbookLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.vibe_schema import DEFAULT_MODELS
from vibe.core.experiments.active import ExperimentName
from vibe.core.experiments.client import RemoteEvalClient
from vibe.core.experiments.manager import (
    ExperimentManager,
    config_variants_from_response,
)
from vibe.core.experiments.models import EvalResponse, ExperimentAttributes


class _StubClient(RemoteEvalClient):
    def __init__(self, response: EvalResponse | None) -> None:
        self._response = response

    async def evaluate(self, attributes: ExperimentAttributes) -> EvalResponse | None:
        return self._response

    async def aclose(self) -> None:
        pass


def _response_forcing(variant: str) -> EvalResponse:
    return EvalResponse.model_validate({
        "features": {
            ExperimentName.SYSTEM_PROMPT.value: {
                "defaultValue": "cli",
                "rules": [
                    {
                        "force": variant,
                        "tracks": [
                            {
                                "experiment": {
                                    "key": ExperimentName.SYSTEM_PROMPT.value
                                },
                                "result": {
                                    "key": "1",
                                    "variationId": 1,
                                    "inExperiment": True,
                                },
                            }
                        ],
                    }
                ],
            }
        }
    })


def _response_forcing_managed_shell(variant: str) -> EvalResponse:
    return EvalResponse.model_validate({
        "features": {
            ExperimentName.MANAGED_SHELL_TOOLS.value: {
                "defaultValue": "legacy",
                "rules": [
                    {
                        "force": variant,
                        "tracks": [
                            {
                                "experiment": {
                                    "key": ExperimentName.MANAGED_SHELL_TOOLS.value
                                },
                                "result": {
                                    "key": "1",
                                    "variationId": 1,
                                    "inExperiment": True,
                                },
                            }
                        ],
                    }
                ],
            }
        }
    })


def _response_forcing_registry_skills(variant: str) -> EvalResponse:
    return EvalResponse.model_validate({
        "features": {
            ExperimentName.REGISTRY_SKILLS.value: {
                "defaultValue": "off",
                "rules": [
                    {
                        "force": variant,
                        "tracks": [
                            {
                                "experiment": {
                                    "key": ExperimentName.REGISTRY_SKILLS.value
                                },
                                "result": {
                                    "key": "1",
                                    "variationId": 1,
                                    "inExperiment": True,
                                },
                            }
                        ],
                    }
                ],
            }
        }
    })


def _response_forcing_without_tracks(variant: str) -> EvalResponse:
    return EvalResponse.model_validate({
        "features": {
            ExperimentName.SYSTEM_PROMPT.value: {
                "defaultValue": "cli",
                "rules": [{"force": variant, "tracks": []}],
            }
        }
    })


def _response_forcing_not_in_experiment(variant: str) -> EvalResponse:
    return EvalResponse.model_validate({
        "features": {
            ExperimentName.SYSTEM_PROMPT.value: {
                "defaultValue": "cli",
                "rules": [
                    {
                        "force": variant,
                        "tracks": [
                            {
                                "experiment": {
                                    "key": ExperimentName.SYSTEM_PROMPT.value
                                },
                                "result": {
                                    "key": "1",
                                    "variationId": 1,
                                    "inExperiment": False,
                                },
                            }
                        ],
                    }
                ],
            }
        }
    })


def _response_with_default_value(variant: str) -> EvalResponse:
    return EvalResponse.model_validate({
        "features": {
            ExperimentName.SYSTEM_PROMPT.value: {"defaultValue": variant, "rules": []}
        }
    })


def _manager_with_variant(variant: str) -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(_response_forcing(variant))
    return manager


def _manager_with_managed_shell_variant(variant: str) -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(_response_forcing_managed_shell(variant))
    return manager


def _manager_with_registry_skills_variant(variant: str) -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(_response_forcing_registry_skills(variant))
    return manager


def _manager_with_forced_variant_without_tracks(variant: str) -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(_response_forcing_without_tracks(variant))
    return manager


def _manager_with_forced_variant_not_in_experiment(variant: str) -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(_response_forcing_not_in_experiment(variant))
    return manager


def _manager_with_default_value(variant: str) -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(_response_with_default_value(variant))
    return manager


def _manager_with_system_prompt_behavior(
    text: object, *, variant: str | None = None
) -> ExperimentManager:
    features: dict[str, Any] = {
        ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: {
            "defaultValue": "",
            "rules": [{"force": text}],
        }
    }
    if variant is not None:
        features[ExperimentName.SYSTEM_PROMPT.value] = {
            "defaultValue": "cli",
            "rules": [{"force": variant}],
        }
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(EvalResponse.model_validate({"features": features}))
    return manager


def _manager_without_variant() -> ExperimentManager:
    manager = ExperimentManager(client=_StubClient(None))
    manager.hydrate(EvalResponse.model_validate({"features": {}}))
    return manager


def _require_growthbook_layer(layer: ConfigLayer[RawConfig]) -> GrowthbookLayer:
    assert isinstance(layer, GrowthbookLayer)
    return layer


@pytest.mark.asyncio
async def test_returns_empty_before_experiment_manager_is_set() -> None:
    layer = GrowthbookLayer()

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_returns_empty_when_experiment_manager_has_no_variant() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_without_variant().config_variants())

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_maps_system_prompt_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_variant("tests").config_variants())

    data = await layer.load()

    assert data.model_dump() == {"system_prompt_id": "tests"}


@pytest.mark.asyncio
async def test_maps_ml4_system_prompt_experiment_variant_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_variant("cli_ml4_2026-10_v2").config_variants())

    data = await layer.load()

    assert data.model_dump() == {"system_prompt_id": "cli_ml4_2026-10_v2"}


@pytest.mark.asyncio
async def test_maps_managed_shell_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_managed_shell_variant("managed").config_variants())

    data = await layer.load()

    assert data.model_dump() == {"managed_shell_tools_enabled": True}


@pytest.mark.asyncio
async def test_maps_smart_approve_available_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.SMART_APPROVE.value: "on"})

    data = await layer.load()

    assert data.model_dump() == {"smart_approve_available": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["ask", "accept-edits", "smart-approve"])
async def test_maps_default_agent_experiment_to_config_field(agent: str) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.DEFAULT_AGENT.value: agent})

    data = await layer.load()

    assert data.model_dump() == {"default_agent": agent}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant", ["", "auto-approve", "plan", "explore", "lean", "nope", True]
)
async def test_default_agent_experiment_ignores_values_it_may_not_roll_out(
    variant: object,
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.DEFAULT_AGENT.value: variant})

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_maps_mistral_mcp_connector_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.MISTRAL_MCP_CONNECTOR.value: True})

    data = await layer.load()

    assert data.model_dump() == {"experimental_enable_mistral_mcp_connector": True}


@pytest.mark.asyncio
async def test_maps_boolean_true_variant_to_smart_approve() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.SMART_APPROVE.value: "true"})

    data = await layer.load()

    assert data.model_dump() == {"smart_approve_available": True}


@pytest.mark.asyncio
async def test_boolean_false_variant_leaves_smart_approve_unset() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.SMART_APPROVE.value: "false"})

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_default_value_rollout_sets_smart_approve_end_to_end() -> None:
    response = EvalResponse.model_validate({
        "features": {
            ExperimentName.SMART_APPROVE.value: {"defaultValue": True, "rules": []},
            ExperimentName.DEFAULT_AGENT.value: {
                "defaultValue": "smart-approve",
                "rules": [],
            },
        }
    })
    layer = GrowthbookLayer()
    layer.set_variants(config_variants_from_response(response))

    data = await layer.load()

    assert data.model_dump() == {
        "smart_approve_available": True,
        "default_agent": "smart-approve",
    }


@pytest.mark.asyncio
async def test_maps_registry_skills_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_registry_skills_variant("on").config_variants())

    data = await layer.load()

    assert data.model_dump() == {"experimental_enable_registry_skills": True}


@pytest.mark.asyncio
async def test_ignores_registry_skills_off_variant() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_registry_skills_variant("off").config_variants())

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.parametrize(
    ("variant", "expected"), [(True, True), ("on", True), (False, None), ("off", None)]
)
@pytest.mark.asyncio
async def test_maps_the_wake_on_process_end_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.WAKE_ON_PROCESS_END.value: variant})

    data = await layer.load()

    assert data.model_dump().get("wake_on_process_end") == expected


@pytest.mark.parametrize(
    ("variant", "expected"), [(True, True), ("on", True), (False, None), ("off", None)]
)
@pytest.mark.asyncio
async def test_maps_the_shared_app_server_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.SHARED_APP_SERVER.value: variant})

    data = await layer.load()

    assert data.model_dump().get("experimental_shared_app_server") == expected


@pytest.mark.parametrize(
    ("variant", "expected"), [(True, True), ("on", True), (False, None), ("off", None)]
)
@pytest.mark.asyncio
async def test_maps_the_final_message_guidance_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.FINAL_MESSAGE_GUIDANCE.value: variant})

    data = await layer.load()

    assert (
        data.model_dump().get("experimental_enable_final_message_guidance") == expected
    )


@pytest.mark.parametrize(
    ("variant", "expected"), [(True, True), ("on", True), (False, None), ("off", None)]
)
@pytest.mark.asyncio
async def test_maps_the_minimal_harness_prompt_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.MINIMAL_HARNESS_PROMPT.value: variant})

    data = await layer.load()

    assert data.model_dump().get("experimental_minimal_harness_prompt") == expected


@pytest.mark.parametrize(("variant", "expected"), [(True, True), ("off", None)])
@pytest.mark.asyncio
async def test_maps_the_pr_auto_fix_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.PR_AUTO_FIX.value: variant})

    data = await layer.load()

    assert data.model_dump().get("experimental_enable_pr_auto_fix") == expected


@pytest.mark.parametrize(("variant", "expected"), [(True, True), ("off", None)])
@pytest.mark.asyncio
async def test_maps_the_pr_auto_fix_new_prs_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.PR_AUTO_FIX_NEW_PRS.value: variant})

    data = await layer.load()

    assert data.model_dump().get("pr_auto_fix_new_prs") == expected


@pytest.mark.asyncio
async def test_smart_approve_off_variant_maps_nothing() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.SMART_APPROVE.value: "off"})

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_maps_forced_system_prompt_without_tracks_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(
        _manager_with_forced_variant_without_tracks("tests").config_variants()
    )

    data = await layer.load()

    assert data.model_dump() == {"system_prompt_id": "tests"}


@pytest.mark.asyncio
async def test_maps_forced_system_prompt_not_in_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(
        _manager_with_forced_variant_not_in_experiment("tests").config_variants()
    )

    data = await layer.load()

    assert data.model_dump() == {"system_prompt_id": "tests"}


@pytest.mark.asyncio
async def test_ignores_unknown_system_prompt_variant() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(
        _manager_with_variant("removed_after_graduation_2025_07").config_variants()
    )

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_growthbook_default_value_equal_to_baseline_not_applied() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_default_value("cli").config_variants())

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_growthbook_differing_default_value_is_applied() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_default_value("tests").config_variants())

    data = await layer.load()

    assert data.model_dump() == {"system_prompt_id": "tests"}


@pytest.mark.asyncio
async def test_default_orchestrator_applies_growthbook_layer() -> None:
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_manager_with_variant("tests").config_variants())

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "tests"


@pytest.mark.asyncio
async def test_selected_toml_wins_over_growthbook_layer(config_dir: Path) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text('system_prompt_id = "minimal"\n', encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_manager_with_variant("tests").config_variants())

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "minimal"


@pytest.mark.asyncio
async def test_selected_toml_disables_growthbook_managed_shell(
    config_dir: Path,
) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text("managed_shell_tools_enabled = false\n", encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_manager_with_managed_shell_variant("managed").config_variants())

    await orchestrator.reload()

    assert orchestrator.config.managed_shell_tools_enabled is False


@pytest.mark.asyncio
async def test_forced_growthbook_variant_without_tracks_loses_to_selected_toml(
    config_dir: Path,
) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text('system_prompt_id = "minimal"\n', encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(
        _manager_with_forced_variant_without_tracks("tests").config_variants()
    )

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "minimal"


@pytest.mark.asyncio
async def test_forced_growthbook_variant_not_in_experiment_loses_to_selected_toml(
    config_dir: Path,
) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text('system_prompt_id = "minimal"\n', encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(
        _manager_with_forced_variant_not_in_experiment("tests").config_variants()
    )

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "minimal"


@pytest.mark.asyncio
async def test_growthbook_default_value_does_not_override_selected_toml(
    config_dir: Path,
) -> None:
    config_path = config_dir / "config.toml"
    config_path.write_text('system_prompt_id = "minimal"\n', encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_manager_with_default_value("tests").config_variants())

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "minimal"


@pytest.mark.asyncio
async def test_unknown_system_prompt_variant_does_not_break_reload() -> None:
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(
        _manager_with_variant("removed_after_graduation_2025_07").config_variants()
    )

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "cli"


@pytest.mark.asyncio
async def test_runtime_overrides_win_over_growthbook_layer() -> None:
    orchestrator = await build_default_orchestrator({"system_prompt_id": "minimal"})
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_manager_with_variant("tests").config_variants())

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_id == "minimal"


@pytest.mark.asyncio
async def test_copied_orchestrator_keeps_growthbook_variant_after_reload() -> None:
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_manager_with_variant("tests").config_variants())
    await orchestrator.reload()

    copied = orchestrator.copy()

    failures = await copied.set_field(
        "/include_commit_signature",
        False,
        reason="exercise copied orchestrator reload",
        target_layer=OverridesLayer.NAME,
    )

    assert failures == []
    assert copied.config.system_prompt_id == "tests"


_SESSION_API_ENV = "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API"
_RETIRED_SESSION_API_FLAG = "vibe_cli_local_runtime_session_api_migration"


async def _session_api_switch(
    monkeypatch: pytest.MonkeyPatch, *, flag: object | None, env: str | None
) -> bool:
    if env is None:
        monkeypatch.delenv(_SESSION_API_ENV, raising=False)
    else:
        monkeypatch.setenv(_SESSION_API_ENV, env)
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    if flag is not None:
        layer.set_variants({_RETIRED_SESSION_API_FLAG: flag})
    await orchestrator.reload()
    return orchestrator.config.experimental_local_runtime_session_api


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "env", "expected"),
    [
        (None, None, True),
        (False, None, True),
        ("off", None, True),
        (None, "false", False),
        (True, "false", False),
        (None, "true", True),
    ],
)
async def test_the_session_api_switch_is_on_unless_the_environment_turns_it_off(
    monkeypatch: pytest.MonkeyPatch,
    flag: object | None,
    env: str | None,
    expected: bool,
) -> None:
    """*Prepare*: The retired migration flag and the environment variable, each
        set or not.
    *Do*: Resolve the configuration.
    *Assert*: The switch is on by default, ignores the retired flag, and
        follows the environment variable whenever it is set.
    """
    # Do
    switch = await _session_api_switch(monkeypatch, flag=flag, env=env)

    # Assert
    assert switch is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "env", "expected"),
    [
        pytest.param(None, None, False, id="default"),
        pytest.param(True, None, True, id="flag-on"),
        pytest.param(True, "false", False, id="env-false-beats-flag-on"),
        pytest.param(False, "true", True, id="env-true-beats-flag-off"),
    ],
)
async def test_the_target_runtime_switch_follows_the_environment_then_the_flag(
    monkeypatch: pytest.MonkeyPatch,
    flag: object | None,
    env: str | None,
    expected: bool,
) -> None:
    """*Prepare*: The target runtime flag and the environment variable, each
        set or not.
    *Do*: Resolve the configuration.
    *Assert*: The environment variable decides whenever it is set; otherwise
        the flag does; otherwise the switch is off.
    """
    # Prepare
    if env is None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
    else:
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", env)
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    if flag is not None:
        layer.set_variants({ExperimentName.TARGET_RUNTIME.value: flag})

    # Do
    await orchestrator.reload()

    # Assert
    assert orchestrator.config.experimental_target_runtime is expected


@pytest.mark.asyncio
async def test_maps_storage_usage_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.STORAGE_USAGE.value: True})

    data = await layer.load()

    assert data.model_dump() == {"experimental_enable_storage_usage": True}


@pytest.mark.parametrize(
    ("variant", "expected"), [(True, True), ("on", True), (False, None), ("off", None)]
)
@pytest.mark.asyncio
async def test_maps_the_sandbox_experiment_to_its_config_field(
    variant: object, expected: bool | None
) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.SANDBOX.value: variant})

    data = await layer.load()

    assert data.model_dump().get("experimental_enable_sandbox") == expected


@pytest.mark.asyncio
async def test_ignores_storage_usage_off_variant() -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.STORAGE_USAGE.value: False})

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_maps_system_prompt_behavior_experiment_to_config_field() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(
        _manager_with_system_prompt_behavior(
            "  You are a remote prompt.\n", variant="cli_ml4_2026-10_v2"
        ).config_variants()
    )

    data = await layer.load()

    assert data.model_dump() == {
        "system_prompt_id": "cli_ml4_2026-10_v2",
        "system_prompt_behavior": "You are a remote prompt.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "   \n", 42, {"prompt": "x"}])
async def test_ignores_blank_or_non_string_system_prompt_behavior(text: object) -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_manager_with_system_prompt_behavior(text).config_variants())

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_default_orchestrator_applies_growthbook_behavior() -> None:
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(
        _manager_with_system_prompt_behavior(
            "You are a remote prompt."
        ).config_variants()
    )

    await orchestrator.reload()

    assert orchestrator.config.system_prompt_behavior == "You are a remote prompt."
    assert (
        orchestrator.config.origin_of("system_prompt_behavior") == GrowthbookLayer.NAME
    )


@pytest.mark.asyncio
async def test_maps_model_system_prompts_dict_and_json_string_to_config_field() -> None:
    for raw in (
        {"  mistral-large-4-0 ": "  Be brief.\n", "mistral-medium-3.5": "Be thorough."},
        '{"mistral-large-4-0": "Be brief.", "mistral-medium-3.5": "Be thorough."}',
    ):
        layer = GrowthbookLayer()
        layer.set_variants({ExperimentName.MODEL_SYSTEM_PROMPTS.value: raw})

        data = await layer.load()

        assert data.model_dump() == {
            "model_system_prompts": {
                "mistral-large-4-0": "Be brief.",
                "mistral-medium-3.5": "Be thorough.",
            }
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {},
        "",
        "not json",
        42,
        True,
        ["mistral-large-4-0"],
        {"mistral-large-4-0": ""},
        {"mistral-large-4-0": "   \n"},
        {"   ": "Ignored blank key."},
        {"mistral-large-4-0": 123},
        {"mistral-large-4-0": None},
    ],
)
async def test_ignores_invalid_or_empty_model_system_prompts(payload: object) -> None:
    layer = GrowthbookLayer()
    layer.set_variants({ExperimentName.MODEL_SYSTEM_PROMPTS.value: payload})

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_filters_invalid_entries_from_model_system_prompts_and_keeps_valid() -> (
    None
):
    layer = GrowthbookLayer()
    layer.set_variants({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
            "mistral-large-4-0": "  Valid prompt.  ",
            "blank-value": "   ",
            "non-string": 42,
            "   ": "blank key",
            123: "non-string key",
        }
    })

    data = await layer.load()

    assert data.model_dump() == {
        "model_system_prompts": {"mistral-large-4-0": "Valid prompt."}
    }


@pytest.mark.asyncio
async def test_default_orchestrator_applies_model_system_prompts() -> None:
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
            "mistral-large-4-0": "Model specific guidance."
        }
    })

    await orchestrator.reload()

    assert orchestrator.config.model_system_prompts == {
        "mistral-large-4-0": "Model specific guidance."
    }
    assert orchestrator.config.origin_of("model_system_prompts") == GrowthbookLayer.NAME


# Flags Vibe used to read for its models: GrowthBook may still serve them.
_RETIRED_MODEL_FLAGS: dict[str, object] = {
    "vibe_cli_extra_models": {
        "models": [{"name": "glm-5-3", "provider": "mistral", "alias": "glm-5-3"}]
    },
    "vibe_cli_default_routing_model": {
        "active_model": "glm-5-2",
        "model_config": {
            "name": "zai-glm-5-2",
            "provider": "mistral",
            "alias": "glm-5-2",
        },
    },
    "vibe_cli_model_catalog": True,
}


@pytest.mark.asyncio
async def test_the_retired_model_flags_map_nothing() -> None:
    layer = GrowthbookLayer()
    layer.set_variants(_RETIRED_MODEL_FLAGS)

    data = await layer.load()

    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_the_retired_model_flags_keep_the_built_in_models(
    config_dir: Path,
) -> None:
    (config_dir / "config.toml").write_text("", encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    layer.set_variants(_RETIRED_MODEL_FLAGS)

    await orchestrator.reload()

    config = orchestrator.config
    assert list(config.available_models()) == [model.alias for model in DEFAULT_MODELS]
    assert config.get_active_model().alias == DEFAULT_MODELS[0].alias
    assert config.origin_of("enable_model_catalog") != GrowthbookLayer.NAME


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_from_cache", "incoming_from_cache"), [(True, False), (False, True)]
)
async def test_set_variants_and_reload_restores_previous_from_cache_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    previous_from_cache: bool,
    incoming_from_cache: bool,
) -> None:
    from vibe.core.config.layers.growthbook import set_variants_and_reload

    orchestrator = await build_default_orchestrator()
    layer = _require_growthbook_layer(orchestrator.get_layer(GrowthbookLayer.NAME))
    previous = {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}
    layer.set_variants(previous, from_cache=previous_from_cache)
    await orchestrator.reload()

    async def _fail_reload(_layer_name: str) -> None:
        raise RuntimeError("reload boom")

    monkeypatch.setattr(orchestrator, "reload_layer", _fail_reload)

    with pytest.raises(RuntimeError, match="reload boom"):
        await set_variants_and_reload(
            orchestrator,
            layer,
            {ExperimentName.OIDC_MIGRATION_MODE.value: "soft"},
            from_cache=incoming_from_cache,
        )

    assert dict(layer.variants) == previous
    assert layer.from_cache is previous_from_cache
