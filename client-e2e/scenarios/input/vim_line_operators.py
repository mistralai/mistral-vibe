"""Vim `d`, `y` and `c` with `j`, `k`, `G` and `gg` take whole lines."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "alpha",
    ESC,
    f"obeta{ESC}ogamma{ESC}odelta{ESC}",
    # `dj` from the first line deletes it and the next one.
    "ggdj",
    # `yk` from the last line yanks both lines and `P` puts them above the first.
    "GykP",
    # `cG` from the third line changes it and the rest into one line.
    f"2jcGomega{ESC}",
]

screen_rows = {35: "> gamma", 36: "  delta", 37: "  omega"}
screen_excludes = ("INSERT", "alpha", "beta")
