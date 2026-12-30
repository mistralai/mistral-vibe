"""Vim `dge` and `dg_` delete back to a word end and up to the last non-blank; Visual `Y`, `D` and `C` take whole lines."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "one two three",
    ESC,
    f"ofour five  {ESC}osix seven{ESC}",
    # `dge` from the last character deletes back through the end of "two": "one tw".
    "gg$dge",
    # `dg_` keeps the trailing blanks that `d$` would take, and `A.` shows them.
    f"jdg_A.{ESC}",
    # `vY` yanks the whole line and `P` puts it above.
    "jvYP",
    # `vD` deletes the whole first line, and `vC` changes the last one.
    "ggvD",
    f"GvCend{ESC}",
]

screen_rows = {35: "> four   .", 36: "  six seven", 37: "  end"}
screen_excludes = ("INSERT", "VISUAL", "one")
