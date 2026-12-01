"""Keys in the startup Sessions page's first second do nothing; once it passes, Enter opens the highlighted session."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

# Keys that went through within the grace would resume at once, then send `zz` as a prompt.
client_args = ("--resume",)
env = {"VIBE_TEST_RESUME_PICKER_GRACE_MS": "1000"}
request_methods = {"session/resume", "workspace/prompt/prepare"}
timeline: Timeline = ["\r", "zz", advance(1000), "\r"]

screen_contains = ("Resumed session 00000003",)
