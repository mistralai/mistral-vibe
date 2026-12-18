from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from vibe.app_server._config_fields import config_fields_response
from vibe.app_server._config_groups import (
    ADVANCED,
    EXPERIMENTAL,
    SETTING_GROUPS,
    group_of,
    group_wires,
    label_of,
)
from vibe.app_server._config_introspect import build_field_wires
from vibe.app_server.protocol import ConfigFieldWire
from vibe.core.config import build_default_orchestrator
from vibe.core.config.vibe_schema import VibeConfigSchema

_GROUPED = {name for _, _, names in SETTING_GROUPS for name in names}


def test_every_shown_setting_is_placed_in_a_group_on_purpose(
    make_config: Callable[..., VibeConfigSchema],
) -> None:
    names = {wire.name for wire in build_field_wires(make_config(), {})}

    unplaced = {
        name
        for name in names
        if name not in _GROUPED and not name.startswith("experimental_")
    }

    assert not unplaced, f"Add these settings to SETTING_GROUPS: {sorted(unplaced)}"


def test_grouped_names_are_config_fields() -> None:
    known = set(VibeConfigSchema.model_fields) | {"max_context_length"}

    assert not _GROUPED - known


def test_field_wires_carry_their_group_and_label(
    make_config: Callable[..., VibeConfigSchema],
) -> None:
    by_name = {wire.name: wire for wire in build_field_wires(make_config(), {})}

    assert by_name["theme"].group == "Interface"
    assert by_name["autocopy_to_clipboard"].label == "Copy on select"
    assert by_name["max_context_length"].group == "Models"


def test_unlisted_settings_fall_back_by_prefix() -> None:
    assert group_of("experimental_enable_something") == EXPERIMENTAL
    assert group_of("something_new") == ADVANCED


def test_labels_read_as_words() -> None:
    assert label_of("enable_mouse_capture") == "Mouse capture"
    assert label_of("experimental_enable_pr_auto_fix") == "PR auto fix"
    assert label_of("otel_endpoint") == "OpenTelemetry endpoint"
    assert label_of("api_timeout") == "API timeout"


def test_group_wires_follow_the_screen_order() -> None:
    assert [group.name for group in group_wires()] == [
        name for name, _, _ in SETTING_GROUPS
    ]
    assert all(group.description for group in group_wires())


def _trusted_project(config_dir: Path, project: Path, user: str, shared: str) -> None:
    from vibe.core.trusted_folders import trusted_folders_manager

    (config_dir / "config.toml").write_text(user)
    project_config = project / ".vibe" / "config.toml"
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text(shared)
    trusted_folders_manager.add_trusted(project_config.parent)


async def _fields(config_dir: Path) -> dict[str, ConfigFieldWire]:
    response = await config_fields_response(await build_default_orchestrator())
    assert response.groups == group_wires()
    assert all(field.group for field in response.fields)
    return {field.name: field for field in response.fields}


@pytest.mark.asyncio
async def test_a_save_below_the_layer_that_decides_names_that_layer(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _trusted_project(
        config_dir, tmp_working_directory, 'theme = "dark"\n', 'theme = "light"\n'
    )

    theme = (await _fields(config_dir))["theme"]

    assert theme.shadowed_by.get("user-toml") == "project-toml"
    assert "project-toml" not in theme.shadowed_by
    assert "overrides" not in theme.shadowed_by


@pytest.mark.asyncio
async def test_a_project_telemetry_opt_in_is_shadowed_by_the_user_opt_out(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _trusted_project(
        config_dir, tmp_working_directory, "enable_telemetry = false\n", ""
    )

    telemetry = (await _fields(config_dir))["enable_telemetry"]

    assert telemetry.shadowed_by.get("project-toml") == "user-toml"


@pytest.mark.asyncio
async def test_fields_whose_layers_combine_are_never_shadowed(
    config_dir: Path, tmp_working_directory: Path
) -> None:
    _trusted_project(
        config_dir,
        tmp_working_directory,
        'disabled_tools = ["a"]\nallowed_models = ["x"]\n',
        'disabled_tools = ["b"]\nallowed_models = ["y"]\n',
    )

    fields = await _fields(config_dir)

    assert fields["disabled_tools"].shadowed_by == {}
    assert fields["allowed_models"].shadowed_by.get("user-toml") == "project-toml"
    assert fields["max_context_length"].shadowed_by == {}


@pytest.mark.asyncio
async def test_fields_read_through_the_adapter_dispatch_serializes_wire_keys(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from tests.app_server.test_unified_harness_backend_adapter import (
        _inert_adapter,
        _RecordingSession,
    )

    session = _RecordingSession()
    adapter = _inert_adapter(session, None, str(tmp_path))

    result = await adapter.dispatch_extension(
        "config/fields/read", {"sessionId": session.session_id}
    )

    payload = result.response.model_dump(mode="json", by_alias=True)

    assert "layerOrder" not in payload
    assert "groups" in payload
    assert "fields" in payload
    assert len(payload["groups"]) > 0
    for group in payload["groups"]:
        assert "name" in group
        assert "description" in group
    for field in payload["fields"]:
        assert "label" in field
        assert "group" in field
        assert "shadowedBy" in field
        assert "merges" not in field
    by_name = {field["name"]: field for field in payload["fields"]}
    assert by_name["theme"]["group"] == "Interface"
    assert by_name["theme"]["label"]


def test_wire_labels_are_unique_within_each_group(
    make_config: Callable[..., VibeConfigSchema],
) -> None:
    wires = build_field_wires(make_config(), {})
    labels_by_group: dict[str, list[str]] = {}
    for wire in wires:
        labels_by_group.setdefault(wire.group, []).append(wire.label)
    for group, labels in labels_by_group.items():
        assert len(labels) == len(set(labels)), (
            f"Duplicate labels in group {group!r}: {sorted(labels)}"
        )
