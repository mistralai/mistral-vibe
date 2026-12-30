"""Details below the settings list take a third of the terminal height."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot
from scenarios.slash_command._config_fixtures import field, fields_read

handshake = {
    "config/fields/read": fields_read({
        **field("outside_workdir", "str", "ask"),
        "description": (
            "What happens when a file or shell tool call reaches a path outside the"
            " working directory and its added directories: 'ask' prompts for"
            " approval, 'deny' refuses the call and tells the agent why, so it keeps"
            " working. Allowlisted paths are unaffected. Override per tool with"
            " 'outside_workdir' under [tools.<name>]."
        ),
    })
}

timeline: Timeline = [resize(30, 98), "/config\r", take_snapshot()]
screen_contains = ("[tools.<name>]",)
screen_excludes = ("scroll details",)
