"""/plugins offers no switch for a plugin from the user's library: `d` sends nothing."""

from __future__ import annotations

from e2e.app_server.plugins import LOCAL_METHODS, catalog, local, sample_plugins
from e2e.app_server.scenario import Timeline

handshake = {
    "plugin_catalog/read": catalog(sample_plugins()),
    "plugins/local/list": {
        "plugins": [local("devtools", enabled=True, scope="remote")]
    },
}
request_methods = LOCAL_METHODS

timeline: Timeline = ["/plugins\r", "d"]

screen_contains = ("Plugins · 3 in this session",)
screen_excludes = ("disable",)
