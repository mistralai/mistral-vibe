"""tmux's default `extended-keys-format xterm` sends Shift+Enter as `CSI 27;2;13~`, which starts a new line instead of sending the prompt (VIBE-5828)."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_XTERM_SHIFT_ENTER = "\x1b[27;2;13~"

timeline: Timeline = ["first", _XTERM_SHIFT_ENTER, "second"]
screen_contains = ("> first", "  second")
