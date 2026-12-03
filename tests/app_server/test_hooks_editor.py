from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._hooks_editor import HooksEditor
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import HooksListResponse, ProtocolErrorCode
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.hooks.config import load_hooks_from_fs
from vibe.core.trusted_folders import TrustedFoldersManager

LINT = '[[hooks]]\nname = "lint"\ntype = "post_agent"\ncommand = "make lint"\n'


def _handler(
    process_services: ProcessServices, trust_store: TrustedFoldersManager
) -> HostRequestHandler:
    return HostRequestHandler(
        HarnessFilesManager(sources=("user", "project"), trust_store=trust_store),
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
        builtin_plugin_roots=[],
    )


async def _call(
    handler: HostRequestHandler, method: str, params: dict[str, Any]
) -> HooksListResponse:
    result = await handler.dispatch(method, params)
    return cast(HooksListResponse, result.response)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".vibe").mkdir(parents=True)
    return root.resolve()


@pytest.mark.asyncio
async def test_lists_project_then_user_files_with_their_paths(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    (project / ".vibe" / "hooks.toml").write_text(LINT)
    trust_store = TrustedFoldersManager()
    trust_store.add_trusted(project)
    handler = _handler(process_services, trust_store)

    listed = await _call(handler, "hooks/list", {"cwd": str(project)})

    assert [(f.scope, f.path, f.exists, f.editable) for f in listed.files] == [
        ("project", str(project / ".vibe" / "hooks.toml"), True, True),
        ("user", str(config_dir / "hooks.toml"), False, True),
    ]
    assert [h.model_dump(exclude_none=True) for h in listed.files[0].hooks] == [
        {"name": "lint", "type": "post_agent", "command": "make lint", "strict": False}
    ]
    assert listed.untrusted_project_file is None


@pytest.mark.asyncio
async def test_an_untrusted_project_file_is_named_but_not_listed(
    project: Path, process_services: ProcessServices
) -> None:
    (project / ".vibe" / "hooks.toml").write_text(LINT)
    handler = _handler(process_services, TrustedFoldersManager())

    listed = await _call(handler, "hooks/list", {"cwd": str(project)})

    assert [f.scope for f in listed.files] == ["user"]
    assert listed.untrusted_project_file == str(project / ".vibe" / "hooks.toml")


@pytest.mark.asyncio
async def test_creates_edits_and_deletes_a_user_hook(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    handler = _handler(process_services, TrustedFoldersManager())
    user_file = str(config_dir / "hooks.toml")
    cwd = str(project)

    listed = await _call(handler, "hooks/list", {"cwd": cwd})
    created = await _call(
        handler,
        "hooks/save",
        {
            "cwd": cwd,
            "path": user_file,
            "expectedVersion": listed.files[0].version,
            "hook": {
                "name": "notify",
                "type": "notification",
                "command": "say done",
                "match": "",
                "description": "  ",
            },
        },
    )
    edited = await _call(
        handler,
        "hooks/save",
        {
            "cwd": cwd,
            "path": user_file,
            "expectedVersion": created.files[0].version,
            "originalName": "notify",
            "hook": {
                "name": "notify",
                "type": "notification",
                "command": "say done",
                "match": "turn_completed",
                "timeout": 5,
            },
        },
    )

    assert (config_dir / "hooks.toml").read_text() == (
        '[[hooks]]\nname = "notify"\ntype = "notification"\ncommand = "say done"\n'
        'match = "turn_completed"\ntimeout = 5\n'
    )
    assert [h.name for h in load_hooks_from_fs().hooks] == ["notify"]
    deleted = await _call(
        handler,
        "hooks/delete",
        {
            "cwd": cwd,
            "path": user_file,
            "expectedVersion": edited.files[0].version,
            "name": "notify",
        },
    )
    assert deleted.files[0].hooks == []


@pytest.mark.asyncio
async def test_refuses_a_file_no_session_reads(
    tmp_path: Path, project: Path, process_services: ProcessServices
) -> None:
    handler = _handler(process_services, TrustedFoldersManager())
    target = tmp_path / "elsewhere.toml"

    with pytest.raises(RequestFailure) as raised:
        await handler.dispatch(
            "hooks/save",
            {
                "cwd": str(project),
                "path": str(target),
                "expectedVersion": "absent",
                "hook": {"name": "a", "type": "post_agent", "command": "x"},
            },
        )

    assert raised.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert not target.exists()


@pytest.mark.asyncio
async def test_refuses_a_name_another_file_declares(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    (project / ".vibe" / "hooks.toml").write_text(LINT)
    trust_store = TrustedFoldersManager()
    trust_store.add_trusted(project)
    handler = _handler(process_services, trust_store)

    with pytest.raises(RequestFailure, match="already declares a hook named 'lint'"):
        await handler.dispatch(
            "hooks/save",
            {
                "cwd": str(project),
                "path": str(config_dir / "hooks.toml"),
                "expectedVersion": "absent",
                "hook": {"name": "lint", "type": "post_agent", "command": "x"},
            },
        )


@pytest.mark.asyncio
async def test_a_stale_version_is_a_conflict(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    (config_dir / "hooks.toml").write_text(LINT)
    handler = _handler(process_services, TrustedFoldersManager())

    with pytest.raises(RequestFailure) as raised:
        await handler.dispatch(
            "hooks/delete",
            {
                "cwd": str(project),
                "path": str(config_dir / "hooks.toml"),
                "expectedVersion": "absent",
                "name": "lint",
            },
        )

    assert raised.value.code is ProtocolErrorCode.CONFLICT
    assert (config_dir / "hooks.toml").read_text() == LINT


@pytest.mark.asyncio
async def test_lists_plugin_hooks_read_only(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    plugin = config_dir / "plugins" / "guard"
    (plugin / "ai.mistral.vibe").mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        '{"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
        ' "name": "guard", "version": "1.0.0", "description": "Guards.",'
        ' "extensions": {"ai.mistral.vibe": {"schemaVersion": 1}}}'
    )
    (plugin / "ai.mistral.vibe" / "hooks.toml").write_text(
        '[[hooks]]\nname = "deny"\ntype = "pre_tool"\ncommand = "./deny.sh"\n'
    )
    handler = _handler(process_services, TrustedFoldersManager())

    listed = await _call(handler, "hooks/list", {"cwd": str(project)})

    plugins = [f for f in listed.files if f.scope == "user_plugin"]
    assert [(f.plugin, f.editable, [h.name for h in f.hooks]) for f in plugins] == [
        ("guard", False, ["guard:deny"])
    ]
    # No timeout in the plugin's file: the default is not shown as written.
    assert plugins[0].hooks[0].timeout is None


def test_the_wire_hook_types_are_the_loaders() -> None:
    from typing import get_args

    from vibe.app_server.protocol import HookEventType
    from vibe.core.hooks.models import HookType

    assert set(get_args(HookEventType.__value__)) == {t.value for t in HookType}


@pytest.mark.asyncio
async def test_a_whole_timeout_is_written_without_a_decimal(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    handler = _handler(process_services, TrustedFoldersManager())

    await handler.dispatch(
        "hooks/save",
        {
            "cwd": str(project),
            "path": str(config_dir / "hooks.toml"),
            "expectedVersion": "absent",
            "hook": {
                "name": "a",
                "type": "post_agent",
                "command": "x",
                "timeout": 30.0,
            },
        },
    )

    assert "timeout = 30\n" in (config_dir / "hooks.toml").read_text()


@pytest.mark.asyncio
async def test_lists_why_an_entry_does_not_load(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    (config_dir / "hooks.toml").write_text(
        '[[hooks]]\nname = "a"\ntype = "bogus"\ncommand = "x"\n'
    )
    handler = _handler(process_services, TrustedFoldersManager())

    listed = await _call(handler, "hooks/list", {"cwd": str(project)})

    user = listed.files[-1]
    assert user.editable and user.hooks == []
    assert user.problem is not None and user.problem.startswith("a does not load")


@pytest.mark.asyncio
async def test_a_stored_change_is_answered_when_plugins_fail_to_list(
    project: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    async def broken_plugins(_: HarnessFilesManager) -> tuple[()]:
        raise RuntimeError("plugin resolve failed")

    editor = HooksEditor(
        lambda _: HarnessFilesManager(
            sources=("user", "project"), trust_store=TrustedFoldersManager()
        ),
        broken_plugins,
    )

    saved = await editor.dispatch(
        "hooks/save",
        {
            "cwd": str(project),
            "path": str(config_dir / "hooks.toml"),
            "expectedVersion": "absent",
            "hook": {"name": "a", "type": "post_agent", "command": "x"},
        },
    )

    assert isinstance(saved, HooksListResponse)
    assert [h.name for h in saved.files[-1].hooks] == ["a"]
