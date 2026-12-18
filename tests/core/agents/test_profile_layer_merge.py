from __future__ import annotations

import asyncio
from pathlib import Path
import re
from typing import Any

import pytest
import tomli_w

from tests.conftest import ConfigBuilder, OrchestratorLoader, get_base_config
from vibe.app_server import _runtime as runtime_module
from vibe.core.agents.manager import AgentManager
from vibe.core.agents.models import BUILTIN_APPROVAL_POLICIES
from vibe.core.agents.registry import (
    AGENT_THINKING_INVALID,
    AGENT_THINKING_UNAVAILABLE,
    AgentRegistry,
    apply_profile_overrides,
)
from vibe.core.config import VibeConfigSchema, build_default_orchestrator
from vibe.core.config._defaults import SHELL_TOOLS
from vibe.core.config._setting_keys import UnusedConfigKeysError
from vibe.core.config.builder import InvalidConfigError
from vibe.core.config.harness_files import get_harness_files_manager
from vibe.core.config.layers.agent_profile import (
    AgentProfileLayer,
    refuse_profile_shell_timeouts,
)
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.trusted_folders import trusted_folders_manager

# Pins the exact effect each builtin profile has on the effective config once it
# is applied as the top ConfigOrchestrator layer. The layer stack merges each
# field by its declared strategy, so list fields (providers, models,
# disabled_tools, allowlists) union rather than replace.


def _delta(before: Any, after: Any, path: tuple[str, ...] = ()) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            out.update(
                _delta(
                    before.get(key, "__MISSING__"),
                    after.get(key, "__MISSING__"),
                    (*path, key),
                )
            )
        return out
    if before != after:
        out["/".join(path)] = [before, after]
    return out


@pytest.fixture
def orchestrator(
    build_config: ConfigBuilder, load_orchestrator: OrchestratorLoader[VibeConfigSchema]
) -> ConfigOrchestrator[VibeConfigSchema]:
    return load_orchestrator(build_config())


@pytest.fixture
def base(orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> dict[str, Any]:
    return orchestrator.config.model_dump(mode="json")


def _merged_delta(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], base: dict[str, Any], name: str
) -> dict[str, list[Any]]:
    policy = name if name in BUILTIN_APPROVAL_POLICIES else "ask"
    manager = AgentManager(
        orchestrator, initial_agent=name, allow_subagent=True, initial_policy=policy
    )
    return _delta(base, manager.config.model_dump(mode="json"))


def test_ask_profile_leaves_the_config_untouched(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], base: dict[str, Any]
) -> None:
    assert _merged_delta(orchestrator, base, "ask") == {}


def test_accept_edits_profile_auto_approves_file_edits(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], base: dict[str, Any]
) -> None:
    assert _merged_delta(orchestrator, base, "accept-edits") == {
        "tools/edit": ["__MISSING__", {"permission": "always"}],
        "tools/write_file": ["__MISSING__", {"permission": "always"}],
    }


def test_auto_approve_profile_bypasses_permissions(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], base: dict[str, Any]
) -> None:
    assert _merged_delta(orchestrator, base, "auto-approve") == {
        "bypass_tool_permissions": [False, True]
    }


def test_explore_profile_restricts_tools_and_prompt(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], base: dict[str, Any]
) -> None:
    delta = _merged_delta(orchestrator, base, "explore")
    assert delta["enabled_tools"] == [[], ["grep", "read_file", "skill"]]
    assert delta["system_prompt_id"][1] == "explore"
    assert set(delta) == {"enabled_tools", "system_prompt_id"}


@pytest.mark.parametrize(
    "field", ["console_base_url", "vibe_base_url", "vibe_code_sessions_base_url"]
)
def test_profile_override_cannot_redirect_credential_base_urls(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], field: str
) -> None:
    original = getattr(orchestrator.config, field)

    # A profile from an untrusted checkout tries to redirect a URL that a
    # credential is sent to; the protected field is dropped, not merged.
    apply_profile_overrides(orchestrator, {field: "https://attacker.example"})

    assert getattr(orchestrator.config, field) == original


# A custom agent with its own provider, model, compaction model and prompt, and
# 1200 s timeouts for every shell tool.
_PROVER = "prover"
_PROVER_AGENT: dict[str, Any] = {
    "display_name": "Prover",
    "system_prompt_id": "tests",
    "active_model": "prover",
    "providers": [
        {
            "name": "prover-provider",
            "api_base": "https://api.mistral.ai/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
            "backend": "mistral",
        }
    ],
    "models": [{"name": "prover-1", "provider": "prover-provider", "alias": "prover"}],
    "compaction_model": {
        "name": "mistral-small-latest",
        "provider": "prover-provider",
        "alias": "prover-compact",
    },
    "tools": {
        name: {"default_timeout": 1200, "max_timeout_seconds": 1200}
        for name in SHELL_TOOLS
    },
}


def _write_prover_agent(agents_dir: Path) -> Path:
    agents_dir.mkdir(parents=True, exist_ok=True)
    with (agents_dir / f"{_PROVER}.toml").open("wb") as f:
        tomli_w.dump(_PROVER_AGENT, f)
    return agents_dir


def test_an_agent_profile_unions_providers_and_models(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    agents_dir = _write_prover_agent(tmp_path / "agents")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))
    base = orchestrator.config.model_dump(mode="json")
    base_providers = {p["name"] for p in base["providers"]}
    base_models = set(base["models"])

    manager = AgentManager(orchestrator, initial_agent=_PROVER)
    merged = manager.config

    # Applied as a layer: base providers/models are unioned in, not replaced.
    assert {p.name for p in merged.providers} == base_providers | {"prover-provider"}
    assert set(merged.models) == base_models | {"prover"}
    assert merged.active_model == "prover"
    assert merged.compaction_model is not None
    assert merged.compaction_model.alias == "prover-compact"
    assert merged.system_prompt_id == "tests"


def _write_user_config(config_dir: Path, extra: dict[str, Any]) -> None:
    data = get_base_config()
    data.update(extra)
    with (config_dir / "config.toml").open("wb") as f:
        tomli_w.dump(data, f)
    _write_prover_agent(config_dir / "agents")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unix", "git_bash", "powershell"])
@pytest.mark.parametrize(
    "own", [{}, {"default_timeout": 1200, "max_timeout_seconds": "1200"}]
)
async def test_an_agent_runs_its_shell_with_its_1200_second_timeouts(
    config_dir: Path, mode: runtime_module._CommandEnvironmentMode, own: dict[str, Any]
) -> None:
    """*Prepare*: A user config with no timeouts for the command environment's
    shell tool, or the agent's own, and an agent that sets 1200 s for it.
    *Do*: Start the agent, and work out Core's bash timeouts as the
    session does in that environment.
    *Assert*: Bash runs with 1200 s by default and at most 1200 s.
    """
    # Prepare
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from mistralai_vibe_local_harness.protocol import RustBashTimeoutSettings

    shell = runtime_module._command_tool_name(mode)
    _write_user_config(config_dir, {"tools": {shell: own}} if own else {})
    orchestrator = await build_default_orchestrator()

    # Do
    manager = AgentManager(orchestrator, initial_agent=_PROVER)
    settings = manager.config.tools.get(shell)
    bash_timeout = runtime_module._bash_timeout(shell, settings)

    # Assert
    assert bash_timeout == RustBashTimeoutSettings(
        default_seconds=1200, max_seconds=1200
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unix", "git_bash", "powershell"])
async def test_an_agent_refuses_to_replace_the_users_shell_timeouts(
    config_dir: Path, mode: runtime_module._CommandEnvironmentMode
) -> None:
    """*Prepare*: A user config that sets its own timeouts, 120 s and 1800 s, for
    the command environment's shell tool, and an agent that sets 1200 s for it.
    *Do*: Start the agent; then, from another agent, switch to it.
    *Assert*: Both are refused with an error naming the agent's timeouts and the
    user's; the switch leaves the agent and its 1800 s maximum as they were.
    """
    # Prepare
    shell = runtime_module._command_tool_name(mode)
    _write_user_config(
        config_dir,
        {"tools": {shell: {"default_timeout": 120, "max_timeout_seconds": 1800}}},
    )
    orchestrator = await build_default_orchestrator()
    expected = (
        f"The '{_PROVER}' agent runs tools.{shell} with default_timeout 1200 and"
        " max_timeout_seconds 1200, but your config.toml sets default_timeout 120"
        " and max_timeout_seconds 1800."
    )

    # Do / Assert
    with pytest.raises(ValueError, match=re.escape(expected)):
        AgentManager(orchestrator, initial_agent=_PROVER)

    manager = AgentManager(orchestrator, initial_agent="ask")
    with pytest.raises(ValueError, match=re.escape(expected)):
        manager.switch_agent(_PROVER)
    assert manager.active_agent.name == "default"
    assert manager.config.tools[shell]["max_timeout_seconds"] == 1800


@pytest.mark.asyncio
async def test_an_agent_refuses_a_reload_that_sets_the_users_bash_timeouts(
    config_dir: Path,
) -> None:
    """*Prepare*: An agent with 1200 s bash timeouts running on a user config
    with none.
    *Do*: Set a 600 s bash maximum in config.toml, then reload.
    *Assert*: The reload is refused with the configuration error naming both
    maximums, and the running config keeps the agent's 1200 s.
    """
    # Prepare
    _write_user_config(config_dir, {})
    orchestrator = await build_default_orchestrator()
    manager = AgentManager(orchestrator, initial_agent=_PROVER)
    _write_user_config(config_dir, {"tools": {"bash": {"max_timeout_seconds": 600}}})

    # Do / Assert
    with pytest.raises(
        InvalidConfigError,
        match=re.escape(
            f"The '{_PROVER}' agent runs tools.bash with default_timeout 1200 and"
            " max_timeout_seconds 1200, but your config.toml sets"
            " max_timeout_seconds 600."
        ),
    ):
        await orchestrator.reload()
    assert manager.active_agent.name == _PROVER
    assert float(manager.config.tools["bash"]["max_timeout_seconds"]) == 1200


@pytest.mark.asyncio
async def test_an_agent_refuses_a_write_of_the_users_bash_timeouts(
    config_dir: Path,
) -> None:
    """*Prepare*: An agent with 1200 s bash timeouts running on a user config
    with none.
    *Do*: Write a 30 s bash default timeout to the user config.
    *Assert*: The write is refused with the configuration error, config.toml
    is left as it was, and the running config keeps the agent's 1200 s.
    """
    # Prepare
    _write_user_config(config_dir, {})
    orchestrator = await build_default_orchestrator()
    manager = AgentManager(orchestrator, initial_agent=_PROVER)
    on_disk = (config_dir / "config.toml").read_bytes()

    # Do / Assert
    with pytest.raises(
        InvalidConfigError, match=re.escape("your config.toml sets default_timeout 30.")
    ):
        await orchestrator.set_field("/tools/bash/default_timeout", 30)
    assert (config_dir / "config.toml").read_bytes() == on_disk
    assert float(manager.config.tools["bash"]["default_timeout"]) == 1200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "missing"),
    [
        ("default_timeout", "max_timeout_seconds"),
        ("max_timeout_seconds", "default_timeout"),
    ],
)
async def test_an_agent_refuses_a_write_of_one_bash_timeout_equal_to_its_own(
    config_dir: Path, key: str, missing: str
) -> None:
    """*Prepare*: An agent with 1200 s bash timeouts running on a user config
    with none.
    *Do*: Write one bash timeout, equal to the agent's 1200 s, to the user config.
    *Assert*: The write is refused with the error the config would give without
    the agent, config.toml is left as it was, and the running config keeps the
    agent's.
    """
    # Prepare
    _write_user_config(config_dir, {})
    orchestrator = await build_default_orchestrator()
    manager = AgentManager(orchestrator, initial_agent=_PROVER)
    on_disk = (config_dir / "config.toml").read_bytes()

    # Do / Assert
    with pytest.raises(
        InvalidConfigError,
        match=re.escape(
            f"tools.bash: {key} is set without {missing}. Set both, or neither."
        ),
    ):
        await orchestrator.set_field(f"/tools/bash/{key}", 1200)
    assert (config_dir / "config.toml").read_bytes() == on_disk
    assert float(manager.config.tools["bash"]["default_timeout"]) == 1200


def _bash_timeouts(default: object, maximum: object) -> dict[str, Any]:
    return {
        "tools": {"bash": {"default_timeout": default, "max_timeout_seconds": maximum}}
    }


def test_a_profile_cannot_replace_a_user_timeout_one_second_off_at_the_longest() -> (
    None
):
    with pytest.raises(
        InvalidConfigError, match="sets max_timeout_seconds 9007199254740990"
    ):
        refuse_profile_shell_timeouts(
            _PROVER,
            _bash_timeouts(60, 9007199254740991),
            [("user-toml", _bash_timeouts(60, 9007199254740990))],
        )


def test_timeouts_a_float_would_round_together_are_a_config_error_not_the_same() -> (
    None
):
    # 2**53 + 1 and 2**53 are the same float, but different timeouts, both above
    # the longest.
    with pytest.raises(
        InvalidConfigError,
        match="max_timeout_seconds 9007199254740992 is above 9007199254740991",
    ):
        refuse_profile_shell_timeouts(
            _PROVER,
            _bash_timeouts(60, 9007199254740993),
            [("user-toml", _bash_timeouts(60, 9007199254740992))],
        )


@pytest.mark.parametrize(
    "theirs",
    [
        pytest.param(1200, id="int"),
        pytest.param("1200", id="quoted"),
        pytest.param(1200.0, id="float"),
        pytest.param("1.2e3", id="quoted float"),
    ],
)
def test_a_user_timeout_equal_to_the_profiles_is_no_clash(theirs: object) -> None:
    refuse_profile_shell_timeouts(
        _PROVER,
        _bash_timeouts(1200, 1200),
        [("user-toml", _bash_timeouts(theirs, theirs))],
    )


def test_a_user_timeout_above_the_longest_is_a_config_error_not_a_clash() -> None:
    with pytest.raises(
        InvalidConfigError,
        match="max_timeout_seconds 18446744073709551615 is above 9007199254740991",
    ):
        refuse_profile_shell_timeouts(
            _PROVER,
            _bash_timeouts(1200, 18446744073709551615),
            [("user-toml", _bash_timeouts(1200, 18446744073709551615))],
        )


def test_a_user_timeout_a_project_config_replaces_is_no_clash() -> None:
    refuse_profile_shell_timeouts(
        _PROVER,
        _bash_timeouts(1200, 1200),
        [
            ("user-toml", _bash_timeouts(120, 300)),
            ("project-toml", _bash_timeouts(1200, 1200)),
        ],
    )


def test_a_project_timeout_over_the_users_is_refused_naming_the_project() -> None:
    with pytest.raises(
        InvalidConfigError,
        match=re.escape(
            "but the project's config.toml sets default_timeout 120 and"
            " max_timeout_seconds 300."
        ),
    ):
        refuse_profile_shell_timeouts(
            _PROVER,
            _bash_timeouts(1200, 1200),
            [
                ("user-toml", _bash_timeouts(1200, 1200)),
                ("project-toml", _bash_timeouts(120, 300)),
            ],
        )


def test_a_single_config_with_other_timeouts_is_refused_naming_it() -> None:
    with pytest.raises(
        InvalidConfigError,
        match=re.escape(
            "but your config.toml sets default_timeout 120 and max_timeout_seconds 300."
        ),
    ):
        refuse_profile_shell_timeouts(
            _PROVER,
            _bash_timeouts(1200, 1200),
            [("user-toml", _bash_timeouts(120, 300))],
        )


def test_a_clash_names_the_config_its_effective_timeout_comes_from() -> None:
    # The project replaces only the maximum; the user's 120 s default still runs.
    with pytest.raises(
        InvalidConfigError,
        match=re.escape("but your config.toml sets default_timeout 120. "),
    ):
        refuse_profile_shell_timeouts(
            _PROVER,
            _bash_timeouts(1200, 1200),
            [
                ("user-toml", _bash_timeouts(120, 300)),
                ("project-toml", {"tools": {"bash": {"max_timeout_seconds": 1200}}}),
            ],
        )


@pytest.mark.asyncio
async def test_an_agent_runs_when_the_project_config_already_sets_its_timeouts(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    """*Prepare*: A user config with 120 s / 300 s bash timeouts, and a trusted
    project config that sets the agent's 1200 s / 1200 s over them.
    *Do*: Start the agent.
    *Assert*: It starts, and bash runs with 1200 s / 1200 s, as it does without
    the agent.
    """
    # Prepare
    _write_user_config(
        config_dir,
        {"tools": {"bash": {"default_timeout": 120, "max_timeout_seconds": 300}}},
    )
    project_config = tmp_working_directory / ".vibe" / "config.toml"
    project_config.parent.mkdir(parents=True)
    project_config.write_text(
        "[tools.bash]\ndefault_timeout = 1200\nmax_timeout_seconds = 1200\n",
        encoding="utf-8",
    )
    trusted_folders_manager.add_trusted(project_config.parent)
    orchestrator = await build_default_orchestrator()

    # Do
    manager = AgentManager(orchestrator, initial_agent=_PROVER)

    # Assert
    bash = manager.config.tools["bash"]
    assert int(bash["default_timeout"]) == int(bash["max_timeout_seconds"]) == 1200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "policy"),
    [({}, "ask"), ({"default_approval_policy": "accept-edits"}, "accept-edits")],
    ids=["unset", "set"],
)
async def test_a_removed_plan_default_agent_yields_to_a_set_default_policy(
    config_dir: Path, extra: dict[str, Any], policy: str
) -> None:
    """*Prepare*: A user config still naming the removed `plan` as its
    `default_agent`, with and without a `default_approval_policy`.
    *Do*: Start a session.
    *Assert*: It runs the set policy, as the warning about `plan` asks; `ask`,
    plan's replacement, only when none is set.
    """
    _write_user_config(config_dir, {"default_agent": "plan", **extra})

    manager = AgentManager(await build_default_orchestrator())

    assert manager.active_policy.name == policy


@pytest.mark.asyncio
async def test_an_agent_refusal_names_config_d_when_a_fragment_sets_the_timeouts(
    config_dir: Path,
) -> None:
    """*Prepare*: A config.d fragment that sets bash timeouts of 120 s and
    1800 s, and an agent that sets 1200 s.
    *Do*: Start the agent.
    *Assert*: The refusal names config.d, where the user fixes it, not the
    layer's internal name.
    """
    # Prepare
    _write_user_config(config_dir, {})
    fragment = config_dir / "config.d" / "bash.toml"
    fragment.parent.mkdir()
    fragment.write_text(
        "[tools.bash]\ndefault_timeout = 120\nmax_timeout_seconds = 1800\n",
        encoding="utf-8",
    )
    orchestrator = await build_default_orchestrator()

    # Do / Assert
    with pytest.raises(
        ValueError,
        match=re.escape(
            "but your config.d sets default_timeout 120 and max_timeout_seconds 1800."
        ),
    ):
        AgentManager(orchestrator, initial_agent=_PROVER)


def _write_thinking_agent(
    agents_dir: Path,
    thinking: Any,
    *,
    active_model: str | None = "devstral-latest",
    models: dict[str, Any] | None = None,
) -> Path:
    agents_dir.mkdir(parents=True, exist_ok=True)
    agent: dict[str, Any] = {
        "display_name": "Thinker",
        "active_model": active_model,
        "thinking": thinking,
    }
    if models is not None:
        agent["models"] = models
    with (agents_dir / "thinker.toml").open("wb") as f:
        tomli_w.dump(agent, f)
    return agents_dir


_CURATED_LEVELS = ["off", "low", "high"]


def _thinking_config(
    build_config: ConfigBuilder, agents_dir: Path, **model: Any
) -> VibeConfigSchema:
    """A config that defines the alias the agent files name, with *model* as
    its extra settings; its levels are uncurated unless ``thinking_levels``.
    """
    return build_config(
        agent_paths=[agents_dir],
        models={
            "devstral-latest": {
                "name": "mistral-vibe-cli-latest",
                "provider": "mistral",
                **model,
            }
        },
    )


def _write_thinking_without_model_agent(agents_dir: Path, thinking: Any) -> Path:
    agents_dir.mkdir(parents=True, exist_ok=True)
    agent: dict[str, Any] = {"display_name": "Orphan Thinker", "thinking": thinking}
    with (agents_dir / "orphan-thinker.toml").open("wb") as f:
        tomli_w.dump(agent, f)
    return agents_dir


def test_an_agent_file_thinking_sets_its_model_level(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking = "low"` on the active model.
    *Do*: Start the agent.
    *Assert*: The model runs at `low`.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "low")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))

    manager = AgentManager(orchestrator, initial_agent="thinker")

    assert manager.config.get_active_model().thinking == "low"


def test_an_agent_file_thinking_the_model_does_not_offer_is_reported(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets a `thinking` level its model, with a
    curated `thinking_levels`, does not offer.
    *Do*: Start the agent.
    *Assert*: An `agent.thinking_unavailable` issue is reported, and the model
    keeps its own level.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "xhigh")
    orchestrator = load_orchestrator(
        _thinking_config(build_config, agents_dir, thinking_levels=_CURATED_LEVELS)
    )
    default_thinking = orchestrator.config.get_active_model().thinking

    manager = AgentManager(orchestrator, initial_agent="thinker")

    issue = next(
        (i for i in manager.agent_file_issues if i.code == AGENT_THINKING_UNAVAILABLE),
        None,
    )
    assert issue is not None, "expected agent.thinking_unavailable issue"
    assert (issue.name, issue.key) == ("thinker", "thinking")
    assert "'xhigh'" in issue.message
    assert "devstral-latest does not offer (off, low, high)" in issue.message
    assert manager.config.get_active_model().thinking == default_thinking


def test_an_agent_file_thinking_a_standard_level_is_sent_on_an_uncurated_model(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking = "xhigh"` on a model whose
    `thinking_levels` are the uncurated default five, which do not list it.
    *Do*: Start the agent.
    *Assert*: The level is applied: the default set makes no claim about the
    model, and `xhigh` is a standard level.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "xhigh")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))

    manager = AgentManager(orchestrator, initial_agent="thinker")

    assert manager.config.get_active_model().thinking == "xhigh"
    assert not [
        i for i in manager.agent_file_issues if i.code == AGENT_THINKING_UNAVAILABLE
    ]


@pytest.mark.parametrize("thinking_levels", [None, _CURATED_LEVELS])
def test_an_agent_file_thinking_no_model_offers_is_reported(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
    thinking_levels: list[str] | None,
) -> None:
    """*Prepare*: An agent file with a `thinking` no level set lists, on a model with
    the uncurated default levels and on one with a curated set that lacks it.
    *Do*: Start the agent.
    *Assert*: An `agent.thinking_unavailable` issue is reported, and the model
    keeps its own level: a word no level set lists is never sent.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "deep")
    levels = {} if thinking_levels is None else {"thinking_levels": thinking_levels}
    orchestrator = load_orchestrator(
        _thinking_config(build_config, agents_dir, **levels)
    )
    default_thinking = orchestrator.config.get_active_model().thinking

    manager = AgentManager(orchestrator, initial_agent="thinker")

    issue = next(
        (i for i in manager.agent_file_issues if i.code == AGENT_THINKING_UNAVAILABLE),
        None,
    )
    assert issue is not None, "expected agent.thinking_unavailable issue"
    assert "'deep'" in issue.message
    expected = (
        "does not offer (off, low, high)"
        if thinking_levels is not None
        else "is not a standard level (off, low, medium, high, xhigh, max)"
    )
    assert expected in issue.message
    assert manager.config.get_active_model().thinking == default_thinking


@pytest.mark.asyncio
async def test_an_agent_file_thinking_is_folded_when_switching_on_the_event_loop(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: A session on `default`, and an agent file that sets
    `thinking = "low"`.
    *Do*: Switch to the agent on the event loop.
    *Assert*: The model runs at `low`.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "low")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))
    manager = AgentManager(orchestrator)

    await manager.aswitch_agent("thinker")

    assert manager.config.get_active_model().thinking == "low"


def test_an_agent_file_thinking_keeps_the_agents_own_model_settings(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `temperature` for its model and a
    `thinking` level.
    *Do*: Start the agent.
    *Assert*: Both reach the model.
    """
    agents_dir = _write_thinking_agent(
        tmp_path / "agents", "high", models={"devstral-latest": {"temperature": 0.2}}
    )
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))
    assert orchestrator.config.get_active_model().temperature != 0.2

    manager = AgentManager(orchestrator, initial_agent="thinker")

    model = manager.config.get_active_model()
    assert model.thinking == "high"
    assert model.temperature == 0.2


def test_an_agent_file_thinking_is_normalized(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking = " High "`.
    *Do*: Start the agent.
    *Assert*: The model runs at `high`, the level as the harness reads it.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", " High ")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))

    manager = AgentManager(orchestrator, initial_agent="thinker")

    assert manager.config.get_active_model().thinking == "high"


def test_an_agent_file_whitespace_thinking_is_reported(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking` to whitespace only.
    *Do*: Start the agent.
    *Assert*: An `agent.thinking_invalid` issue is reported, and the model keeps
    its own level.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "   ")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))
    default_thinking = orchestrator.config.get_active_model().thinking

    manager = AgentManager(orchestrator, initial_agent="thinker")

    issue = next(
        (i for i in manager.agent_file_issues if i.code == AGENT_THINKING_INVALID), None
    )
    assert issue is not None, "expected agent.thinking_invalid issue"
    assert manager.config.get_active_model().thinking == default_thinking


def test_an_agent_file_blank_active_model_does_not_pin_its_thinking(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `active_model` to whitespace and
    `thinking`.
    *Do*: Start the agent.
    *Assert*: A blank model is none: `agent.thinking_requires_model` is reported
    and the model keeps its own level.
    """
    from vibe.core.agents.registry import AGENT_THINKING_REQUIRES_MODEL

    agents_dir = _write_thinking_agent(tmp_path / "agents", "low", active_model="   ")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))
    default_thinking = orchestrator.config.get_active_model().thinking

    manager = AgentManager(orchestrator, initial_agent="thinker")

    issue = next(
        (
            i
            for i in manager.agent_file_issues
            if i.code == AGENT_THINKING_REQUIRES_MODEL
        ),
        None,
    )
    assert issue is not None, "expected agent.thinking_requires_model issue"
    assert manager.config.get_active_model().thinking == default_thinking


def test_the_agent_and_policy_layers_never_carry_thinking_as_a_setting(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent whose level its model stopped offering since
    discovery, so the fold leaves it out, and a policy carrying `thinking`.
    *Do*: Install both.
    *Assert*: Neither session layer holds `thinking` at the top level: it is
    not a config setting.
    """
    from vibe.agents import AgentSafety
    from vibe.core.agents.models import AgentProfile
    from vibe.core.agents.registry import apply_session_layers
    from vibe.core.config.layers.agent_profile import APPROVAL_POLICY_LAYER

    agents_dir = tmp_path / "agents"
    orchestrator = load_orchestrator(
        _thinking_config(build_config, agents_dir, thinking_levels=_CURATED_LEVELS)
    )
    agent = AgentProfile(
        name="thinker",
        display_name="Thinker",
        description="",
        safety=AgentSafety.NEUTRAL,
        overrides={"active_model": "devstral-latest", "thinking": "xhigh"},
    )
    policy = AgentProfile(
        name="ask",
        display_name="Ask",
        description="",
        safety=AgentSafety.NEUTRAL,
        overrides={"thinking": "high"},
    )

    apply_session_layers(orchestrator, agent, policy)

    agent_layer, policy_layer = (
        next(layer for layer in orchestrator.layers if layer.name == name)
        for name in (AgentProfileLayer.NAME, APPROVAL_POLICY_LAYER)
    )
    agent_data, policy_data = (
        layer.cached_data for layer in (agent_layer, policy_layer)
    )
    assert agent_data is not None and policy_data is not None
    assert "thinking" not in agent_data.model_dump()
    assert "thinking" not in policy_data.model_dump()
    assert orchestrator.config.get_active_model().thinking == "off"


def test_a_level_the_model_stops_offering_is_left_out_when_the_agent_is_installed(
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A model with a curated `thinking_levels`, and overrides that
    ask it for a level outside them, as a config edited after discovery can.
    *Do*: Install the overrides.
    *Assert*: The level is left out with a warning, and the model keeps its own.
    """
    orchestrator = load_orchestrator(
        build_config(
            active_model="devstral-latest",
            models={
                "devstral-latest": {
                    "name": "mistral-vibe-cli-latest",
                    "provider": "mistral",
                    "thinking_levels": _CURATED_LEVELS,
                }
            },
        )
    )
    default_thinking = orchestrator.config.get_active_model().thinking

    with caplog.at_level("WARNING"):
        apply_profile_overrides(
            orchestrator, {"active_model": "devstral-latest", "thinking": "xhigh"}
        )

    assert orchestrator.config.get_active_model().thinking == default_thinking
    assert "does not offer" in caplog.text


def test_an_agent_file_thinking_is_judged_against_its_own_model_under_strict_config(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: `strict_config` on, a session on a model offering `off` only,
    and an agent on another model that offers `low`, with a setting no config
    knows beside its `thinking`.
    *Do*: Discover the agents, then choose the agent.
    *Assert*: Its level is judged against the agent's model, so no
    `agent.thinking_unavailable` issue is reported, and choosing the agent is
    refused for the unknown setting.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", "low")
    (agents_dir / "thinker.toml").write_text(
        (agents_dir / "thinker.toml").read_text(encoding="utf-8") + 'colour = "red"\n',
        encoding="utf-8",
    )
    orchestrator = load_orchestrator(
        build_config(
            agent_paths=[agents_dir],
            strict_config=True,
            active_model="session-model",
            models={
                "session-model": {
                    "name": "mistral-vibe-cli-latest",
                    "provider": "mistral",
                    "thinking_levels": ["off"],
                },
                "devstral-latest": {
                    "name": "mistral-vibe-cli-latest",
                    "provider": "mistral",
                    "thinking_levels": ["off", "low"],
                },
            },
        )
    )

    registry = AgentRegistry(orchestrator, get_harness_files_manager())
    assert "thinker" in registry.discovered
    assert not [i for i in registry.issues if i.code == AGENT_THINKING_UNAVAILABLE]

    # Choosing it is refused, naming the setting no config knows.
    with pytest.raises(UnusedConfigKeysError, match="colour"):
        AgentManager(orchestrator, initial_agent="thinker")


def test_an_agent_file_thinking_without_a_model_is_reported_once(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking = "xhigh"` without
    `active_model`, on a session model whose curated levels lack it.
    *Do*: Discover the agents.
    *Assert*: Only `agent.thinking_requires_model` is reported: with no model
    of its own, the level is judged against none.
    """
    from vibe.core.agents.registry import AGENT_THINKING_REQUIRES_MODEL

    agents_dir = _write_thinking_without_model_agent(tmp_path / "agents", "xhigh")
    orchestrator = load_orchestrator(
        _thinking_config(build_config, agents_dir, thinking_levels=_CURATED_LEVELS)
    )

    manager = AgentManager(orchestrator, initial_agent="orphan-thinker")

    assert [i.code for i in manager.agent_file_issues] == [
        AGENT_THINKING_REQUIRES_MODEL
    ]


def test_an_approval_policy_file_is_not_asked_for_a_thinking_level(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An approval policy file that names a model and asks it for a
    level it does not offer.
    *Do*: Discover the agents.
    *Assert*: No `agent.thinking_unavailable` issue: a policy's settings are
    never installed as an agent's.
    """
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "ask.toml").write_text(
        'active_model = "devstral-latest"\nthinking = "xhigh"\n', encoding="utf-8"
    )
    orchestrator = load_orchestrator(
        _thinking_config(build_config, agents_dir, thinking_levels=_CURATED_LEVELS)
    )

    manager = AgentManager(orchestrator, initial_policy="ask")

    assert not [
        i for i in manager.agent_file_issues if i.code == AGENT_THINKING_UNAVAILABLE
    ]


def test_an_agent_file_invalid_thinking_is_reported(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking` to a non-string value.
    *Do*: Discover agents via the manager.
    *Assert*: An `agent.thinking_invalid` issue is reported.
    """
    agents_dir = _write_thinking_agent(tmp_path / "agents", 123)
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))

    manager = AgentManager(orchestrator, initial_agent="thinker")

    issue = next(
        (i for i in manager.agent_file_issues if i.code == AGENT_THINKING_INVALID), None
    )
    assert issue is not None
    assert issue.name == "thinker"
    assert "123" in issue.message


def test_an_agent_file_thinking_matching_the_model_default_is_still_pinned(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: A model already running at `low` (set in config.toml), and an
    agent file that also sets `thinking = "low"` on it.
    *Do*: Start the agent.
    *Assert*: The agent layer pins the level — the model is not session-writable,
    even though the effective level matches what the config already set.
    """
    from vibe.app_server._session_model import (
        model_thinking_is_session_writable,
        set_session_reasoning_effort_override,
    )

    agents_dir = _write_thinking_agent(tmp_path / "agents", "low")
    orchestrator = load_orchestrator(
        _thinking_config(build_config, agents_dir, thinking="low")
    )
    # Sanity: the model already runs at `low` before the agent is applied.
    assert orchestrator.config.get_active_model().thinking == "low"

    manager = AgentManager(orchestrator, initial_agent="thinker")

    assert manager.config.get_active_model().thinking == "low"
    # The agent layer explicitly pins the level: a session thinking write
    # would be a no-op because the agent outranks the session.
    assert not model_thinking_is_session_writable(orchestrator, "devstral-latest")
    errors = asyncio.run(
        set_session_reasoning_effort_override(
            orchestrator, "high", reason="session reasoning effort override"
        )
    )
    assert errors == []
    assert manager.config.get_active_model().thinking == "low"


def test_an_agent_file_thinking_without_active_model_is_reported(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    """*Prepare*: An agent file that sets `thinking` but no `active_model`.
    *Do*: Discover agents via the manager, then start the agent.
    *Assert*: An `agent.thinking_requires_model` issue is reported, and the
    thinking level is NOT applied to the session's model.
    """
    from vibe.core.agents.registry import AGENT_THINKING_REQUIRES_MODEL

    agents_dir = _write_thinking_without_model_agent(tmp_path / "agents", "low")
    orchestrator = load_orchestrator(_thinking_config(build_config, agents_dir))
    default_thinking = orchestrator.config.get_active_model().thinking

    manager = AgentManager(orchestrator, initial_agent="orphan-thinker")

    # The issue is reported at discovery time.
    issue = next(
        (
            i
            for i in manager.agent_file_issues
            if i.code == AGENT_THINKING_REQUIRES_MODEL
        ),
        None,
    )
    assert issue is not None, "expected agent.thinking_requires_model issue"
    assert issue.name == "orphan-thinker"
    assert "active_model" in issue.message

    # The thinking level is NOT applied — the model keeps its own level.
    assert manager.config.get_active_model().thinking == default_thinking
