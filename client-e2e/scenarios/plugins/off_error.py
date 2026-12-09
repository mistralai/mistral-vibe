"""/plugins says why it cannot list the plugins that are off, under Off."""

from __future__ import annotations

from e2e.app_server.plugins import LOCAL_METHODS, catalog, sample_plugins
from e2e.app_server.scenario import Timeline

handshake = {
    "plugin_catalog/read": catalog(sample_plugins()),
    "plugins/local/list": {
        "error": {"code": "internal_error", "message": "config.toml unreadable"}
    },
}
request_methods = LOCAL_METHODS

timeline: Timeline = ["/plugins\r"]

screen_contains = ("Off", "Failed to list them: config.toml unreadable")
