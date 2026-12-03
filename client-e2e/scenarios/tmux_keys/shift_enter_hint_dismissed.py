"""Ctrl+X then `h` removes the tmux Shift+Enter warning, and the box with it when it was the only one (VIBE-5828)."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.tmux_keys._fake_tmux import TMUX_DEFAULTS_ENV

_CTRL_X = "\x18"

env = TMUX_DEFAULTS_ENV
# The `x` settles once the warning has mounted, so Ctrl+X answers a shown warning.
timeline: Timeline = ["x", _CTRL_X, "h"]
screen_contains = ("> x",)
screen_excludes = ("Warnings", "Shift+Enter sends the prompt", "> xh")
