"""A pasted image `file://` URL becomes an `[Image #1]` placeholder, like its path."""

from __future__ import annotations

from e2e.app_server.events import paste
from e2e.app_server.scenario import Timeline

screen_contains = ("[Image #1]",)
screen_excludes = ("file://",)

timeline: Timeline = [paste("file:///tmp/vibe_e2e_fixtures/pasted%20image.png")]
