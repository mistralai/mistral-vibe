"""Over a question, a key navigation mode does not own leaves the rail and reaches the question."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X
from scenarios.rail._question import ASKED, env, handshake

__all__ = ["env", "handshake"]

timeline: Timeline = [*ASKED, CTRL_X, "2"]

request_methods = frozenset({"callback/result"})
