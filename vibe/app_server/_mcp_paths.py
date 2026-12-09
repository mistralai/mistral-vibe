"""Where the app server keeps its MCP servers' tool descriptors on disk."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema


def mcp_descriptor_cache_root(config: VibeConfigSchema) -> Path:
    """The configured servers' descriptors, shared by sessions and the
    sessionless local MCP tools.
    """
    return _descriptors(config) / "unified"


def plugin_mcp_descriptor_cache_root(config: VibeConfigSchema) -> Path:
    """Plugin servers' descriptors, apart: they are discovered under private
    aliases that must not collide with the configured servers'.
    """
    return _descriptors(config) / "plugins"


def _descriptors(config: VibeConfigSchema) -> Path:
    return (
        Path(config.session_logging.save_dir).expanduser().resolve().parent
        / "mcp-descriptors"
    )
