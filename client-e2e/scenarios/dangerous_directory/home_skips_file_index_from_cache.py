"""A warm startup cache in the home directory does not start a file index of it either."""

from __future__ import annotations

import os

from e2e.app_server.config import WORKSPACE_DIR
from e2e.app_server.scenario import Timeline
from scenarios.dangerous_directory._cache import cached_home

env = {"HOME": os.fspath(WORKSPACE_DIR), "VIBE_HOME": cached_home(show_warning=True)}

timeline: Timeline = ["@fixture.j"]

screen_contains = ("You are in the home directory", "@fixture.j")
screen_excludes = ("data/fixture.json",)
