"""Triple-clicking a wrapped row of a task's output selects every row of that output line."""

from __future__ import annotations

import base64

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, TASKS, tasks_handshake

env = {"SSH_TTY": "/dev/pts/0"}

_LINE = " ".join(f"invoices/batch-{index:02}.pdf" for index in range(1, 9))
_OUTPUT = f"scanning\n{_LINE}\nindexed 8 PDFs\n".encode()

handshake = tasks_handshake(TASKS)
handshake["session/backgroundProcess/output"] |= {
    "outputBase64": base64.b64encode(_OUTPUT).decode(),
    "nextCursor": len(_OUTPUT),
    "bytesAvailable": len(_OUTPUT),
}

expected_clipboard = _LINE

# The line's second row is row 37 (1-based SGR coordinates).
_TRIPLE_CLICK = "\x1b[<0;10;37M\x1b[<0;10;37m" * 3

timeline: Timeline = [*SETUP, CTRL_X, "b", DOWN, "\r", _TRIPLE_CLICK]
