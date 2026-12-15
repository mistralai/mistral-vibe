"""A key the server cannot save shows why in the prompt; the model does not switch."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.model._missing_key import PICK_CUSTOM, handshake

handshake = handshake(outcome="save_error", detail="no keyring")
request_methods = {"setup/store-credential", "config/model/write"}

timeline: Timeline = [*PICK_CUSTOM, "test-key", "\r"]
screen_contains = ("Couldn't save the key: no keyring", "requires CUSTOM_API_KEY")
screen_excludes = ("Select Thinking Level",)
