"""Paging through a short settings list never skips unseen rows above the details."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from scenarios.slash_command._config_fixtures import field, fields_read

handshake = {
    "config/fields/read": fields_read(
        *(field(f"setting_{index:02}", "bool", True) for index in range(30))
    )
}

_PAGE_DOWN = "\x1b[6~"

timeline: Timeline = [resize(24, 98), "/config\r", _PAGE_DOWN, _PAGE_DOWN]
screen_contains = ("setting_08", "setting_14")
screen_excludes = ("setting_15",)
