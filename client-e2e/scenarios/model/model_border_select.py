"""A drag over the model on the input box's border selects its name instead of opening /model; a click on the selection only clears it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

# The input box's top border is row 37; "mistral-medium-3.5[medium]" fills columns 78-103 of 120.
_ROW = 37
# A drag stops before the cell under the pointer, so it ends one cell past the text it selects.
_SELECT = f"\x1b[<0;78;{_ROW}M\x1b[<32;90;{_ROW}M\x1b[<32;96;{_ROW}M\x1b[<0;96;{_ROW}m"
_CLICK = f"\x1b[<0;85;{_ROW}M\x1b[<0;85;{_ROW}m"

expected_clipboard = "mistral-medium-3.5"
screen_excludes = ("Select Model",)

timeline: Timeline = [_SELECT, _CLICK]
