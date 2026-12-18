"""Registry re-export: the builtin command data lives in a neutral module the
app-server (which must not import the ACP SDK) shares with this package.
"""

from __future__ import annotations

from vibe.core.commands.builtin_registry import (
    AcpCommand,
    AcpCommandKind,
    AcpCommandRegistry,
    _build_commands,
)

__all__ = ["AcpCommand", "AcpCommandKind", "AcpCommandRegistry", "_build_commands"]
