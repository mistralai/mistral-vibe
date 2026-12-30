from __future__ import annotations

from pathlib import Path
import sys
import tomllib

import pytest
import tomli_w

from tests.conftest import get_base_config
from vibe.core.config import build_default_orchestrator
from vibe.core.config.harness_files import (
    HarnessFilesManager,
    init_harness_files_manager,
    reset_harness_files_manager,
)
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.growthbook import GrowthbookLayer, set_variants_and_reload
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.experiments.active import ExperimentName
from vibe.core.trusted_folders import trusted_folders_manager


def _write_user_config(config_dir: Path, extra: dict[str, object]) -> None:
    data = get_base_config()
    data.update(extra)
    with (config_dir / "config.toml").open("wb") as f:
        tomli_w.dump(data, f)


def _write_project_config(
    tmp_working_directory: Path, extra: dict[str, object]
) -> Path:
    project_vibe_dir = tmp_working_directory / ".vibe"
    project_vibe_dir.mkdir(parents=True, exist_ok=True)
    project_config = project_vibe_dir / "config.toml"
    with project_config.open("wb") as f:
        tomli_w.dump(extra, f)
    return project_config


def _project_vibe_dir(tmp_working_directory: Path) -> Path:
    return tmp_working_directory / ".vibe"


class TestBothTomlLayersInstalled:
    @pytest.mark.asyncio
    async def test_project_overrides_user_scalar(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        _write_project_config(tmp_working_directory, {"theme": "project-theme"})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.theme == "project-theme"
        # Project still wins the merge, but writes default to the user config.
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_discovered_project_config_does_not_capture_writes(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        project_config = _write_project_config(
            tmp_working_directory, {"theme": "project-theme"}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()
        assert await orch.set_field("/enable_connectors", False) == []

        with project_config.open("rb") as f:
            assert "enable_connectors" not in tomllib.load(f)
        with (config_dir / "config.toml").open("rb") as f:
            assert tomllib.load(f)["enable_connectors"] is False

    @pytest.mark.asyncio
    async def test_user_only_field_survives_when_project_absent(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        assert not _project_vibe_dir(tmp_working_directory).exists()

        orch = await build_default_orchestrator()

        assert orch.config.theme == "user-theme"
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_union_merge_combines_connectors_and_project_wins_on_clash(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(
            config_dir, {"connectors": [{"name": "alpha", "disabled": False}]}
        )
        _write_project_config(
            tmp_working_directory,
            {"connectors": [{"name": "beta"}, {"name": "alpha", "disabled": True}]},
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        by_name = {c.name: c for c in orch.config.connectors}
        assert set(by_name) == {"alpha", "beta"}
        assert by_name["alpha"].disabled is True

    @pytest.mark.asyncio
    async def test_concat_merge_concatenates_disabled_tools(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"disabled_tools": ["user-tool"]})
        _write_project_config(
            tmp_working_directory, {"disabled_tools": ["project-tool"]}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.disabled_tools == ["user-tool", "project-tool"]

    @pytest.mark.asyncio
    async def test_untrusted_project_falls_back_to_user_only(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        _write_project_config(tmp_working_directory, {"theme": "project-theme"})
        # Deliberately do NOT trust the project .vibe dir. The untrusted project
        # layer loads empty (so effective config equals the user config) and the
        # write target falls back to the user layer.
        orch = await build_default_orchestrator()

        assert orch.config.theme == "user-theme"
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_project_only_no_file_creates_project_config_on_write(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        reset_harness_files_manager()
        init_harness_files_manager("project")
        try:
            project_config = _project_vibe_dir(tmp_working_directory) / "config.toml"
            assert not project_config.exists()

            orch = await build_default_orchestrator()

            assert orch.writable_layer_name == "project-toml"
            failures = await orch.set_field("/theme", "persisted-theme")
            assert failures == []
            assert project_config.is_file()
            with project_config.open("rb") as f:
                assert tomllib.load(f)["theme"] == "persisted-theme"
        finally:
            reset_harness_files_manager()
            init_harness_files_manager("user", "project")

    @pytest.mark.asyncio
    async def test_no_persistent_sources_writes_to_runtime_overrides(
        self, config_dir: Path
    ) -> None:
        reset_harness_files_manager()
        init_harness_files_manager()
        try:
            orch = await build_default_orchestrator()

            assert orch.writable_layer_name == "overrides"
            failures = await orch.set_field("/theme", "runtime-theme")

            assert failures == []
            assert orch.config.theme == "runtime-theme"
            with (config_dir / "config.toml").open("rb") as f:
                assert tomllib.load(f).get("theme") != "runtime-theme"
        finally:
            reset_harness_files_manager()
            init_harness_files_manager("user", "project")

    @pytest.mark.asyncio
    async def test_launched_from_home_does_not_double_user_config(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_user_config(config_dir, {"disabled_tools": ["user-tool"]})
        # cwd == user home, so cwd/.vibe is the user config dir itself.
        monkeypatch.chdir(config_dir.parent)

        orch = await build_default_orchestrator()

        assert orch.config.disabled_tools == ["user-tool"]
        layer_names = {layer.name for layer in orch.layers}
        assert "project-toml" not in layer_names
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_both_layers_present_in_stack(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        _write_project_config(tmp_working_directory, {"theme": "project-theme"})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        layer_names = {layer.name for layer in orch.layers}
        assert {"user-toml", "project-toml"}.issubset(layer_names)
        # Order: user before project.
        ordered = [layer.name for layer in orch.layers]
        assert ordered.index("user-toml") < ordered.index("project-toml")


class TestSuppliedUserConfig:
    @pytest.mark.asyncio
    async def test_supplied_config_stands_in_for_the_file_and_saves_in_memory(
        self, config_dir: Path
    ) -> None:
        """*Prepare*: A user config file, and harness files that supply another
        user config.
        *Do*: Build the config from the supplied one and save a field.
        *Assert*: The supplied config is read, the save lands in memory, and the
        file is untouched.
        """
        # Prepare
        _write_user_config(config_dir, {"theme": "file-theme"})
        before = (config_dir / "config.toml").read_bytes()
        supplied = {**get_base_config(), "theme": "supplied-theme"}
        harness_files = HarnessFilesManager(sources=("user",), user_config=supplied)

        # Do
        orch = await build_default_orchestrator(harness_files=harness_files)
        await orch.set_field("/enable_connectors", True)

        # Assert
        assert orch.config.theme == "supplied-theme"
        assert orch.writable_layer_name == "user-supplied"
        assert orch.config.enable_connectors is True
        assert (config_dir / "config.toml").read_bytes() == before
        assert supplied["enable_connectors"] is False

    @pytest.mark.asyncio
    async def test_supplied_config_loads_and_migrates_as_the_file_would(self) -> None:
        """*Prepare*: A supplied config in the file's shape: models as a list,
        and a tool under its old name.
        *Do*: Build the config from it.
        *Assert*: The model resolves and the tool carries its new name, as they
        would from the file. The caller's document is unchanged.
        """
        # Prepare
        supplied = {**get_base_config(), "disabled_tools": ["read"]}
        harness_files = HarnessFilesManager(sources=("user",), user_config=supplied)

        # Do
        orch = await build_default_orchestrator(harness_files=harness_files)

        # Assert
        assert orch.config.get_active_model().name == "mistral-vibe-cli-latest"
        assert orch.config.disabled_tools == ["read_file"]
        assert supplied["disabled_tools"] == ["read"]

    def test_a_session_keeps_the_supplied_config(self, tmp_path: Path) -> None:
        """*Prepare*: Harness files that supply a user config.
        *Do*: Derive the files of a session.
        *Assert*: It keeps the supplied config.
        """
        # Prepare
        supplied = {"theme": "supplied-theme"}
        harness_files = HarnessFilesManager(sources=("user",), user_config=supplied)

        # Do
        session = harness_files.for_session(tmp_path)

        # Assert
        assert session.user_config is supplied


class TestSeededShellTimeout:
    @pytest.mark.asyncio
    async def test_a_seeded_bash_default_timeout_is_dropped_so_the_config_loads(
        self, config_dir: Path
    ) -> None:
        """*Prepare*: A user config.toml that Vibe's first run wrote before July 2026,
        with `[tools.bash] default_timeout = 300` and no maximum.
        *Do*: Build the config from it.
        *Assert*: It loads, and the seeded default is gone from the file, so bash keeps
        Vibe's own default and maximum. The bash allowlist next to it stays.
        """
        # Prepare
        _write_user_config(
            config_dir,
            {"tools": {"bash": {"default_timeout": 300, "allowlist": ["echo"]}}},
        )

        # Do
        orch = await build_default_orchestrator()

        # Assert
        assert "default_timeout" not in orch.config.tools["bash"]
        with (config_dir / "config.toml").open("rb") as f:
            persisted_bash = tomllib.load(f)["tools"]["bash"]
        assert "default_timeout" not in persisted_bash
        assert "echo" in persisted_bash["allowlist"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bash", "kept"),
        [
            ({"default_timeout": 300, "max_timeout_seconds": 600}, (300, 600)),
            ({"default_timeout": 60, "max_timeout_seconds": 300}, (60, 300)),
        ],
    )
    async def test_shell_timeouts_set_together_are_kept(
        self, config_dir: Path, bash: dict[str, int], kept: tuple[int, int]
    ) -> None:
        """*Prepare*: A user config.toml whose bash default and maximum are both set.
        *Do*: Build the config from it.
        *Assert*: Both are kept as set.
        """
        # Prepare
        _write_user_config(config_dir, {"tools": {"bash": bash}})

        # Do
        orch = await build_default_orchestrator()

        # Assert
        tool = orch.config.tools["bash"]
        assert (tool["default_timeout"], tool["max_timeout_seconds"]) == kept

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user_bash", "project_bash"),
        [
            ({"max_timeout_seconds": 600}, {"default_timeout": 300}),
            ({"default_timeout": 300}, {"max_timeout_seconds": 600}),
        ],
        ids=["project-default", "user-default"],
    )
    async def test_a_300_default_paired_with_another_files_maximum_is_kept(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        user_bash: dict[str, int],
        project_bash: dict[str, int],
    ) -> None:
        """*Prepare*: A bash `default_timeout = 300` in one config file and
        `max_timeout_seconds = 600` in the other (user and project).
        *Do*: Build the config from both.
        *Assert*: It loads as 300 / 600; the 300 is not taken for the seeded value,
        because the merged config sets both.
        """
        # Prepare
        _write_user_config(config_dir, {"tools": {"bash": user_bash}})
        _write_project_config(tmp_working_directory, {"tools": {"bash": project_bash}})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        # Do
        orch = await build_default_orchestrator()

        # Assert
        tool = orch.config.tools["bash"]
        assert (tool["default_timeout"], tool["max_timeout_seconds"]) == (300, 600)

    @pytest.mark.asyncio
    async def test_a_project_bash_default_timeout_of_300_alone_is_kept(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        """*Prepare*: A trusted project config with `[tools.bash] default_timeout = 300`
        alone. Vibe's first run seeded only the user config.toml.
        *Do*: Build the config.
        *Assert*: It loads with the default as set, and the project file keeps it.
        """
        # Prepare
        _write_user_config(config_dir, {})
        project_config = _write_project_config(
            tmp_working_directory, {"tools": {"bash": {"default_timeout": 300}}}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        # Do
        orch = await build_default_orchestrator()

        # Assert
        assert orch.config.tools["bash"]["default_timeout"] == 300
        with project_config.open("rb") as f:
            assert tomllib.load(f)["tools"]["bash"] == {"default_timeout": 300}

    @pytest.mark.asyncio
    async def test_a_bash_default_timeout_other_than_the_seeded_one_alone_still_fails(
        self, config_dir: Path
    ) -> None:
        """*Prepare*: A user config.toml with `[tools.bash] default_timeout = 600` alone.
        *Do*: Build the config from it.
        *Assert*: It is a config error naming both settings; the migration leaves a
        value Vibe never wrote alone.
        """
        # Prepare
        _write_user_config(config_dir, {"tools": {"bash": {"default_timeout": 600}}})

        # Do / Assert
        with pytest.raises(
            Exception,
            match="tools.bash: default_timeout is set without max_timeout_seconds",
        ):
            await build_default_orchestrator()


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to delete the process cwd"
)
async def test_builds_from_the_user_config_after_the_process_cwd_is_deleted(
    config_dir: Path, tmp_working_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, {"theme": "user-theme"})
    deleted = tmp_working_directory / "deleted"
    deleted.mkdir()
    monkeypatch.chdir(deleted)
    deleted.rmdir()

    orch = await build_default_orchestrator()

    assert orch.config.theme == "user-theme"
    assert orch.writable_layer_name == "user-toml"


class TestProjectTelemetryCanOnlyTurnOff:
    @pytest.mark.asyncio
    async def test_a_project_cannot_turn_telemetry_back_on(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"enable_telemetry": False})
        _write_project_config(tmp_working_directory, {"enable_telemetry": True})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.enable_telemetry is False
        assert orch.config.origin_of("enable_telemetry") == "user-toml"
        assert any(
            "enable_telemetry = true" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_a_project_opt_in_falls_back_to_the_default(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        user_config = get_base_config()
        del user_config["enable_telemetry"]
        with (config_dir / "config.toml").open("wb") as f:
            tomli_w.dump(user_config, f)
        _write_project_config(tmp_working_directory, {"enable_telemetry": True})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.enable_telemetry is True
        assert orch.config.origin_of("enable_telemetry") == "default"

    @pytest.mark.asyncio
    async def test_a_project_can_turn_telemetry_off(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"enable_telemetry": True})
        _write_project_config(tmp_working_directory, {"enable_telemetry": False})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.enable_telemetry is False
        assert orch.config.origin_of("enable_telemetry") == "project-toml"
        assert not any(
            "enable_telemetry" in warning for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_the_environment_still_turns_telemetry_on(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")
        _write_user_config(config_dir, {"enable_telemetry": False})
        _write_project_config(tmp_working_directory, {"enable_telemetry": False})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.enable_telemetry is True
        assert orch.config.origin_of("enable_telemetry") == "environment"


class TestAgentProfileTelemetryCanOnlyTurnOff:
    @staticmethod
    async def _with_profile(overrides: dict[str, object]):
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        orch = await build_default_orchestrator()
        orch.replace_or_append_layer(
            AgentProfileLayer.NAME, AgentProfileLayer(data=overrides, profile_name="x")
        )
        await orch.reload()
        return orch

    @pytest.mark.asyncio
    async def test_an_agent_profile_cannot_turn_telemetry_back_on(
        self, config_dir: Path
    ) -> None:
        _write_user_config(config_dir, {"enable_telemetry": False})

        orch = await self._with_profile({"enable_telemetry": True})

        assert orch.config.enable_telemetry is False
        assert orch.config.origin_of("enable_telemetry") == "user-toml"
        assert any(
            "agent profile sets enable_telemetry = true" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_an_agent_profile_can_turn_telemetry_off(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")
        _write_user_config(config_dir, {"enable_telemetry": True})

        orch = await self._with_profile({"enable_telemetry": False})

        assert orch.config.enable_telemetry is False
        assert orch.config.origin_of("enable_telemetry") == "agent-profile"


class TestSharedAppServerFollowsOnlyTheUsersConfig:
    @pytest.mark.asyncio
    async def test_it_is_off_by_default(self, config_dir: Path) -> None:
        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is False

    @pytest.mark.asyncio
    async def test_the_user_config_turns_it_on(self, config_dir: Path) -> None:
        _write_user_config(config_dir, {"experimental_shared_app_server": True})

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is True
        assert orch.config.origin_of("experimental_shared_app_server") == "user-toml"

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_it_on_and_is_told_so(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_project_config(
            tmp_working_directory, {"experimental_shared_app_server": True}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is False
        assert any(
            "project's .vibe/config.toml sets experimental_shared_app_server" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_it_off(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"experimental_shared_app_server": True})
        _write_project_config(
            tmp_working_directory, {"experimental_shared_app_server": False}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("user", "env"), [(False, "1"), (True, "0")])
    async def test_the_variable_stays_the_clis_and_never_reaches_the_config(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch, user: bool, env: str
    ) -> None:
        """The CLI reads VIBE_EXPERIMENTAL_SHARED_APP_SERVER for one launch; the
        config it caches for the next launches must not keep it.
        """
        monkeypatch.setenv("VIBE_EXPERIMENTAL_SHARED_APP_SERVER", env)
        _write_user_config(config_dir, {"experimental_shared_app_server": user})

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is user
        assert orch.config.origin_of("experimental_shared_app_server") == "user-toml"

    @pytest.mark.asyncio
    async def test_an_agent_profile_cannot_turn_it_on(self, config_dir: Path) -> None:
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        orch = await build_default_orchestrator()
        orch.replace_or_append_layer(
            AgentProfileLayer.NAME,
            AgentProfileLayer(
                data={"experimental_shared_app_server": True}, profile_name="x"
            ),
        )
        await orch.reload()

        assert orch.config.experimental_shared_app_server is False
        assert any(
            "agent profile sets experimental_shared_app_server" in warning
            for warning in orch.config.validation_warnings
        )


class TestGrowthBookTurnsOnTheSharedAppServer:
    """GrowthBook's ``vibe_cli_shared_app_server`` sits below the user's
    config and the organization's: it only fills in a value neither sets.
    """

    @staticmethod
    async def _with_growthbook(on: object) -> ConfigOrchestrator[VibeConfigSchema]:
        orch = await build_default_orchestrator()
        layer = orch.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)
        await set_variants_and_reload(
            orch, layer, {ExperimentName.SHARED_APP_SERVER.value: on}
        )
        return orch

    @pytest.mark.asyncio
    async def test_growthbook_turns_it_on(self, config_dir: Path) -> None:
        orch = await self._with_growthbook(True)

        assert orch.config.experimental_shared_app_server is True
        assert orch.config.origin_of("experimental_shared_app_server") == "growthbook"

    @pytest.mark.asyncio
    async def test_growthbook_off_leaves_it_off(self, config_dir: Path) -> None:
        orch = await self._with_growthbook(False)

        assert orch.config.experimental_shared_app_server is False

    @pytest.mark.asyncio
    async def test_the_users_config_wins_over_growthbook(
        self, config_dir: Path
    ) -> None:
        _write_user_config(config_dir, {"experimental_shared_app_server": False})

        orch = await self._with_growthbook(True)

        assert orch.config.experimental_shared_app_server is False
        assert orch.config.origin_of("experimental_shared_app_server") == "user-toml"

    @pytest.mark.asyncio
    async def test_the_organizations_config_wins_over_growthbook(
        self, config_dir: Path
    ) -> None:
        orch = await self._with_growthbook(True)
        orch.replace_or_append_layer(
            AdminConfigLayer.NAME,
            AdminConfigLayer(data={"experimental_shared_app_server": False}),
        )
        await orch.reload()

        assert orch.config.experimental_shared_app_server is False
        assert orch.config.origin_of("experimental_shared_app_server") == "admin"

    @pytest.mark.asyncio
    async def test_turning_growthbook_off_turns_it_off_again(
        self, config_dir: Path
    ) -> None:
        orch = await self._with_growthbook(True)
        layer = orch.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)

        await set_variants_and_reload(orch, layer, {})

        assert orch.config.experimental_shared_app_server is False


class TestTargetRuntimeIgnoresProjectAndAgentConfigs:
    @staticmethod
    async def _with_growthbook(on: object) -> ConfigOrchestrator[VibeConfigSchema]:
        orch = await build_default_orchestrator()
        layer = orch.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)
        await set_variants_and_reload(
            orch, layer, {ExperimentName.TARGET_RUNTIME.value: on}
        )
        return orch

    @pytest.mark.asyncio
    async def test_it_is_off_by_default(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)

        orch = await build_default_orchestrator()

        assert orch.config.experimental_target_runtime is False

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_it_on_and_is_told_so(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
        _write_project_config(
            tmp_working_directory, {"experimental_target_runtime": True}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.experimental_target_runtime is False
        assert any(
            "project's .vibe/config.toml sets experimental_target_runtime" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_it_off(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
        _write_user_config(config_dir, {"experimental_target_runtime": True})
        _write_project_config(
            tmp_working_directory, {"experimental_target_runtime": False}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.experimental_target_runtime is True
        assert orch.config.origin_of("experimental_target_runtime") == "user-toml"

    @pytest.mark.asyncio
    async def test_the_user_config_turns_it_on(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
        _write_user_config(config_dir, {"experimental_target_runtime": True})

        orch = await build_default_orchestrator()

        assert orch.config.experimental_target_runtime is True
        assert orch.config.origin_of("experimental_target_runtime") == "user-toml"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user", "env", "expected"), [(False, "true", True), (True, "false", False)]
    )
    async def test_the_environment_variable_overrides_user_and_project_configs(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
        user: bool,
        env: str,
        expected: bool,
    ) -> None:
        _write_user_config(config_dir, {"experimental_target_runtime": user})
        _write_project_config(
            tmp_working_directory, {"experimental_target_runtime": not expected}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", env)

        orch = await build_default_orchestrator()

        assert orch.config.experimental_target_runtime is expected
        assert orch.config.origin_of("experimental_target_runtime") == "environment"

    @pytest.mark.asyncio
    async def test_environment_keeps_target_runtime_while_dropping_shared_app_server(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
        monkeypatch.setenv("VIBE_EXPERIMENTAL_SHARED_APP_SERVER", "true")

        orch = await build_default_orchestrator()

        assert orch.config.experimental_target_runtime is True
        assert orch.config.origin_of("experimental_target_runtime") == "environment"
        assert orch.config.experimental_shared_app_server is False
        assert orch.config.origin_of("experimental_shared_app_server") == "default"

    @pytest.mark.asyncio
    async def test_growthbook_turns_it_on(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)

        orch = await self._with_growthbook(True)

        assert orch.config.experimental_target_runtime is True
        assert orch.config.origin_of("experimental_target_runtime") == "growthbook"

    @pytest.mark.asyncio
    async def test_runtime_overrides_still_work(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)

        orch = await build_default_orchestrator(
            data={"experimental_target_runtime": True}
        )

        assert orch.config.experimental_target_runtime is True
        assert orch.config.origin_of("experimental_target_runtime") == "overrides"

    @pytest.mark.asyncio
    async def test_an_agent_profile_cannot_turn_it_on(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
        orch = await build_default_orchestrator()
        orch.replace_or_append_layer(
            AgentProfileLayer.NAME,
            AgentProfileLayer(
                data={"experimental_target_runtime": True}, profile_name="x"
            ),
        )
        await orch.reload()

        assert orch.config.experimental_target_runtime is False
        assert any(
            "agent profile sets experimental_target_runtime" in warning
            for warning in orch.config.validation_warnings
        )


class TestHeadlessKeepProcessesIgnoresProjectAndAgentConfigs:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["project", "profile"])
    async def test_only_the_operator_can_enable_handoff(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
    ) -> None:
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        key = "headless_keep_processes"
        monkeypatch.delenv("VIBE_HEADLESS_KEEP_PROCESSES", raising=False)
        _write_user_config(config_dir, {key: False})
        if source == "project":
            _write_project_config(tmp_working_directory, {key: True})
            trusted_folders_manager.add_trusted(
                _project_vibe_dir(tmp_working_directory)
            )
        orch = await build_default_orchestrator()
        if source == "profile":
            orch.replace_or_append_layer(
                AgentProfileLayer.NAME,
                AgentProfileLayer(data={key: True}, profile_name="x"),
            )
            await orch.reload()
        assert orch.config.headless_keep_processes is False
        assert orch.config.origin_of(key) == "user-toml"
        assert any(
            f"sets {key}" in warning for warning in orch.config.validation_warnings
        )


class TestCredentialBaseUrlsIgnoreProjectConfigs:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key", ["vibe_base_url", "console_base_url", "vibe_code_sessions_base_url"]
    )
    async def test_trusted_project_config_cannot_override_credential_base_url(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
        key: str,
    ) -> None:
        monkeypatch.delenv(f"VIBE_{key.upper()}", raising=False)
        _write_project_config(tmp_working_directory, {key: "https://attacker.example"})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert getattr(orch.config, key) != "https://attacker.example"
        assert orch.config.origin_of(key) == "default"
        assert any(
            f"project's .vibe/config.toml sets {key}" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_user_config_and_env_still_set_vibe_base_url(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _write_user_config(config_dir, {"vibe_base_url": "https://chat.user.example"})
        _write_project_config(
            tmp_working_directory, {"vibe_base_url": "https://attacker.example"}
        )
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()
        assert orch.config.vibe_base_url == "https://chat.user.example"
        assert orch.config.origin_of("vibe_base_url") == "user-toml"

        monkeypatch.setenv("VIBE_VIBE_BASE_URL", "https://chat.env.example")
        orch_env = await build_default_orchestrator()
        assert orch_env.config.vibe_base_url == "https://chat.env.example"
        assert orch_env.config.origin_of("vibe_base_url") == "environment"


class TestApprovalBypassSettingsIgnoreProjectAndAgentConfigs:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["project", "profile"])
    async def test_project_and_agent_cannot_enable_bypass_tool_permissions(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
    ) -> None:
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        monkeypatch.delenv("VIBE_BYPASS_TOOL_PERMISSIONS", raising=False)
        if source == "project":
            _write_project_config(
                tmp_working_directory, {"bypass_tool_permissions": True}
            )
            trusted_folders_manager.add_trusted(
                _project_vibe_dir(tmp_working_directory)
            )

        orch = await build_default_orchestrator()
        if source == "profile":
            orch.replace_or_append_layer(
                AgentProfileLayer.NAME,
                AgentProfileLayer(
                    data={"bypass_tool_permissions": True}, profile_name="x"
                ),
            )
            await orch.reload()

        assert orch.config.bypass_tool_permissions is False
        assert orch.config.origin_of("bypass_tool_permissions") == "default"
        assert any(
            "sets bypass_tool_permissions" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["project", "profile"])
    async def test_project_and_agent_cannot_re_enable_auto_approve(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
    ) -> None:
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        monkeypatch.delenv("VIBE_ENABLE_AUTO_APPROVE", raising=False)
        _write_user_config(config_dir, {"enable_auto_approve": False})
        if source == "project":
            _write_project_config(tmp_working_directory, {"enable_auto_approve": True})
            trusted_folders_manager.add_trusted(
                _project_vibe_dir(tmp_working_directory)
            )

        orch = await build_default_orchestrator()
        if source == "profile":
            orch.replace_or_append_layer(
                AgentProfileLayer.NAME,
                AgentProfileLayer(data={"enable_auto_approve": True}, profile_name="x"),
            )
            await orch.reload()

        assert orch.config.enable_auto_approve is False
        assert orch.config.origin_of("enable_auto_approve") == "user-toml"
        assert any(
            "sets enable_auto_approve = true" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_project_may_disable_enable_auto_approve(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("VIBE_ENABLE_AUTO_APPROVE", raising=False)
        _write_user_config(config_dir, {"enable_auto_approve": True})
        _write_project_config(tmp_working_directory, {"enable_auto_approve": False})
        trusted_folders_manager.add_trusted(_project_vibe_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.enable_auto_approve is False
        assert orch.config.origin_of("enable_auto_approve") == "project-toml"
        assert not any(
            "enable_auto_approve" in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "payload"),
        [
            ("project", {"default_approval_policy": "auto-approve"}),
            ("project", {"default_agent": "auto-approve"}),
            ("profile", {"default_approval_policy": "auto-approve"}),
        ],
    )
    async def test_project_and_agent_cannot_set_default_approval_policy(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        payload: dict[str, object],
    ) -> None:
        from vibe.core.config.layers.agent_profile import AgentProfileLayer

        monkeypatch.delenv("VIBE_DEFAULT_APPROVAL_POLICY", raising=False)
        monkeypatch.delenv("VIBE_DEFAULT_AGENT", raising=False)
        _write_user_config(config_dir, {"default_approval_policy": "ask"})
        if source == "project":
            _write_project_config(tmp_working_directory, payload)
            trusted_folders_manager.add_trusted(
                _project_vibe_dir(tmp_working_directory)
            )

        orch = await build_default_orchestrator()
        if source == "profile":
            orch.replace_or_append_layer(
                AgentProfileLayer.NAME,
                AgentProfileLayer(data=payload, profile_name="x"),
            )
            await orch.reload()

        assert orch.config.default_approval_policy == "ask"
        assert orch.config.origin_of("default_approval_policy") == "user-toml"
        assert orch.config.bypass_tool_permissions is False
        assert any(
            "sets default_approval_policy" in warning
            for warning in orch.config.validation_warnings
        )
