"""Saving below the layer a value comes from warns that the save won't change it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.slash_command._config_fixtures import field, fields_read

_LAYERS = [("project-toml", 220000), ("user-toml", 200000), ("default", 180000)]
handshake = {
    "config/fields/read": fields_read(
        field(
            "auto_compact_threshold",
            "int",
            220000,
            layers=_LAYERS,
            shadowed_by={"user-toml": "project-toml"},
        )
    )
}

# The project config sets it: Tab to the session (above it), then to the user config (below it).
timeline: Timeline = ["/config\r", "\r", "\t\t"]
screen_contains = ("Project config also sets this",)
