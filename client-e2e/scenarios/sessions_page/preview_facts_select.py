"""A drag over the preview's title and facts copies them, the wrapped folder rejoined into one line, down to the short ID; the highlight leaves the folder's wrap indent out, as the copy does."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from scenarios.sessions_page._sessions import listed, session

_DOCS = "00000000-0000-4000-8000-000000000002"
_FOLDER = "/projects/website/packages/very-long-workspace-name/docs"

handshake = {
    **listed(session(1, "Current work"), session(2, "Docs refresh", _FOLDER)),
    f"session/read#{_DOCS}": {
        "state": {"eventId": 1, "session": {"id": _DOCS}, "history": []}
    },
}
request_methods = {"session/read"}

env = {"SSH_TTY": "/dev/pts/0"}
# From the preview's title to the end of its Id fact.
_DRAG = "\x1b[<0;79;6M\x1b[<32;97;13M\x1b[<0;97;13m"
timeline: Timeline = ["/sessions", "\r", "\x1b[B", advance(200), _DRAG, take_snapshot()]
expected_clipboard = (
    "Docs refresh\n○ Nothing new\nFirst      Continue docs refresh\n"
    f"Folder     {_FOLDER}\n"
    "Model      mistral-medium-3.5 (default)\nId         00000002"
)
