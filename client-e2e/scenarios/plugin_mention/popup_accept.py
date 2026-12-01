"""`@` lists the session's plugins above files, tagged and described; Tab inserts an atomic mention."""

from __future__ import annotations

from e2e.app_server.plugins import mentionable_plugins
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"plugin_catalog/read": mentionable_plugins()}
request_methods = ("plugin_catalog/read",)

expected_clipboard = "ask @devtools to lint"

timeline: Timeline = [
    "ask ",
    "@",
    take_snapshot("popup"),
    "dt",
    "\t",
    "to lint",
    take_snapshot("accepted"),
    "\x1b[18~\x19",
]
