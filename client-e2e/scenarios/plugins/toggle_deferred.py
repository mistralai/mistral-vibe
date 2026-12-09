"""`e` while the session cannot reload yet says the plugin was turned on and reloads later."""

from __future__ import annotations

from e2e.app_server.plugins import LOCAL_METHODS, catalog, local, sample_plugins
from e2e.app_server.scenario import Timeline

handshake = {
    "plugin_catalog/read": catalog(sample_plugins()),
    "plugins/local/list": {"plugins": [local("herdr", enabled=False)]},
    "plugins/local/setEnabled": {},
    "plugin/reload": {"deferred": True},
}
request_methods = LOCAL_METHODS

timeline: Timeline = ["/plugins\r", "j", "j", "j", "e"]

screen_contains = ("Turned herdr on. Plugins will reload once the session is idle.",)
