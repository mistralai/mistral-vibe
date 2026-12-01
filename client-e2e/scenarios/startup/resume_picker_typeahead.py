"""Text and Enter typed before the `--resume` picker opens send nothing; Enter in the picker resumes."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

typeahead = "fix the tests\r"

# The golden pins one `session/resume` and no prompt; the terminal's own echo keeps the typed text on screen.
client_args = ("--resume",)
request_methods = {"session/resume", "workspace/prompt/prepare"}
timeline: Timeline = [advance(100), "\r"]

screen_contains = ("Resumed session 00000003",)
