"""Summarize up to here sends the typed instructions and keeps the message and what follows below a summary row."""

from __future__ import annotations

from scenarios.rewind._summarize import (
    SUMMARY,
    answer,
    conversation,
    handshake as _handshake,
)

# Down twice to option 3, "Summarize up to here", then type the instructions on its row.
timeline = [*conversation, "\x1b[B", "\x1b[B", "keep the paths", "\r"]

handshake = {**_handshake, "session/rewind/summarize": answer("up_to_here")}
request_methods = {"session/rewind/summarize"}

screen_contains = ("⏵ Conversation summarized", "Going on with the parser.")
screen_excludes = ("Hi. What do you need?", "Summarizing conversation", SUMMARY)
