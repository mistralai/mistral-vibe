"""With `mouse off` and the Shift+Enter settings missing, one Ctrl+X then `h` removes both tmux warnings (VIBE-5828)."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.tmux_keys._fake_tmux import TMUX_MOUSE_OFF_DEFAULTS_ENV

_CTRL_X = "\x18"

env = TMUX_MOUSE_OFF_DEFAULTS_ENV
mouse_tracking = False
request_methods = {"telemetry/record"}
# The `x` settles once the warnings have mounted, so Ctrl+X answers shown warnings.
timeline: Timeline = ["x", _CTRL_X, "h"]
screen_contains = ("> x",)
screen_excludes = (
    "Warnings",
    "Shift+Enter sends the prompt",
    "The mouse wheel scrolls",
    "> xh",
)
