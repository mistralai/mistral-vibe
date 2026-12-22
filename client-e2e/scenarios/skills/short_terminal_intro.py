"""In a terminal too short for the highlighted skill's description, the description is cut to its rows with no inert scrollbar."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize
from e2e.app_server.skills import METHODS, catalog, installed, registry_on, skill

handshake = {
    **registry_on(),
    "skills/installed": installed([
        skill("only-skill", description="A description long enough. " * 12)
    ]),
    "skills/catalog": catalog(),
}
request_methods = METHODS

timeline: Timeline = [resize(12, 120), "/skills\r"]
# The rows the description takes end at its text: a scrollbar would add a cell past it.
_FIRST = "│    A description long enough." + " A description long enough." * 3 + " A"
_SECOND = "│    description long enough." + " A description long enough." * 3 + " A…"
screen_rows = {5: "│", 6: _FIRST, 7: _SECOND, 8: "│"}
