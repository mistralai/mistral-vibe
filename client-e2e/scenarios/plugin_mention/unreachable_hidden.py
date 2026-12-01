"""`@` offers only the plugins `plugin_catalog/read` marks `mentionable`."""

from __future__ import annotations

from e2e.app_server.plugins import mentionable_plugins
from e2e.app_server.scenario import Timeline

handshake = {"plugin_catalog/read": mentionable_plugins()}

screen_contains = ("devtools", "Dev Tools · Lint, format and review helpers.", "docs")
screen_excludes = ("legacy", "clashing")

timeline: Timeline = ["ask @"]
