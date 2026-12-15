"""A managed hooks file lists under its own heading and cannot be edited or deleted here."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, USER, hook, hook_file, listing
from e2e.app_server.scenario import Timeline
from scenarios.hooks_command._data import NOTIFY

_AUDIT = hook("audit", "pre_tool", "/usr/local/bin/vibe-audit")
handshake = {
    "hooks/list": listing(
        hook_file("managed", "/etc/mistral-vibe/hooks.toml", [_AUDIT], editable=False),
        hook_file("user", USER, [NOTIFY]),
    )
}
request_methods = METHODS

timeline: Timeline = ["/hooks\r", "e", "x"]

screen_contains = (
    "Managed · /etc/mistral-vibe/hooks.toml",
    "User · /home/user/.vibe/hooks.toml",
    "↑↓/jk navigate  o open file  n new",
)
screen_excludes = ("Edit hook", "Delete hook")
