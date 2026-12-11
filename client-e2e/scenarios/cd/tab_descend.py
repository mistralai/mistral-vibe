"""Tab on a folder moves into it and keeps the list open on its subfolders."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.cd._dirs import CLIENT_ARGS, REQUEST_METHODS, handshake

handshake = handshake()
client_args = CLIENT_ARGS
request_methods = REQUEST_METHODS
screen_contains = ("/ cd alpha/", "alpha/one/", "alpha/two/")
screen_excludes = ("beta/",)

timeline: Timeline = ["/cd a", "\t"]
