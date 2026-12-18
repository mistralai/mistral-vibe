"""Copying a thread takes its questions and answers, not its rail, rules or input box."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = (
    "btw · answered from the conversation above, never added to it\n"
    "which file are you fixing?\n"
    "The parser, in src/parse.rs.\n"
    "and why that one?\n"
    "The parser, in src/parse.rs."
)

handshake = {"session/sideQuestion": {"answer": "The parser, in `src/parse.rs`."}}
request_methods = {"session/sideQuestion"}

_DRAG_THREAD = "\x1b[<0;1;1M\x1b[<32;78;19M\x1b[<0;78;19m"

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw which file are you fixing?\r",
    "and why that one?\r",
    _DRAG_THREAD,
]
