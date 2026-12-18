"""What an MCP stdio server of a client's session starts with, when its config
does not say: the session folder and the client's values of the variables the
MCP SDK passes on. The session's own servers and the discovery of its
plugins' servers both take them from here, so the two never start a server
differently.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vibe.utils.session_environment import SessionEnvironment


@dataclass(frozen=True, slots=True)
class MCPStdioDefaults:
    """Where an MCP stdio server of a client's session starts, and the
    variables it inherits, when its config does not say.
    """

    cwd: Path
    env: Mapping[str, str]

    def env_for(self, server_env: Mapping[str, str]) -> dict[str, str]:
        """The variables a server whose config sets ``server_env`` starts with.

        The SDK merges them over its own copy of the variables it passes on,
        under its spelling: on Windows a config ``Path`` would sit beside the
        client's ``PATH`` instead of replacing it.
        """
        return {**self.env, **sdk_inherited_spelling(server_env)}

    def search_path_for(self, server_env: Mapping[str, str]) -> str | None:
        """The ``PATH`` such a server starts with, which its command is looked
        up on: the MCP SDK and ``CreateProcess`` would search this process's on
        Windows. ``None`` when neither the client nor the config sets one: the
        server then inherits this process's, so its own search is the right one.
        """
        return self.env_for(server_env).get("PATH")


def mcp_stdio_defaults(
    environment: SessionEnvironment | None, cwd: Path | None
) -> MCPStdioDefaults | None:
    """The session folder ``cwd`` and the client's values of the variables an
    MCP stdio server inherits, for a session with an ``environment`` of its own.

    Without one the process's apply: its folder, and its values of those
    variables, which the MCP SDK passes on (``get_default_environment``).
    """
    if environment is None or cwd is None:
        return None
    from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS

    # Windows variable names ignore case: ``Path`` is ``PATH`` there.
    fold = str.upper if sys.platform == "win32" else str
    wanted = {fold(name): name for name in DEFAULT_INHERITED_ENV_VARS}
    inherited = {
        wanted[fold(name)]: value
        for name, value in environment.vars.items()
        if fold(name) in wanted
    }
    return MCPStdioDefaults(cwd=cwd, env=inherited)


def sdk_inherited_spelling(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` with each variable the MCP SDK passes on to a stdio server
    renamed to the SDK's spelling, where names ignore case (Windows).
    """
    if sys.platform != "win32":
        return dict(env)
    from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS

    spelling = {name.upper(): name for name in DEFAULT_INHERITED_ENV_VARS}
    return {spelling.get(name.upper(), name): value for name, value in env.items()}


__all__ = ["MCPStdioDefaults", "mcp_stdio_defaults", "sdk_inherited_spelling"]
