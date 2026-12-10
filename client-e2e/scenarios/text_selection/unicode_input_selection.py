"""UTF-8 input selection keeps composer byte offsets on character boundaries."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

_SELECT = "\x1b[<0;4;38M\x1b[<32;11;38M\x1b[<0;11;38m"

screen_contains = ("Copied",)
timeline: Timeline = ["café 😀 naïve", _SELECT, take_snapshot()]
