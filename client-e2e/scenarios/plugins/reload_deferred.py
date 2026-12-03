"""/reload-plugins the session cannot take yet says it waits, not that nothing changed."""

from __future__ import annotations

from e2e.app_server.plugins import METHODS, catalog, sample_plugins
from e2e.app_server.scenario import Timeline

handshake = {
    "plugin_catalog/read": catalog(sample_plugins()),
    "plugin/reload": {"deferred": True},
}
request_methods = METHODS

timeline: Timeline = ["/reload-plugins\r"]

screen_contains = ("Plugins will reload once the session is idle.",)
screen_excludes = ("Nothing changed",)
