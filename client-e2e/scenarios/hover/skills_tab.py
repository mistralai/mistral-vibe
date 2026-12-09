"""Hovering the closed `/skills` tab tints it; the open one keeps its pill."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.app_server.skills import METHODS, catalog, entry, installed, registry_on, skill
from e2e.pty.mouse import hover

handshake = {
    **registry_on(),
    "skills/installed": installed([skill("lint"), skill("deploy")]),
    "skills/catalog": catalog([entry("translate", 4, "workspace", "Translate docs")]),
}
request_methods = METHODS

timeline: Timeline = ["/skills\r", hover(30, 20), take_snapshot()]
