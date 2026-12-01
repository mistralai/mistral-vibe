"""/hooks lists each hooks file under where it sits and its path, with the highlighted hook's details."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.hooks_command._data import listed

handshake = {"hooks/list": listed()}
request_methods = METHODS

_DOWN = "\x1b[B"
timeline: Timeline = ["/hooks\r", take_snapshot("open"), _DOWN, take_snapshot("guard")]

screen_contains = (
    "Hooks · 4 configured",
    "Project · /srv/repo/.vibe/hooks.toml",
    "User · /home/user/.vibe/hooks.toml",
    "User plugin guard-kit · /home/user/.vibe/plugins/guard-kit/ai.mistral.vibe/hooks.toml",
    # The guard's details, now highlighted.
    "./guard.sh",
    "re:bash|process_start  compared with the tool's name",
    "Strict   yes  a failure blocks",
    "Timeout  60s, the default",
    "Enter/e edit  x delete  o open file  n new",
)
