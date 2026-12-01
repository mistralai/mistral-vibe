"""One Backspace removes an accepted `@plugin` mention whole."""

from __future__ import annotations

from e2e.app_server.plugins import mentionable_plugins
from e2e.app_server.scenario import Timeline

handshake = {"plugin_catalog/read": mentionable_plugins()}

_BACKSPACE = "\x7f"

expected_clipboard = "ask done"

# The first Backspace takes the space the accept left, the second the mention.
timeline: Timeline = ["ask @doc", "\t", _BACKSPACE * 2, "done\x1b[18~\x19"]
