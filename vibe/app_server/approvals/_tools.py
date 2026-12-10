"""Which tool calls Vibe gates, by the runtime's stable tool ID.

The table is explicit: a builtin Vibe has not classified asks the user rather
than running, so a runtime that gains a tool never gains an unapproved one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Literal

from vibe.app_server._unified_permissions import (
    PROCESS_UNGATED_BUILTINS,
    RUST_BUILTIN_TOOL_SOURCES,
)

type ToolMode = Literal["allow", "ask", "deny", "classify"]
type ProvidedToolModes = Mapping[str, ToolMode | Mapping[str, ToolMode]]
"""A provided group's mode, or one mode per tool name of the group."""


class ToolGate(StrEnum):
    NEVER = auto()
    """Never asked: the call cannot widen what the Session may do."""
    BUILTIN = auto()
    """A runtime builtin Vibe's rules judge, under the builtin's mode."""
    PROVIDED = auto()
    """An MCP, connector, plugin, client or Vibe tool: its group's mode, then the rules."""
    UNKNOWN = auto()
    """A builtin Vibe does not know: the user decides."""


@dataclass(frozen=True, slots=True)
class GatedTool:
    gate: ToolGate
    route: str
    """The ID Vibe's rules and grants use: the tool ID, or the builtin it aliases."""


# The builtins Vibe's permission rules judge: the resolver's own table.
_GATED_BUILTINS = frozenset(RUST_BUILTIN_TOOL_SOURCES) - PROCESS_UNGATED_BUILTINS

_BUILTIN_ALIASES = {"file_system.search_replace": "file_system.edit"}

# A process read or stop only observes or revokes a process the start gate
# allowed (the resolver's own table). Starting an agent and signing in are
# allowed by default today, and the rest coordinate the agent tree or pause the
# agent.
_NEVER_GATED_BUILTINS = PROCESS_UNGATED_BUILTINS | frozenset({
    "self.wait",
    "self.sleep",
    "agents.list",
    "agents.list_configs",
    "agents.spawn",
    "agents.send_message",
    "agents.interrupt",
    "subagent.list",
    "subagent.spawn",
    "subagent.send_message",
    "subagent.interrupt",
    "subagent.wait",
    "subagent.stop",
    "builtin.auth.request_sign_in",
    "builtin.auth.list_unauthenticated_sources",
})

# Asking the user is the escalation channel itself: gating it would open an
# approval just to ask a question.
_NEVER_GATED_PROVIDED = frozenset({"ui.ask_user_question"})


TOOL_NAME_ALIASES: Mapping[str, str] = {
    "file_system.read_file": "read_file",
    "file_system.write_file": "write_file",
    "file_system.edit": "edit",
    "file_system.bash": "bash",
    "skill.read": "skill",
    "vibe.web_fetch": "web_fetch",
    "vibe.web_search": "web_search",
}
"""The name Vibe knows a builtin by, from its stable runtime ID."""


def vibe_tool_name(tool_id: str) -> str:
    """The name Vibe and the classifier know a tool by, from its stable ID."""
    route = _BUILTIN_ALIASES.get(tool_id, tool_id)
    return TOOL_NAME_ALIASES.get(route, route)


def gated_tool(tool_id: str, *, builtin: bool) -> GatedTool:
    """Classify one call by its stable tool ID, e.g. ``file_system.bash``.

    ``builtin`` says whether the runtime runs the tool itself. A provided tool's
    ID has the same ``group.tool`` form, so the ID alone cannot tell an MCP
    group named ``agents`` from the runtime's own agent tools.
    """
    if not builtin:
        if tool_id in _NEVER_GATED_PROVIDED:
            return GatedTool(ToolGate.NEVER, tool_id)
        return GatedTool(ToolGate.PROVIDED, tool_id)
    route = _BUILTIN_ALIASES.get(tool_id, tool_id)
    if route in _NEVER_GATED_BUILTINS:
        return GatedTool(ToolGate.NEVER, route)
    if route in _GATED_BUILTINS:
        return GatedTool(ToolGate.BUILTIN, route)
    return GatedTool(ToolGate.UNKNOWN, route)


def pinned_provided_mode(route: str, modes: ProvidedToolModes) -> ToolMode | None:
    """The explicitly pinned mode of one provided tool, or ``None`` if unpinned."""
    group, _, tool = route.partition(".")
    mode = modes.get(group)
    if isinstance(mode, Mapping):
        return mode.get(tool)
    return mode


def provided_tool_mode(
    route: str, modes: ProvidedToolModes, default: ToolMode
) -> ToolMode:
    """The mode of one provided tool: its group's, or its own within the group."""
    return pinned_provided_mode(route, modes) or default


__all__ = [
    "TOOL_NAME_ALIASES",
    "GatedTool",
    "ProvidedToolModes",
    "ToolGate",
    "ToolMode",
    "gated_tool",
    "pinned_provided_mode",
    "provided_tool_mode",
    "vibe_tool_name",
]
