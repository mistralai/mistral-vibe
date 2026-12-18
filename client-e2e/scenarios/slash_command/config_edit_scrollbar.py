"""Drag the config choice scrollbar to reveal models beyond the first viewport."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

models = [
    {
        "name": f"model-{index}",
        "alias": f"model-{index}",
        "thinking": "off",
        "supportsImages": False,
        "displayName": f"Model {index}",
    }
    for index in range(30)
]
handshake = {
    "config/read": {"config": {"models": models}},
    "runtime/read": {"runtime": {"config": {"models": models}}},
}

screen_contains = ("Model 28",)
screen_excludes = ("Model 29", "default (currently")
timeline: Timeline = [
    "/config\r",
    "\r",
    "\x1b[<0;118;9M",
    "\x1b[<32;118;30M",
    "\x1b[<0;118;30m",
    "\x1b[<65;100;18M",
    "\x1b[<64;100;18M",
]
