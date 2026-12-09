from __future__ import annotations

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_raw_layer import FakeRawLayer
from vibe.core.config import VibeConfigSchema
from vibe.core.config.builder import ConfigBuilder as _LayeredConfigBuilder


@pytest.mark.parametrize(
    ("patterns", "kept"),
    [([""], []), ([" "], []), (["", "read_file"], ["read_file"])],
    ids=["empty", "whitespace", "blank-and-name"],
)
@pytest.mark.parametrize("key", ["enabled_tools", "disabled_tools"])
def test_blank_tool_patterns_are_dropped(
    key: str, patterns: list[str], kept: list[str]
) -> None:
    """*Prepare*: A tool filter holding a blank entry.
    *Do*: Build the config.
    *Assert*: The blank entry is gone and the others are kept.
    """
    config = (
        build_test_vibe_config(enabled_tools=patterns)
        if key == "enabled_tools"
        else build_test_vibe_config(disabled_tools=patterns)
    )

    assert getattr(config, key) == kept


@pytest.mark.asyncio
async def test_a_higher_layer_holding_only_blanks_lifts_the_allowlist() -> None:
    """*Prepare*: A lower layer allows only bash; a higher one sets `enabled_tools = [""]`.
    *Do*: Build the config.
    *Assert*: enabled_tools replaces across layers, so the blank-only value wins and
    filters nothing, and a warning says the blank entry was ignored.
    """
    builder = _LayeredConfigBuilder(VibeConfigSchema)
    builder.add_layer(FakeRawLayer(name="project", data={"enabled_tools": ["bash"]}))
    builder.add_layer(FakeRawLayer(name="user", data={"enabled_tools": [""]}))

    config = await builder.build()

    assert config.enabled_tools == []
    assert config.validation_warnings == (
        "enabled_tools: blank entries are ignored. "
        "Nothing else is listed, so no tool is filtered out.",
    )


@pytest.mark.asyncio
async def test_non_blank_tool_patterns_are_kept_without_a_warning() -> None:
    builder = _LayeredConfigBuilder(VibeConfigSchema)
    builder.add_layer(
        FakeRawLayer(
            name="user",
            data={"enabled_tools": ["bash", "re:^grep$"], "disabled_tools": ["bash"]},
        )
    )

    config = await builder.build()

    assert config.enabled_tools == ["bash", "re:^grep$"]
    assert config.disabled_tools == ["bash"]
    assert config.validation_warnings == ()
