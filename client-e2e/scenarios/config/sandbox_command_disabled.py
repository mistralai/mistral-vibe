"""A disabled shortcut typed during startup stays local."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

typeahead = "/sandbox\r"
timeline: Timeline = []
request_methods = {"config/fields/read", "config/write", "workspace/prompt/prepare"}
screen_contains = ("The /sandbox shortcut is disabled",)
