from __future__ import annotations

from pathlib import Path
import tomllib

import pytest

from vibe.core.config.fingerprint import create_file_fingerprint
from vibe.core.config.layer import UntrustedLayerError
from vibe.core.config.layers.project import ProjectConfigLayer
from vibe.core.config.patch import AddOperationPatch, ConfigPatch, ReplaceOperationPatch
from vibe.core.config.types import MISSING_BACKING_STORE_DATA_FINGERPRINT
from vibe.core.paths._vibe_home import GlobalPath
from vibe.core.trusted_folders import trusted_folders_manager


@pytest.mark.asyncio
async def test_reads_toml_when_trusted(tmp_working_directory: Path) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "project-model"\n')

    layer = ProjectConfigLayer(path=tmp_working_directory)
    data = await layer.load()
    assert data.model_extra == {"active_model": "project-model"}
    fp1 = layer.fingerprint
    assert isinstance(fp1, str)
    assert fp1

    config_path.unlink()
    data = await layer.load(force=True)
    assert data.model_extra == {}
    assert layer.fingerprint == MISSING_BACKING_STORE_DATA_FINGERPRINT


@pytest.mark.asyncio
async def test_duplicate_model_aliases_dedup_last_wins(
    tmp_working_directory: Path,
) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        "[[models]]\n"
        'name = "devstral-small-latest"\n'
        'provider = "mistral"\n'
        'alias = "devstral-small"\n'
        "\n"
        "[[models]]\n"
        'name = "devstral-small-next"\n'
        'provider = "mistral"\n'
        'alias = "devstral-small"\n'
    )

    layer = ProjectConfigLayer(path=tmp_working_directory)
    data = await layer.load()

    assert data.model_extra is not None
    models = data.model_extra["models"]
    assert list(models) == ["devstral-small"]
    assert models["devstral-small"]["name"] == "devstral-small-next"


@pytest.mark.asyncio
async def test_untrusted_raises(tmp_working_directory: Path) -> None:
    trusted_folders_manager.add_untrusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "project-model"\n')

    layer = ProjectConfigLayer(path=tmp_working_directory)
    with pytest.raises(UntrustedLayerError):
        await layer.load()


@pytest.mark.asyncio
async def test_unresolved_trust_defaults_to_untrusted(
    tmp_working_directory: Path,
) -> None:
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('key = "value"\n')

    layer = ProjectConfigLayer(path=tmp_working_directory)
    with pytest.raises(UntrustedLayerError):
        await layer.load()


@pytest.mark.asyncio
async def test_resolve_and_load_never_mutate_trust_store_when_untrusted(
    tmp_working_directory: Path,
) -> None:
    """Resolving/loading must be a pure read of the trust store.

    Trust resolution used to write back into the store, marking the layer's
    ``.vibe`` directory untrusted while the parent stayed trusted. That silently
    disabled project config on the next launch. Neither ``resolve_trust`` nor a
    failed ``load`` may touch the store.
    """
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "project-model"\n')

    trusted_before = list(trusted_folders_manager._trusted)
    untrusted_before = list(trusted_folders_manager._untrusted)

    layer = ProjectConfigLayer(path=tmp_working_directory)
    assert await layer.resolve_trust() is False
    with pytest.raises(UntrustedLayerError):
        await layer.load()

    assert trusted_folders_manager.is_explicitly_untrusted(config_path.parent) is False
    assert trusted_folders_manager._trusted == trusted_before
    assert trusted_folders_manager._untrusted == untrusted_before


@pytest.mark.asyncio
async def test_resolve_and_load_do_not_untrust_vibe_dir_under_untrusted_parent(
    tmp_working_directory: Path,
) -> None:
    """Trust resolution is a pure read even with an explicitly untrusted parent.

    Distrusting the workspace must not cascade a fresh untrusted entry onto its
    ``.vibe`` directory; only the entry the user set may exist afterwards.
    """
    trusted_folders_manager.add_untrusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "project-model"\n')

    untrusted_before = list(trusted_folders_manager._untrusted)

    layer = ProjectConfigLayer(path=tmp_working_directory)
    assert await layer.resolve_trust() is False
    with pytest.raises(UntrustedLayerError):
        await layer.load()

    assert trusted_folders_manager.is_explicitly_untrusted(config_path.parent) is False
    assert trusted_folders_manager._untrusted == untrusted_before


@pytest.mark.asyncio
async def test_missing_file_returns_empty(tmp_working_directory: Path) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)

    layer = ProjectConfigLayer(path=tmp_working_directory)
    data = await layer.load()
    assert data.model_extra == {}
    assert layer.fingerprint == MISSING_BACKING_STORE_DATA_FINGERPRINT


@pytest.mark.asyncio
async def test_default_name(tmp_working_directory: Path) -> None:
    layer = ProjectConfigLayer(path=tmp_working_directory)
    assert layer.name == "project-toml"


@pytest.mark.asyncio
async def test_trust_uses_path_parent_for_resolution(
    tmp_working_directory: Path,
) -> None:
    project_dir = tmp_working_directory / "my-project"
    project_dir.mkdir()

    config_path = project_dir / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('value = "trusted"\n')
    trusted_folders_manager.add_trusted(project_dir / ".vibe")

    layer = ProjectConfigLayer(path=project_dir)
    data = await layer.load()
    assert data.model_extra == {"value": "trusted"}


@pytest.mark.asyncio
async def test_find_file_prefers_closest_config(tmp_working_directory: Path) -> None:
    parent_config = tmp_working_directory / ".vibe" / "config.toml"
    parent_config.parent.mkdir(parents=True, exist_ok=True)
    parent_config.write_text('level = "parent"\n')

    child = tmp_working_directory / "child"
    child.mkdir()
    child_config = child / ".vibe" / "config.toml"
    child_config.parent.mkdir(parents=True, exist_ok=True)
    child_config.write_text('level = "child"\n')

    trusted_folders_manager.add_trusted(child)
    layer = ProjectConfigLayer(path=child)
    data = await layer.load()
    assert data.model_extra == {"level": "child"}


@pytest.mark.asyncio
async def test_find_file_result_is_cached(tmp_working_directory: Path) -> None:
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("x = 1\n")
    trusted_folders_manager.add_trusted(tmp_working_directory)

    layer = ProjectConfigLayer(path=tmp_working_directory)
    await layer.load()

    assert layer._is_set is True
    cached_path = layer._config_file_path
    await layer.resolve_trust()
    assert layer._config_file_path is cached_path


@pytest.mark.asyncio
async def test_is_file_discovered_reflects_cached_discovery_state(
    tmp_working_directory: Path,
) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "project-model"\n')

    layer = ProjectConfigLayer(path=tmp_working_directory)

    assert layer.is_file_discovered is False

    await layer.load()

    assert layer.is_file_discovered is True


@pytest.mark.asyncio
async def test_config_file_added_after_first_search_is_not_detected(
    tmp_working_directory: Path,
) -> None:
    layer = ProjectConfigLayer(path=tmp_working_directory)
    await layer._find_config_file()

    assert layer._is_set is True
    assert layer._config_file_path is None

    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "new-model"\n')

    await layer._find_config_file()

    assert layer._config_file_path is None


@pytest.mark.asyncio
async def test_finds_config_in_parent_directory(tmp_working_directory: Path) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "parent-model"\n')

    subdir = tmp_working_directory / "sub" / "project"
    subdir.mkdir(parents=True)

    layer = ProjectConfigLayer(path=subdir)
    data = await layer.load()
    assert data.model_extra == {"active_model": "parent-model"}


@pytest.mark.asyncio
async def test_trusted_ancestor_satisfies_trust_check(
    tmp_working_directory: Path,
) -> None:
    parent = tmp_working_directory / "workspace"
    parent.mkdir()
    child = parent / "project"
    child.mkdir()

    trusted_folders_manager.add_trusted(parent)

    config_path = child / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('active_model = "child-model"\n')

    layer = ProjectConfigLayer(path=child)
    data = await layer.load()
    assert data.model_extra == {"active_model": "child-model"}


@pytest.mark.asyncio
async def test_walk_stops_at_vibe_home_parent(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Create an isolated tmp root and point VIBE_HOME into it
    tmp_root = tmp_path_factory.mktemp("walk_stop")
    fake_vibe_home = tmp_root / ".vibe"
    fake_vibe_home.mkdir()
    monkeypatch.setattr(
        "vibe.core.config.layers.project.VIBE_HOME", GlobalPath(lambda: fake_vibe_home)
    )

    # Place a config at tmp_root/.vibe/config.toml — should NOT be picked up
    home_config = fake_vibe_home / "config.toml"
    home_config.write_text('active_model = "home-model"\n')

    # subdir lives inside tmp_root so the walk would reach the config without the stop guard
    subdir = tmp_root / "vibe-test-project"
    subdir.mkdir()
    trusted_folders_manager.add_trusted(subdir)

    layer = ProjectConfigLayer(path=subdir)
    data = await layer.load()
    assert data.model_extra == {}


@pytest.mark.asyncio
async def test_apply_persists_to_discovered_file(tmp_working_directory: Path) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('active_model = "old"\n')

    layer = ProjectConfigLayer(path=tmp_working_directory)
    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            ReplaceOperationPatch(path="/active_model", value="new"),
            AddOperationPatch(path="/default_agent", value="ask"),
            fingerprint=fingerprint,
        )
    )

    with config_path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "new", "default_agent": "ask"}
        assert layer.fingerprint == create_file_fingerprint(file)


@pytest.mark.asyncio
async def test_apply_writes_through_symlinked_config(
    tmp_working_directory: Path,
) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    target = tmp_working_directory / "dotfiles" / "config.toml"
    target.parent.mkdir()
    target.write_text('active_model = "old"\n')
    link = tmp_working_directory / ".vibe" / "config.toml"
    link.parent.mkdir()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    layer = ProjectConfigLayer(path=tmp_working_directory)
    await layer.load()
    fingerprint = layer.fingerprint
    assert isinstance(fingerprint, str)

    await layer.apply(
        ConfigPatch(
            ReplaceOperationPatch(path="/active_model", value="new"),
            fingerprint=fingerprint,
        )
    )

    assert link.is_symlink()
    assert layer.config_file_path == link
    with target.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "new"}
        assert layer.fingerprint == create_file_fingerprint(file)


@pytest.mark.asyncio
async def test_apply_creates_file_when_none_discovered(
    tmp_working_directory: Path,
) -> None:
    # No .vibe/config.toml exists; the layer is still trusted (nothing to distrust).
    layer = ProjectConfigLayer(path=tmp_working_directory)
    await layer.load()
    assert layer.fingerprint == MISSING_BACKING_STORE_DATA_FINGERPRINT

    await layer.apply(
        ConfigPatch(
            AddOperationPatch(path="/active_model", value="created"),
            fingerprint=MISSING_BACKING_STORE_DATA_FINGERPRINT,
        )
    )

    created_path = tmp_working_directory / ".vibe" / "config.toml"
    with created_path.open("rb") as file:
        assert tomllib.load(file) == {"active_model": "created"}
        assert layer.fingerprint == create_file_fingerprint(file)

    assert layer.is_file_discovered
    assert layer.config_file_path == created_path


@pytest.mark.asyncio
async def test_a_trusted_project_names_its_root_and_its_mcp_servers(
    tmp_working_directory: Path,
) -> None:
    # Prepare
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[mcp_servers]]\nname = "charts"\ntransport = "stdio"\ncommand = "srv"\n'
    )
    layer = ProjectConfigLayer(path=tmp_working_directory / "sub")

    # Do
    await layer.load()

    # Assert
    assert layer.project_root == tmp_working_directory.resolve()
    assert layer.declares_mcp_server("charts")
    assert not layer.declares_mcp_server("other")


@pytest.mark.asyncio
async def test_a_symlinked_project_config_names_the_project_holding_it(
    tmp_working_directory: Path, tmp_path: Path
) -> None:
    # Prepare
    shared = tmp_path / "dotfiles" / "config.toml"
    shared.parent.mkdir(parents=True)
    shared.write_text(
        '[[mcp_servers]]\nname = "charts"\ntransport = "stdio"\ncommand = "srv"\n'
    )
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.symlink_to(shared)
    layer = ProjectConfigLayer(path=tmp_working_directory)

    # Do
    await layer.load()

    # Assert
    assert layer.project_root == tmp_working_directory.resolve()


@pytest.mark.asyncio
async def test_a_project_declares_a_server_under_its_normalized_name(
    tmp_working_directory: Path,
) -> None:
    # Prepare
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[mcp_servers]]\nname = "my charts"\ntransport = "stdio"\ncommand = "srv"\n'
    )
    layer = ProjectConfigLayer(path=tmp_working_directory)

    # Do
    await layer.load()

    # Assert
    assert layer.declares_mcp_server("my_charts")


@pytest.mark.asyncio
async def test_a_project_server_whose_name_is_no_string_declares_nothing(
    tmp_working_directory: Path,
) -> None:
    # Prepare
    trusted_folders_manager.add_trusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[mcp_servers]]\nname = 5\ntransport = "stdio"\ncommand = "srv"\n'
        '[[mcp_servers]]\nname = "charts"\ntransport = "stdio"\ncommand = "srv"\n'
    )
    layer = ProjectConfigLayer(path=tmp_working_directory)

    # Do
    await layer.load()

    # Assert
    assert layer.declares_mcp_server("charts")
    assert not layer.declares_mcp_server("5")


@pytest.mark.asyncio
async def test_an_untrusted_project_declares_no_mcp_server(
    tmp_working_directory: Path,
) -> None:
    # Prepare
    trusted_folders_manager.add_untrusted(tmp_working_directory)
    config_path = tmp_working_directory / ".vibe" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[mcp_servers]]\nname = "charts"\ntransport = "stdio"\ncommand = "srv"\n'
    )
    layer = ProjectConfigLayer(path=tmp_working_directory)

    # Do
    with pytest.raises(UntrustedLayerError):
        await layer.load()

    # Assert
    assert not layer.declares_mcp_server("charts")
