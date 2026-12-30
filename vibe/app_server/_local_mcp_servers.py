"""The user's local MCP servers as a settings screen lists them.

``mcp_local/servers/list`` lists the servers ``mcp_local/tools/*`` serves, the
user's own config's and their local plugins', each with where it is declared,
its state and why it failed.

It sends no server's settings: no command line, argument, URL, environment
value or header. Those can hold credentials, and a settings screen that only
lists the servers needs none of them. The one exception is a program its
search path does not find: its error names that program, without arguments,
and, for a relative path, its working folder.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Final, Literal

from pydantic import Field

from vibe.app_server._model import ProtocolModel
from vibe.core.config import MCPServer
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.project import layer_declares_mcp_server
from vibe.core.utils.matching import harness_mcp_server_prefix, namespace_excluded

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import MCPRouteSnapshot
    from vibe.core.config.layer import ConfigLayer, RawConfig

SERVERS_LIST_METHOD: Final = "mcp_local/servers/list"

# A server not run on this connection yet, or still starting.
STARTING: Final = "starting"

type LocalMCPServerOrigin = Literal[
    "user", "plugin", "organization", "environment", "other"
]


class LocalMCPServersListParams(ProtocolModel):
    # Start the servers that are not running yet and wait for them, each up to
    # its startup timeout, to report each as it is now. Left out, what is
    # already known, starting nothing.
    wait: bool = False


class LocalMCPServer(ProtocolModel):
    name: str
    transport: Literal["stdio", "http", "streamable-http"]
    # Where the server is declared: ``user`` is the user's own config file.
    origin: LocalMCPServerOrigin
    plugin_name: str | None = None
    # ``disabled`` when Vibe's config turns it off (``disabled = true``), for
    # Code and Work. Otherwise ``starting`` until it has run on this
    # connection, which a list with ``wait`` does, then the harness's state:
    # ``enabled`` or ``connected`` when its tools can be called, ``needs_auth``
    # or ``unavailable``. Clients show a state they do not know as it is.
    status: str
    # Why it is ``unavailable``, in one of three forms: a failure's code, such
    # as ``mcp_timeout`` or ``mcp_transport_failed``; for a command its search
    # path does not find, the harness's English message naming it, which tells
    # the user what to install; or, when the server refused its credentials,
    # the English sentence ``authentication was rejected``. Clients show a
    # value they do not map as it is.
    error: str | None = None


class LocalMCPServersListResponse(ProtocolModel):
    # ``enable_mcp``: off, no server runs and none is listed.
    enabled: bool
    servers: list[LocalMCPServer] = Field(default_factory=list)


def project_local_mcp_servers(
    servers: Sequence[tuple[MCPServer, LocalMCPServerOrigin, str | None]],
    snapshot: MCPRouteSnapshot | None,
    *,
    waited: bool,
    enabled_tools: Sequence[str] = (),
    disabled_tools: Sequence[str] = (),
) -> list[LocalMCPServer]:
    """``servers`` (each with where it is declared and its plugin) as the
    settings screen lists them, in the state ``snapshot``, this connection's,
    last saw. A server it has not seen is ``starting``, since a list that
    waits starts it, or ``unavailable`` when this list ``waited``.

    The config, not the snapshot, says whether a server is turned off (via
    ``disabled = true`` or ``enabled_tools`` / ``disabled_tools`` excluding its
    namespace): a snapshot taken before a toggle made since would contradict
    it. A server turned back on since is ``starting``, like one the snapshot
    has not seen.
    """
    from mistralai_vibe_local_harness.vibe._mcp_models import MCP_DISCOVERY_PENDING

    states = {} if snapshot is None else {s.name: s for s in snapshot.sources}
    listed: list[LocalMCPServer] = []
    for server, origin, plugin_name in servers:
        state = states.get(server.name)
        excluded = namespace_excluded(
            harness_mcp_server_prefix(server.name), enabled_tools, disabled_tools
        )
        if server.disabled or excluded:
            status, error = "disabled", None
        elif state is None:
            status, error = ("unavailable" if waited else STARTING), None
        elif state.status == "disabled" or state.error == MCP_DISCOVERY_PENDING:
            status, error = STARTING, None
        else:
            status, error = state.status, state.error
        listed.append(
            LocalMCPServer(
                name=server.name,
                transport=server.transport,
                origin=origin,
                plugin_name=plugin_name,
                status=status,
                error=error,
            )
        )
    return listed


def declaring_layer(layers: Sequence[ConfigLayer[RawConfig]], name: str) -> str | None:
    """The highest of ``layers`` declaring the server ``name``, the one whose
    entry runs, as ``mcp_servers`` merges whole entries by name. None for a
    server no layer declares, such as a plugin's.
    """
    return next(
        (
            layer.name
            for layer in reversed(layers)
            if layer_declares_mcp_server(layer, name)
        ),
        None,
    )


def server_origin(
    layer: str | None, *, writable: str, locking: frozenset[str]
) -> LocalMCPServerOrigin:
    """Where a configured server is declared, from ``declaring_layer``: the
    user's own file, the environment, the organization's config (``locking``,
    from ``locking_layers``), or another layer.
    """
    if layer == writable:
        return "user"
    if layer == EnvironmentLayer.NAME:
        return "environment"
    if layer in locking:
        return "organization"
    return "other"


__all__ = [
    "SERVERS_LIST_METHOD",
    "STARTING",
    "LocalMCPServer",
    "LocalMCPServerOrigin",
    "LocalMCPServersListParams",
    "LocalMCPServersListResponse",
    "declaring_layer",
    "project_local_mcp_servers",
    "server_origin",
]
