"""Which calls the gate asks about, by the runtime's tool ID."""

from __future__ import annotations

import pytest

from vibe.app_server.approvals._tools import ToolGate, gated_tool, provided_tool_mode


@pytest.mark.parametrize(
    ("tool_id", "builtin", "gate", "route"),
    [
        ("file_system.bash", True, ToolGate.BUILTIN, "file_system.bash"),
        ("file_system.search_replace", True, ToolGate.BUILTIN, "file_system.edit"),
        ("process.start", True, ToolGate.BUILTIN, "process.start"),
        ("process.output", True, ToolGate.NEVER, "process.output"),
        ("agents.spawn", True, ToolGate.NEVER, "agents.spawn"),
        (
            "builtin.auth.request_sign_in",
            True,
            ToolGate.NEVER,
            "builtin.auth.request_sign_in",
        ),
        ("file_system.delete_tree", True, ToolGate.UNKNOWN, "file_system.delete_tree"),
        ("ui.ask_user_question", False, ToolGate.NEVER, "ui.ask_user_question"),
        ("github.create_issue", False, ToolGate.PROVIDED, "github.create_issue"),
        ("vibe.todo", False, ToolGate.PROVIDED, "vibe.todo"),
        ("agents.spawn", False, ToolGate.PROVIDED, "agents.spawn"),
        ("process.stop", False, ToolGate.PROVIDED, "process.stop"),
    ],
)
def test_each_tool_id_has_one_gate(
    tool_id: str, builtin: bool, gate: ToolGate, route: str
) -> None:
    tool = gated_tool(tool_id, builtin=builtin)

    assert (tool.gate, tool.route) == (gate, route)


def test_a_provided_mode_is_its_group_s_or_its_own() -> None:
    modes = {"client": "allow", "vibe": {"scratchpad": "allow"}}

    assert provided_tool_mode("client.read", modes, "ask") == "allow"
    assert provided_tool_mode("vibe.scratchpad", modes, "ask") == "allow"
    assert provided_tool_mode("vibe.todo", modes, "ask") == "ask"
    assert provided_tool_mode("github.issue", modes, "ask") == "ask"
