"""Enter on a setting the managed config sets opens it read-only, with its layers and why."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.slash_command._config_fixtures import field, fields_read

_LAYERS = [("managed-toml", True), ("user-toml", False), ("default", False)]
handshake = {
    "config/fields/read": fields_read(
        field("enable_telemetry", "bool", True, layers=_LAYERS)
    )
}

# Open the row, then try to type, Tab and save: nothing is written.
timeline: Timeline = ["/config\r", "\r", "x", "\t", "\r", take_snapshot()]
screen_contains = (
    "Set by your administrator.",
    "You can't change it here.",
    "Managed config",
    "Esc back",
)
screen_excludes = ("Save to",)
