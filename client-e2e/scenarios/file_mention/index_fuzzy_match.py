"""Outside the home directory, `@` searches the file index by name."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

timeline: Timeline = ["@fixture.j"]

screen_contains = ("data/fixture.json",)
