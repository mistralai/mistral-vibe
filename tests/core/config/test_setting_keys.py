from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import tomli_w

from tests.conftest import ConfigBuilder, OrchestratorLoader
from vibe.core.agents.manager import AgentManager
from vibe.core.agents.models import BUILTIN_AGENTS
from vibe.core.config._setting_keys import (
    InvalidStrictConfigError,
    KeyIssueKind,
    UnusedConfigKeysError,
    config_json_schema,
    find_unused_keys,
    notice,
)
from vibe.core.config.default_orchestrator import build_default_orchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.project import ProjectConfigLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.tools.builtins.web_fetch import LEGACY_CHROME_USER_AGENT
from vibe.core.trusted_folders import trusted_folders_manager


def _issues(data: dict[str, Any], layer: str = "user-toml") -> dict[str, KeyIssueKind]:
    return {
        issue.path: issue.kind
        for issue in find_unused_keys(VibeConfigSchema, [(layer, data)])
    }


async def _supplied(data: dict[str, Any]) -> VibeConfigSchema:
    layer = SuppliedUserConfigLayer(data=data)
    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema,
        layers=[layer, EnvironmentLayer(schema=VibeConfigSchema)],
        default_layer_resolver=lambda: layer,
    )
    return orchestrator.config


def test_unknown_top_level_key_is_named_with_a_suggestion() -> None:
    [issue] = find_unused_keys(
        VibeConfigSchema, [("user-toml", {"actiev_model": "x", "api_timeout": 10})]
    )

    assert issue.kind is KeyIssueKind.UNKNOWN
    assert issue.describe() == (
        "`actiev_model` is not a Vibe setting (did you mean `active_model`?)"
    )


def test_unknown_nested_keys_are_named_with_their_path() -> None:
    issues = _issues({
        "session_logging": {"enabeld": False},
        "models": [{"alias": "a", "name": "a", "provider": "p", "temperatrue": 0.1}],
    })

    assert issues == {
        "session_logging.enabeld": KeyIssueKind.UNKNOWN,
        "models[0].temperatrue": KeyIssueKind.UNKNOWN,
    }


def test_unknown_tool_setting_is_named_but_mcp_tools_are_left_alone() -> None:
    issues = _issues({
        "tools": {
            "bash": {"permission": "always", "alowlist": ["ls"]},
            "my_mcp_tool": {"anything": 1},
        }
    })

    assert issues == {"tools.bash.alowlist": KeyIssueKind.UNKNOWN}


def test_tool_settings_without_effect_are_flagged() -> None:
    issues = _issues({"tools": {"read_file": {"max_read_bytes": 10}}})

    assert issues == {"tools.read_file.max_read_bytes": KeyIssueKind.NO_EFFECT}


def test_retired_settings_are_flagged_as_no_longer_used() -> None:
    issues = _issues({
        "include_model_info": False,
        "include_prompt_detail": False,
        "api_connect_timeout": 5.0,
    })

    assert issues == {
        "include_model_info": KeyIssueKind.RETIRED,
        "include_prompt_detail": KeyIssueKind.RETIRED,
        "api_connect_timeout": KeyIssueKind.RETIRED,
    }


@pytest.mark.asyncio
async def test_a_custom_compaction_prompt_id_is_flagged_as_no_longer_used() -> None:
    config = await _supplied({"compaction_prompt_id": "missing_prompt"})

    assert config.validation_warnings
    assert _issues({"compaction_prompt_id": "missing_prompt"}) == {
        "compaction_prompt_id": KeyIssueKind.RETIRED
    }
    assert _issues({"compaction_prompt_id": "compact"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [["lean"], []])
async def test_the_removed_installed_agents_setting_loads_without_a_notice(
    value: list[str],
) -> None:
    # `/leanstall` wrote it, and no agent needs installing since Lean left.
    config = await _supplied({"strict_config": True, "installed_agents": value})

    assert not config.validation_warnings
    for layer in ("user-toml", "project-toml", "agent-profile"):
        assert _issues({"installed_agents": value}, layer=layer) == {}
    schema = config_json_schema(VibeConfigSchema)["properties"]["installed_agents"]
    assert schema["deprecated"] is True
    assert schema["type"] == "array"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False])
async def test_the_removed_auto_update_setting_loads_without_a_notice(
    value: bool,
) -> None:
    # Vibe asks before it updates, so no settings screen offers this switch.
    assert "enable_auto_update" not in VibeConfigSchema.model_fields
    config = await _supplied({"strict_config": True, "enable_auto_update": value})

    assert not config.validation_warnings
    for layer in ("user-toml", "project-toml", "agent-profile"):
        assert _issues({"enable_auto_update": value}, layer=layer) == {}
    schema = config_json_schema(VibeConfigSchema)["properties"]["enable_auto_update"]
    assert schema["deprecated"] is True
    assert schema["type"] == "boolean"


def test_tool_paths_left_in_a_config_is_flagged_as_no_longer_used() -> None:
    # The startup migration drops it from the files Vibe writes, but not from
    # an agent profile.
    assert _issues({"tool_paths": ["/tools"]}, layer="agent-profile") == {
        "tool_paths": KeyIssueKind.RETIRED
    }
    assert _issues({"tool_paths": []}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False])
async def test_the_removed_greeting_setting_loads_without_a_notice(value: bool) -> None:
    config = await _supplied({"strict_config": True, "show_greeting": value})

    assert not config.validation_warnings
    for layer in ("user-toml", "project-toml", "agent-profile"):
        assert _issues({"show_greeting": value}, layer=layer) == {}


def test_config_json_schema_accepts_the_removed_greeting_setting() -> None:
    show_greeting = config_json_schema(VibeConfigSchema)["properties"]["show_greeting"]

    assert show_greeting["deprecated"] is True
    assert show_greeting["type"] == "boolean"


def test_effective_settings_raise_no_issue() -> None:
    assert not _issues({
        "active_model": "devstral",
        "session_logging": {"enabled": False},
        "tools": {"bash": {"permission": "ask", "allowlist": ["ls"]}},
    })


def test_builtin_agent_profiles_raise_no_issue() -> None:
    for profile in BUILTIN_AGENTS.values():
        assert not _issues(profile.overrides, layer="agent-profile"), profile.name


def test_layers_vibe_writes_are_not_checked() -> None:
    assert not _issues({"not_a_setting": 1}, layer="growthbook")


def test_tool_filters_naming_retired_tools_are_flagged() -> None:
    issues = find_unused_keys(
        VibeConfigSchema,
        [
            (
                "user-toml",
                {
                    "enabled_tools": ["read_file", "bash_output"],
                    "disabled_tools": ["grep", "web_search", "Web_Fetch", "web_fetch"],
                },
            )
        ],
    )

    assert [issue.describe() for issue in issues] == [
        "`bash_output` in `enabled_tools` matches no tool (background processes"
        " follow the `bash` tool)",
        "`grep` in `disabled_tools` matches no tool (the agent searches through"
        " `bash`, which also runs any other command)",
    ]


def test_native_web_search_settings_and_filters_raise_no_issue() -> None:
    assert not _issues({
        "disabled_tools": ["web_search"],
        "tools": {
            "web_search": {
                "permission": "ask",
                "model": "mistral-medium-latest",
                "timeout": 45,
            }
        },
    })


@pytest.mark.parametrize("server", ["Web", "-web"])
def test_tool_filters_naming_an_mcp_tool_are_not_flagged(server: str) -> None:
    issues = find_unused_keys(
        VibeConfigSchema,
        [
            ("user-toml", {"mcp_servers": [{"name": server, "transport": "stdio"}]}),
            ("overrides", {"disabled_tools": ["web_search"]}),
        ],
    )

    assert issues == []


@pytest.mark.asyncio
async def test_strict_config_only_warns_about_tool_filters_naming_retired_tools() -> (
    None
):
    config = await _supplied({"strict_config": True, "disabled_tools": ["grep"]})

    [warning] = config.validation_warnings
    assert "`grep` in `disabled_tools` matches no tool" in warning


@pytest.mark.parametrize("layer", ["admin", "growthbook", "agent-profile"])
def test_tool_filters_vibe_or_an_admin_writes_are_not_checked(layer: str) -> None:
    assert not _issues({"disabled_tools": ["web_fetch"]}, layer=layer)


def test_notice_names_the_layer_and_caps_the_list() -> None:
    issues = find_unused_keys(
        VibeConfigSchema,
        [("project-toml", {f"unknown_{index}": 1 for index in range(8)})],
    )

    [message] = notice(issues)

    assert message.startswith("Settings in the project's .vibe/config.toml")
    assert "`unknown_0`" in message
    assert "and 2 more" in message


def test_a_config_d_fragment_is_checked_and_named_by_its_file() -> None:
    issues = find_unused_keys(
        VibeConfigSchema,
        [
            (
                "user-fragments-toml:tools.toml",
                {"actiev_model": "x", "disabled_tools": ["grep"]},
            )
        ],
    )

    [message] = notice(issues)

    assert message.startswith("Settings in your config.d/tools.toml that Vibe ignores")
    assert "did you mean `active_model`" in message
    assert "`grep` in `disabled_tools` matches no tool" in message


@pytest.mark.asyncio
async def test_unknown_key_warns_and_the_config_still_loads() -> None:
    config = await _supplied({"actiev_model": "x", "api_timeout": 12.0})

    assert config.api_timeout == 12.0
    [warning] = config.validation_warnings
    assert "supplied user config" in warning
    assert "`actiev_model`" in warning


@pytest.mark.asyncio
async def test_strict_config_refuses_and_names_every_key() -> None:
    with pytest.raises(UnusedConfigKeysError) as raised:
        await _supplied({
            "strict_config": True,
            "actiev_model": "x",
            "tools": {"web_fetch": {"max_content_bytes": 5}},
        })

    message = str(raised.value)
    assert "`actiev_model`" in message
    assert "`tools.web_fetch.max_content_bytes` has no effect" in message


@pytest.mark.asyncio
async def test_strict_config_from_the_environment_refuses() -> None:
    with (
        patch.dict(os.environ, {"VIBE_STRICT_CONFIG": "1"}, clear=True),
        pytest.raises(UnusedConfigKeysError, match="actiev_model"),
    ):
        await _supplied({"actiev_model": "x"})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["VIBE_STRICT_CONFIG", "vibe_strict_config"])
@pytest.mark.parametrize("value", ["2", "tru", "enabled"])
async def test_a_strict_value_that_is_not_a_boolean_refuses_a_clean_config(
    name: str, value: str
) -> None:
    # The environment layer drops a value it cannot parse, which would turn
    # strict mode off without a word.
    with (
        patch.dict(os.environ, {name: value}, clear=True),
        pytest.raises(InvalidStrictConfigError) as raised,
    ):
        await _supplied({"api_timeout": 12.0})

    assert str(raised.value).startswith(
        f"Config refused because {name}={value!r} is not a boolean."
    )
    assert isinstance(raised.value, UnusedConfigKeysError)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "0", "off", "False", "no"])
async def test_a_strict_value_that_says_off_only_warns(value: str) -> None:
    with patch.dict(os.environ, {"VIBE_STRICT_CONFIG": value}, clear=True):
        config = await _supplied({"actiev_model": "x"})

    assert config.strict_config is False
    assert "`actiev_model`" in config.validation_warnings[0]


@pytest.mark.asyncio
async def test_strict_config_accepts_a_clean_config() -> None:
    config = await _supplied({"strict_config": True, "api_timeout": 12.0})

    assert config.strict_config is True
    assert not config.validation_warnings


@pytest.mark.asyncio
async def test_strict_config_refuses_the_settings_of_a_former_custom_tool(
    tmp_working_directory: Path,
) -> None:
    # A custom web_fetch read `proxy_host`; the builtin runs now and never does.
    tools_dir = tmp_working_directory / ".vibe" / "tools"
    tools_dir.mkdir(parents=True)
    (tools_dir / "my_web_fetch.py").write_text("raise RuntimeError('imported')\n")
    trusted_folders_manager.add_trusted(tmp_working_directory)

    with pytest.raises(UnusedConfigKeysError, match="tools.web_fetch.proxy_host"):
        await _supplied({
            "strict_config": True,
            "tools": {"web_fetch": {"proxy_host": "proxy.internal"}},
        })


@pytest.mark.asyncio
async def test_checking_tool_settings_never_imports_custom_tools(
    tmp_path: Path, tmp_working_directory: Path, config_dir: Path
) -> None:
    # Worktree naming, project links and run-server settings load the config
    # this way, outside a session.
    marker = tmp_path / "imported.txt"
    module = f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n"
    for tools_dir in (tmp_working_directory / ".vibe" / "tools", config_dir / "tools"):
        tools_dir.mkdir(parents=True)
        (tools_dir / "marker.py").write_text(module)
    (tmp_working_directory / ".vibe" / "config.toml").write_text(
        tomli_w.dumps({"tools": {"bash": {"allowlist": ["ls"]}}})
    )
    trusted_folders_manager.add_trusted(tmp_working_directory)

    await build_default_orchestrator(
        harness_files=HarnessFilesManager(sources=("user", "project")).for_session(
            tmp_working_directory
        )
    )

    assert not marker.exists()


def test_a_legacy_name_vibe_still_reads_is_checked_like_its_setting() -> None:
    # `max_inline_chars` is another name for `max_inline_bytes`, which has no
    # effect with the unified harness: left at its default it asks for nothing.
    assert _issues({"tools": {"bash_output": {"max_inline_chars": 30000}}}) == {}
    assert _issues({"tools": {"bash_output": {"max_inline_chars": 1000}}}) == {
        "tools.bash_output.max_inline_chars": KeyIssueKind.NO_EFFECT
    }


def test_config_json_schema_lists_a_legacy_name_vibe_still_reads() -> None:
    tools = config_json_schema(VibeConfigSchema)["properties"]["tools"]["properties"]
    bash_output = tools["bash_output"]["properties"]

    assert bash_output["max_inline_chars"] == bash_output["max_inline_bytes"]


@pytest.mark.asyncio
async def test_project_config_issue_names_the_project_file(
    tmp_working_directory: Path,
) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(tomli_w.dumps({"api_timeuot": 1.0}))
    project = ProjectConfigLayer(path=tmp_working_directory)

    orchestrator = await ConfigOrchestrator[VibeConfigSchema].create(
        schema=VibeConfigSchema,
        layers=[project],
        default_layer_resolver=lambda: project,
    )

    [warning] = orchestrator.config.validation_warnings
    assert "project's .vibe/config.toml" in warning
    assert "did you mean `api_timeout`" in warning


def test_config_json_schema_describes_tool_settings() -> None:
    schema = config_json_schema(VibeConfigSchema)

    tools = schema["properties"]["tools"]["properties"]
    bash = tools["bash"]
    assert "allowlist" in bash["properties"]
    assert bash["additionalProperties"] is False
    assert schema["additionalProperties"] is False
    assert tools["read_file"]["properties"]["max_read_bytes"]["deprecated"] is True
    assert tools["task"]["properties"]["permission"]["deprecated"] is True
    assert schema["properties"]["strict_config"]["type"] == "boolean"


# What Vibe up to July 2026 wrote into every new config.toml, cut down.
_OLD_DEFAULT_FILE: dict[str, Any] = {
    "vim_keybindings": False,
    "experiment_overrides": {},
    "include_model_info": True,
    "tools": {
        "read_file": {"permission": "always", "max_read_bytes": 51200},
        "grep": {"sensitive_patterns": ["**/.env", "**/.env.*"]},
        "web_fetch": {"user_agent": LEGACY_CHROME_USER_AGENT},
        "edit": {"fuzzy_threshold": 0.9},
    },
}


def test_a_file_of_old_written_defaults_raises_no_issue() -> None:
    assert not _issues(_OLD_DEFAULT_FILE)


def test_a_changed_unused_setting_is_still_reported() -> None:
    issues = _issues({
        "include_model_info": False,
        "tools": {
            "read_file": {"max_read_bytes": 10},
            "edit": {"fuzzy_threshold": 0.5},
            "task": {"permission": "always"},
        },
    })

    assert issues == {
        "include_model_info": KeyIssueKind.RETIRED,
        "tools.read_file.max_read_bytes": KeyIssueKind.NO_EFFECT,
        "tools.edit.fuzzy_threshold": KeyIssueKind.RETIRED,
        "tools.task.permission": KeyIssueKind.NO_EFFECT,
    }


def test_strict_config_keeps_a_profile_with_an_unused_key_until_it_is_used(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "reviewer.toml").write_text("api_timeuot = 1.0\n", encoding="utf-8")
    orchestrator = load_orchestrator(
        build_config(strict_config=True, agent_paths=[agents_dir])
    )

    assert "reviewer" in AgentManager(orchestrator).available_agents
    with pytest.raises(UnusedConfigKeysError, match="api_timeuot"):
        AgentManager(orchestrator, initial_agent="reviewer")


def test_a_refused_profile_switch_keeps_the_session_on_its_profile(
    tmp_path: Path,
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "reviewer.toml").write_text("api_timeuot = 1.0\n", encoding="utf-8")
    orchestrator = load_orchestrator(
        build_config(strict_config=True, agent_paths=[agents_dir])
    )
    agents = AgentManager(orchestrator)
    previous = agents.active_agent.name

    with pytest.raises(UnusedConfigKeysError, match="api_timeuot"):
        agents.switch_agent("reviewer")

    assert agents.active_agent.name == previous
    orchestrator.rebuild()
