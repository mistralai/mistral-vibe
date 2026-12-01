"""A plugin's hook can be opened in the editor but not edited or deleted here."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS
from e2e.app_server.scenario import Timeline
from scenarios.hooks_command._data import listed

handshake = {"hooks/list": listed()}
request_methods = METHODS

_END = "\x1b[F"
timeline: Timeline = ["/hooks\r", _END, "e", "x"]

screen_contains = ("guard-kit:deny", "↑↓/jk navigate  o open file  n new")
screen_excludes = ("Edit hook", "Delete hook")
