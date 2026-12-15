"""Esc on the missing-key prompt stores nothing and returns to the /model picker."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.model._missing_key import ESCAPE, PICK_CUSTOM, handshake

handshake = handshake()
request_methods = {"setup/store-credential", "config/model/write"}

timeline: Timeline = [*PICK_CUSTOM, "test-key", ESCAPE]
screen_contains = ("Select Model", "Add an API key to use")
screen_excludes = ("requires CUSTOM_API_KEY", "Select Thinking Level")
