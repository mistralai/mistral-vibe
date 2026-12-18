from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest
import tomli_w

from tests.conftest import get_base_config
from tests.core.sandbox._lookup import access
from vibe.core.config import build_default_orchestrator
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.models import SandboxFilesystemAccess, SandboxNetworkAccess
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.sandbox import (
    SandboxContext,
    SandboxPolicy,
    resolve_sandbox_policy,
    sandbox_rule_layers,
)
from vibe.core.trusted_folders import trusted_folders_manager

READ = SandboxFilesystemAccess.READ
READ_WRITE = SandboxFilesystemAccess.READ_WRITE
BLOCKED = SandboxFilesystemAccess.BLOCKED
HOME = PurePosixPath("/home/me")
REPO = HOME / "repo"


def _write_user_config(config_dir: Path, sandbox: dict[str, object]) -> None:
    data = get_base_config()
    data["sandbox"] = sandbox
    with (config_dir / "config.toml").open("wb") as f:
        tomli_w.dump(data, f)


def _write_project_config(project: Path, sandbox: dict[str, object]) -> None:
    project_vibe_dir = project / ".vibe"
    project_vibe_dir.mkdir(parents=True, exist_ok=True)
    with (project_vibe_dir / "config.toml").open("wb") as f:
        tomli_w.dump({"sandbox": sandbox}, f)
    trusted_folders_manager.add_trusted(project_vibe_dir)


def _rules(rules: dict[str, str]) -> dict[str, object]:
    return {"filesystem": {"rules": rules}}


async def _orchestrator(admin_toml: str = "") -> ConfigOrchestrator[VibeConfigSchema]:
    orch = await build_default_orchestrator()
    admin = orch.get_layer(AdminConfigLayer.NAME)
    assert isinstance(admin, AdminConfigLayer)
    admin.load_managed_toml(admin_toml)
    await orch.reload()
    return orch


def _policy(orch: ConfigOrchestrator[VibeConfigSchema]) -> SandboxPolicy:
    context = SandboxContext(
        project_roots=(REPO,), home=HOME, tmpdir=None, vibe_home=HOME / ".vibe"
    )
    return resolve_sandbox_policy(
        orch.config.sandbox, context=context, layers=sandbox_rule_layers(orch)
    )


@pytest.mark.asyncio
async def test_rule_layers_are_each_layers_own_rules_lowest_first(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _write_user_config(config_dir, _rules({"~/a": "blocked"}))
    _write_project_config(tmp_working_directory, _rules({"~/b": "read"}))

    orch = await _orchestrator('[sandbox.filesystem.rules]\n"~/c" = "read-write"\n')

    assert sandbox_rule_layers(orch) == (
        {"~/a": BLOCKED},
        {"~/b": READ},
        {"~/c": READ_WRITE},
    )


@pytest.mark.asyncio
async def test_only_config_file_layers_set_sandbox_rules(config_dir: Path) -> None:
    _write_user_config(config_dir, _rules({"~/a": "blocked"}))
    orch = await build_default_orchestrator({"sandbox": _rules({"~/b": "read-write"})})
    orch.replace_or_append_layer(
        AgentProfileLayer.NAME,
        AgentProfileLayer(
            data={"sandbox": _rules({"~/c": "read-write"})}, profile_name="x"
        ),
    )
    await orch.reload()

    assert sandbox_rule_layers(orch) == ({"~/a": BLOCKED},)


@pytest.mark.asyncio
async def test_a_project_rule_overrides_a_user_rule_on_the_same_path(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _write_user_config(config_dir, _rules({"~/x": "blocked"}))
    _write_project_config(tmp_working_directory, _rules({"/home/me/x": "read-write"}))

    policy = _policy(await _orchestrator())

    assert access(policy, HOME / "x" / "a") is READ_WRITE


@pytest.mark.asyncio
async def test_a_user_rule_cannot_reopen_a_file_under_an_admin_blocked_folder(
    config_dir: Path,
) -> None:
    _write_user_config(config_dir, _rules({"~/.ssh/key": "read-write"}))

    policy = _policy(
        await _orchestrator('[sandbox.filesystem.rules]\n"~/.ssh" = "blocked"\n')
    )

    assert access(policy, HOME / ".ssh" / "key") is BLOCKED


@pytest.mark.asyncio
async def test_any_layer_can_unlock_the_project_git_dir(config_dir: Path) -> None:
    _write_user_config(config_dir, _rules({".git": "read-write"}))

    policy = _policy(await _orchestrator())

    assert access(policy, REPO / ".git" / "config") is READ_WRITE


@pytest.mark.asyncio
async def test_a_later_config_d_fragment_overrides_an_earlier_one_on_the_same_path(
    config_dir: Path,
) -> None:
    _write_user_config(config_dir, {})
    fragments = config_dir / "config.d"
    fragments.mkdir()
    for name, rule in (("10-block.toml", "blocked"), ("20-open.toml", "read-write")):
        with (fragments / name).open("wb") as f:
            tomli_w.dump({"sandbox": _rules({"~/x": rule})}, f)

    policy = _policy(await _orchestrator())

    assert access(policy, HOME / "x") is READ_WRITE


@pytest.mark.asyncio
async def test_every_layers_patterns_block(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _write_user_config(config_dir, _rules({"**/.env": "blocked"}))
    _write_project_config(tmp_working_directory, _rules({"**/.npmrc": "blocked"}))

    policy = _policy(
        await _orchestrator('[sandbox.filesystem.rules]\n"**/id_*" = "blocked"\n')
    )

    assert set(policy.filesystem.blocked_patterns) == {
        "**/.env",
        "**/.npmrc",
        "**/id_*",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin_toml", "allow", "deny"),
    [
        pytest.param(
            '[sandbox.network]\nallow = ["github.com"]\ndeny = ["evil.com"]\n',
            ("github.com",),
            ("evil.com",),
            id="admin-lists-replace-the-users",
        ),
        pytest.param(
            "[sandbox.network]\nallow = []\n", (), ("ads.net",), id="admin-allows-none"
        ),
    ],
)
async def test_the_highest_layer_that_sets_a_network_list_replaces_the_lower_ones(
    config_dir: Path, admin_toml: str, allow: tuple[str, ...], deny: tuple[str, ...]
) -> None:
    _write_user_config(
        config_dir, {"network": {"allow": ["pypi.org"], "deny": ["ads.net"]}}
    )

    policy = _policy(await _orchestrator(admin_toml))

    assert policy.network.allow == allow
    assert policy.network.deny == deny


@pytest.mark.asyncio
async def test_the_highest_layers_switches_and_defaults_apply(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _write_user_config(
        config_dir,
        {
            "filesystem": {"default": "blocked"},
            "network": {"default": "blocked", "allow_localhost": False},
        },
    )
    _write_project_config(tmp_working_directory, {"filesystem": {"default": "read"}})

    policy = _policy(
        await _orchestrator(
            '[sandbox.network]\ndefault = "allowed"\nallow_localhost = true\n'
        )
    )

    assert policy.filesystem.default is READ
    assert policy.network.default is SandboxNetworkAccess.ALLOWED
    assert policy.network.allow_localhost is True
