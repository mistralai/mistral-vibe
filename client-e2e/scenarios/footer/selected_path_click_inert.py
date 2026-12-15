"""While part of the footer path is selected, a click on the path only clears the selection: it does not copy the whole path."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

# "← sessions · /test/workdir" on row 40: "/test/workdir" at columns 14-26, "workdir" at 20-26.
_ROW = 40
# A drag stops before the cell under the pointer, so it ends one cell past the text it selects.
_SELECT = f"\x1b[<0;20;{_ROW}M\x1b[<32;27;{_ROW}M\x1b[<0;27;{_ROW}m"
_CLICK = f"\x1b[<0;15;{_ROW}M\x1b[<0;15;{_ROW}m"

expected_clipboard = "workdir"

timeline: Timeline = [_SELECT, _CLICK]
