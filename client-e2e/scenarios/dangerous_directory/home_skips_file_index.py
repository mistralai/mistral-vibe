"""Launched from the home directory, `@` never searches a file index of it."""

from __future__ import annotations

import os

from e2e.app_server.config import WORKSPACE_DIR
from e2e.app_server.scenario import Timeline

env = {"HOME": os.fspath(WORKSPACE_DIR)}

timeline: Timeline = ["@fixture.j"]

screen_contains = ("You are in the home directory", "@fixture.j")
screen_excludes = ("data/fixture.json",)
