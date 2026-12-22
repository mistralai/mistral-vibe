"""Edit a draft across startup and submit the corrected text exactly once."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

typeahead = "fix the tets"
request_methods = ("workspace/prompt/prepare",)

timeline: Timeline = [advance(100), "\x1b[D\x1b[D", "s", "\r"]
