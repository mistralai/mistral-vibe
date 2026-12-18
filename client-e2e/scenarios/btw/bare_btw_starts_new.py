"""After Esc, a bare /btw starts a new thread rather than reopening the last one, whose row stays."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = ["/btw is the parser tested?\r", "\x1b[27u", "/btw\r"]

screen_contains = ("Esc back",)
screen_excludes = ("> is the parser tested?", "Yes, the tests cover it.")
