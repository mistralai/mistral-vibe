"""Shared skills add one after another: Esc from an added skill's page goes back to the Shared tab, on the next skill."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from e2e.app_server.skills import (
    APPLIED,
    METHODS,
    catalog,
    detail,
    entry,
    installed,
    registry_on,
    skill,
    versions,
)


def _added(name: str) -> dict[str, object]:
    return skill(name, source="registry", version=1, alias="latest")


handshake = {
    **registry_on(),
    "skills/installed": [
        installed([]),
        installed([_added("deploy")]),
        installed([_added("deploy"), _added("lint")]),
    ],
    "skills/catalog": catalog(
        [entry("deploy"), entry("lint"), entry("review")], project=False
    ),
    "skills/versions": versions(1),
    "skills/detail": detail("# skill\n\nA shared skill."),
    "skills/import": APPLIED,
}
request_methods = METHODS

_ESCAPE = "\x1b[27u"

timeline: Timeline = [
    "/skills\r",
    "\t",
    "\r",
    "j",
    "\r",
    _ESCAPE,
    "\r",
    "j",
    "\r",
    _ESCAPE,
]

screen_contains = ("review  v1", " My Skills 2 ", " Shared 1 ", "Enter view")
screen_excludes = ("deploy", "lint", "not in My Skills")
