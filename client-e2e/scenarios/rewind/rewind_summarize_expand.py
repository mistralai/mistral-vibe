"""Ctrl+O unfolds the summary row a summarize from here leaves."""

from __future__ import annotations

from scenarios.rewind._summarize import SUMMARY, handshake, timeline as _summarize

__all__ = ["handshake"]

timeline = [*_summarize, "\x0f"]

screen_contains = ("⏷ Conversation summarized", SUMMARY)
