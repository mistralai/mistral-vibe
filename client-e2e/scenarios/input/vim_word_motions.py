"""Vim `W`, `B`, `E` and `gE` move by WORDs, runs of non-blanks, alone and after `d`, `c` and `y`."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"runtime/read": {"runtime": {"config": {"vimKeybindings": True}}}}

ESC = "\x1b[27u"

timeline: Timeline = [
    "foo.bar baz-qux one,two",
    ESC,
    # `dW` from the line start deletes "foo.bar " where `dw` would stop at the dot.
    "0dW",
    # `cE` from the start changes "baz-qux" whole, to "new".
    "cE",
    f"new{ESC}",
    # `$B` lands on "one,two"; `yE` yanks it and `P` puts it back before itself.
    "$ByEP",
    # `gE` goes back to the end of "new"; `a!` appends after it.
    f"$gEa!{ESC}",
]

screen_rows = {37: "> new! one,twoone,two"}
screen_excludes = ("INSERT", "foo", "baz")
