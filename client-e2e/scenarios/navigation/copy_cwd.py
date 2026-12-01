"""Ctrl+X, Down reaches the working directory in the bottom bar; Enter copies it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"
_DOWN = "\x1b[B"
_LEFT = "\x1b[D"

timeline: Timeline = [_CTRL_X, _DOWN, _LEFT, "\r"]
screen_contains = ("Copied",)
