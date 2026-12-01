"""Collapsed, the loop manager keeps to half the terminal, so a long list of loops scrolls."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.loops.manager_expand import handshake
from scenarios.rail._fixtures import CTRL_X, SETUP

__all__ = ["handshake"]

timeline: Timeline = [*SETUP, CTRL_X, "o"]

screen_contains = ("Watch 00", "Ctrl+F expand  Esc close")
screen_excludes = ("Watch 23",)
