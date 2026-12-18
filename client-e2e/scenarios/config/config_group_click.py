"""A click on a sidebar group opens its settings."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

timeline: Timeline = ["/config\r", "\x1b[<0;5;7M\x1b[<0;5;7m"]

screen_contains = ("Approvals, auto-approve and file access", "Skip all tool approvals")
