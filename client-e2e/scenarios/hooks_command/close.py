"""Esc leaves the form, then closes /hooks and gives the input box back."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS
from e2e.app_server.scenario import Timeline
from scenarios.hooks_command._data import listed

handshake = {"hooks/list": listed()}
request_methods = METHODS

_ESC = "\x1b[27u"
timeline: Timeline = ["/hooks\r", "n", _ESC, _ESC]

screen_excludes = ("Search hooks", "Hooks ·", "New hook")
