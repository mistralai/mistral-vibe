from __future__ import annotations

from pydantic import ValidationError
import pytest

from vibe.app_server._runtime import _profile_tools
from vibe.core.plugins._native import _PluginAgentDocument


def test_a_blank_profile_allowlist_leaves_every_tool() -> None:
    """*Prepare*: An agent profile with `enabled_tools = [" "]`.
    *Do*: Narrow the catalogue with it.
    *Assert*: The blank entry narrows nothing, as with no allowlist.
    """
    tools = {"read_file", "write_file", "bash"}

    assert _profile_tools(tools, {"enabled_tools": [" "], "disabled_tools": [""]}) == (
        tools
    )


@pytest.mark.parametrize("key", ["enabled_tools", "disabled_tools"])
@pytest.mark.parametrize("name", ["", " "])
def test_a_plugin_agent_rejects_a_blank_tool_name(key: str, name: str) -> None:
    with pytest.raises(ValidationError, match="tool names cannot be blank"):
        _PluginAgentDocument.model_validate({
            "schema_version": 1,
            "agent_type": "subagent",
            "description": "Reads files.",
            key: [name],
        })
