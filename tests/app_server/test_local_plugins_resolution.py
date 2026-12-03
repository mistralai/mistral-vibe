"""``plugins/local/*`` across the user's linked projects (DSK-2061).

The RFC "Plugins local and remote resolution" (Eng Tech Docs / RFCs): each
row says what a new session gets where no project applies, whether the
user's switch can change it, and the linked projects where sessions get it
another way. Real config files throughout, no stubbed config read.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import time
import tomllib
from typing import Any, cast
import zipfile

import httpx
import pytest
import respx

from tests.stubs.process_services import fake_process_services
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._host import HostRequestHandler
from vibe.app_server.protocol import (
    LocalPluginSummary,
    PluginsLocalListResponse,
    PluginsLocalSetEnabledResponse,
    ProtocolErrorCode,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.plugins import NativePluginResolver, remote
from vibe.core.plugins.remote import sync_remote_plugins

_BASE = "https://chat.mistral.ai/api/v1/code/plugins"
_ID = "6f1c2c0e-1111-4111-8111-111111111111"


def _mount(
    destination: Path,
    name: str,
    *,
    namespace: str | None = None,
    default_enabled: bool = True,
) -> Path:
    destination.mkdir(parents=True)
    manifest: dict[str, object] = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name,
        "version": "1.0.0",
        "description": f"{name} plugin.",
    }
    extension: dict[str, object] = {"schemaVersion": 1}
    if namespace is not None:
        extension["toolNamespace"] = namespace
    if not default_enabled:
        extension["defaultEnabled"] = False
    if len(extension) > 1:
        manifest["extensions"] = {"ai.mistral.vibe": extension}
    (destination / "plugin.json").write_text(json.dumps(manifest))
    skill = destination / "skills" / f"{name}-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(f"---\nname: {name}-skill\ndescription: Does {name}.\n---\n\nb\n")
    return destination


def _project(tmp_path: Path, name: str, config: str | None = None) -> Path:
    root = tmp_path / name
    (root / ".vibe").mkdir(parents=True)
    if config is not None:
        (root / ".vibe" / "config.toml").write_text(config)
    return root


def _handler(builtin_roots: list[Path] | None = None) -> HostRequestHandler:
    services = fake_process_services()
    return HostRequestHandler(
        HarnessFilesManager(sources=("user", "project")),
        builtin_plugin_roots=builtin_roots or [],
        org_config=services.org_config,
        worktrees=services.worktrees,
        experiments=services.experiments,
        model_catalog=services.model_catalog,
        session_configs=services.session_configs,
    )


async def _list(
    handler: HostRequestHandler, *projects: Path
) -> PluginsLocalListResponse:
    result = await handler.dispatch(
        "plugins/local/list",
        {"linkedProjectRoots": [str(project) for project in projects]},
    )
    return cast(PluginsLocalListResponse, result.response)


async def _row(
    handler: HostRequestHandler, name: str, *projects: Path
) -> LocalPluginSummary:
    return next(p for p in (await _list(handler, *projects)).plugins if p.name == name)


async def _toggle(
    handler: HostRequestHandler, name: str, enabled: bool, **params: Any
) -> PluginsLocalSetEnabledResponse:
    result = await handler.dispatch(
        "plugins/local/setEnabled", {"name": name, "enabled": enabled, **params}
    )
    return cast(PluginsLocalSetEnabledResponse, result.response)


def _exceptions(row: LocalPluginSummary) -> list[tuple[str, str, list[str]]]:
    return [
        (Path(e.project_root).name, e.effective, e.collides_with)
        for e in row.exceptions
    ]


def _user_config(config_dir: Path) -> dict[str, Any]:
    return tomllib.loads((config_dir / "config.toml").read_text())


def _prepend(config: Path, line: str) -> None:
    config.write_text(line + "\n" + config.read_text())


@pytest.mark.asyncio
async def test_a_project_that_turns_a_global_plugin_off_is_its_exception(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 1."""
    _mount(config_dir / "plugins" / "notes", "notes")
    vortex = _project(tmp_path, "vortex", 'disabled_plugins = ["notes"]\n')
    dashboard = _project(tmp_path, "dashboard")

    row = await _row(_handler(), "notes", vortex, dashboard)

    assert (row.enabled, row.effective, row.locked) == (True, "on", False)
    assert _exceptions(row) == [("vortex", "off", [])]


@pytest.mark.asyncio
async def test_a_project_that_turns_on_an_off_by_default_plugin_reads_on(
    tmp_path: Path,
) -> None:
    """Example 2: the page no longer says off while that project runs it."""
    builtins = tmp_path / "builtins"
    _mount(builtins / "computer-use", "computer-use", default_enabled=False)
    dashboard = _project(tmp_path, "dashboard", 'enabled_plugins = ["computer-use"]\n')

    row = await _row(_handler([builtins]), "computer-use", dashboard)

    assert (row.enabled, row.effective, row.locked) == (False, "off", False)
    assert _exceptions(row) == [("dashboard", "on", [])]


@pytest.mark.asyncio
async def test_an_admin_off_beats_a_project_on_and_locks_the_row(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Example 3, with the environment standing in for the admin layer.

    The admin layer is not implemented yet; the environment sits above the
    project and user layers the same way.
    """
    builtins = tmp_path / "builtins"
    _mount(builtins / "computer-use", "computer-use", default_enabled=False)
    _prepend(config_dir / "config.toml", 'enabled_plugins = ["computer-use"]')
    monkeypatch.setenv("VIBE_DISABLED_PLUGINS", '["computer-use"]')
    dashboard = _project(tmp_path, "dashboard", 'enabled_plugins = ["computer-use"]\n')
    handler = _handler([builtins])

    row = await _row(handler, "computer-use", dashboard)
    with pytest.raises(RequestFailure) as refused:
        await _toggle(handler, "computer-use", True)

    assert (row.effective, row.locked) == ("off", True)
    assert row.exceptions == []
    assert refused.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert cast(dict[str, Any], refused.value.data)["reason"] == "locked"


@pytest.mark.asyncio
async def test_a_toggle_that_clashes_only_in_a_linked_project_is_accepted(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 4: the user's default changes; the project shows the clash."""
    _mount(config_dir / "plugins" / "notes", "notes", namespace="acme")
    _prepend(config_dir / "config.toml", 'disabled_plugins = ["notes"]')
    vortex = _project(tmp_path, "vortex")
    _mount(vortex / ".vibe" / "plugins" / "acme-tools", "acme-tools", namespace="acme")
    project_config = vortex / ".vibe" / "config.toml"
    project_config.write_text("# the project's own\n")
    handler = _handler()

    turned_on = await _toggle(handler, "notes", True)
    row = await _row(handler, "notes", vortex)

    assert (turned_on.plugin.enabled, turned_on.plugin.effective) == (True, "on")
    assert _user_config(config_dir).get("disabled_plugins", []) == []
    assert _exceptions(row) == [("vortex", "clash", ["acme-tools"])]
    assert project_config.read_text() == "# the project's own\n"


@pytest.mark.asyncio
async def test_a_linked_project_deleted_between_two_lists_adds_nothing(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 5: the next list has no exception from it, and toggles work."""
    _mount(config_dir / "plugins" / "notes", "notes")
    vortex = _project(tmp_path, "vortex", 'disabled_plugins = ["notes"]\n')
    handler = _handler()
    before = await _row(handler, "notes", vortex)

    shutil.rmtree(vortex)
    after = await _list(handler, vortex)
    turned_off = await _toggle(handler, "notes", False)

    assert _exceptions(before) == [("vortex", "off", [])]
    assert next(p for p in after.plugins if p.name == "notes").exceptions == []
    assert turned_off.plugin.effective == "off"


@pytest.mark.asyncio
async def test_a_linked_project_whose_config_cannot_be_read_is_a_warning(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 5: an invalid TOML gives a warning, never a failed list."""
    _mount(config_dir / "plugins" / "notes", "notes")
    broken = _project(tmp_path, "broken", "disabled_plugins = [\n")
    handler = _handler()

    listing = await _list(handler, broken)
    turned_off = await _toggle(handler, "notes", False)

    assert [Path(w.project_root).name for w in listing.warnings] == ["broken"]
    assert next(p for p in listing.plugins if p.name == "notes").exceptions == []
    assert turned_off.plugin.enabled is False


@pytest.mark.asyncio
async def test_a_linked_project_whose_plugins_fail_to_resolve_is_a_warning(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any failure in one checkout's resolve is that checkout's warning."""
    _mount(config_dir / "plugins" / "notes", "notes")
    broken = _project(tmp_path, "broken")
    (broken / ".vibe" / "plugins").mkdir()
    vortex = _project(tmp_path, "vortex", 'disabled_plugins = ["notes"]\n')
    resolve = NativePluginResolver.resolve

    def failing(self: NativePluginResolver) -> Any:
        if any(
            broken.resolve() in root.resolve().parents for root in self._project_roots
        ):
            raise RuntimeError("unreadable plugin folder")
        return resolve(self)

    monkeypatch.setattr(NativePluginResolver, "resolve", failing)

    listing = await _list(_handler(), broken, vortex)

    assert [Path(w.project_root).name for w in listing.warnings] == ["broken"]
    notes = next(p for p in listing.plugins if p.name == "notes")
    assert _exceptions(notes) == [("vortex", "off", [])]


@pytest.mark.asyncio
async def test_a_project_the_list_is_not_given_is_never_read(
    tmp_path: Path, config_dir: Path
) -> None:
    """Only linked projects, which their sessions trust, are read."""
    _mount(config_dir / "plugins" / "notes", "notes")
    _project(tmp_path, "elsewhere", 'disabled_plugins = ["notes"]\n')

    listing = await _list(_handler())

    assert listing.warnings == []
    assert next(p for p in listing.plugins if p.name == "notes").exceptions == []


@pytest.mark.asyncio
async def test_an_edit_to_a_project_config_shows_on_the_next_list(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 6: nothing is cached between two lists."""
    _mount(config_dir / "plugins" / "notes", "notes")
    vortex = _project(tmp_path, "vortex")
    handler = _handler()
    before = await _row(handler, "notes", vortex)

    (vortex / ".vibe" / "config.toml").write_text('disabled_plugins = ["notes"]\n')
    after = await _row(handler, "notes", vortex)

    assert before.exceptions == []
    assert _exceptions(after) == [("vortex", "off", [])]


@pytest.mark.asyncio
async def test_turning_on_a_plugin_that_clashes_with_vibe_is_refused(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 8: Vibe's own plugin is never turned off for another.

    Only a built-in plugin may use the ``vibe`` namespace.
    """
    builtins = tmp_path / "builtins"
    _mount(builtins / "vibe", "vibe")
    _mount(
        builtins / "vibe-extra", "vibe-extra", namespace="vibe", default_enabled=False
    )
    handler = _handler([builtins])

    with pytest.raises(RequestFailure) as refused:
        await _toggle(handler, "vibe-extra", True, turnOffCollisions=True)

    data = cast(dict[str, Any], refused.value.data)
    assert (data["reason"], data["collidesWith"]) == ("namespace_collision", ["vibe"])
    assert _user_config(config_dir).get("enabled_plugins", []) == []


@pytest.mark.asyncio
async def test_turning_off_an_off_by_default_plugin_keeps_a_projects_on(
    tmp_path: Path, config_dir: Path
) -> None:
    """Turning it off only removes the user's "on": the project keeps it."""
    builtins = tmp_path / "builtins"
    _mount(builtins / "computer-use", "computer-use", default_enabled=False)
    _prepend(config_dir / "config.toml", 'enabled_plugins = ["computer-use"]')
    dashboard = _project(tmp_path, "dashboard", 'enabled_plugins = ["computer-use"]\n')
    handler = _handler([builtins])

    turned_off = await _toggle(handler, "computer-use", False)
    row = await _row(handler, "computer-use", dashboard)

    assert turned_off.plugin.effective == "off"
    assert _user_config(config_dir).get("enabled_plugins", []) == []
    assert _user_config(config_dir).get("disabled_plugins", []) == []
    assert _exceptions(row) == [("dashboard", "on", [])]


@pytest.mark.asyncio
async def test_the_list_and_a_session_in_the_project_agree(
    tmp_path: Path, config_dir: Path
) -> None:
    """Example 10: the same files give the same plugin set."""
    builtins = tmp_path / "builtins"
    _mount(builtins / "computer-use", "computer-use", default_enabled=False)
    _mount(config_dir / "plugins" / "notes", "notes")
    _mount(config_dir / "plugins" / "drafts", "drafts")
    vortex = _project(
        tmp_path,
        "vortex",
        'enabled_plugins = ["computer-use"]\ndisabled_plugins = ["notes"]\n',
    )
    handler = _handler([builtins])

    listing = await _list(handler, vortex)
    files = HarnessFilesManager(sources=("user", "project")).for_session(vortex)
    files = files.trusting(vortex)
    session = NativePluginResolver.from_harness_files(
        files,
        builtin_roots=[builtins],
        data_root_base=tmp_path / "data",
        config_orchestrator=await handler._load_orchestrator(files),
    ).resolve()

    def in_vortex(row: LocalPluginSummary) -> bool:
        here = next(
            (e.effective for e in row.exceptions if Path(e.project_root) == vortex),
            row.effective,
        )
        return here == "on"

    listed_on = sorted(p.name for p in listing.plugins if in_vortex(p))
    assert listed_on == sorted(p.name for p in session.plugins)
    assert listed_on == ["computer-use", "drafts"]


@pytest.mark.asyncio
async def test_twenty_linked_projects_share_the_layers_built_once(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One list: the shared stack is built once, not once per project."""
    _mount(config_dir / "plugins" / "notes", "notes")
    projects = [
        _project(
            tmp_path,
            f"p{index:02}",
            'disabled_plugins = ["notes"]\n' if index % 2 else None,
        )
        for index in range(20)
    ]
    handler = _handler()
    await _list(handler)
    loads: list[object] = []
    controller = handler._local_plugins
    load = controller._load_orchestrator

    async def counting(files: HarnessFilesManager) -> Any:
        loads.append(files)
        return await load(files)

    monkeypatch.setattr(controller, "_load_orchestrator", counting)

    started = time.monotonic()
    row = await _row(handler, "notes", *projects)
    elapsed = time.monotonic() - started

    assert len(row.exceptions) == 10
    # The user's own stack, then the listing's: never one per project.
    assert len(loads) == 2
    assert elapsed < 10


# Library (registry) plugins: their switch lives in le-chat (#78946).


def _registry_zip(name: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            f"{name}/plugin.json",
            json.dumps({
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": "1.0.0",
                "description": f"{name} from the registry.",
            }),
        )
        archive.writestr(
            f"{name}/skills/draft/SKILL.md",
            "---\nname: draft\ndescription: Drafts things.\n---\n\nbody\n",
        )
    return buffer.getvalue()


def _listed(name: str = "release-notes", *, enabled: bool = True) -> dict[str, object]:
    return {
        "id": _ID,
        "name": name,
        "title": "Release notes",
        "description": "Writes release notes",
        "version": 3,
        "ownedByUser": False,
        "sharingScope": "workspace",
        "enablePolicy": "default_off",
        "enabled": enabled,
        "canToggle": True,
    }


@pytest.fixture
def le_chat(config_dir: Path) -> Any:
    remote._choices.clear()
    remote._switch_retry_at.clear()
    remote._read_errors.clear()
    _prepend(config_dir / "config.toml", "experimental_enable_remote_plugins = true")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router
    remote._choices.clear()
    remote._switch_retry_at.clear()
    remote._read_errors.clear()


def _library(router: Any, *plugins: dict[str, object]) -> None:
    router.get(_BASE).mock(
        return_value=httpx.Response(
            200, json={"plugins": list(plugins), "incomplete": False}
        )
    )
    router.get(f"{_BASE}/{_ID}/versions/3/content").mock(
        return_value=httpx.Response(200, content=_registry_zip("release-notes"))
    )


@pytest.mark.asyncio
async def test_a_project_that_disables_a_library_plugin_reads_off(
    tmp_path: Path, le_chat: Any
) -> None:
    """Example 9: that project's sessions do not load it, and the row says so."""
    _library(le_chat, _listed())
    vortex = _project(tmp_path, "vortex", 'disabled_plugins = ["release-notes"]\n')
    handler = _handler()

    row = await _row(handler, "release-notes", vortex)
    files = HarnessFilesManager(sources=("user", "project")).for_session(vortex)
    files = files.trusting(vortex)
    session = NativePluginResolver.from_harness_files(
        files,
        data_root_base=tmp_path / "data",
        config_orchestrator=await handler._load_orchestrator(files),
    ).resolve()

    assert (row.scope, row.effective) == ("remote", "on")
    assert _exceptions(row) == [("vortex", "off", [])]
    assert "release-notes" not in {p.name for p in session.plugins}


@pytest.mark.asyncio
async def test_a_library_plugin_not_downloaded_reads_off_when_config_turns_it_off(
    le_chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no package on disk, the row still follows a layer above the user's."""
    _library(le_chat, _listed())
    le_chat.get(f"{_BASE}/{_ID}/versions/3/content").mock(
        return_value=httpx.Response(502)
    )
    monkeypatch.setenv("VIBE_DISABLED_PLUGINS", '["release-notes"]')

    row = await _row(_handler(), "release-notes")

    assert (row.enabled, row.locked, row.effective) == (False, True, "off")


@pytest.mark.asyncio
async def test_the_users_own_off_does_not_turn_a_library_plugin_off(
    config_dir: Path, le_chat: Any
) -> None:
    """le-chat holds the user's switch for it, not ``disabled_plugins``."""
    _library(le_chat, _listed())
    _prepend(config_dir / "config.toml", 'disabled_plugins = ["release-notes"]')

    row = await _row(_handler(), "release-notes")

    assert (row.effective, row.locked) == ("on", False)


@pytest.mark.asyncio
async def test_a_library_toggle_while_le_chat_is_unreachable_is_refused(
    config_dir: Path, le_chat: Any
) -> None:
    """Example 7: no answer from le-chat, so the switch stays as it was."""
    _library(le_chat, _listed())
    handler = _handler()
    await _list(handler)
    le_chat.put(f"{_BASE}/{_ID}/enabled").mock(side_effect=httpx.ConnectError("down"))

    with pytest.raises(RequestFailure) as refused:
        await _toggle(handler, "release-notes", False)

    assert cast(dict[str, Any], refused.value.data)["reason"] == "registry_unreachable"
    assert (await _row(handler, "release-notes")).enabled is True


@pytest.mark.asyncio
async def test_signing_out_drops_the_library_rows(
    config_dir: Path, le_chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Example 7: the sign-out path, not stubbed: the next sync finds no account."""
    _library(le_chat, _listed())
    handler = _handler()
    before = await _list(handler)

    monkeypatch.delenv("MISTRAL_API_KEY")
    await sync_remote_plugins(
        (
            await handler._load_orchestrator(HarnessFilesManager(sources=("user",)))
        ).config
    )
    after = await _list(handler)

    assert "release-notes" in {p.name for p in before.plugins}
    assert "release-notes" not in {p.name for p in after.plugins}


@pytest.mark.asyncio
async def test_each_linked_projects_own_plugins_come_with_the_one_call(
    tmp_path: Path, config_dir: Path
) -> None:
    """A project's ``.vibe/plugins`` are its rows, tagged with its folder."""
    _mount(config_dir / "plugins" / "notes", "notes")
    vortex = _project(tmp_path, "vortex", 'disabled_plugins = ["deploy"]\n')
    _mount(vortex / ".vibe" / "plugins" / "deploy", "deploy")
    dashboard = _project(tmp_path, "dashboard")
    _mount(dashboard / ".vibe" / "plugins" / "review", "review")

    listing = await _list(_handler(), vortex, dashboard)

    assert sorted(
        (
            p.name,
            p.scope,
            Path(p.project_root).name if p.project_root else None,
            p.effective,
            p.locked,
        )
        for p in listing.plugins
    ) == [
        ("deploy", "project", "vortex", "off", True),
        ("notes", "global", None, "on", False),
        ("review", "project", "dashboard", "on", False),
    ]


@pytest.mark.asyncio
async def test_a_project_on_beats_the_users_own_off(
    tmp_path: Path, config_dir: Path
) -> None:
    """Project above user: a user who once turned it off still gets it there."""
    builtins = tmp_path / "builtins"
    _mount(builtins / "computer-use", "computer-use", default_enabled=False)
    _prepend(config_dir / "config.toml", 'disabled_plugins = ["computer-use"]')
    dashboard = _project(tmp_path, "dashboard", 'enabled_plugins = ["computer-use"]\n')
    handler = _handler([builtins])

    row = await _row(handler, "computer-use", dashboard)
    files = HarnessFilesManager(sources=("user", "project")).for_session(dashboard)
    files = files.trusting(dashboard)
    session = NativePluginResolver.from_harness_files(
        files,
        builtin_roots=[builtins],
        data_root_base=tmp_path / "data",
        config_orchestrator=await handler._load_orchestrator(files),
    ).resolve()

    assert (row.effective, row.locked) == ("off", False)
    assert _exceptions(row) == [("dashboard", "on", [])]
    assert [p.name for p in session.plugins] == ["computer-use"]


@pytest.mark.asyncio
async def test_turning_on_again_clears_an_old_off_for_an_off_by_default_plugin(
    tmp_path: Path, config_dir: Path
) -> None:
    """An ``off`` an older Desktop wrote goes with the next switch."""
    builtins = tmp_path / "builtins"
    _mount(builtins / "computer-use", "computer-use", default_enabled=False)
    _prepend(config_dir / "config.toml", 'disabled_plugins = ["computer-use"]')
    handler = _handler([builtins])

    await _toggle(handler, "computer-use", True)
    await _toggle(handler, "computer-use", False)

    assert _user_config(config_dir).get("disabled_plugins", []) == []
    assert _user_config(config_dir).get("enabled_plugins", []) == []


@pytest.mark.asyncio
async def test_a_linked_root_through_a_symlink_comes_back_as_it_was_sent(
    tmp_path: Path, config_dir: Path
) -> None:
    """Desktop matches the answer to the project it linked by that string."""
    _mount(config_dir / "plugins" / "notes", "notes")
    real = _project(tmp_path, "vortex", 'disabled_plugins = ["notes"]\n')
    _mount(real / ".vibe" / "plugins" / "deploy", "deploy")
    linked = tmp_path / "linked-vortex"
    linked.symlink_to(real)

    listing = await _list(_handler(), linked)

    notes = next(p for p in listing.plugins if p.name == "notes")
    deploy = next(p for p in listing.plugins if p.name == "deploy")
    assert [e.project_root for e in notes.exceptions] == [str(linked)]
    assert deploy.project_root == str(linked)


@pytest.mark.asyncio
async def test_a_library_plugin_another_layer_turns_off_is_locked(
    config_dir: Path, le_chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its switch lives in le-chat, but here the environment decides it."""
    _library(le_chat, _listed())
    monkeypatch.setenv("VIBE_DISABLED_PLUGINS", '["release-notes"]')
    handler = _handler()
    toggled = le_chat.put(f"{_BASE}/{_ID}/enabled").mock(
        return_value=httpx.Response(200, json={})
    )

    row = await _row(handler, "release-notes")
    with pytest.raises(RequestFailure) as refused:
        await _toggle(handler, "release-notes", False)

    assert (row.effective, row.locked) == ("off", True)
    assert cast(dict[str, Any], refused.value.data)["reason"] == "locked"
    assert not toggled.called


@pytest.mark.asyncio
async def test_an_off_library_plugin_another_layer_turns_off_is_locked(
    config_dir: Path, le_chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not downloaded, so not resolved: its row still says the switch is fixed."""
    _library(le_chat, _listed(enabled=False))
    monkeypatch.setenv("VIBE_DISABLED_PLUGINS", '["release-notes"]')

    row = await _row(_handler(), "release-notes")

    assert (row.enabled, row.effective, row.locked) == (False, "off", True)


@pytest.mark.asyncio
async def test_listing_never_stamps_a_projects_sparse_model_over_the_users(
    tmp_path: Path, config_dir: Path
) -> None:
    """A list reads a linked project's config: it must not rewrite it."""
    _mount(config_dir / "plugins" / "notes", "notes")
    _prepend(
        config_dir / "config.toml",
        '[[models]]\nname = "my-gguf"\nprovider = "my-llamacpp"\nalias = "local"\n',
    )
    vortex = _project(tmp_path, "vortex", '[models.local]\nthinking = "low"\n')
    before = (vortex / ".vibe" / "config.toml").read_text()

    await _list(_handler(), vortex)

    assert (vortex / ".vibe" / "config.toml").read_text() == before
