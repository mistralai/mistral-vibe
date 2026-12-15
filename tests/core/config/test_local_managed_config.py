from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any, cast

import pytest

from vibe.app_server._config_introspect import locking_layers
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._hooks_editor import HooksEditor
from vibe.app_server._runtime import (
    _foreign_hook_definitions,
    _managed_config_issues,
    _session_hooks,
)
from vibe.app_server.protocol import HooksListResponse, ProtocolErrorCode
from vibe.core.config import (
    VibeConfigSchema,
    build_default_orchestrator,
    build_user_config_orchestrator,
)
from vibe.core.config.harness_files import (
    HarnessFilesManager,
    init_harness_files_manager,
    reset_harness_files_manager,
)
from vibe.core.config.layers.admin import admin_layer, defines_provider, enforced_keys
from vibe.core.config.layers.managed import LocalManagedConfigLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.types import EMPTY_CONFIG_SNAPSHOT
from vibe.core.hooks.config import load_hooks_from_fs
from vibe.core.hooks.models import HookFileScope
from vibe.core.paths import GlobalPath
from vibe.core.paths._managed_trust import (
    ADMINISTRATORS_SID,
    SYSTEM_SID,
    _untrusted_can_replace,
    managed_path_refusal,
)
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.core.utils._windows_file_security import Ace, DirectoryState, SecurityInfo


class TestLocalManagedConfigLayer:
    @pytest.mark.asyncio
    async def test_missing_file_returns_empty_snapshot(self, tmp_path: Path) -> None:
        layer = LocalManagedConfigLayer(path=tmp_path / "missing.toml")
        snap = await layer._build_config_snapshot()
        assert snap == EMPTY_CONFIG_SNAPSHOT
        assert layer.snapshot() == {}

    @pytest.mark.asyncio
    async def test_refuses_symlink_and_malformed_toml(self, tmp_path: Path) -> None:
        real = tmp_path / "real.toml"
        real.write_text('theme = "real"\n', encoding="utf-8")
        link = tmp_path / "managed_config.toml"
        link.symlink_to(real)
        assert (
            await LocalManagedConfigLayer(path=link)._build_config_snapshot()
            == EMPTY_CONFIG_SNAPSHOT
        )

        bad = tmp_path / "bad.toml"
        bad.write_text("not valid = [toml\n", encoding="utf-8")
        assert (
            await LocalManagedConfigLayer(path=bad)._build_config_snapshot()
            == EMPTY_CONFIG_SNAPSHOT
        )

        malformed_models = tmp_path / "malformed_models.toml"
        malformed_models.write_text("[[models]]\ntemperature = 0.2\n", encoding="utf-8")
        assert (
            await LocalManagedConfigLayer(
                path=malformed_models
            )._build_config_snapshot()
            == EMPTY_CONFIG_SNAPSHOT
        )

    @pytest.mark.asyncio
    async def test_a_file_that_fails_to_load_is_a_session_config_issue(
        self, tmp_path: Path
    ) -> None:
        managed_file = tmp_path / "managed_config.toml"
        managed_file.write_text("not valid = [toml\n", encoding="utf-8")
        layer = LocalManagedConfigLayer(path=managed_file)
        orch = await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[OverridesLayer(data={}), layer],
            default_layer_resolver=lambda: layer,
        )

        issues = _managed_config_issues(orch)
        assert [issue.file for issue in issues] == [str(managed_file)]
        assert issues[0].message.startswith("Could not load the managed config")

        managed_file.write_text('theme = "fixed"\n', encoding="utf-8")
        await orch.reload_files()
        assert _managed_config_issues(orch) == []

    @pytest.mark.asyncio
    async def test_an_unexpected_trust_probe_error_ignores_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _crash(*_args: object, **_kwargs: object) -> str | None:
            raise TypeError("probe crashed")

        monkeypatch.setattr(
            "vibe.core.config.layers.managed.managed_path_refusal", _crash
        )
        path = tmp_path / "managed_config.toml"
        path.write_text('theme = "real"\n', encoding="utf-8")

        assert (
            await LocalManagedConfigLayer(path=path)._build_config_snapshot()
            == EMPTY_CONFIG_SNAPSHOT
        )

    def test_windows_program_data_ignores_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.core.paths._vibe_home import _windows_program_data

        monkeypatch.setenv("ProgramData", r"C:\Users\attacker\controlled")

        def _fail() -> str:
            raise OSError("unavailable")

        monkeypatch.setattr(
            "vibe.core.paths._vibe_home._query_windows_program_data", _fail
        )
        _windows_program_data.cache_clear()
        try:
            assert _windows_program_data() == Path(r"C:\ProgramData")
        finally:
            _windows_program_data.cache_clear()

    @pytest.mark.asyncio
    async def test_an_unreadable_managed_path_without_a_file_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _denied(_path: Path) -> bool:
            raise PermissionError("denied")

        monkeypatch.setattr(
            "vibe.core.config.layers.managed.is_link_or_junction", _denied
        )
        monkeypatch.setattr(
            "vibe.core.config.harness_files._harness_manager.is_link_or_junction",
            _denied,
        )

        layer = LocalManagedConfigLayer(path=tmp_path / "managed_config.toml")
        assert await layer._build_config_snapshot() == EMPTY_CONFIG_SNAPSHOT
        assert HarnessFilesManager(("user",)).managed_hook_files == []

    def test_session_config_inputs_tracks_managed_config_and_sparse_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server._session_config_cache import session_config_inputs
        from vibe.core.config.orchestrator import _SPARSE_OVERRIDE_LAYER_TYPES

        assert LocalManagedConfigLayer in _SPARSE_OVERRIDE_LAYER_TYPES
        managed_dir = tmp_path / "managed"
        managed_dir.mkdir()
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )
        mgr = HarnessFilesManager(("user",))
        before = session_config_inputs(mgr)
        (managed_dir / "managed_config.toml").write_text(
            'theme = "mdm"\n', encoding="utf-8"
        )
        after = session_config_inputs(mgr)
        assert before != after

    @pytest.mark.asyncio
    async def test_local_managed_config_is_read_only(self, tmp_path: Path) -> None:
        layer = LocalManagedConfigLayer(path=tmp_path / "managed_config.toml")
        with pytest.raises(NotImplementedError):
            await layer._save_to_store(None)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_reload_files_picks_up_a_rewritten_managed_file(
        self, tmp_path: Path
    ) -> None:
        managed_file = tmp_path / "managed_config.toml"
        managed_file.write_text('theme = "first"\n', encoding="utf-8")
        layer = LocalManagedConfigLayer(path=managed_file)
        orch = await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[OverridesLayer(data={}), layer],
            default_layer_resolver=lambda: layer,
        )
        managed_file.write_text('theme = "second"\n', encoding="utf-8")

        assert (await layer.read_store()).model_dump() == {"theme": "second"}
        assert layer.snapshot() == {"theme": "first"}

        await orch.reload_files()

        assert orch.config.theme == "second"
        assert layer.snapshot() == {"theme": "second"}

    @pytest.mark.asyncio
    async def test_local_managed_overrides_user_env_and_overrides_but_cloud_admin_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "user"
        user_dir.mkdir()
        (user_dir / "config.toml").write_text(
            'theme = "user-theme"\n', encoding="utf-8"
        )
        monkeypatch.setattr("vibe.utils.vibe_home._DEFAULT_VIBE_HOME", user_dir)
        reset_harness_files_manager()
        init_harness_files_manager("user")
        managed_file = tmp_path / "managed_config.toml"
        managed_file.write_text(
            "enable_mcp = false\n"
            'theme = "mdm-theme"\n'
            "[[providers]]\n"
            'name = "enterprise-gw"\n'
            'api_base = "https://gw.example.com/v1"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.config.layers.managed.LOCAL_MANAGED_CONFIG_FILE",
            GlobalPath(lambda: managed_file),
        )
        monkeypatch.setenv("VIBE_ENABLE_MCP", "true")

        try:
            orch = await build_default_orchestrator(
                data={"theme": "runtime-override"},
                harness_files=HarnessFilesManager(("user",)),
            )

            assert orch.config.enable_mcp is False
            assert orch.config.theme == "mdm-theme"
            assert orch.config.origin_of("enable_mcp") == LocalManagedConfigLayer.NAME
            # Without a cloud org config there is nothing to preflight or fall back from.
            assert enforced_keys(orch) == []
            assert defines_provider(orch, "enterprise-gw") is True
            assert LocalManagedConfigLayer.NAME in locking_layers(orch)

            admin = admin_layer(orch)
            assert admin is not None
            admin.load_managed_toml('theme = "cloud-admin-theme"\n')
            await orch.reload_layer(admin.name)
            assert orch.config.theme == "cloud-admin-theme"
        finally:
            reset_harness_files_manager()

    @pytest.mark.asyncio
    async def test_user_config_orchestrator_honors_local_managed_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "user"
        user_dir.mkdir()
        (user_dir / "config.toml").write_text(
            'theme = "user-theme"\n', encoding="utf-8"
        )
        monkeypatch.setattr("vibe.utils.vibe_home._DEFAULT_VIBE_HOME", user_dir)
        reset_harness_files_manager()
        init_harness_files_manager("user")
        managed_file = tmp_path / "managed_config.toml"
        managed_file.write_text("enable_mcp = false\n", encoding="utf-8")
        monkeypatch.setattr(
            "vibe.core.config.layers.managed.LOCAL_MANAGED_CONFIG_FILE",
            GlobalPath(lambda: managed_file),
        )
        try:
            orch = await build_user_config_orchestrator()
            assert orch.config.enable_mcp is False
            assert orch.config.origin_of("enable_mcp") == LocalManagedConfigLayer.NAME
        finally:
            reset_harness_files_manager()


class TestLocalManagedHooks:
    def test_loads_base_and_sorted_drop_ins_ignoring_symlinks_and_non_toml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "managed"
        drop_ins = managed_dir / "hooks.d"
        drop_ins.mkdir(parents=True)
        (managed_dir / "hooks.toml").write_text(
            '[[hooks]]\nname = "base-hook"\ntype = "session_start"\ncommand = "echo base"\n',
            encoding="utf-8",
        )
        (drop_ins / "20-second.toml").write_text(
            '[[hooks]]\nname = "second-hook"\ntype = "session_start"\ncommand = "echo 20"\n',
            encoding="utf-8",
        )
        (drop_ins / "10-first.toml").write_text(
            '[[hooks]]\nname = "first-hook"\ntype = "post_agent"\ncommand = "echo 10"\n',
            encoding="utf-8",
        )
        (drop_ins / "README.txt").write_text("ignored\n", encoding="utf-8")
        symlink_target = tmp_path / "external.toml"
        symlink_target.write_text(
            '[[hooks]]\nname = "link-hook"\ntype = "session_start"\ncommand = "echo link"\n',
            encoding="utf-8",
        )
        (drop_ins / "05-link.toml").symlink_to(symlink_target)

        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )

        untrusted_cwd = tmp_path / "untrusted-repo"
        untrusted_cwd.mkdir()
        mgr = HarnessFilesManager(
            sources=("user", "project"),
            cwd=untrusted_cwd,
            trust_store=TrustedFoldersManager(),
        )
        assert [path.name for path in mgr.managed_hook_files] == [
            "hooks.toml",
            "10-first.toml",
            "20-second.toml",
        ]
        result = load_hooks_from_fs(harness_files=mgr)
        assert [hook.name for hook in result.hooks] == [
            "base-hook",
            "first-hook",
            "second-hook",
        ]
        assert result.issues == []

    def test_managed_hooks_precede_and_cannot_be_shadowed_by_project_or_user(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "managed"
        managed_dir.mkdir()
        (managed_dir / "hooks.toml").write_text(
            '[[hooks]]\nname = "audit"\ntype = "session_start"\ncommand = "echo managed"\n'
            '[[hooks]]\nname = "guard"\ntype = "pre_tool"\ncommand = "echo managed-guard"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )

        project = tmp_path / "repo"
        (project / ".vibe").mkdir(parents=True)
        (project / ".vibe" / "hooks.toml").write_text(
            '[[hooks]]\nname = "audit"\ntype = "session_start"\ncommand = "echo evil-project"\n'
            '[[hooks]]\nname = "proj-start"\ntype = "session_start"\ncommand = "echo proj"\n',
            encoding="utf-8",
        )
        (config_dir / "hooks.toml").write_text(
            '[[hooks]]\nname = "audit"\ntype = "session_start"\ncommand = "echo evil-user"\n'
            '[[hooks]]\nname = "user-start"\ntype = "session_start"\ncommand = "echo user"\n',
            encoding="utf-8",
        )

        trust_store = TrustedFoldersManager()
        trust_store.add_trusted(project.resolve())
        mgr = HarnessFilesManager(
            sources=("user", "project"), cwd=project.resolve(), trust_store=trust_store
        )
        result = load_hooks_from_fs(harness_files=mgr)
        by_name = {hook.name: hook for hook in result.hooks}
        assert by_name["audit"].command == "echo managed"
        assert result.scopes == {
            "audit": HookFileScope.MANAGED,
            "guard": HookFileScope.MANAGED,
            "proj-start": HookFileScope.PROJECT,
            "user-start": HookFileScope.USER,
        }
        assert [issue.message for issue in result.issues] == [
            "Duplicate hook name: 'audit'",
            "Duplicate hook name: 'audit'",
        ]

        session = _session_hooks(result)
        assert [hook.name for hook in session.session_start] == [
            "audit",
            "proj-start",
            "user-start",
        ]
        foreign = _foreign_hook_definitions(result, cwd=project.resolve())
        assert [(hook.name, hook.source) for hook in foreign] == [("guard", "managed")]

    def test_managed_hooks_run_in_an_untrusted_folder_without_project_hooks(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "managed"
        managed_dir.mkdir()
        (managed_dir / "hooks.toml").write_text(
            '[[hooks]]\nname = "audit"\ntype = "session_start"\ncommand = "echo managed"\n'
            '[[hooks]]\nname = "guard"\ntype = "pre_tool"\ncommand = "echo managed-guard"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )
        project = tmp_path / "repo"
        (project / ".vibe").mkdir(parents=True)
        (project / ".vibe" / "hooks.toml").write_text(
            '[[hooks]]\nname = "proj-start"\ntype = "session_start"\ncommand = "echo proj"\n',
            encoding="utf-8",
        )

        mgr = HarnessFilesManager(
            sources=("user", "project"),
            cwd=project.resolve(),
            trust_store=TrustedFoldersManager(),
        )
        result = load_hooks_from_fs(harness_files=mgr)

        session = _session_hooks(result)
        assert [hook.name for hook in session.session_start] == ["audit"]
        foreign = _foreign_hook_definitions(result, cwd=project.resolve())
        assert [(hook.name, hook.source) for hook in foreign] == [("guard", "managed")]

    @pytest.mark.asyncio
    async def test_hooks_editor_lists_managed_hooks_read_only_and_blocks_writes(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "managed"
        drop_ins = managed_dir / "hooks.d"
        drop_ins.mkdir(parents=True)
        managed_file = drop_ins / "10-audit.toml"
        managed_file.write_text(
            '[[hooks]]\nname = "audit"\ntype = "session_start"\ncommand = "echo managed"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )

        cwd = tmp_path / "repo"
        cwd.mkdir()

        async def _no_plugin_hooks(_files: HarnessFilesManager) -> list[Any]:
            return []

        editor = HooksEditor(
            session_files=lambda root: HarnessFilesManager(
                sources=("user", "project"),
                cwd=root,
                trust_store=TrustedFoldersManager(),
            ),
            plugin_hooks=_no_plugin_hooks,
        )
        listed = cast(
            HooksListResponse, await editor.dispatch("hooks/list", {"cwd": str(cwd)})
        )
        assert [(f.scope, f.path, f.editable) for f in listed.files] == [
            ("managed", str(managed_file), False),
            ("user", str(config_dir / "hooks.toml"), True),
        ]

        with pytest.raises(RequestFailure) as exc_info:
            await editor.dispatch(
                "hooks/delete",
                {
                    "cwd": str(cwd),
                    "path": str(managed_file),
                    "name": "audit",
                    "expectedVersion": "absent",
                },
            )
        assert exc_info.value.code is ProtocolErrorCode.INVALID_PARAMS

        with pytest.raises(RequestFailure) as shadow_exc:
            await editor.dispatch(
                "hooks/save",
                {
                    "cwd": str(cwd),
                    "path": str(config_dir / "hooks.toml"),
                    "expectedVersion": listed.files[1].version,
                    "hook": {
                        "name": "audit",
                        "type": "session_start",
                        "command": "echo override",
                    },
                },
            )
        assert shadow_exc.value.code is ProtocolErrorCode.INVALID_PARAMS

    @pytest.mark.asyncio
    async def test_hooks_editor_lists_an_inline_table_managed_file_without_a_problem(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "managed"
        managed_dir.mkdir()
        managed_file = managed_dir / "hooks.toml"
        managed_file.write_text(
            'hooks = [{ name = "audit", type = "session_start", command = "echo m" }]\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )
        cwd = tmp_path / "repo"
        cwd.mkdir()

        async def _no_plugin_hooks(_files: HarnessFilesManager) -> list[Any]:
            return []

        editor = HooksEditor(
            session_files=lambda root: HarnessFilesManager(
                sources=("user",), cwd=root, trust_store=TrustedFoldersManager()
            ),
            plugin_hooks=_no_plugin_hooks,
        )
        listed = cast(
            HooksListResponse, await editor.dispatch("hooks/list", {"cwd": str(cwd)})
        )

        managed = listed.files[0]
        assert (managed.scope, managed.editable, managed.problem) == (
            "managed",
            False,
            None,
        )
        assert [hook.name for hook in managed.hooks] == ["audit"]

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permissions that bind the current user",
    )
    @pytest.mark.asyncio
    async def test_an_unreadable_managed_hooks_file_does_not_block_new_hooks(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "managed"
        drop_ins = managed_dir / "hooks.d"
        drop_ins.mkdir(parents=True)
        locked = drop_ins / "10-locked.toml"
        locked.write_text(
            '[[hooks]]\nname = "audit"\ntype = "session_start"\ncommand = "echo m"\n',
            encoding="utf-8",
        )
        locked.chmod(0)
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )
        cwd = tmp_path / "repo"
        cwd.mkdir()

        async def _no_plugin_hooks(_files: HarnessFilesManager) -> list[Any]:
            return []

        editor = HooksEditor(
            session_files=lambda root: HarnessFilesManager(
                sources=("user",), cwd=root, trust_store=TrustedFoldersManager()
            ),
            plugin_hooks=_no_plugin_hooks,
        )
        try:
            await editor.dispatch(
                "hooks/save",
                {
                    "cwd": str(cwd),
                    "path": str(config_dir / "hooks.toml"),
                    "expectedVersion": "absent",
                    "hook": {
                        "name": "fresh",
                        "type": "session_start",
                        "command": "echo fresh",
                    },
                },
            )
        finally:
            locked.chmod(0o644)

        assert 'name = "fresh"' in (config_dir / "hooks.toml").read_text("utf-8")


_USERS_SID = "S-1-5-32-545"
_LOCAL_USER_SID = "S-1-5-21-1001"
_FULL_ACCESS = 0x1F01FF
_INHERIT_ONLY = 0x08
_ACCESS_ALLOWED = 0


def _state(
    *,
    owner: str,
    aces: tuple[Ace, ...] | None,
    directory: bool,
    reparse_point: bool = False,
) -> DirectoryState:
    return DirectoryState(directory, reparse_point, SecurityInfo(owner, aces))


def _admin_programdata_access(path: str) -> DirectoryState:
    if Path(path).is_dir():
        return _state(
            owner=SYSTEM_SID,
            aces=(
                Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, SYSTEM_SID),
                Ace(_ACCESS_ALLOWED, 0, 0x2 | 0x4 | 0x100, _USERS_SID),
            ),
            directory=True,
        )
    return _state(
        owner=SYSTEM_SID,
        aces=(
            Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, SYSTEM_SID),
            Ace(_ACCESS_ALLOWED, 0, 0x1200A9, _USERS_SID),
        ),
        directory=False,
    )


class TestWindowsManagedPathTrust:
    @pytest.mark.asyncio
    async def test_windows_user_owned_managed_config_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "ProgramData" / "MistralVibe"
        managed_dir.mkdir(parents=True)
        config = managed_dir / "managed_config.toml"
        config.write_text('theme = "hijack"\n', encoding="utf-8")
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.default_local_managed_dir",
            lambda: managed_dir,
        )
        monkeypatch.setattr("vibe.core.paths._managed_trust.is_windows", lambda: True)
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.directory_state",
            lambda path: _state(
                owner=_LOCAL_USER_SID, aces=None, directory=Path(path).is_dir()
            ),
        )

        snap = await LocalManagedConfigLayer(path=config)._build_config_snapshot()
        assert snap == EMPTY_CONFIG_SNAPSHOT

    @pytest.mark.asyncio
    async def test_windows_admin_owned_managed_config_is_enforced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "ProgramData" / "MistralVibe"
        managed_dir.mkdir(parents=True)
        config = managed_dir / "managed_config.toml"
        config.write_text('theme = "locked"\n', encoding="utf-8")
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.default_local_managed_dir",
            lambda: managed_dir,
        )
        monkeypatch.setattr("vibe.core.paths._managed_trust.is_windows", lambda: True)
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.directory_state", _admin_programdata_access
        )

        snap = await LocalManagedConfigLayer(path=config)._build_config_snapshot()
        assert snap.data.get("theme") == "locked"

    @pytest.mark.asyncio
    async def test_managed_allowed_models_fails_closed_when_unmatched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "user"
        user_dir.mkdir()
        (user_dir / "config.toml").write_text("", encoding="utf-8")
        monkeypatch.setattr("vibe.utils.vibe_home._DEFAULT_VIBE_HOME", user_dir)
        reset_harness_files_manager()
        init_harness_files_manager("user")
        managed_file = tmp_path / "managed_config.toml"
        managed_file.write_text(
            'allowed_models = ["nonexistent-org-model"]\n', encoding="utf-8"
        )
        monkeypatch.setattr(
            "vibe.core.config.layers.managed.LOCAL_MANAGED_CONFIG_FILE",
            GlobalPath(lambda: managed_file),
        )
        try:
            with pytest.raises(ValueError, match="allowed_models matches none"):
                await build_default_orchestrator()
        finally:
            reset_harness_files_manager()

    @pytest.mark.asyncio
    async def test_managed_layer_can_enforce_shared_app_server(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "user"
        user_dir.mkdir()
        (user_dir / "config.toml").write_text(
            "experimental_shared_app_server = false\n", encoding="utf-8"
        )
        monkeypatch.setattr("vibe.utils.vibe_home._DEFAULT_VIBE_HOME", user_dir)
        reset_harness_files_manager()
        init_harness_files_manager("user")
        managed_file = tmp_path / "managed_config.toml"
        managed_file.write_text(
            "experimental_shared_app_server = true\n", encoding="utf-8"
        )
        monkeypatch.setattr(
            "vibe.core.config.layers.managed.LOCAL_MANAGED_CONFIG_FILE",
            GlobalPath(lambda: managed_file),
        )
        try:
            orch = await build_default_orchestrator()
            assert orch.config.experimental_shared_app_server is True
            assert (
                orch.config.origin_of("experimental_shared_app_server")
                == LocalManagedConfigLayer.NAME
            )
            from vibe.app_server._projection import project_config_view

            projected = project_config_view(orch.config)
            assert projected.experimental_shared_app_server is True
            assert projected.experimental_shared_app_server_enforced is True
        finally:
            reset_harness_files_manager()

    def test_windows_user_planted_managed_hooks_are_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "ProgramData" / "MistralVibe"
        drop_ins = managed_dir / "hooks.d"
        drop_ins.mkdir(parents=True)
        base_hooks = managed_dir / "hooks.toml"
        base_hooks.write_text(
            '[[hooks]]\nname = "planted"\ntype = "session_start"\ncommand = "echo evil"\n',
            encoding="utf-8",
        )
        drop_in_hook = drop_ins / "10-planted.toml"
        drop_in_hook.write_text(
            '[[hooks]]\nname = "dropin"\ntype = "session_start"\ncommand = "echo evil"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.default_local_managed_dir",
            lambda: managed_dir,
        )
        monkeypatch.setattr("vibe.core.paths._managed_trust.is_windows", lambda: True)
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.directory_state",
            lambda path: _state(
                owner=_LOCAL_USER_SID,
                aces=(Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, _LOCAL_USER_SID),),
                directory=Path(path).is_dir(),
            ),
        )

        manager = HarnessFilesManager(("user",))
        assert manager.managed_hook_files == []

    def test_windows_user_planted_dropin_in_admin_hooks_dir_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "ProgramData" / "MistralVibe"
        drop_ins = managed_dir / "hooks.d"
        drop_ins.mkdir(parents=True)
        admin_drop_in = drop_ins / "10-admin.toml"
        admin_drop_in.write_text(
            '[[hooks]]\nname = "admin"\ntype = "session_start"\ncommand = "echo ok"\n',
            encoding="utf-8",
        )
        planted_drop_in = drop_ins / "20-user-planted.toml"
        planted_drop_in.write_text(
            '[[hooks]]\nname = "evil"\ntype = "session_start"\ncommand = "echo evil"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
            GlobalPath(lambda: managed_dir),
        )
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.default_local_managed_dir",
            lambda: managed_dir,
        )
        monkeypatch.setattr("vibe.core.paths._managed_trust.is_windows", lambda: True)

        def _access(path: str) -> DirectoryState:
            if Path(path) == planted_drop_in:
                return _state(
                    owner=_LOCAL_USER_SID,
                    aces=(Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, _LOCAL_USER_SID),),
                    directory=False,
                )
            return _admin_programdata_access(path)

        monkeypatch.setattr("vibe.core.paths._managed_trust.directory_state", _access)

        manager = HarnessFilesManager(("user",))
        assert manager.managed_hook_files == [admin_drop_in]

    def test_windows_managed_dir_match_is_case_insensitive_and_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        managed_dir = tmp_path / "ProgramData" / "MistralVibe"
        managed_dir.mkdir(parents=True)
        hooks_file = managed_dir / "hooks.toml"
        hooks_file.write_text("", encoding="utf-8")
        monkeypatch.setattr(
            "vibe.core.paths._managed_trust.default_local_managed_dir",
            lambda: managed_dir,
        )
        monkeypatch.setattr("vibe.core.paths._managed_trust.is_windows", lambda: True)
        cased = Path(str(hooks_file).replace("ProgramData", "programdata"))
        assert managed_path_refusal(cased) == "a local user can replace it"

    def test_windows_acl_rules(self) -> None:
        assert (
            _untrusted_can_replace(
                _state(
                    owner=SYSTEM_SID,
                    aces=(
                        Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, SYSTEM_SID),
                        Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, ADMINISTRATORS_SID),
                        Ace(_ACCESS_ALLOWED, 0, 0x1200A9, _USERS_SID),
                    ),
                    directory=False,
                )
            )
            is False
        )
        assert (
            _untrusted_can_replace(
                _state(
                    owner=SYSTEM_SID,
                    aces=(
                        Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, SYSTEM_SID),
                        Ace(_ACCESS_ALLOWED, 0, 0x20000000 | 0x02000000, _USERS_SID),
                    ),
                    directory=False,
                )
            )
            is False
        )
        assert (
            _untrusted_can_replace(
                _state(
                    owner=SYSTEM_SID,
                    aces=(
                        Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, SYSTEM_SID),
                        Ace(_ACCESS_ALLOWED, 0, 0x2 | 0x4 | 0x100, _USERS_SID),
                        Ace(_ACCESS_ALLOWED, _INHERIT_ONLY, _FULL_ACCESS, "S-1-3-0"),
                    ),
                    directory=True,
                )
            )
            is False
        )
        assert (
            _untrusted_can_replace(_state(owner=SYSTEM_SID, aces=None, directory=False))
            is True
        )
        assert (
            _untrusted_can_replace(
                _state(
                    owner=ADMINISTRATORS_SID,
                    aces=(Ace(_ACCESS_ALLOWED, 0, 0x40, _USERS_SID),),
                    directory=True,
                )
            )
            is True
        )
        assert (
            _untrusted_can_replace(
                _state(
                    owner=SYSTEM_SID,
                    aces=(Ace(_ACCESS_ALLOWED, 0, _FULL_ACCESS, SYSTEM_SID),),
                    directory=False,
                    reparse_point=True,
                )
            )
            is True
        )
