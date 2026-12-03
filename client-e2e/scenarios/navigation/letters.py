"""Ctrl+X leads the model, thinking level, mode, cwd and context with their letters; `a` opens the mode picker."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_CTRL_X = "\x18"

timeline: Timeline = [_CTRL_X, take_snapshot("letters"), "a"]
screen_contains = ("Select Mode",)
