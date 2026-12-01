"""Ctrl+X, Left reaches the mode on the input box's border; Enter opens the mode picker, where Enter switches and saves the default."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_CTRL_X = "\x18"
_LEFT = "\x1b[D"
_DOWN = "\x1b[B"

request_methods = {"session/approvalPolicy/update", "config/write"}
timeline: Timeline = [_CTRL_X, _LEFT, "\r", take_snapshot("picker"), _DOWN, "\r"]
screen_contains = ("smart approve",)
screen_excludes = ("Select Mode",)
