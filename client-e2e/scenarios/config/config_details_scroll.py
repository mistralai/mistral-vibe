"""A description longer than the details pane shows a scrollbar, and the wheel scrolls it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot
from scenarios.slash_command._config_fixtures import field, fields_read

_LONG = " ".join(f"Sentence {index} of a long description." for index in range(1, 30))
handshake = {
    "config/fields/read": fields_read({
        **field("api_timeout", "float", 720.0),
        "description": _LONG,
    })
}

_WHEEL_DOWN = "\x1b[<65;100;10M"

timeline: Timeline = [
    resize(20, 120),
    "/config\r",
    take_snapshot(),
    _WHEEL_DOWN,
    _WHEEL_DOWN,
    take_snapshot(),
]
screen_excludes = ("Default value",)
