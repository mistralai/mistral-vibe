"""A model whose provider key is missing is marked; picking it asks for the key, stores it, then chains /thinking."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.model._missing_key import PICK_CUSTOM, handshake

handshake = handshake()
request_methods = {"setup/store-credential"}

timeline: Timeline = [
    *PICK_CUSTOM[:-1],
    take_snapshot("picker"),
    PICK_CUSTOM[-1],
    "test-key",
    take_snapshot("prompt"),
    "\r",
]
screen_contains = ("Select Thinking Level",)
screen_excludes = ("test-key", "requires CUSTOM_API_KEY")
