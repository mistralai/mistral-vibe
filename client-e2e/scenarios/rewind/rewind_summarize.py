"""Summarize from here replaces the message and what follows with a folded summary row and an empty composer."""

from __future__ import annotations

from scenarios.rewind._summarize import SUMMARY, handshake, timeline

__all__ = ["handshake", "timeline"]

request_methods = {"session/rewind/summarize"}

screen_contains = ("Hi. What do you need?", "⏵ Conversation summarized")
screen_excludes = ("Going on with the parser.", "Summarizing conversation", SUMMARY)
