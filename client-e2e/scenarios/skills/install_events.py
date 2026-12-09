"""Adding a shared skill sends the Shared tab's first look, the page view and the import through `telemetry/record`, each once, never the skill's name."""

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

handshake = {
    **registry_on(),
    "skills/installed": [
        installed([]),
        installed([skill("translate", source="registry", version=4, alias="latest")]),
    ],
    "skills/catalog": catalog([entry("translate", 4, description="Translate docs")]),
    "skills/versions": versions(4, 3),
    "skills/detail": detail("# translate\n\nTranslate the docs folder."),
    "skills/import": APPLIED,
}
request_methods = METHODS | {"telemetry/record"}

timeline: Timeline = ["/skills\r", "\t", "\t", "\t", "\r", "jj", "\r"]

screen_contains = ("● Enabled", "r remove")
