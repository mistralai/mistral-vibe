"""A short terminal shows the enlarge hint instead of an editor clipped to zero rows."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from scenarios.slash_command._config_fixtures import field, fields_read

handshake = {"config/fields/read": fields_read(field("api_timeout", "float", 720.0))}

timeline: Timeline = [resize(14, 80), "/config\r", "\r"]
screen_contains = ("Enlarge terminal to edit this setting",)
screen_excludes = ("Save to",)
