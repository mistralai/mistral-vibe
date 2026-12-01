from __future__ import annotations

from typing import Any

import pytest

from vibe.core.config import VibeConfigSchema
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.tools.manager import ToolManager


async def _bash_allowlist(user: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    user_layer = OverridesLayer(data={"tools": {"bash": user}})
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[user_layer, AgentProfileLayer(data={"tools": {"bash": profile}})],
        default_layer_resolver=lambda: user_layer,
    )
    config = orchestrator.config
    return ToolManager(lambda: config).get_tool_config("bash").allowlist


@pytest.mark.asyncio
async def test_a_layer_that_sets_an_allowlist_drops_the_additions_below_it() -> None:
    allowlist = await _bash_allowlist(
        {"allowlist_extra": ["git push"]}, {"allowlist": ["ls"]}
    )

    assert allowlist == ["ls"]


@pytest.mark.asyncio
async def test_a_layer_that_sets_both_keeps_its_own_additions() -> None:
    allowlist = await _bash_allowlist(
        {"allowlist_extra": ["git push"]},
        {"allowlist": ["ls"], "allowlist_extra": ["make"]},
    )

    assert allowlist == ["ls", "make"]


@pytest.mark.asyncio
async def test_additions_survive_a_layer_that_leaves_the_allowlist_alone() -> None:
    allowlist = await _bash_allowlist(
        {"allowlist_extra": ["git push"]}, {"permission": "ask"}
    )

    assert allowlist[-1] == "git push"


@pytest.mark.asyncio
async def test_additions_from_several_layers_add_up() -> None:
    allowlist = await _bash_allowlist(
        {"allowlist_extra": ["git push", "make"]}, {"allowlist_extra": ["make", "uv"]}
    )

    assert allowlist[-3:] == ["git push", "make", "uv"]
