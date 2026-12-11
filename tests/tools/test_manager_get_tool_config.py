from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import build_test_vibe_config
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools import manager as tool_manager_module
from vibe.core.tools.base import BaseToolConfig, ToolPermission
from vibe.core.tools.manager import NoSuchToolError, ToolManager
from vibe.core.trusted_folders import trusted_folders_manager


def _manager(
    vibe_config,
    *,
    managed_shell: bool = False,
    local_managed_shell_runtime: bool = True,
) -> ToolManager:
    if managed_shell:
        vibe_config = vibe_config.model_copy(
            update={"managed_shell_tools_enabled": True}
        )
    return ToolManager(
        lambda: vibe_config,
        local_managed_shell_runtime_enabled=local_managed_shell_runtime,
    )


@pytest.fixture
def tool_manager(vibe_config):
    return _manager(vibe_config)


def test_returns_default_config_when_no_overrides(tool_manager):
    config = tool_manager.get_tool_config("bash")

    assert (
        type(config).__name__ == "BashToolConfig"
    )  # due to vibe's discover system isinstance would fail
    assert config.default_timeout is None  # type: ignore[attr-defined]
    assert config.native_default_timeout == 300  # type: ignore[attr-defined]
    assert config.max_output_bytes == 16000  # type: ignore[attr-defined]
    assert config.permission == ToolPermission.ASK


def test_managed_bash_companion_tools_are_registered(tool_manager):
    tools = tool_manager.available_tools

    assert "bash" in tools
    assert "windows_shell" not in tools
    assert "bash_output" not in tools
    assert "bash_stdin" not in tools
    assert "bash_sessions" not in tools
    assert "bash_log_file" not in tools


def test_managed_bash_companion_tools_are_registered_in_treatment():
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" in tools
    assert "bash_output" in tools
    assert "bash_stdin" in tools
    assert "bash_sessions" in tools
    assert "bash_log_file" in tools
    assert tools["bash"].__name__ == "ExperimentalBash"


def test_managed_posix_uses_client_bash_when_local_managed_shell_is_disabled(
    monkeypatch,
):
    from vibe.core.tools.builtins import experimental_bash
    from vibe.core.tools.builtins.managed_shell import backend

    monkeypatch.setattr(tool_manager_module, "is_windows", lambda: False)
    monkeypatch.setattr(experimental_bash, "is_windows", lambda: False)
    monkeypatch.setattr(
        backend,
        "managed_shell_supported",
        lambda family=None: family in {"posix", None},
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(
        vibe_config, managed_shell=True, local_managed_shell_runtime=False
    )
    tools = manager.available_tools

    assert tools["bash"].__name__ == "Bash"
    assert "bash_output" not in tools
    assert "bash_stdin" not in tools
    assert "bash_sessions" not in tools
    assert "bash_log_file" not in tools


def test_get_rebuilds_instance_when_bash_variant_switches():
    base = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    holder = {"managed": False}

    def config_getter():
        if holder["managed"]:
            return base.model_copy(update={"managed_shell_tools_enabled": True})
        return base

    manager = ToolManager(config_getter)
    legacy = manager.get("bash")
    assert type(legacy).__name__ == "Bash"

    holder["managed"] = True
    experimental = manager.get("bash")
    assert type(experimental).__name__ == "ExperimentalBash"
    assert experimental is not legacy


def test_experimental_bash_falls_back_when_backend_is_unsupported(monkeypatch):
    from vibe.core.tools.builtins.managed_shell import backend

    monkeypatch.setattr(backend, "managed_shell_supported", lambda family=None: False)
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" in tools
    assert "bash_output" not in tools
    assert "bash_stdin" not in tools
    assert "bash_sessions" not in tools
    assert "bash_log_file" not in tools
    assert tools["bash"].__name__ == "Bash"


def test_old_experimental_bash_tool_config_key_has_no_effect():
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests",
        include_project_context=False,
        experimental_bash_tool=True,
    )
    manager = _manager(vibe_config)
    tools = manager.available_tools

    assert "bash" in tools
    assert "bash_output" not in tools
    assert tools["bash"].__name__ == "Bash"


def _simulate_native_windows(
    monkeypatch,
    *,
    git_bash_available: bool,
    powershell_available: bool,
    managed_supported: bool,
) -> None:
    from vibe.core.tools.builtins import git_bash, windows_shell
    from vibe.core.tools.builtins.managed_shell import backend

    monkeypatch.setattr(tool_manager_module, "is_windows", lambda: True)
    monkeypatch.setattr(git_bash, "is_windows", lambda: True)
    monkeypatch.setattr(
        git_bash, "git_bash_shell_available", lambda: git_bash_available
    )
    monkeypatch.setattr(windows_shell, "is_windows", lambda: True)
    monkeypatch.setattr(
        windows_shell, "git_bash_shell_available", lambda: git_bash_available
    )
    monkeypatch.setattr(
        windows_shell, "powershell_shell_available", lambda: powershell_available
    )
    monkeypatch.setattr(backend, "is_windows", lambda: True)

    def fake_managed_shell_supported(family=None):
        match family:
            case "git_bash":
                return managed_supported and git_bash_available
            case "powershell":
                return managed_supported and powershell_available
            case "windows" | None:
                return managed_supported
            case _:
                return False

    monkeypatch.setattr(
        backend, "managed_shell_supported", fake_managed_shell_supported
    )


def test_native_windows_exposes_git_bash_fallback_first(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=True,
        powershell_available=True,
        managed_supported=False,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" not in tools
    assert "git_bash" in tools
    assert "git_bash_output" not in tools
    assert "powershell" not in tools
    assert "windows_shell" not in tools
    assert tools["git_bash"].__name__ == "GitBash"


def test_native_windows_exposes_managed_git_bash_family_first(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=True,
        powershell_available=True,
        managed_supported=True,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" not in tools
    assert "bash_output" not in tools
    assert "windows_shell" not in tools
    assert "git_bash" in tools
    assert "git_bash_output" in tools
    assert "git_bash_stdin" in tools
    assert "git_bash_sessions" in tools
    assert "git_bash_log_file" in tools
    assert "powershell" not in tools
    assert "powershell_output" not in tools
    assert tools["git_bash"].__name__ == "ExperimentalGitBash"


def test_native_windows_uses_client_git_bash_when_local_managed_shell_is_disabled(
    monkeypatch,
):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=True,
        powershell_available=True,
        managed_supported=True,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(
        vibe_config, managed_shell=True, local_managed_shell_runtime=False
    )
    tools = manager.available_tools

    assert tools["git_bash"].__name__ == "GitBash"
    assert "git_bash_output" not in tools
    assert "git_bash_stdin" not in tools
    assert "git_bash_sessions" not in tools
    assert "git_bash_log_file" not in tools


def test_native_windows_exposes_powershell_fallback_only(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=False,
        powershell_available=True,
        managed_supported=False,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" not in tools
    assert "bash_output" not in tools
    assert "git_bash" not in tools
    assert "windows_shell" not in tools
    assert "powershell" in tools
    assert "powershell_output" not in tools
    assert tools["powershell"].__name__ == "WindowsShell"


def test_native_windows_hides_bash_when_no_shell_candidate_in_treatment(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=False,
        powershell_available=False,
        managed_supported=False,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" not in tools
    assert "bash_output" not in tools
    assert "git_bash" not in tools
    assert "powershell" not in tools
    assert "windows_shell" not in tools


def test_native_windows_exposes_managed_powershell_family(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=False,
        powershell_available=True,
        managed_supported=True,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(vibe_config, managed_shell=True)
    tools = manager.available_tools

    assert "bash" not in tools
    assert "bash_output" not in tools
    assert "git_bash" not in tools
    assert "windows_shell" not in tools
    assert "powershell" in tools
    assert "powershell_output" in tools
    assert "powershell_stdin" in tools
    assert "powershell_sessions" in tools
    assert "powershell_log_file" in tools
    assert tools["powershell"].__name__ == "ExperimentalWindowsShell"


def test_native_windows_uses_client_powershell_when_local_managed_shell_is_disabled(
    monkeypatch,
):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=False,
        powershell_available=True,
        managed_supported=True,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests", include_project_context=False
    )
    manager = _manager(
        vibe_config, managed_shell=True, local_managed_shell_runtime=False
    )
    tools = manager.available_tools

    assert tools["powershell"].__name__ == "WindowsShell"
    assert "powershell_output" not in tools
    assert "powershell_stdin" not in tools
    assert "powershell_sessions" not in tools
    assert "powershell_log_file" not in tools


def test_native_windows_uses_powershell_config_not_bash(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=False,
        powershell_available=True,
        managed_supported=True,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests",
        include_project_context=False,
        tools={
            "bash": {"permission": "never"},
            "powershell": {"permission": "always", "shell": "powershell.exe"},
        },
    )
    manager = _manager(vibe_config, managed_shell=True)

    config = manager.get_tool_config("powershell")

    assert config.permission == ToolPermission.ALWAYS
    assert config.model_dump()["shell"] == "powershell.exe"


def test_native_windows_uses_git_bash_config_not_bash_or_powershell(monkeypatch):
    _simulate_native_windows(
        monkeypatch,
        git_bash_available=True,
        powershell_available=True,
        managed_supported=True,
    )
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests",
        include_project_context=False,
        tools={
            "bash": {"permission": "never"},
            "powershell": {"permission": "never"},
            "git_bash": {"permission": "always", "shell": "C:/Git/bin/bash.exe"},
        },
    )
    manager = _manager(vibe_config, managed_shell=True)

    config = manager.get_tool_config("git_bash")

    assert config.permission == ToolPermission.ALWAYS
    assert config.model_dump()["shell"] == "C:/Git/bin/bash.exe"


def test_managed_bash_inherits_bash_tool_config_permissions():
    vibe_config = build_test_vibe_config(
        system_prompt_id="tests",
        include_project_context=False,
        tools={"bash": {"permission": "always"}},
    )
    manager = _manager(vibe_config, managed_shell=True)

    config = manager.get_tool_config("bash")

    assert type(config).__name__ == "ExperimentalBashToolConfig"
    assert config.permission == ToolPermission.ALWAYS
    assert config.default_timeout is None  # type: ignore[attr-defined]
    assert config.native_default_timeout == 300  # type: ignore[attr-defined]


def test_merges_user_overrides_with_defaults():
    vibe_config = build_test_vibe_config(tools={"bash": {"permission": "always"}})
    manager = ToolManager(lambda: vibe_config)

    config = manager.get_tool_config("bash")

    assert (
        type(config).__name__ == "BashToolConfig"
    )  # due to vibe's discover system isinstance would fail
    assert config.permission == ToolPermission.ALWAYS
    assert config.default_timeout is None  # type: ignore[attr-defined]
    assert config.native_default_timeout == 300  # type: ignore[attr-defined]


def test_preserves_tool_specific_fields_from_overrides():
    vibe_config = build_test_vibe_config(tools={"bash": {"permission": "ask"}})
    vibe_config.tools["bash"]["default_timeout"] = 600
    manager = ToolManager(lambda: vibe_config)

    config = manager.get_tool_config("bash")

    assert type(config).__name__ == "BashToolConfig"
    assert config.default_timeout == 600  # type: ignore[attr-defined]


def test_falls_back_to_base_config_for_unknown_tool(tool_manager):
    config = tool_manager.get_tool_config("nonexistent_tool")

    assert type(config) is BaseToolConfig
    assert config.permission == ToolPermission.ASK


def test_provided_tool_default_permission_does_not_change_other_tools(tool_manager):
    assert (
        tool_manager.get_tool_config(
            "provided_tool", default_permission=ToolPermission.ALWAYS
        ).permission
        is ToolPermission.ALWAYS
    )
    assert (
        tool_manager.get_tool_config("provided_tool").permission is ToolPermission.ASK
    )
    assert (
        tool_manager.get_tool_config(
            "bash", default_permission=ToolPermission.ALWAYS
        ).permission
        is ToolPermission.ASK
    )


def test_partial_override_preserves_tool_defaults():
    vibe_config = build_test_vibe_config(
        tools={"read_file": {"sensitive_patterns": ["**/*.key"]}}
    )
    manager = ToolManager(lambda: vibe_config)

    config = manager.get_tool_config("read_file")

    assert (
        config.permission == ToolPermission.ALWAYS
    )  # ReadConfig default, not BaseToolConfig.ASK
    assert config.sensitive_patterns == ["**/*.key"]  # type: ignore[attr-defined]


class TestToolManagerFiltering:
    def test_enabled_tools_filters_to_only_enabled(self):
        vibe_config = build_test_vibe_config(enabled_tools=["bash", "grep"])
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert len(tools) < len(manager._all_tools)
        assert "bash" in tools
        assert "grep" in tools
        assert "read_file" not in tools
        assert "write_file" not in tools

    def test_blank_enabled_tools_entry_keeps_every_tool(self):
        vibe_config = build_test_vibe_config(enabled_tools=[" "])
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert {"bash", "grep", "read_file"} <= tools.keys()

    def test_disabled_tools_excludes_disabled(self):
        vibe_config = build_test_vibe_config(disabled_tools=["bash", "write_file"])
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert len(tools) < len(manager._all_tools)
        assert "bash" not in tools
        assert "write_file" not in tools
        assert "grep" in tools
        assert "read_file" in tools

    def test_disabled_tools_filter_enabled_tools(self):
        vibe_config = build_test_vibe_config(
            enabled_tools=["bash"], disabled_tools=["bash"]
        )
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert tools == {}

    def test_glob_pattern_matching(self):
        vibe_config = build_test_vibe_config(
            disabled_tools=["write_*"]  # Matches write_file
        )
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert "write_file" not in tools
        assert "bash" in tools
        assert "grep" in tools

    def test_regex_pattern_matching(self):
        vibe_config = build_test_vibe_config(enabled_tools=["re:^(bash|grep)$"])
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert len(tools) == 2
        assert "bash" in tools
        assert "grep" in tools

    def test_get_raises_for_disabled_tool(self):
        vibe_config = build_test_vibe_config(disabled_tools=["bash"])
        manager = ToolManager(lambda: vibe_config)

        assert "bash" not in manager.available_tools
        with pytest.raises(NoSuchToolError):
            manager.get("bash")

    def test_case_insensitive_matching(self):
        vibe_config = build_test_vibe_config(enabled_tools=["BASH", "GREP"])
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert "bash" in tools
        assert "grep" in tools

    def test_empty_enabled_tools_returns_all(self):
        vibe_config = build_test_vibe_config(enabled_tools=[])
        manager = ToolManager(lambda: vibe_config)

        tools = manager.available_tools
        assert "bash" in tools
        assert "grep" in tools
        assert "read_file" in tools

    def test_custom_tool_files_are_never_imported(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        marker = tmp_path / "imported.txt"
        module = f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n"
        project_tools = tmp_path / ".vibe" / "tools"
        user_tools = config_dir / "tools"
        for tools_dir in (project_tools, user_tools):
            tools_dir.mkdir(parents=True)
            (tools_dir / "marker.py").write_text(module)
        trusted_folders_manager.add_trusted(tmp_path)
        monkeypatch.chdir(tmp_path)
        vibe_config = build_test_vibe_config()

        manager = ToolManager(
            lambda: vibe_config,
            harness_files=HarnessFilesManager(sources=("user", "project")),
        )

        assert "marker" not in manager.available_tools
        assert "bash" in manager.available_tools
        assert not marker.exists()


class TestToolRuntimeAvailability:
    """Tests for is_available() filtering in ToolManager."""

    def test_default_is_available_returns_true(self):
        """Tools without is_available() override should be available."""
        vibe_config = build_test_vibe_config()
        manager = ToolManager(lambda: vibe_config)

        assert "bash" in manager.available_tools


class TestToolManagerModuleReuse:
    """Tests for module reuse across ToolManager instances.

    When multiple ToolManager instances are created (e.g., main agent + subagent),
    they should reuse the same tool modules from sys.modules to preserve class identity.
    This prevents Pydantic validation errors when tool results from one agent
    are validated against types from another.
    """

    def test_multiple_managers_share_tool_classes(self):
        """Tool classes should be identical across multiple ToolManager instances."""
        vibe_config = build_test_vibe_config()

        manager1 = ToolManager(lambda: vibe_config)
        manager2 = ToolManager(lambda: vibe_config)

        # Get the same tool class from both managers
        todo_class1 = manager1.available_tools.get("todo")
        todo_class2 = manager2.available_tools.get("todo")

        assert todo_class1 is not None
        assert todo_class2 is not None
        # Class objects should be identical (same id), not just equal
        assert todo_class1 is todo_class2

    def test_tool_state_classes_are_identical(self):
        """Tool state classes should be identical across managers."""
        vibe_config = build_test_vibe_config()

        manager1 = ToolManager(lambda: vibe_config)
        manager2 = ToolManager(lambda: vibe_config)

        todo_class1 = manager1.available_tools["todo"]
        todo_class2 = manager2.available_tools["todo"]

        state_class1 = todo_class1._get_tool_state_class()
        state_class2 = todo_class2._get_tool_state_class()

        assert state_class1 is state_class2

    def test_tool_args_results_classes_are_identical(self):
        """Tool args and result classes should be identical across managers."""
        vibe_config = build_test_vibe_config()

        manager1 = ToolManager(lambda: vibe_config)
        manager2 = ToolManager(lambda: vibe_config)

        todo_class1 = manager1.available_tools["todo"]
        todo_class2 = manager2.available_tools["todo"]

        args1, result1 = todo_class1._get_tool_args_results()
        args2, result2 = todo_class2._get_tool_args_results()

        assert args1 is args2
        assert result1 is result2

    def test_tool_instances_are_isolated(self):
        """Tool instances should be separate even though classes are shared.

        This ensures subagents have isolated state (e.g., separate todo lists)
        while still sharing class definitions for Pydantic validation.
        """
        vibe_config = build_test_vibe_config()

        manager1 = ToolManager(lambda: vibe_config)
        manager2 = ToolManager(lambda: vibe_config)

        # Get tool instances from each manager
        tool1 = manager1.get("todo")
        tool2 = manager2.get("todo")

        # Instances should be different objects
        assert tool1 is not tool2

        # State should be different objects
        assert tool1.state is not tool2.state

        # Verify state is truly isolated by modifying one
        from vibe.core.tools.builtins.todo import TodoItem

        tool1.state.todos = [TodoItem(id="1", content="test")]
        assert len(tool1.state.todos) == 1
        assert len(tool2.state.todos) == 0  # Unaffected!

    def test_class_shared_but_instances_isolated(self):
        """Classes must be shared (for validation) but instances isolated (for state)."""
        vibe_config = build_test_vibe_config()

        manager1 = ToolManager(lambda: vibe_config)
        manager2 = ToolManager(lambda: vibe_config)

        tool1 = manager1.get("todo")
        tool2 = manager2.get("todo")

        # Classes are shared (same object)
        assert type(tool1) is type(tool2)
        assert type(tool1.state) is type(tool2.state)

        # But instances are different
        assert tool1 is not tool2
        assert tool1.state is not tool2.state


def test_builtin_discovery_lists_every_tool_file() -> None:
    """A builtin module that stops loading fails here, not as a missing tool."""
    from vibe.core.paths import DEFAULT_TOOL_DIR
    from vibe.core.tools.manager import builtin_tool_classes

    discovered = {tool_class.get_name() for tool_class in builtin_tool_classes()}
    # One line per builtin module: the shell families publish several names.
    expected = {
        "ask_user_question",
        "bash",
        "bash_log_file",
        "bash_output",
        "bash_sessions",
        "bash_stdin",
        "edit",
        "git_bash",
        "git_bash_log_file",
        "git_bash_output",
        "git_bash_sessions",
        "git_bash_stdin",
        "grep",
        "powershell",
        "powershell_log_file",
        "powershell_output",
        "powershell_sessions",
        "powershell_stdin",
        "read_file",
        "skill",
        "task",
        "todo",
        "web_fetch",
        "web_search",
        "write_file",
    }
    assert discovered == expected
    # Every non-underscore file in the builtin directory contributed.
    modules = {
        tool_class.__module__.rsplit(".", 1)[-1]
        for tool_class in builtin_tool_classes()
    }
    assert modules == {
        path.stem
        for path in DEFAULT_TOOL_DIR.path.glob("*.py")
        if not path.name.startswith("_")
    }


def test_allowlist_extra_adds_to_the_default_allowlist():
    vibe_config = build_test_vibe_config(
        tools={"bash": {"allowlist_extra": ["make", "npm test"]}}
    )
    manager = ToolManager(lambda: vibe_config)
    defaults = ToolManager(lambda: build_test_vibe_config()).get_tool_config("bash")

    config = manager.get_tool_config("bash")

    assert config.allowlist == [*defaults.allowlist, "make", "npm test"]


def test_allowlist_extra_adds_to_a_configured_allowlist_once():
    vibe_config = build_test_vibe_config(
        tools={"bash": {"allowlist": ["ls", "make"], "allowlist_extra": ["make", "uv"]}}
    )
    manager = ToolManager(lambda: vibe_config)

    config = manager.get_tool_config("bash")

    assert config.allowlist == ["ls", "make", "uv"]
