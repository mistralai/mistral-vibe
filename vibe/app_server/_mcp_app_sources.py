"""Whose MCP server a session runs under a name, for that server's MCP Apps.

One rule for every use: the effect of a call naming its app, and the app's
``session/mcpApp/*`` requests. It reads the merged catalog the session's
Runtime was configured with, so a name is the plugin's or the user's exactly
as the Runtime routes it: a configured entry wins the name over a plugin's,
even disabled, and a plugin server counts only while the session pins it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from mistralai_vibe_local_harness.vibe._mcp_apps import (
    MCPAppServer,
    mcp_app_fingerprint,
)
from vibe.app_server._session_backend_port import (
    ResolvedMCPCatalog,
    ResolvedMCPServerConfig,
)
from vibe.app_server.protocol import (
    McpAppPluginSource,
    McpAppServerSource,
    McpAppSource,
)

if TYPE_CHECKING:
    from vibe.app_server._plugin_mcp import PluginMCPCatalog


class PluginSourceRoots(Protocol):
    def source_root(self, session_id: str, plugin_name: str) -> Path | None: ...


class ContactedServer(MCPAppServer, Protocol):
    """The config of the server the Runtime contacts for a request."""

    @property
    def name(self) -> str: ...


@dataclass(slots=True)
class McpAppSources:
    """The app source of each server name in one session's merged MCP catalog.

    Each callable reads the session's current state, which a config reload or
    a ``plugin/reload`` replaces.
    """

    merged_catalog: Callable[[], ResolvedMCPCatalog]
    plugin_mcp: Callable[[], PluginMCPCatalog]
    plugin_provider: Callable[[], PluginSourceRoots | None]
    # The plugins the session runs now: one it no longer pins serves no app.
    pinned_plugin_names: Callable[[], frozenset[str]]
    session_id: str

    def source(self, server_name: str) -> McpAppSource | None:
        """Whose server ``server_name`` is, or None if it serves no app here.

        None for a name the catalog does not run (a connector, an unknown or
        disabled server) and for a plugin the session no longer pins.
        """
        server = self._configured(server_name)
        if server is None:
            return None
        return self._source_of(server, mcp_app_fingerprint(server))

    def contacted_source(self, contacted: ContactedServer) -> McpAppSource | None:
        """Whose server a request reaches, from the config the Runtime contacts.

        None, as for ``source``, and also when that config is not the one this
        session's catalog runs under its name: a config reload has replaced
        one and not yet the other, so the request cannot be named for sure.
        """
        server = self._configured(contacted.name)
        if server is None:
            return None
        fingerprint = mcp_app_fingerprint(contacted)
        if mcp_app_fingerprint(server) != fingerprint:
            return None
        return self._source_of(server, fingerprint)

    def _configured(self, server_name: str) -> ResolvedMCPServerConfig | None:
        server = next(
            (
                server
                for server in self.merged_catalog().servers
                if server.name == server_name
            ),
            None,
        )
        return None if server is None or server.disabled else server

    def _source_of(
        self, server: ResolvedMCPServerConfig, fingerprint: str
    ) -> McpAppSource | None:
        # A project plugin ships in the repository and was never installed:
        # its app's origin is its server's, as a config server's is.
        if server.authorization.owner == "plugin" and not server.project_plugin:
            return self._plugin_source(server.name)
        # Computed per request, as the Runtime does: it resolves paths on
        # disk, which an upgrade moves without changing the config.
        return McpAppServerSource(server=server.name, fingerprint=fingerprint)

    def plugin_name(self, server_name: str) -> str | None:
        """The plugin whose own server the session runs as ``server_name``.

        Any plugin's, installed or shipped in the project, pinned now or not:
        it names whose calls they were, not whose app may serve them. None for
        a name the catalog does not run or that a config entry won.
        """
        server = next(
            (
                server
                for server in self.merged_catalog().servers
                if server.name == server_name
            ),
            None,
        )
        if server is None or server.authorization.owner != "plugin":
            return None
        entry = self.plugin_mcp().entry(server_name)
        return None if entry is None else entry.plugin_name

    def _plugin_source(self, server_name: str) -> McpAppPluginSource | None:
        entry = self.plugin_mcp().entry(server_name)
        if entry is None:
            return None
        root = self._pinned_root(entry.plugin_name)
        if root is None:
            return None
        return McpAppPluginSource(
            plugin_name=entry.plugin_name, plugin_root=str(root.absolute())
        )

    def _pinned_root(self, plugin_name: str) -> Path | None:
        """The install folder this session pinned ``plugin_name`` from."""
        # Recorded at pin: stable across updates, distinct per install, None once unpinned.
        provider = self.plugin_provider()
        if provider is None or plugin_name not in self.pinned_plugin_names():
            return None
        return provider.source_root(self.session_id, plugin_name)


__all__ = ["ContactedServer", "McpAppSources", "PluginSourceRoots"]
