"""In the mode picker, `s` switches the session without saving the default: no `config/write` goes out."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"
_LEFT = "\x1b[D"
_DOWN = "\x1b[B"

request_methods = {"session/approvalPolicy/update", "config/write"}
timeline: Timeline = [_CTRL_X, _LEFT, "\r", _DOWN, "s"]
screen_contains = ("smart approve",)
screen_excludes = ("Select Mode",)
