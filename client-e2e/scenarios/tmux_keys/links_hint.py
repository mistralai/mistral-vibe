"""Inside tmux 3.4+ without the `hyperlinks` feature and with mouse capture off, a one-time startup warning names the `~/.tmux.conf` line that lets the terminal open links (VIBE-6357)."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.tmux_keys._fake_tmux import TMUX_NO_HYPERLINKS_ENV

_CONFIG = {"enableMouseCapture": False}

env = TMUX_NO_HYPERLINKS_ENV
handshake = {
    "config/read": {"config": _CONFIG},
    "runtime/read": {"runtime": {"config": _CONFIG}},
}
mouse_tracking = False
timeline: Timeline = [take_snapshot()]
screen_contains = (
    "Warnings",
    "tmux hides link URLs from your terminal",
    "'*:hyperlinks'",
    "/raw",
)
screen_excludes = ("`", "Shift+Enter sends the prompt", "The mouse wheel scrolls")
