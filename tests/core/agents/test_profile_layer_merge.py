from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import pytest
import tomli_w

from tests.conftest import ConfigBuilder, OrchestratorLoader, get_base_config
from vibe.app_server import _runtime as runtime_module
from vibe.core.agents.manager import AgentManager
from vibe.core.agents.models import BUILTIN_APPROVAL_POLICIES
from vibe.core.agents.registry import apply_profile_overrides
from vibe.core.config import VibeConfigSchema, build_default_orchestrator
from vibe.core.config._defaults import SHELL_TOOLS
from vibe.core.config.builder import InvalidConfigError
from vibe.core.config.layers.agent_profile import refuse_profile_shell_timeouts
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
    orchestrator = load_orchestrator(build_config(agent_paths=[agents_dir]))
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
