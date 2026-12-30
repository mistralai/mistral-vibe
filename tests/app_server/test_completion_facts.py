"""The model facts a session compiles from Vibe config, per provider adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json

import httpx2
from pydantic import ValidationError
import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe import ImageLimitRefusal
from mistralai_vibe_local_harness.vibe._ssl import (
    build_ssl_context as harness_ssl_context,
)
from mistralai_vibe_local_harness.vibe.completion_profile import (
    CatalogueEntry,
    InputModality,
    ReasoningControl,
    ReasoningSupport,
    WarningCode,
    catalogue_endpoint,
    credential_fingerprint,
)
from vibe import __version__
from vibe.app_server import _completion_facts
from vibe.app_server._agent_socket import OUTCOME_ERROR_FIELD
from vibe.app_server._completion_facts import (
    ModelFactsError,
    SavedCompletionFacts,
    compile_agent_compaction_threshold,
    compile_agent_route_facts,
    compile_session_model_facts,
    context_limit_key,
    provider_catalogue_fetcher,
    refused_image_limit_from_pin,
    refused_image_limit_to_pin,
)
from vibe.app_server._context_limits import PROCESS_CONTEXT_LIMITS
from vibe.app_server.run_export import RunOutcome
from vibe.core.config import ModelConfig, ProviderConfig
from vibe.core.types import Backend
from vibe.utils.http import build_ssl_context, configure_ssl_context
from vibe.utils.session_environment import SessionEnvironment, using_session_environment

_TEXT_AND_IMAGE = (InputModality.TEXT, InputModality.IMAGE)
_TEXT_ONLY = (InputModality.TEXT,)


def _provider(
    *,
    backend: Backend = Backend.MISTRAL,
    api_style: str = "openai",
    emits_finish_reason: bool = True,
) -> ProviderConfig:
    return ProviderConfig(
        name="p",
        api_base="https://provider.example/v1",
        backend=backend,
        api_style=api_style,
        emits_finish_reason=emits_finish_reason,
    )


def _model(name: str = "custom-model", **fields: object) -> ModelConfig:
    return ModelConfig.model_validate({
        "name": name,
        "provider": "p",
        "alias": name,
        **fields,
    })


def test_explicit_model_settings_are_the_facts() -> None:
    """*Prepare*: A model declaring its window, output cap, images and threshold.
    *Do*: Compile the session's facts.
    *Assert*: Each declared value is a fact, and nothing warns.
    """
    # Prepare
    model = _model(
        max_context_length=128_000,
        max_output_tokens=16_000,
        supports_images=True,
        auto_compact_threshold=90_000,
    )

    # Do
    facts = compile_session_model_facts(_provider(), model, model)

    # Assert
    assert facts.agent.context_window == 128_000
    assert facts.agent.max_output_tokens == 16_000
    assert facts.agent.input_modalities == _TEXT_AND_IMAGE
    assert facts.agent.compaction_threshold == 90_000
    assert facts.warnings == ()


def test_a_models_image_count_wins_over_the_table_and_the_default() -> None:
    """*Prepare*: Mistral Large 4, which the Mistral API table caps at 100 images,
    declaring 12, and a compaction model declaring none.
    *Do*: Compile the session's facts on a server that is not Mistral's public API.
    *Assert*: The agent model takes its declared 12; the compaction model takes the
    Mistral format's default 8.
    """
    # Prepare
    agent = _model("mistral-large-4", max_images=12)
    compaction = _model("custom-model")

    # Do
    facts = compile_session_model_facts(_provider(), agent, compaction)

    # Assert
    assert (facts.agent.max_images, facts.compaction.max_images) == (12, 8)


@pytest.mark.parametrize(
    ("api_base", "expected"),
    [("https://api.mistral.ai/v1", 20), ("https://llm.example.com/v1", 8)],
    ids=["public-api", "self-hosted"],
)
def test_the_mistral_api_table_holds_on_mistrals_public_api_only(
    api_base: str, expected: int
) -> None:
    """*Prepare*: DeepSeek V4.1 Flash with no image count and no model card, on
    Mistral's public API and on a self-hosted server.
    *Do*: Compile the session's facts.
    *Assert*: The public API takes the Mistral API table's 20; the self-hosted server
    takes the Mistral format's default 8.
    """
    # Prepare
    provider = _provider().model_copy(update={"api_base": api_base})
    model = _model("deepseek-v4-1-flash-1017")

    # Do
    facts = compile_session_model_facts(provider, model, model)

    # Assert
    assert (facts.agent.max_images, facts.compaction.max_images) == (expected, expected)


@pytest.mark.parametrize("max_images", [0, 2**32], ids=["zero", "above-core"])
def test_an_image_count_core_cannot_read_is_refused(max_images: int) -> None:
    """*Prepare*: A model config whose image count is 0, or above the largest count
    Core reads (a u32).
    *Do*: Build it.
    *Assert*: Validation refuses it.
    """
    # Do / Assert
    with pytest.raises(ValidationError, match="max_images"):
        _model("mistral-large-4", max_images=max_images)


def test_an_unset_window_is_guessed_with_a_warning() -> None:
    """*Prepare*: A model no table knows, declaring nothing.
    *Do*: Compile the session's facts.
    *Assert*: The default window and its default threshold apply, images stay
    off as the config says, and the guess is a warning.
    """
    # Do
    facts = compile_session_model_facts(_provider(), _model(), _model())

    # Assert
    assert facts.agent.context_window == 262_144
    assert facts.agent.compaction_threshold == 202_144
    assert facts.agent.input_modalities == _TEXT_ONLY
    assert [warning.code for warning in facts.warnings] == [WarningCode.WINDOW_GUESSED]


def test_a_known_model_takes_its_window_from_the_table() -> None:
    """*Prepare*: A known Mistral model with no declared window.
    *Do*: Compile its threshold.
    *Assert*: It is the default for the known 262,144-token window, unwarned.
    """
    # Do
    facts = compile_session_model_facts(
        _provider(), _model("mistral-medium-3.5"), _model("mistral-medium-3.5")
    )

    # Assert
    assert facts.agent.context_window == 262_144
    assert facts.agent.compaction_threshold == 202_144
    assert facts.warnings == ()


def test_a_known_model_takes_its_input_modalities_from_the_table_when_unset() -> None:
    """*Prepare*: A known image model, with images unset and set off.
    *Do*: Compile the session's facts for each.
    *Assert*: Unset takes the table's input modalities; an explicit false wins.
    """
    # Do
    unset = compile_session_model_facts(
        _provider(), _model("mistral-medium-3.5"), _model("mistral-medium-3.5")
    )
    off = _model("mistral-medium-3.5", supports_images=False)
    declared_off = compile_session_model_facts(_provider(), off, off)

    # Assert
    assert unset.agent.input_modalities == _TEXT_AND_IMAGE
    assert declared_off.agent.input_modalities == _TEXT_ONLY


@pytest.mark.parametrize(
    ("name", "modalities"),
    [("azure_ai/gpt-5.5", _TEXT_ONLY), ("azure_ai/claude-opus-5-5", _TEXT_AND_IMAGE)],
)
def test_the_gateway_gpt_5_5_reads_no_images(
    name: str, modalities: tuple[InputModality, ...]
) -> None:
    """*Prepare*: The internal AI gateway, which sends tool-result images, and
    gpt-5.5 on it with images unset: the gateway answers HTTP 500 to any image
    sent to that model. Claude on the same gateway reads them.
    *Do*: Compile the session's facts.
    *Assert*: gpt-5.5 reads text only, so Core sends it ``[Image]`` in place of
    every image, tool results included; Claude keeps its images.
    """
    # Prepare
    provider = ProviderConfig(
        name="p",
        api_base="https://internal-ai-gateway.mistralai.com",
        backend=Backend.GENERIC,
        api_style="openai",
    )
    model = _model(name)

    # Do
    facts = compile_session_model_facts(provider, model, model)

    # Assert
    assert provider.sends_tool_result_images is True
    assert facts.agent.input_modalities == modalities
    assert facts.compaction.input_modalities == modalities


def test_only_the_agent_route_warns() -> None:
    """*Prepare*: A known agent model and an unknown compaction model.
    *Do*: Compile the session's facts.
    *Assert*: The compaction route's guessed window does not warn: of its
    facts only image support is read.
    """
    # Do
    facts = compile_session_model_facts(
        _provider(), _model("mistral-medium-3.5"), _model("unknown-compactor")
    )

    # Assert
    assert facts.compaction.context_window == 262_144
    assert facts.warnings == ()


@pytest.mark.parametrize(
    ("window", "threshold", "fitted", "bounds", "fit", "moved"),
    [
        (262_144, 800_000, 238_144, "50000 to 238144", "too high for", "capped"),
        (100_000, 100_000, 76_000, "50000 to 76000", "too high for", "capped"),
        (100_000, 20_000, 50_000, "50000 to 76000", "too low for", "raised"),
    ],
    ids=["above-range", "at-window", "below-range"],
)
def test_a_threshold_outside_the_window_range_is_fitted_with_a_warning(
    window: int, threshold: int, fitted: int, bounds: str, fit: str, moved: str
) -> None:
    model = _model(max_context_length=window, auto_compact_threshold=threshold)

    facts = compile_session_model_facts(_provider(), model, model)
    route = compile_agent_route_facts(_provider(), model)

    assert facts.agent.compaction_threshold == fitted
    assert compile_agent_compaction_threshold(_provider(), model) == fitted
    assert route.threshold_warning == (
        f"Model 'custom-model': auto_compact_threshold {threshold} is {fit} "
        f"max_context_length {window} (allowed: {bounds}), so it was "
        f"{moved} automatically to {fitted}. "
        "Set auto_compact_threshold within that range or remove it."
    )


def test_a_threshold_inside_the_window_range_does_not_warn() -> None:
    model = _model(max_context_length=100_000, auto_compact_threshold=60_000)

    route = compile_agent_route_facts(_provider(), model)

    assert route.compaction_threshold == 60_000
    assert route.threshold_warning is None


@pytest.mark.parametrize(
    ("provider", "message"),
    [
        (_provider(), "context window of 10000 tokens is too small"),
        (_provider(backend=Backend.GENERIC, api_style="soap"), "no completion adapter"),
    ],
    ids=["window-too-small", "unknown-api-style"],
)
def test_settings_no_profile_can_hold_are_a_config_error(
    provider: ProviderConfig, message: str
) -> None:
    """*Prepare*: A window too small to compact in, or an API style no adapter
    speaks.
    *Do*: Compile the session's facts.
    *Assert*: The error names the model, the provider and the cause, and ends a
    run as ``config_error``.
    """
    # Prepare
    model = _model(max_context_length=10_000)

    # Do
    with pytest.raises(ModelFactsError) as raised:
        compile_session_model_facts(provider, model, model)

    # Assert
    assert "Model 'custom-model' cannot be used with provider 'p'" in str(raised.value)
    assert message in str(raised.value)
    assert raised.value.data == {OUTCOME_ERROR_FIELD: RunOutcome.CONFIG_ERROR.value}


@pytest.mark.parametrize(
    "api_style",
    ["openai", "reasoning", "openai-responses", "anthropic", "vertex-anthropic"],
)
def test_every_generic_api_style_compiles(api_style: str) -> None:
    """*Prepare*: A generic provider of each API style the Runtime speaks.
    *Do*: Compile a model declaring images on it.
    *Assert*: Images reach the facts.
    """
    # Prepare
    model = _model(supports_images=True, max_context_length=128_000)

    # Do
    facts = compile_session_model_facts(
        _provider(backend=Backend.GENERIC, api_style=api_style), model, model
    )

    # Assert
    assert facts.agent.input_modalities == _TEXT_AND_IMAGE


def test_a_narrowed_level_set_is_the_reasoning_support() -> None:
    """*Prepare*: An unknown model whose config narrows thinking to off and high.
    *Do*: Compile the session's facts.
    *Assert*: The route's reasoning levels are high, and off is allowed.
    """
    # Prepare
    model = _model(thinking_levels=["off", "high"], thinking="high")

    # Do
    facts = compile_session_model_facts(_provider(), model, model)

    # Assert
    assert facts.agent_reasoning is not None
    assert facts.agent_reasoning.levels == ("high",)
    assert facts.agent_reasoning.can_turn_off is True


def test_only_mistral_large_4_picks_its_own_sampling() -> None:
    """*Prepare*: Mistral Large 4 as the agent's model, Mistral Large 2512 as the
    compaction model.
    *Do*: Compile the session's facts.
    *Assert*: Only the agent's route leaves temperature and top_p to its model.
    """
    # Do
    facts = compile_session_model_facts(
        _provider(), _model("mistral-large-4-0"), _model("mistral-large-2512")
    )

    # Assert
    assert facts.agent_picks_own_sampling is True
    assert facts.compaction_picks_own_sampling is False


def test_only_known_claude_routes_enable_signed_thinking_blocks() -> None:
    """*Prepare*: Hosted Claude as the agent's model, Mistral Large 4 as the
    compaction model on the Mistral wire format.
    *Do*: Compile the session's facts.
    *Assert*: Only the agent's route enables signed thinking block replay.
    """
    # Do
    facts = compile_session_model_facts(
        _provider(), _model("claude-sonnet-5-5"), _model("mistral-large-4-0")
    )

    # Assert
    assert facts.agent_signed_thinking_blocks is True
    assert facts.compaction_signed_thinking_blocks is False


def test_the_default_level_set_leaves_reasoning_unknown() -> None:
    """*Prepare*: An unknown model that keeps the default thinking levels.
    *Do*: Compile the session's facts.
    *Assert*: Its reasoning levels stay unknown.
    """
    # Do
    facts = compile_session_model_facts(_provider(), _model(), _model())

    # Assert
    assert facts.agent_reasoning is None
    assert facts.compaction_reasoning is None


def test_the_configs_level_set_wins_over_a_known_models() -> None:
    """*Prepare*: Mistral Large 4, whose table row lists low, medium and high,
    while its config lists low, high and max.
    *Do*: Compile the session's facts at each listed level.
    *Assert*: The config's levels apply, and each level runs as written.
    """
    # Prepare
    provider = _provider()

    for level in ("low", "high", "max"):
        model = _model(
            "mistral-large-4", thinking=level, thinking_levels=["low", "high", "max"]
        )

        # Do
        facts = compile_session_model_facts(provider, model, model)

        # Assert
        assert facts.agent_reasoning == ReasoningSupport(
            ("low", "high", "max"), can_turn_off=False
        )
        assert facts.agent_thinking == level
        assert facts.warnings == ()


def test_a_level_outside_the_configs_level_set_runs_and_is_offered() -> None:
    """*Prepare*: A model whose config lists low, high and max, set to medium.
    *Do*: Compile the session's facts and the picker's levels.
    *Assert*: The session runs at medium, and the picker offers it beside the
    listed levels so the user can switch away from it: the provider, not Vibe,
    says whether the model takes it.
    """
    # Prepare
    provider = _provider()
    model = _model(
        "mistral-large-4", thinking="medium", thinking_levels=["low", "high", "max"]
    )

    # Do
    facts = compile_session_model_facts(provider, model, model)
    route = compile_agent_route_facts(provider, model)

    # Assert
    assert facts.agent_thinking == "medium"
    assert route.thinking_levels == ("low", "medium", "high", "max")


@pytest.mark.parametrize(
    ("levels", "thinking", "expected_levels", "expected_offered"),
    [
        (["low", "turbo"], "turbo", ("low", "turbo"), ("low", "turbo")),
        (
            ["off", "high", "turbo", "low"],
            "turbo",
            ("low", "turbo", "high"),
            ("off", "high", "turbo", "low"),
        ),
        (["low", "high"], "ultra", ("low", "high"), ("low", "high", "ultra")),
    ],
    ids=["listed", "ranked-around-own-level", "unlisted-goes-last"],
)
def test_a_level_of_the_models_own_runs_as_written_over_a_known_model(
    levels: list[str],
    thinking: str,
    expected_levels: tuple[str, ...],
    expected_offered: tuple[str, ...],
) -> None:
    """*Prepare*: A known model, served on an OpenAI-compatible route, whose table
    row lists low, medium and high, while its config lists a level of its own, and sets
    it or a word it does not list.
    *Do*: Compile the session's facts and the picker's levels.
    *Assert*: The config's levels are the model's, lowest first with the own level
    kept in its place; the session runs the level as written, and the picker
    offers the list in the config's order, an unlisted level last.
    """
    # Prepare
    provider = _provider(backend=Backend.GENERIC)
    model = _model("mistral-large-4", thinking=thinking, thinking_levels=levels)

    # Do
    facts = compile_session_model_facts(provider, model, model)
    route = compile_agent_route_facts(provider, model)

    # Assert
    assert facts.agent_reasoning is not None
    assert facts.agent_reasoning.levels == expected_levels
    assert facts.agent_thinking == thinking
    assert route.thinking == thinking
    assert route.thinking_levels == expected_offered


def test_a_mistral_route_runs_any_level_as_written() -> None:
    """*Prepare*: A Mistral model whose config lists a level of its own first and
    is set to it.
    *Do*: Compile the session's facts.
    *Assert*: The level runs as written with every listed level kept: the harness
    does not judge it. The Mistral SDK leaves it out of the request, which the
    config warns about.
    """
    # Prepare
    model = _model(thinking="turbo", thinking_levels=["turbo", "high"])

    # Do
    facts = compile_session_model_facts(_provider(), model, model)

    # Assert
    assert facts.agent_thinking == "turbo"
    assert facts.agent_reasoning is not None
    assert facts.agent_reasoning.levels == ("turbo", "high")


def test_the_configs_own_levels_win_over_the_catalogues(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: An Anthropic catalogue that lists low and high for the model, and
    a config that lists low and a level of the model's own, set to it.
    *Do*: Compile the session's facts.
    *Assert*: The config's levels apply and its level runs as written; the
    catalogue still says how the model takes reasoning.
    """
    # Prepare
    catalogue.entry = CatalogueEntry(
        reasoning=ReasoningSupport(("low", "high"), can_turn_off=True)
    )
    provider = _provider(backend=Backend.GENERIC, api_style="anthropic").model_copy(
        update={"api_key_env_var": _KEY_VAR}
    )
    model = _model(thinking="turbo", thinking_levels=["low", "turbo"])

    # Do
    facts = compile_session_model_facts(provider, model, model)

    # Assert
    assert facts.agent_reasoning == ReasoningSupport(
        ("low", "turbo"), can_turn_off=False
    )
    assert facts.agent_thinking == "turbo"
    assert catalogue.fetched == ["custom-model"]


def test_a_level_outside_the_known_levels_runs_when_the_config_lists_none() -> None:
    """*Prepare*: Mistral Large 4, whose known levels are low, medium and high, set to
    xhigh with no level set in its config.
    *Do*: Compile the session's facts.
    *Assert*: The session runs at xhigh: with no listed levels, Vibe sends the level
    and the provider says whether the model takes it.
    """
    # Prepare
    model = _model("mistral-large-4", thinking="xhigh")

    # Do
    facts = compile_session_model_facts(_provider(), model, model)

    # Assert
    assert facts.agent_thinking == "xhigh"


@pytest.mark.parametrize("name", ["mistral-large-4", "mistral-large-4-0"])
def test_mistral_large_4_offers_the_levels_its_api_takes(name: str) -> None:
    """*Prepare*: Mistral Large 4, under each id the API serves it, with no level set
    in its config.
    *Do*: Compile the picker's levels.
    *Assert*: The picker offers low, medium and high, the efforts the API takes.
    """
    # Do
    route = compile_agent_route_facts(_provider(), _model(name))

    # Assert
    assert route.thinking_levels == ("low", "medium", "high")


def test_mistral_large_latest_offers_the_levels_of_the_model_its_card_names(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: The latest alias, whose card names Mistral Large 4.
    *Do*: Compile the session's facts, then the picker's levels.
    *Assert*: The picker offers low, medium and high, Mistral Large 4's efforts.
    """
    # Prepare
    catalogue.entry = CatalogueEntry(name="mistral-large-4")
    model = _model("mistral-large-latest")

    # Do
    compile_session_model_facts(_keyed_provider(), model, model)
    route = compile_agent_route_facts(_keyed_provider(), model)

    # Assert
    assert route.thinking_levels == ("low", "medium", "high")


@pytest.mark.parametrize("levels", [[], ["off"]])
def test_an_off_only_level_set_keeps_the_models_known_reasoning(
    levels: list[str],
) -> None:
    """*Prepare*: Claude Opus 4.8, which reasons and can stop, with a config that
    lists no level but off.
    *Do*: Compile the session's facts.
    *Assert*: The model keeps its known reasoning, so off goes out as a disabled
    thinking block: read as a model without reasoning, no field would be sent and
    the model would keep thinking.
    """
    # Prepare
    model = _model("claude-opus-4-8", thinking="off", thinking_levels=levels)
    provider = _provider(backend=Backend.GENERIC, api_style="anthropic")

    # Do
    facts = compile_session_model_facts(provider, model, model)

    # Assert
    assert facts.agent_reasoning is not None
    assert facts.agent_reasoning.levels
    assert facts.agent_reasoning.can_turn_off
    assert facts.agent_thinking == "off"


@pytest.mark.parametrize(("agent_cap", "warns"), [(None, False), (1_000, True)])
def test_an_agent_cap_too_small_to_reason_warns(
    agent_cap: int | None, warns: bool
) -> None:
    model = _model("claude-haiku-4-5", thinking="high")
    provider = _provider(backend=Backend.GENERIC, api_style="anthropic")

    facts = compile_session_model_facts(
        provider, model, model, agent_max_tokens=agent_cap
    )

    codes = [warning.code for warning in facts.warnings]
    assert (WarningCode.REASONING_BUDGET_UNAVAILABLE in codes) is warns


def test_reasoning_off_on_a_model_that_always_reasons_runs_as_written() -> None:
    """*Prepare*: A known model that cannot turn reasoning off, configured off.
    *Do*: Compile the session's facts.
    *Assert*: The session runs at off: the provider, not Vibe, refuses it.
    """
    # Prepare
    model = _model("claude-opus-5-5", thinking="off")
    provider = _provider(backend=Backend.GENERIC, api_style="anthropic")

    # Do
    facts = compile_session_model_facts(provider, model, model)

    # Assert
    assert facts.agent_thinking == "off"


_KEY_VAR = "CATALOGUE_TEST_API_KEY"


@dataclass
class _CountingFetcher:
    entry: CatalogueEntry | None
    endpoint: str = catalogue_endpoint("https://provider.example/v1")
    # What the real fetcher sends for the keyed provider below.
    credential: str = credential_fingerprint("test-key", {})
    fail: bool = False
    fetched: list[str] = field(default_factory=list)
    in_flight: int = 0
    most_in_flight: int = 0

    async def fetch(self, model: str) -> CatalogueEntry | None:
        self.fetched.append(model)
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        # Yield so another lookup started alongside this one runs meanwhile.
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        if self.fail:
            raise httpx2.ConnectError("refused")
        return self.entry


def _keyed_provider() -> ProviderConfig:
    return _provider().model_copy(update={"api_key_env_var": _KEY_VAR})


@pytest.fixture
def catalogue(monkeypatch: pytest.MonkeyPatch) -> _CountingFetcher:
    fetcher = _CountingFetcher(
        CatalogueEntry(context_window=500_000, input_modalities=_TEXT_AND_IMAGE)
    )
    monkeypatch.setenv(_KEY_VAR, "test-key")
    monkeypatch.setattr(
        _completion_facts,
        "catalogue_fetcher_factory",
        lambda _provider, _client: fetcher,
    )
    return fetcher


def test_the_catalogue_fills_what_the_model_leaves_unset(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: A Mistral provider whose catalogue knows the model's window.
    *Do*: Compile the session's facts twice.
    *Assert*: The window comes from the catalogue, asked once; the facts match a
    model declaring that window, and its own image setting still wins.
    """
    # Prepare
    model = _model(supports_images=False)
    declared = _model(supports_images=False, max_context_length=500_000)

    # Do
    first = compile_session_model_facts(_keyed_provider(), model, model)
    second = compile_session_model_facts(_keyed_provider(), model, model)
    without_catalogue = compile_session_model_facts(_provider(), declared, declared)

    # Assert
    assert first.agent.context_window == second.agent.context_window == 500_000
    assert first.agent == without_catalogue.agent
    assert first.agent.input_modalities == _TEXT_ONLY
    assert first.warnings == ()
    assert catalogue.fetched == ["custom-model"]


def test_the_catalogue_fills_the_input_modalities_the_model_leaves_unset(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: A catalogue reporting image input for an unknown model.
    *Do*: Compile the facts of that model with images unset.
    *Assert*: The input modalities come from the catalogue.
    """
    # Do
    facts = compile_session_model_facts(_keyed_provider(), _model(), _model())

    # Assert
    assert facts.agent.input_modalities == _TEXT_AND_IMAGE
    assert catalogue.fetched == ["custom-model"]


def test_the_catalogue_never_sets_the_threshold(catalogue: _CountingFetcher) -> None:
    """*Prepare*: A model declaring its threshold, with a catalogue window.
    *Do*: Compile the session's facts.
    *Assert*: The declared threshold stands.
    """
    # Prepare
    model = _model(auto_compact_threshold=90_000)

    # Do
    facts = compile_session_model_facts(_keyed_provider(), model, model)

    # Assert
    assert facts.agent.context_window == 500_000
    assert facts.agent.compaction_threshold == 90_000


def test_a_failed_catalogue_warns_and_falls_to_the_next_layer(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: A catalogue that refuses the connection.
    *Do*: Compile the session's facts twice.
    *Assert*: The window is guessed, the failure warns each time for the session
    sink to show once, and the catalogue is not asked again.
    """
    # Prepare
    catalogue.fail = True

    # Do
    first = compile_session_model_facts(_keyed_provider(), _model(), _model())
    second = compile_session_model_facts(_keyed_provider(), _model(), _model())

    # Assert
    assert first.agent.context_window == 262_144
    codes = [warning.code for warning in first.warnings]
    assert codes == [WarningCode.CATALOGUE_UNAVAILABLE, WarningCode.WINDOW_GUESSED]
    assert second.warnings == first.warnings
    assert catalogue.fetched == ["custom-model"]


def test_a_client_that_cannot_be_built_costs_the_catalogue_not_the_session(
    catalogue: _CountingFetcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A proxy in the environment the client cannot transport, such
    as SOCKS without `socksio`, so building the catalogue client fails before
    any request.
    *Do*: Compile the session's facts.
    *Assert*: The compile succeeds with a guessed window, the fetcher is never
    asked, and the session start does not fail.
    """

    # Prepare
    def _unbuildable_client(**_kwargs: object) -> httpx2.AsyncClient:
        raise ImportError(
            "Using SOCKS proxy, but the 'socksio' package is not installed."
        )

    monkeypatch.setattr(_completion_facts, "VibeAsyncHTTPClient", _unbuildable_client)

    # Do
    facts = compile_session_model_facts(_keyed_provider(), _model(), _model())

    # Assert
    assert facts.agent.context_window == 262_144
    assert [warning.code for warning in facts.warnings] == [WarningCode.WINDOW_GUESSED]
    assert catalogue.fetched == []


@pytest.mark.parametrize("enable_system_trust_store", [False, True])
def test_the_catalogue_trusts_what_completions_trust(
    catalogue: _CountingFetcher,
    monkeypatch: pytest.MonkeyPatch,
    enable_system_trust_store: bool,
) -> None:
    """*Prepare*: The process's trust store setting, on or off.
    *Do*: Compile the session's facts, catching the catalogue client's context.
    *Assert*: It is the Harness Runtime's context for the provider, the one
    completions use, not Vibe's own: off, that one trusts certifi only, so an
    on-prem server completions reach failed the lookup (ConnectError) and the
    session fell back to a guessed window.
    """
    # Prepare
    configure_ssl_context(enable_system_trust_store=enable_system_trust_store)
    contexts: list[object] = []

    def _catching_client(**kwargs: object) -> httpx2.AsyncClient:
        contexts.append(kwargs.get("verify"))
        raise RuntimeError("stop before any request")

    monkeypatch.setattr(_completion_facts, "VibeAsyncHTTPClient", _catching_client)

    # Do
    compile_session_model_facts(_keyed_provider(), _model(), _model())

    # Assert
    completions_context = harness_ssl_context(
        use_system_trust_store=enable_system_trust_store
    )
    assert contexts == [completions_context]
    assert contexts[0] is not build_ssl_context()


def test_a_compile_on_the_event_loop_reads_only_the_cache(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: A catalogue nothing has asked yet.
    *Do*: Compile on a running event loop, then off it.
    *Assert*: The loop compile neither fetches nor waits; the next one fetches.
    """

    # Prepare
    async def on_loop() -> int:
        facts = compile_session_model_facts(_keyed_provider(), _model(), _model())
        return facts.agent.context_window

    # Do
    loop_window = asyncio.run(on_loop())
    fetched_on_loop = list(catalogue.fetched)
    thread_facts = compile_session_model_facts(_keyed_provider(), _model(), _model())

    # Assert
    assert (loop_window, fetched_on_loop) == (262_144, [])
    assert thread_facts.agent.context_window == 500_000


@pytest.mark.parametrize(
    "provider",
    [
        _provider(),
        _provider(backend=Backend.GENERIC, api_style="openai").model_copy(
            update={"api_key_env_var": _KEY_VAR}
        ),
    ],
    ids=["no-key", "no-catalogue"],
)
def test_a_route_without_a_key_or_catalogue_asks_nothing(
    catalogue: _CountingFetcher, provider: ProviderConfig
) -> None:
    """*Prepare*: A Mistral provider with no key, and an OpenAI-style one.
    *Do*: Compile the session's facts.
    *Assert*: No catalogue is asked.
    """
    # Do
    compile_session_model_facts(provider, _model(), _model())

    # Assert
    assert catalogue.fetched == []


def test_a_learned_window_lowers_both_routes_on_its_server_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A model advertised at 131,072 tokens, and a 16,384-token window
    learned for it on one server and key.
    *Do*: Compile the session's facts there, on another server, and with
    another key.
    *Assert*: Only the first runs both routes on the learned window, and says
    which key it learns under.
    """
    # Prepare
    monkeypatch.setenv(_KEY_VAR, "test-key")
    model = _model(max_context_length=131_072)
    provider = _keyed_provider()
    key = context_limit_key(provider, model)
    assert key is not None
    PROCESS_CONTEXT_LIMITS.learn(key, 16_384, exact=True, window=131_072)
    elsewhere = provider.model_copy(update={"api_base": "https://other.example/v1"})

    # Do
    learned = compile_session_model_facts(provider, model, model)
    other_server = compile_session_model_facts(elsewhere, model, model)
    monkeypatch.setenv(_KEY_VAR, "another-key")
    other_key = compile_session_model_facts(provider, model, model)

    # Assert
    assert learned.agent.context_window == learned.compaction.context_window == 16_384
    assert learned.context_limit_key == key
    assert other_server.agent.context_window == 131_072
    assert other_key.agent.context_window == 131_072


def test_a_learned_window_lowers_the_catalogues(catalogue: _CountingFetcher) -> None:
    """*Prepare*: A model whose window comes from the catalogue (500,000), and a
    window learned for it.
    *Do*: Compile the session's facts.
    *Assert*: The learned window wins.
    """
    # Prepare
    model = _model()
    key = context_limit_key(_keyed_provider(), model)
    assert key is not None
    PROCESS_CONTEXT_LIMITS.learn(key, 190_672, exact=False, window=500_000)

    # Do
    facts = compile_session_model_facts(_keyed_provider(), model, model)

    # Assert
    assert facts.agent.context_window == 190_672


@pytest.mark.parametrize(
    "stored",
    [
        "not json",
        "[]",
        '{"endpoint": "e"}',
        '{"endpoint": "e", "model": "m", "context_window": -1}',
        '{"endpoint": "e", "model": "m", '
        '"reasoning": {"levels": [7], "can_turn_off": false, "control": "effort"}}',
        '{"endpoint": "e", "model": "m", '
        '"reasoning": {"levels": ["off"], "can_turn_off": false, "control": "effort"}}',
    ],
    ids=["not-json", "not-object", "no-model", "bad-window", "bad-level", "off-level"],
)
def test_a_saved_catalogue_answer_round_trips_and_a_bad_one_is_ignored(
    stored: str,
) -> None:
    """*Prepare*: A catalogue answer with every fact, a level of the model's own
    among its levels, and a stored value that is not one.
    *Do*: Store the answer and read both back.
    *Assert*: The answer comes back whole; the bad value reads as nothing, so a
    reopen asks the catalogue instead of failing.
    """
    from mistralai_vibe_local_harness.vibe.completion_profile import ReasoningSupport

    # Prepare
    snapshot = _completion_facts.CatalogueSnapshot(
        endpoint="https://provider.example/v1/models",
        model="m",
        entry=CatalogueEntry(
            context_window=131_072,
            max_output_tokens=8_192,
            input_modalities=_TEXT_ONLY,
            name="m-2604",
            reasoning=ReasoningSupport(
                ("low", "turbo", "high"),
                can_turn_off=True,
                control=ReasoningControl.BUDGET_TOKENS,
            ),
        ),
    )

    # Do
    restored = _completion_facts.CatalogueSnapshot.from_pin(snapshot.to_pin())
    ignored = _completion_facts.CatalogueSnapshot.from_pin(stored)

    # Assert
    assert restored == snapshot
    assert ignored is None


def test_a_saved_catalogue_answer_reads_its_standard_levels_lowest_first() -> None:
    """*Prepare*: A saved catalogue answer listing high before low, with a level
    of the model's own between them.
    *Do*: Read it back.
    *Assert*: The standard levels come lowest first and the own level keeps its
    place, so the lowest a compaction asks for is low.
    """
    # Prepare
    stored = (
        '{"endpoint": "e", "model": "m", "reasoning": {"levels": '
        '["high", "turbo", "low"], "can_turn_off": false, "control": "effort"}}'
    )

    # Do
    restored = _completion_facts.CatalogueSnapshot.from_pin(stored)

    # Assert
    assert restored is not None
    assert restored.entry.reasoning is not None
    assert restored.entry.reasoning.levels == ("low", "turbo", "high")


def test_a_reopen_keeps_its_saved_answer_but_asks_the_catalogue_again(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: A session saved with the catalogue's answer for its agent model,
    which compacts with another model.
    *Do*: Compile its facts again with that saved answer, as a reopen does, after
    the card changed its window.
    *Assert*: The reopen asks for both models at once, and its facts match the
    first compile: the saved window stands.
    """
    # Prepare
    agent = _model("agent-model")
    compaction = _model("compaction-model")
    first = compile_session_model_facts(_keyed_provider(), agent, compaction)
    catalogue.fetched.clear()
    _completion_facts.PROCESS_CATALOGUE_CACHE.clear()
    catalogue.entry = CatalogueEntry(context_window=131_072)

    # Do
    reopened = compile_session_model_facts(
        _keyed_provider(), agent, compaction, saved=first.catalogue
    )

    # Assert
    assert first.catalogue is not None
    assert catalogue.fetched == ["agent-model", "compaction-model"]
    assert catalogue.most_in_flight == 2
    assert reopened.agent == first.agent
    assert reopened.warnings == ()


@pytest.mark.parametrize(
    ("at_reopen", "expected"),
    [(85, 85), (4, 4), (None, 8)],
    ids=["same-limit", "lowered-limit", "card-without-limit"],
)
def test_a_reopen_takes_the_image_limit_the_card_states_now(
    catalogue: _CountingFetcher, at_reopen: int | None, expected: int
) -> None:
    """*Prepare*: A session started when the card stated 85 images.
    *Do*: Reopen it with its saved answer while the card states ``at_reopen``.
    *Assert*: The reopened session takes the card's limit now, or the Mistral
    default of 8 when the card states none; the saved pin never holds it.
    """
    # Prepare
    model = _model()
    catalogue.entry = CatalogueEntry(context_window=500_000, max_images=85)
    first = compile_session_model_facts(_keyed_provider(), model, model)
    assert first.catalogue is not None
    saved = _completion_facts.CatalogueSnapshot.from_pin(first.catalogue.to_pin())
    _completion_facts.PROCESS_CATALOGUE_CACHE.clear()
    catalogue.entry = CatalogueEntry(context_window=500_000, max_images=at_reopen)

    # Do
    reopened = compile_session_model_facts(_keyed_provider(), model, model, saved=saved)

    # Assert
    assert first.agent.max_images == 85
    assert reopened.agent.max_images == reopened.compaction.max_images == expected


def test_a_reopen_with_an_unreachable_card_takes_the_start_fallback_image_limit(
    catalogue: _CountingFetcher,
) -> None:
    """*Prepare*: A session started when the card stated 85 images, then a
    catalogue that refuses the connection.
    *Do*: Reopen the session with its saved answer, and start a new one.
    *Assert*: Both take the same fallback limit; the reopen keeps the saved window
    and does not warn.
    """
    # Prepare
    model = _model()
    catalogue.entry = CatalogueEntry(context_window=500_000, max_images=85)
    first = compile_session_model_facts(_keyed_provider(), model, model)
    _completion_facts.PROCESS_CATALOGUE_CACHE.clear()
    catalogue.fail = True

    # Do
    reopened = compile_session_model_facts(
        _keyed_provider(), model, model, saved=first.catalogue
    )
    _completion_facts.PROCESS_CATALOGUE_CACHE.clear()
    started = compile_session_model_facts(_keyed_provider(), model, model)

    # Assert
    assert reopened.agent.max_images == started.agent.max_images == 8
    assert reopened.agent.context_window == 500_000
    assert reopened.warnings == ()


_ROUTE = "https://provider.example/v1"


@pytest.mark.parametrize(
    ("card", "setting", "refused", "compaction", "expected"),
    [
        (
            85,
            None,
            ImageLimitRefusal(_ROUTE, "custom-model", 4),
            "custom-model",
            (4, 4),
        ),
        (
            None,
            100,
            ImageLimitRefusal(_ROUTE, "custom-model", 4),
            "custom-model",
            (4, 4),
        ),
        (85, None, ImageLimitRefusal(_ROUTE, "custom-model", 4), "other", (4, 85)),
        (
            85,
            None,
            ImageLimitRefusal(_ROUTE, "custom-model", 90),
            "custom-model",
            (85, 85),
        ),
        (85, None, ImageLimitRefusal(_ROUTE, "other", 4), "custom-model", (85, 85)),
        (
            85,
            None,
            ImageLimitRefusal("https://other.example/v1", "custom-model", 4),
            "custom-model",
            (85, 85),
        ),
    ],
    ids=[
        "card",
        "setting",
        "other-compaction-model",
        "refused-above",
        "other-model",
        "other-endpoint",
    ],
)
def test_a_refused_image_limit_holds_its_route_over_the_card_and_the_setting(
    catalogue: _CountingFetcher,
    card: int | None,
    setting: int | None,
    refused: ImageLimitRefusal,
    compaction: str,
    expected: tuple[int, int],
) -> None:
    """*Prepare*: A card stating ``card`` images, an agent model whose ``max_images``
    setting is ``setting``, a compaction model, and an image limit a route refused
    a request at.
    *Do*: Compile the session's facts with that refused limit.
    *Assert*: On the refused route, the agent model is held to the refused limit,
    and so is the compaction model when it is the same model; neither the card nor
    the setting raises it. A refused limit above the card, or of another model or
    endpoint, changes nothing.
    """
    # Prepare
    catalogue.entry = CatalogueEntry(context_window=500_000, max_images=card)
    agent = _model() if setting is None else _model(max_images=setting)
    compaction_model = agent if compaction == "custom-model" else _model(compaction)

    # Do
    facts = compile_session_model_facts(
        _keyed_provider(), agent, compaction_model, refused=refused
    )

    # Assert
    assert (facts.agent.max_images, facts.compaction.max_images) == expected


def test_a_saved_refused_image_limit_round_trips_and_a_bad_one_is_ignored() -> None:
    """*Prepare*: A refused image limit, the same value with a key a later
    version adds, and values that are not one.
    *Do*: Write it as a pin and read each value back.
    *Assert*: The pin stores the route's endpoint, model and limit, and reads
    back as the limit; the later key is ignored, and each bad value reads as
    nothing.
    """
    # Prepare
    refused = ImageLimitRefusal(_ROUTE, "custom-model", 4)
    later = json.dumps({
        "endpoint": _ROUTE,
        "model": "custom-model",
        "limit": 4,
        "x": 1,
    })
    bad = [
        "not json",
        json.dumps({"endpoint": _ROUTE, "model": "custom-model"}),
        json.dumps({"endpoint": _ROUTE, "model": "custom-model", "limit": 0}),
        json.dumps({"endpoint": _ROUTE, "model": "custom-model", "limit": 2**32}),
        json.dumps({"endpoint": "", "model": "custom-model", "limit": 4}),
    ]

    # Do
    pin = refused_image_limit_to_pin(refused)
    restored = refused_image_limit_from_pin(pin)
    from_later = refused_image_limit_from_pin(later)
    ignored = [refused_image_limit_from_pin(value) for value in bad]

    # Assert
    assert json.loads(pin) == {"endpoint": _ROUTE, "model": "custom-model", "limit": 4}
    assert restored == from_later == refused
    assert ignored == [None] * len(bad)


def test_saved_completion_facts_only_lower_the_refused_limit_of_one_route() -> None:
    """*Prepare*: A session's saved catalogue holding a route refused at 8.
    *Do*: Record a higher limit and a lower one for that route, then a limit for
    another model.
    *Assert*: The higher limit changes nothing, the lower one replaces it, and
    the other model's limit replaces the route: one route is held at a time.
    """
    # Prepare
    saved = SavedCompletionFacts(refused_image_limit=ImageLimitRefusal(_ROUTE, "m", 8))

    # Do
    higher = saved.record_refused_image_limit(ImageLimitRefusal(_ROUTE, "m", 20))
    after_higher = saved.refused_image_limit
    lower = saved.record_refused_image_limit(ImageLimitRefusal(_ROUTE, "m", 4))
    after_lower = saved.refused_image_limit
    other = saved.record_refused_image_limit(ImageLimitRefusal(_ROUTE, "n", 30))

    # Assert
    assert (higher, lower, other) == (False, True, True)
    assert after_higher == ImageLimitRefusal(_ROUTE, "m", 8)
    assert after_lower == ImageLimitRefusal(_ROUTE, "m", 4)
    assert saved.refused_image_limit == ImageLimitRefusal(_ROUTE, "n", 30)


@pytest.mark.parametrize(
    ("provider", "name", "lowest"),
    [
        (_provider(), "zai-glm-5-3", "low"),
        (_provider(backend=Backend.GENERIC), "gpt-6-astra", "low"),
        (_provider(), "mistral-large-4", "low"),
        (_provider(), "mistral-medium-3.5", "off"),
        (_provider(), "custom-model", "off"),
    ],
    ids=["glm-5.3", "gpt-6-astra", "mistral-large-4", "can-turn-off", "unknown-model"],
)
def test_an_unset_thinking_takes_the_models_lowest_setting(
    provider: ProviderConfig, name: str, lowest: str
) -> None:
    """*Prepare*: A model entry without `thinking`, on models that always reason
    (Mistral Large 4 among them), one that can stop and one nobody knows.
    *Do*: Compile the session's facts.
    *Assert*: Both routes think at the model's lowest setting: off where it can
    stop, else its lowest level. Nothing is refused.
    """
    # Do
    facts = compile_session_model_facts(provider, _model(name), _model(name))

    # Assert
    assert facts.agent_thinking == lowest
    assert facts.compaction_thinking == lowest


@pytest.mark.parametrize(
    ("levels", "expected"),
    [
        (["low", "medium", "high"], "high"),
        (["low", "medium", "high", "max"], "high"),
        (["low", "medium"], "medium"),
        (["off", "high"], "high"),
    ],
    ids=["neon", "with-max", "no-high", "can-turn-off"],
)
def test_an_unset_thinking_on_listed_levels_starts_on_their_default(
    levels: list[str], expected: str
) -> None:
    """*Prepare*: A model entry listing its levels without `thinking`, as an org
    admin config declares Gemini 4 Neon.
    *Do*: Compile the session's facts and the picker's route facts.
    *Assert*: Both routes and the picker start on the set's default, as a
    catalog model does: high when listed, else the last level.
    """
    # Prepare
    provider = _provider(backend=Backend.GENERIC)
    model = _model(thinking_levels=levels)

    # Do
    facts = compile_session_model_facts(provider, model, model)
    route = compile_agent_route_facts(provider, model)

    # Assert
    assert facts.agent_thinking == expected
    assert facts.compaction_thinking == expected
    assert route.thinking == expected


def test_off_on_a_model_that_always_reasons_is_left_to_the_provider() -> None:
    """*Prepare*: GLM 5.3 with thinking set to off.
    *Do*: Compile the session's facts.
    *Assert*: The session runs at off, which the provider refuses with its own
    message naming the levels it takes.
    """
    # Prepare
    model = _model("zai-glm-5-3", thinking="off")

    # Do
    facts = compile_session_model_facts(_provider(), model, model)

    # Assert
    assert facts.agent_thinking == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "user_agent"),
    [
        (_provider(), f"mistral-client-python/Mistral-Vibe/{__version__}"),
        (
            _provider(backend=Backend.GENERIC, api_style="anthropic"),
            f"Mistral-Vibe/{__version__}",
        ),
    ],
)
async def test_the_catalogue_lookup_identifies_vibe(
    provider: ProviderConfig, user_agent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_KEY_VAR, "test-key")
    sent: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers.get("user-agent"))
        return httpx2.Response(200, json={"id": "m"})

    keyed = provider.model_copy(update={"api_key_env_var": _KEY_VAR})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        await provider_catalogue_fetcher(keyed, client).fetch("m")

    assert sent == [user_agent]


@pytest.mark.asyncio
async def test_the_catalogue_lookup_sends_env_headers_of_the_running_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Env headers whose variables differ in the process and the session.
    *Do*: Fetch a model inside the session.
    *Assert*: The session's values are sent, and the cache key covers the API
        key and the credential-named headers, distinct from the process's.
    """
    monkeypatch.setenv(_KEY_VAR, "test-key")
    monkeypatch.setenv("PROJECT_ID", "process")
    monkeypatch.setenv("GATEWAY_TOKEN", "process-token")
    provider = _provider().model_copy(
        update={
            "api_key_env_var": _KEY_VAR,
            "env_http_headers": {
                "x-project-id": "PROJECT_ID",
                "x-gateway-token": "GATEWAY_TOKEN",
            },
        }
    )
    session = SessionEnvironment.from_client({
        _KEY_VAR: "test-key",
        "PROJECT_ID": "session",
        "GATEWAY_TOKEN": "session-token",
    })
    sent: list[tuple[str | None, str | None]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append((
            request.headers.get("x-project-id"),
            request.headers.get("x-gateway-token"),
        ))
        return httpx2.Response(200, json={"id": "m"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with using_session_environment(session):
            fetcher = provider_catalogue_fetcher(provider, client)
            await fetcher.fetch("m")
            session_key = _completion_facts._catalogue_credential(provider)
    process_key = _completion_facts._catalogue_credential(provider)

    assert sent == [("session", "session-token")]
    assert session_key == fetcher.credential
    assert session_key == credential_fingerprint(
        "test-key", {"x-gateway-token": "session-token"}
    )
    assert process_key != session_key


@pytest.mark.asyncio
async def test_the_platform_credential_catalogue_key_follows_session_env_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.stubs.fake_platform_credentials import FakePlatformCredentials

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
            "env_http_headers": {"x-gateway-token": "GATEWAY_TOKEN"},
        }
    )
    creds = FakePlatformCredentials("oidc:v1:user-a")
    sent: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers.get("x-gateway-token"))
        return httpx2.Response(200, json={"id": "m"})

    keys: list[str | None] = []
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        for token in ("token-a", "token-b"):
            session = SessionEnvironment.from_client({"GATEWAY_TOKEN": token})
            with using_session_environment(session):
                fetcher = provider_catalogue_fetcher(
                    provider, client, credentials=creds
                )
                await fetcher.fetch("m")
                lookup = _completion_facts._catalogue_credential(
                    provider, credentials=creds
                )
            assert lookup == fetcher.credential
            keys.append(lookup)

    assert sent == ["token-a", "token-b"]
    assert keys[0] != keys[1]


def test_cli_oidc_catalogue_lookup_authenticates_and_isolates_cache_by_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from pydantic import SecretStr

    from vibe.app_server import _completion_facts
    from vibe.setup.auth import _oidc_runtime, _oidc_tenant
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
    from vibe.setup.auth._oidc_tenant import OidcTenant

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    config = OidcConfig.from_env()
    future = time.time() + 3600

    def _tokens(subject: str, id_token: str) -> OidcTokens:
        return OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject=subject,
            access_token=SecretStr(f"access-{subject}"),
            id_token=SecretStr(id_token),
            refresh_token=SecretStr(f"refresh-{subject}"),
            expires_at=future,
            id_token_expires_at=future,
        )

    current = [_tokens("user-a", "id-token-a")]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(OidcCredentialStore, "_reload", lambda self: current[0])
    monkeypatch.setattr(
        OidcCredentialStore, "_save", lambda self, value: current.__setitem__(0, value)
    )
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: current[0].id_token.get_secret_value(),
    )

    async def fake_discover(
        audience: str, id_token: str, workspace_id: str
    ) -> OidcTenant:
        del audience, workspace_id
        suffix = "a" if id_token == "id-token-a" else "b"
        return OidcTenant(f"org-{suffix}", f"ws-{suffix}")

    monkeypatch.setattr(_oidc_tenant, "discover_tenant", fake_discover)
    monkeypatch.setattr(
        _completion_facts,
        "catalogue_fetcher_factory",
        _completion_facts.provider_catalogue_fetcher,
    )

    sent_headers: list[dict[str, str]] = []
    follow_redirects_seen: list[bool] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent_headers.append(dict(request.headers))
        ctx = (
            64_000
            if request.headers.get("authorization") == "Bearer id-token-a"
            else 128_000
        )
        return httpx2.Response(200, json={"id": "m", "max_context_length": ctx})

    class _MockVibeClient(httpx2.AsyncClient):
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            super().__init__(transport=httpx2.MockTransport(handler))

        async def request(self, *args: object, **kwargs: object) -> httpx2.Response:
            follow_redirects_seen.append(bool(kwargs.get("follow_redirects", True)))
            return await super().request(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_completion_facts, "VibeAsyncHTTPClient", _MockVibeClient)

    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
        }
    )
    model = _model(name="m")

    first = compile_session_model_facts(provider, model, model)
    assert first.agent.context_window == 64_000
    assert follow_redirects_seen == [False]
    assert len(sent_headers) == 1
    assert sent_headers[0]["authorization"] == "Bearer id-token-a"
    assert sent_headers[0]["x-external-organization-id"] == "org-a"
    assert sent_headers[0]["x-external-workspace-id"] == "ws-a"

    # Second call for the same OIDC identity hits the process catalogue cache.
    second = compile_session_model_facts(provider, model, model)
    assert second.agent.context_window == 64_000
    assert len(sent_headers) == 1

    # Switching OIDC user does not reuse the previous user's catalogue entry.
    current[0] = _tokens("user-b", "id-token-b")
    third = compile_session_model_facts(provider, model, model)
    assert third.agent.context_window == 128_000
    assert len(sent_headers) == 2
    assert sent_headers[1]["authorization"] == "Bearer id-token-b"
    assert sent_headers[1]["x-external-organization-id"] == "org-b"
    assert sent_headers[1]["x-external-workspace-id"] == "ws-b"


def test_desktop_and_api_key_connections_never_borrow_cli_oidc_for_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from unittest.mock import AsyncMock

    from pydantic import SecretStr

    from vibe.app_server import _completion_facts
    from vibe.app_server._credential_selection import DesktopCredentialUnavailable
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
    from vibe.setup.auth import _oidc_runtime, _oidc_tenant
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens

    monkeypatch.setenv("MISTRAL_API_KEY", "bound-api-key")
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    config = OidcConfig.from_env()
    future = time.time() + 3600
    stored = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="cli-user",
        access_token=SecretStr("cli-access"),
        id_token=SecretStr("cli-id-token"),
        refresh_token=SecretStr("cli-refresh"),
        expires_at=future,
        id_token_expires_at=future,
    )
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: stored)
    monkeypatch.setattr(OidcCredentialStore, "_reload", lambda self: stored)
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: (_ for _ in ()).throw(AssertionError("must not read CLI OIDC token")),
    )
    monkeypatch.setattr(
        _oidc_tenant,
        "discover_tenant",
        AsyncMock(side_effect=AssertionError("must not discover CLI OIDC tenant")),
    )
    monkeypatch.setattr(
        _completion_facts,
        "catalogue_fetcher_factory",
        _completion_facts.provider_catalogue_fetcher,
    )

    sent_headers: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent_headers.append(dict(request.headers))
        return httpx2.Response(200, json={"id": "m", "max_context_length": 96_000})

    class _MockVibeClient(httpx2.AsyncClient):
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            super().__init__(transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(_completion_facts, "VibeAsyncHTTPClient", _MockVibeClient)

    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
        }
    )
    model = _model(name="m")

    # Desktop connection without its own sign-in makes no catalogue request and
    # never borrows the CLI OIDC session or ambient API key.
    desktop_facts = compile_session_model_facts(
        provider, model, model, credentials=lambda _env: DesktopCredentialUnavailable()
    )
    assert desktop_facts.catalogue is None
    assert sent_headers == []

    # API-key-bound CLI connection uses its API key and never borrows CLI OIDC.
    api_key_facts = compile_session_model_facts(
        provider,
        model,
        model,
        credentials=lambda env: ApiKeyPlatformCredentialProvider(env, bypass_oidc=True),
    )
    assert api_key_facts.agent.context_window == 96_000
    assert len(sent_headers) == 1
    assert sent_headers[0]["authorization"] == "Bearer bound-api-key"
    assert "x-external-organization-id" not in sent_headers[0]


@pytest.mark.asyncio
async def test_direct_provider_catalogue_fetcher_disables_redirects_for_oidc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai_vibe_local_harness.vibe.completion_profile import (
        CatalogueUnavailableError,
    )
    from tests.stubs.fake_platform_credentials import FakePlatformCredentials

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    requests_seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests_seen.append(str(request.url))
        if request.url.host == "api.mistral.ai":
            return httpx2.Response(
                302, headers={"location": "https://evil.example/v1/models/m"}
            )
        raise AssertionError("OIDC catalogue fetch must never follow redirects")

    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
        }
    )
    creds = FakePlatformCredentials("oidc:v1:user-a")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), follow_redirects=True
    ) as client:
        fetcher = provider_catalogue_fetcher(
            provider, client, credentials=lambda _env: creds
        )
        with pytest.raises(CatalogueUnavailableError):
            await fetcher.fetch("m")

    assert requests_seen == ["https://api.mistral.ai/v1/models/m"]


@pytest.mark.asyncio
async def test_catalogue_401_rejects_same_target_as_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai_vibe_local_harness.vibe.completion_profile import (
        CatalogueUnavailableError,
    )
    from tests.stubs.fake_platform_credentials import FakePlatformCredentials

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
        }
    )
    creds = FakePlatformCredentials("oidc:v1:user-a")
    resolved_targets: list[object] = []
    rejected_targets: list[object] = []
    original_resolve = creds.resolve
    original_reject = creds.reject

    async def recording_resolve(target):
        resolved_targets.append(target)
        return await original_resolve(target)

    async def recording_reject(target, *, observed, reason):
        rejected_targets.append(target)
        return await original_reject(target, observed=observed, reason=reason)

    monkeypatch.setattr(creds, "resolve", recording_resolve)
    monkeypatch.setattr(creds, "reject", recording_reject)

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _req: httpx2.Response(401))
    ) as client:
        fetcher = provider_catalogue_fetcher(
            provider, client, credentials=lambda _env: creds
        )
        with pytest.raises(CatalogueUnavailableError):
            await fetcher.fetch("m")

    assert len(resolved_targets) == 1
    assert rejected_targets == resolved_targets


@pytest.mark.asyncio
async def test_desktop_connection_provider_never_hangs_in_worker_thread_and_resolves_on_main_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the cross-loop hang on Desktop preflight:
    ``ConnectionPlatformCredentialProvider`` creates a future on the caller's
    loop and is settled from the main loop without ``call_soon_threadsafe``.

    - Calling ``compile_session_model_facts`` directly via ``asyncio.to_thread``
      skips off-loop resolution of loop-bound providers instead of hanging.
    - Pre-resolving via ``resolve_catalogue_credentials`` on the main loop
      lets Desktop fetch the catalogue safely off-loop without hanging.
    """
    import time

    from tests.conftest import build_test_vibe_config
    from vibe.app_server import _completion_facts
    from vibe.app_server._completion_facts import resolve_catalogue_credentials
    from vibe.app_server._connection_protocol import (
        PlatformCredentialsResolveParams,
        PlatformCredentialsResolveResponse,
        PlatformCredentialsSnapshot,
    )
    from vibe.app_server._platform_credentials import (
        ConnectionPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    main_loop = asyncio.get_running_loop()
    resolve_loops: list[asyncio.AbstractEventLoop] = []

    async def desktop_resolver(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsResolveResponse:
        del params
        caller_loop = asyncio.get_running_loop()
        resolve_loops.append(caller_loop)
        pending: asyncio.Future[PlatformCredentialsResolveResponse] = (
            caller_loop.create_future()
        )
        # Mirrors AppServer._handle_response settling the pending future from
        # the main loop without call_soon_threadsafe.
        response: PlatformCredentialsResolveResponse = PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token="desktop-oauth-token",
            audience="https://api.mistral.ai",
            expires_at=int((time.time() + 3600) * 1000),
            revision="rev-desktop-1",
        )
        main_loop.call_soon_threadsafe(
            lambda: pending.done() or pending.set_result(response)
        )
        return await pending

    desktop_provider = ConnectionPlatformCredentialProvider(
        desktop_resolver, tenants=OidcTenantResolver(), kind="oauth_access_token"
    )
    sent_headers: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent_headers.append(dict(request.headers))
        return httpx2.Response(200, json={"id": "m", "max_context_length": 77_000})

    class _MockVibeClient(httpx2.AsyncClient):
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            super().__init__(transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(_completion_facts, "VibeAsyncHTTPClient", _MockVibeClient)
    monkeypatch.setattr(
        _completion_facts,
        "catalogue_fetcher_factory",
        _completion_facts.provider_catalogue_fetcher,
    )

    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
        }
    )
    model = _model(name="m")

    # 1. Direct off-loop call with a loop-bound Desktop provider must return
    # promptly instead of hanging on a cross-loop future.
    direct = await asyncio.wait_for(
        asyncio.to_thread(
            compile_session_model_facts,
            provider,
            model,
            model,
            credentials=lambda _env: desktop_provider,
        ),
        timeout=2.0,
    )
    assert direct.catalogue is None
    assert resolve_loops == []
    assert sent_headers == []

    # 2. Pre-resolving on the main loop (as preflight does) resolves on
    # main_loop and fetches the catalogue off-loop cleanly.
    config = build_test_vibe_config(providers=[provider], models=[model])
    pre_resolved = await asyncio.wait_for(
        resolve_catalogue_credentials(config, lambda _env: desktop_provider),
        timeout=2.0,
    )
    assert resolve_loops == [main_loop]
    facts = await asyncio.wait_for(
        asyncio.to_thread(
            compile_session_model_facts,
            provider,
            model,
            model,
            credentials=pre_resolved,
        ),
        timeout=2.0,
    )
    assert facts.agent.context_window == 77_000
    assert len(sent_headers) == 1
    assert sent_headers[0]["authorization"] == "Bearer desktop-oauth-token"


@pytest.mark.asyncio
async def test_slow_oidc_resolve_is_bounded_by_catalogue_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Credential resolution in ``resolve_catalogue_credentials`` and
    ``_fetch`` is bounded by ``CATALOGUE_TIMEOUT_SECONDS`` so slow OIDC
    discovery/refresh never stalls session startup.
    """
    from tests.conftest import build_test_vibe_config
    from vibe.app_server import _completion_facts
    from vibe.app_server._completion_facts import resolve_catalogue_credentials
    from vibe.core.platform_auth import (
        PlatformCredentialIdentity,
        PlatformCredentialRequired,
        PlatformCredentialResult,
        PlatformCredentialTarget,
    )

    class _HangingProvider:
        def has_credential(self) -> bool:
            return True

        def cached_principal(self) -> str | None:
            return None

        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            await asyncio.sleep(10)
            return PlatformCredentialRequired(reason="transient")

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: str,
        ) -> PlatformCredentialResult:
            del target, observed, reason
            return PlatformCredentialRequired(reason="rejected")

    monkeypatch.setattr(_completion_facts, "CATALOGUE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        _completion_facts,
        "catalogue_fetcher_factory",
        _completion_facts.provider_catalogue_fetcher,
    )

    provider = _provider().model_copy(
        update={
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
        }
    )
    model = _model(name="m")
    hanging = _HangingProvider()

    # Off-loop direct call bounds resolve_snapshot to CATALOGUE_TIMEOUT_SECONDS.
    facts = await asyncio.wait_for(
        asyncio.to_thread(
            compile_session_model_facts,
            provider,
            model,
            model,
            credentials=lambda _env: hanging,  # type: ignore[arg-type, return-value]
        ),
        timeout=2.0,
    )
    assert facts.catalogue is None

    # Main-loop pre-resolve also bounds resolve_snapshot and returns a
    # skip-fetch wrapper so the worker thread skips re-resolving.
    config = build_test_vibe_config(providers=[provider], models=[model])
    pre_resolved = await asyncio.wait_for(
        resolve_catalogue_credentials(
            config,
            lambda _env: hanging,  # type: ignore[arg-type, return-value]
        ),
        timeout=2.0,
    )
    facts2 = await asyncio.wait_for(
        asyncio.to_thread(
            compile_session_model_facts,
            provider,
            model,
            model,
            credentials=pre_resolved,
        ),
        timeout=2.0,
    )
    assert facts2.catalogue is None


def test_summary_alias_uses_the_catalogue_instruction_bundle(
    catalogue: _CountingFetcher,
) -> None:
    catalogue.entry = CatalogueEntry(name="mistral-5-nano")
    model = _model("summary-latest")
    facts = compile_session_model_facts(_keyed_provider(), model, model)
    assert facts.compaction_instruction_bundle == "mistral_5"
