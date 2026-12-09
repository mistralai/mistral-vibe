"""/plugins lists an installed plugin that is off under Off, and `e` turns it on and reloads."""

from __future__ import annotations

from e2e.app_server.plugins import LOCAL_METHODS, catalog, entry, local, sample_plugins
from e2e.app_server.scenario import Timeline, take_snapshot

_HERDR = "Reports the session's state to the herdr pane it runs in."
_AFTER = [*sample_plugins(), entry("herdr", "4e5f6a7b8c9d0e1f2a3b4c5d6e7f8091")]

handshake = {
    "plugin_catalog/read": [
        catalog(sample_plugins()),
        catalog(sample_plugins()),
        catalog(_AFTER),
    ],
    "plugins/local/list": [
        {
            "plugins": [
                local("devtools", enabled=True),
                local("herdr", enabled=False, description=_HERDR),
            ]
        },
        {
            "plugins": [
                local("devtools", enabled=True),
                local("herdr", enabled=True, description=_HERDR),
            ]
        },
    ],
    "plugins/local/setEnabled": {},
    "plugin/reload": {},
}
request_methods = LOCAL_METHODS

timeline: Timeline = ["/plugins\r", "j", "j", "j", take_snapshot("off"), "e"]

screen_contains = ("Plugins reloaded", "Plugins · 4 in this session")
screen_excludes = ("Off",)
