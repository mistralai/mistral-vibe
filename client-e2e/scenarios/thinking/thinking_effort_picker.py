from __future__ import annotations

from e2e.app_server.scenario import Timeline

# A bare `/effort` opens the thinking-level picker, and Enter saves the level it lands on.
timeline: Timeline = ["/effort\r", "\x1b[B", "\r"]

screen_contains = ("Applied: thinking high.",)
request_methods = {"config/model/write"}
