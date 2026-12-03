"""Inside tmux with its default settings, a startup warning names the `~/.tmux.conf` lines Shift+Enter needs (VIBE-5828)."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.tmux_keys._fake_tmux import TMUX_DEFAULTS_ENV

env = TMUX_DEFAULTS_ENV
timeline: Timeline = [take_snapshot()]
screen_contains = (
    "Warnings",
    "Shift+Enter sends the prompt in tmux",
    "'*:extkeys'",
    "restart",
    "Ctrl+J",
)
screen_excludes = ("`", "tmux has mouse off", "csi-u")
