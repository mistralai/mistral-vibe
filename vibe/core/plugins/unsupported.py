"""The parts of a plugin that Vibe does not support yet (DSK-2284).

Vibe Work runs a plugin's Views, the MCP Apps of its own MCP servers and its
volumes; Vibe does not yet, except the MCP Apps of a client that renders them
(Vibe Desktop, DSK-2287: it declares ``mcpServerApps`` at ``initialize``). (Its
starter prompt is supported: the Plugins page's "Try in chat" starts with it,
DSK-2397.) The plugin still loads with its other
parts. These are only read from the plugin's files, so the Plugins
page can say which parts are not supported, and the model does not call a tool
that does not exist (``render_<view>``) or promise a UI the user will not see.
They are read as le-chat reads them for a library plugin not yet downloaded
(``ts/packages/le-chat-server/src/services/plugins/plugin-unsupported-parts.ts``),
so its row says the same parts before and after the download.

Reading never fails: a part whose file is missing or malformed is not reported.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from pathlib import Path
import re
from stat import S_ISREG
from typing import TYPE_CHECKING, Literal

from vibe.core.plugins.views import plugin_views

if TYPE_CHECKING:
    from vibe.core.plugins._native import PluginDescriptor

logger = logging.getLogger(__name__)

type UnsupportedPart = Literal["view", "mcp_app", "volumes"]

_MCP_CONFIG = Path("mcp.json")
_MCP_MANIFEST = Path("ai.mistral.vibe") / "mcp-manifest.json"
_MCP_CONFIG_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
_MCP_SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_RESERVED_ENV_NAMES = frozenset({"PLUGIN_ROOT", "PLUGIN_DATA"})
_PLUGIN_CWD_ROOTS = ("${PLUGIN_ROOT}", "${PLUGIN_DATA}")
_UI_URI_SCHEME = "ui://"
# le-chat reads at most 64 MiB of a package's catalog files and lists a larger
# package with no parts (MAX_PLUGIN_CATALOG_SOURCE_BYTES in
# ts/packages/le-chat-server/src/services/harness/features/plugins/vibe-work-plugins.ts).
# Here each file read, mcp.json and the manifest, is held to it on its own: the
# manifest is by far the largest of them.
_MAX_PLUGIN_FILE_BYTES = 64 * 1024 * 1024
# A manifest can inline its apps' HTML, and this runs at every session start
# and Plugins listing: each version of a manifest is parsed once.
_MANIFEST_CACHE_SIZE = 32


def unsupported_parts(plugin: PluginDescriptor) -> list[UnsupportedPart]:
    """The parts the plugin ships that Vibe does not support yet.

    A listing drops the ones its client runs
    (``ClientCapabilities.supported_plugin_parts``).
    Never raises: a plugin's files are not trusted (a synced plugin is someone
    else's), and this runs at every session start and Plugins page listing.
    """
    try:
        return _parts(plugin, has_views=bool(plugin_views(plugin.root)))
    except Exception:
        logger.warning(
            "Could not read the parts of plugin %r", plugin.name, exc_info=True
        )
        return []


def unsupported_note(
    plugin: PluginDescriptor, *, supported: frozenset[UnsupportedPart] = frozenset()
) -> str | None:
    """What the model is told of those parts, or None when there are none."""
    try:
        views = [name for name, _ in plugin_views(plugin.root)]
        parts = [
            part
            for part in _parts(plugin, has_views=bool(views))
            if part not in supported
        ]
    except Exception:
        logger.warning(
            "Could not read the parts of plugin %r", plugin.name, exc_info=True
        )
        return None
    if not parts:
        return None
    sentences: list[str] = []
    if "view" in parts:
        listed = ", ".join(f"`{name}`" for name in views)
        sentences.append(
            f"its Views ({listed}): the `render_*` tools that show them do not "
            "exist here, so do not call them"
        )
    if "mcp_app" in parts:
        sentences.append(
            "the interactive UI (MCP Apps) of its MCP server's tools: the tools "
            "run, so give the user their result as text"
        )
    if "volumes" in parts:
        sentences.append("its volumes, which are not mounted")
    return (
        "Not supported in this app for now: "
        + "; ".join(sentences)
        + ". If the user asks for these parts, tell them they are not supported "
        "here for now."
    )


def _parts(plugin: PluginDescriptor, *, has_views: bool) -> list[UnsupportedPart]:
    found: dict[UnsupportedPart, bool] = {
        "view": has_views,
        "mcp_app": _has_mcp_app(plugin.root),
        "volumes": plugin.has_volumes,
    }
    return [part for part, present in found.items() if present]


def _has_mcp_app(root: Path) -> bool:
    """Whether a tool of one of the plugin's MCP servers has a ``ui://`` app.

    Read as le-chat reads it for its library list, so a library plugin's row
    reads the same before and after its download (DSK-2542): a server counts
    when le-chat keeps it from ``mcp.json`` and the build-time MCP manifest
    lists it, as Vibe Work runs no other, and only a tool whose ``_meta``
    points at a UI resource counts, as Vibe Work shows nothing for a resource
    no tool uses.
    """
    declared = _le_chat_mcp_servers(root)
    if not declared:
        return False
    try:
        found = _plugin_file(root, _MCP_MANIFEST)
        if found is None:
            return False
        path, stat = found
        with_apps = _servers_with_apps(path, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return False
    return not declared.isdisjoint(with_apps)


def _decode_as_le_chat(raw: bytes) -> str:
    """Strict UTF-8 without a leading BOM, as le-chat's ``TextDecoder("utf-8",
    { fatal: true })``: ``json.loads`` on bytes would also take UTF-16 and
    UTF-32, which le-chat refuses. Raises UnicodeDecodeError, a ValueError.
    """
    return raw.decode("utf-8-sig")


def _plugin_file(root: Path, relative: Path) -> tuple[Path, os.stat_result] | None:
    """The file, resolved, if it is a regular file inside the plugin root and
    within the size bound: a symlink to a device or a FIFO would never finish
    reading, at every session start.
    """
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root.resolve(strict=True)):
        return None
    stat = path.stat()
    if not S_ISREG(stat.st_mode) or stat.st_size > _MAX_PLUGIN_FILE_BYTES:
        return None
    return path, stat


@functools.lru_cache(maxsize=_MANIFEST_CACHE_SIZE)
def _servers_with_apps(path: Path, size: int, mtime_ns: int) -> frozenset[str]:
    """The manifest's servers that have a tool with an app.

    ``size`` and ``mtime_ns`` only key the cache: they change when the file
    does, save a rewrite of the same size within the clock's resolution. A
    read error is not cached.
    """
    del size, mtime_ns
    raw = path.read_bytes()
    if _UI_URI_SCHEME.encode() not in raw:
        return frozenset()
    try:
        document = json.loads(_decode_as_le_chat(raw))
    except (ValueError, RecursionError):
        return frozenset()
    servers = document.get("servers") if isinstance(document, dict) else None
    if not isinstance(servers, dict):
        return frozenset()
    return frozenset(
        name for name, server in servers.items() if _server_has_app(server)
    )


def _server_has_app(server: object) -> bool:
    if not isinstance(server, dict):
        return False
    return any(_tool_has_app(tool) for tool in _list(server.get("tools")))


def _tool_has_app(tool: object) -> bool:
    meta = tool.get("_meta") if isinstance(tool, dict) else None
    if not isinstance(meta, dict):
        return False
    ui = meta.get("ui")
    nested = ui.get("resourceUri") if isinstance(ui, dict) else None
    return _is_ui_uri(nested) or _is_ui_uri(meta.get("ui/resourceUri"))


def _is_ui_uri(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(_UI_URI_SCHEME)
        and value.strip() != _UI_URI_SCHEME
    )


def _list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _le_chat_mcp_servers(root: Path) -> frozenset[str]:
    """The servers le-chat keeps from the plugin's ``mcp.json``.

    ``parsePluginMcpConfig`` in
    ``ts/packages/le-chat-server/src/services/harness/features/plugins/runtime/plugin-mcp-launch.ts``:
    stdio servers with a valid name, command, cwd and env, the others skipped;
    none when the file does not parse. Vibe's own loader is stricter in places
    (it requires ``$schema``), but this note must match le-chat's library list.
    """
    try:
        found = _plugin_file(root, _MCP_CONFIG)
        if found is None:
            return frozenset()
        document = json.loads(_decode_as_le_chat(found[0].read_bytes()))
    except (OSError, ValueError, RecursionError):
        return frozenset()
    if (
        not isinstance(document, dict)
        or set(document) - {"$schema", "mcpServers"}
        or document.get("$schema", _MCP_CONFIG_SCHEMA) != _MCP_CONFIG_SCHEMA
        or not isinstance(document.get("mcpServers"), dict)
    ):
        return frozenset()
    return frozenset(
        name
        for name, server in document["mcpServers"].items()
        if _MCP_SERVER_NAME.fullmatch(name) and _is_le_chat_stdio_server(server)
    )


def _is_le_chat_stdio_server(server: object) -> bool:
    if not isinstance(server, dict) or set(server) - {
        "type",
        "command",
        "args",
        "env",
        "cwd",
    }:
        return False
    command = server.get("command")
    args = server.get("args", [])
    env = server.get("env", {})
    return (
        server.get("type") == "stdio"
        and isinstance(command, str)
        and _is_plugin_command(command)
        and isinstance(args, list)
        and all(isinstance(arg, str) for arg in args)
        and isinstance(env, dict)
        and all(isinstance(value, str) for value in env.values())
        and not any(key.upper() in _RESERVED_ENV_NAMES for key in env)
        and ("cwd" not in server or _is_plugin_cwd(server["cwd"]))
    )


def _is_plugin_command(command: str) -> bool:
    if command.startswith("./"):
        return ".." not in command[2:].split("/")
    return bool(command) and not (
        "/" in command or "\\" in command or command in {".", ".."}
    )


def _is_plugin_cwd(cwd: object) -> bool:
    if not isinstance(cwd, str):
        return False
    rooted = cwd.startswith("./") or any(
        cwd == root or cwd.startswith(f"{root}/") for root in _PLUGIN_CWD_ROOTS
    )
    return rooted and ".." not in cwd.split("/")
