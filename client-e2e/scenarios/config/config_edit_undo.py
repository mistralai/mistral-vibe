"""Cmd+Z and Cmd+Y undo and redo a settings text box, a typed word or a run of deletes at a time."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_UNDO = "\x1b[122;9u"
_REDO = "\x1b[121;9u"

# Auto compact threshold 200000: delete three digits, type 123, undo both runs, redo and undo the deletes, then save what is left.
timeline: Timeline = [
    "/config\r",
    "j\r",
    "\x7f\x7f\x7f",
    "123",
    _UNDO,
    _UNDO,
    _REDO,
    _UNDO,
    "\r",
]
