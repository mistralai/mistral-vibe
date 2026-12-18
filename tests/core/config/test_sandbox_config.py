from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError
import pytest
import tomli_w

from tests.conftest import get_base_config
from vibe.core.config import build_default_orchestrator
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.layers.growthbook import GrowthbookLayer, set_variants_and_reload
from vibe.core.config.models import (
    SandboxFilesystemAccess,
    SandboxFilesystemConfig,
    SandboxNetworkAccess,
)
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import (
    SANDBOX_KEYS,
    VibeConfigSchema,
    create_default_config,
    sandbox_feature_enabled,
)
from vibe.core.experiments.active import ExperimentName
from vibe.core.trusted_folders import trusted_folders_manager


def _write_user_config(config_dir: Path, sandbox: dict[str, object]) -> None:
    data = get_base_config()
    data["sandbox"] = sandbox
    with (config_dir / "config.toml").open("wb") as f:
        tomli_w.dump(data, f)


def _write_project_config(
    tmp_working_directory: Path, sandbox: dict[str, object]
) -> None:
    project_vibe_dir = tmp_working_directory / ".vibe"
    project_vibe_dir.mkdir(parents=True, exist_ok=True)
    with (project_vibe_dir / "config.toml").open("wb") as f:
        tomli_w.dump({"sandbox": sandbox}, f)
    trusted_folders_manager.add_trusted(project_vibe_dir)


async def _with_admin(
    orch: ConfigOrchestrator[VibeConfigSchema], toml: str
) -> VibeConfigSchema:
    admin = orch.get_layer(AdminConfigLayer.NAME)
    assert isinstance(admin, AdminConfigLayer)
    admin.load_managed_toml(toml)
    await orch.reload()
    return orch.config


class TestDefaults:
    @pytest.mark.asyncio
    async def test_the_sandbox_is_off_with_the_workspace_base(
        self, config_dir: Path
    ) -> None:
        sandbox = (await build_default_orchestrator()).config.sandbox

        assert sandbox.enabled is False
        assert sandbox.auto_allow is True
        assert sandbox.allow_unsandboxed is True
        assert sandbox.filesystem.default is SandboxFilesystemAccess.READ
        assert sandbox.filesystem.rules == {}
        assert sandbox.network.default is SandboxNetworkAccess.BLOCKED
        assert sandbox.network.allow == []
        assert sandbox.network.deny == []
        assert sandbox.network.allow_localhost is True

    @pytest.mark.asyncio
    async def test_reads_the_rfc_example_from_config_toml(
        self, config_dir: Path
    ) -> None:
        _write_user_config(
            config_dir,
            {
                "enabled": True,
                "filesystem": {
                    "default": "read",
                    "rules": {
                        ".": "read-write",
                        "~/.ssh": "blocked",
                        "**/.env": "blocked",
                    },
                },
                "network": {
                    "default": "blocked",
                    "allow": ["github.com", "*.pypi.org"],
                    "allow_localhost": False,
                },
            },
        )

        sandbox = (await build_default_orchestrator()).config.sandbox

        assert sandbox.enabled is True
        assert sandbox.filesystem.rules == {
            ".": SandboxFilesystemAccess.READ_WRITE,
            "~/.ssh": SandboxFilesystemAccess.BLOCKED,
            "**/.env": SandboxFilesystemAccess.BLOCKED,
        }
        assert sandbox.network.allow == ["github.com", "*.pypi.org"]
        assert sandbox.network.allow_localhost is False


class TestFilesystemRules:
    @pytest.mark.parametrize("pattern", ["**/.env", "secret?.txt", "keys/[ab].pem"])
    def test_a_wildcard_pattern_can_only_block(self, pattern: str) -> None:
        with pytest.raises(ValidationError, match="wildcard pattern can only be"):
            SandboxFilesystemConfig.model_validate({"rules": {pattern: "read"}})

    def test_a_wildcard_pattern_may_block(self) -> None:
        config = SandboxFilesystemConfig.model_validate({
            "rules": {"**/.env": "blocked"}
        })

        assert config.rules == {"**/.env": SandboxFilesystemAccess.BLOCKED}

    def test_a_plain_path_takes_any_access(self) -> None:
        config = SandboxFilesystemConfig.model_validate({
            "rules": {"~/.cargo": "read-write", "~/docs": "read", "~/.ssh": "blocked"}
        })

        assert config.rules["~/.cargo"] is SandboxFilesystemAccess.READ_WRITE

    def test_an_unknown_access_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            SandboxFilesystemConfig.model_validate({"rules": {"~/.cargo": "write"}})

    @pytest.mark.parametrize(
        "rule",
        ["../shared", "~/a/../b", "build/..", r"..\shared", r"C:\a\..\b", "**/../.env"],
    )
    def test_a_parent_segment_is_refused_in_any_rule(self, rule: str) -> None:
        with pytest.raises(ValidationError, match=r'"\.\." is not allowed'):
            SandboxFilesystemConfig.model_validate({"rules": {rule: "blocked"}})

    @pytest.mark.parametrize("rule", ["~/..cache", "a..b/c", ".../x"])
    def test_dots_inside_a_name_are_not_a_parent_segment(self, rule: str) -> None:
        config = SandboxFilesystemConfig.model_validate({"rules": {rule: "read"}})

        assert config.rules == {rule: SandboxFilesystemAccess.READ}

    def test_the_schema_refuses_a_wildcard_that_allows(self) -> None:
        with pytest.raises(ValidationError, match="wildcard pattern can only be"):
            VibeConfigSchema.model_validate({
                "sandbox": {"filesystem": {"rules": {"**/.env": "read-write"}}}
            })


class TestLayers:
    @pytest.mark.asyncio
    async def test_the_project_overrides_the_user(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(
            config_dir,
            {"auto_allow": True, "filesystem": {"rules": {"~/.cache": "read-write"}}},
        )
        _write_project_config(
            tmp_working_directory,
            {"auto_allow": False, "filesystem": {"rules": {"~/.cargo": "read-write"}}},
        )

        sandbox = (await build_default_orchestrator()).config.sandbox

        assert sandbox.auto_allow is False
        assert sandbox.filesystem.rules == {
            "~/.cache": SandboxFilesystemAccess.READ_WRITE,
            "~/.cargo": SandboxFilesystemAccess.READ_WRITE,
        }

    @pytest.mark.asyncio
    async def test_the_admin_switches_win_over_user_and_project(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"enabled": False, "allow_unsandboxed": True})
        _write_project_config(
            tmp_working_directory, {"enabled": False, "allow_unsandboxed": True}
        )

        config = await _with_admin(
            await build_default_orchestrator(),
            "[sandbox]\nenabled = true\nallow_unsandboxed = false\n",
        )

        assert config.sandbox.enabled is True
        assert config.sandbox.allow_unsandboxed is False
        assert config.origin_of("sandbox") == "admin"

    @pytest.mark.asyncio
    async def test_an_admin_blocked_rule_cannot_be_reopened_below(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(
            config_dir,
            {"filesystem": {"rules": {"~/.ssh": "read", "~/.cache": "read-write"}}},
        )
        _write_project_config(
            tmp_working_directory,
            {
                "filesystem": {
                    "default": "read-write",
                    "rules": {"~/.ssh": "read-write"},
                }
            },
        )

        config = await _with_admin(
            await build_default_orchestrator(),
            '[sandbox.filesystem]\ndefault = "read"\nrules = { "~/.ssh" = "blocked" }\n',
        )

        assert config.sandbox.filesystem.default is SandboxFilesystemAccess.READ
        assert config.sandbox.filesystem.rules == {
            "~/.ssh": SandboxFilesystemAccess.BLOCKED,
            "~/.cache": SandboxFilesystemAccess.READ_WRITE,
        }

    @pytest.mark.asyncio
    async def test_the_admin_network_lists_replace_the_lower_ones(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(
            config_dir,
            {
                "network": {
                    "default": "allowed",
                    "allow": ["example.com"],
                    "deny": ["ads.example"],
                }
            },
        )
        _write_project_config(
            tmp_working_directory, {"network": {"allow": ["*.pypi.org"]}}
        )

        config = await _with_admin(
            await build_default_orchestrator(),
            '[sandbox.network]\ndefault = "blocked"\nallow = ["github.com"]\n'
            'deny = ["evil.example"]\nallow_localhost = false\n',
        )

        network = config.sandbox.network
        assert network.default is SandboxNetworkAccess.BLOCKED
        assert network.allow == ["github.com"]
        assert network.deny == ["evil.example"]
        assert network.allow_localhost is False


class TestFeatureFlag:
    @pytest.mark.asyncio
    async def test_a_user_enabled_sandbox_has_no_effect_while_the_flag_is_off(
        self, config_dir: Path
    ) -> None:
        _write_user_config(config_dir, {"enabled": True})

        config = (await build_default_orchestrator()).config

        assert config.experimental_enable_sandbox is False
        assert sandbox_feature_enabled(config) is False

    @pytest.mark.asyncio
    async def test_the_flag_in_config_toml_turns_the_sandbox_on(
        self, config_dir: Path
    ) -> None:
        data = get_base_config()
        data["experimental_enable_sandbox"] = True
        data["sandbox"] = {"enabled": True}
        with (config_dir / "config.toml").open("wb") as f:
            tomli_w.dump(data, f)

        config = (await build_default_orchestrator()).config

        assert sandbox_feature_enabled(config) is True

    @pytest.mark.asyncio
    async def test_the_growthbook_rollout_turns_the_flag_on(
        self, config_dir: Path
    ) -> None:
        _write_user_config(config_dir, {"enabled": True})
        orchestrator = await build_default_orchestrator()
        layer = orchestrator.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)

        await set_variants_and_reload(
            orchestrator, layer, {ExperimentName.SANDBOX.value: True}
        )

        assert orchestrator.config.experimental_enable_sandbox is True
        assert sandbox_feature_enabled(orchestrator.config) is True

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_the_flag_on_and_is_told_so(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_project_config(tmp_working_directory, {"enabled": True})
        project_config = tmp_working_directory / ".vibe" / "config.toml"
        with project_config.open("wb") as f:
            tomli_w.dump(
                {"experimental_enable_sandbox": True, "sandbox": {"enabled": True}}, f
            )

        config = (await build_default_orchestrator()).config

        assert config.experimental_enable_sandbox is False
        assert sandbox_feature_enabled(config) is False
        assert any(
            "project's .vibe/config.toml sets experimental_enable_sandbox" in warning
            for warning in config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_an_agent_profile_cannot_turn_the_flag_on(
        self, config_dir: Path
    ) -> None:
        orchestrator = await build_default_orchestrator()
        orchestrator.replace_or_append_layer(
            AgentProfileLayer.NAME,
            AgentProfileLayer(
                data={
                    "experimental_enable_sandbox": True,
                    "sandbox": {"enabled": True},
                },
                profile_name="x",
            ),
        )
        await orchestrator.reload()

        assert orchestrator.config.experimental_enable_sandbox is False
        assert sandbox_feature_enabled(orchestrator.config) is False

    def test_the_flag_alone_does_not_turn_the_sandbox_on(self) -> None:
        config = VibeConfigSchema.model_validate({"experimental_enable_sandbox": True})

        assert sandbox_feature_enabled(config) is False

    def test_the_default_config_leaves_the_sandbox_out(self) -> None:
        assert SANDBOX_KEYS.isdisjoint(create_default_config())
