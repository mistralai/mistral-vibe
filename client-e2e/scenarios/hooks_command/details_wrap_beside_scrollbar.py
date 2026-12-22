"""A hook's details wrap short of their scrollbar, so the bar never hides the last character of a row."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, hook, hook_file, listing
from e2e.app_server.scenario import Timeline

# One unbroken word, so each row fills to the wrap width; `Z` ends the first row when it ignores the bar.
_COMMAND = "a" * 104 + "Z" + "b" * 1500

handshake = {
    "hooks/list": listing(
        hook_file("project", PROJECT, [hook("long", "post_agent", _COMMAND)])
    )
}
request_methods = METHODS

timeline: Timeline = ["/hooks\r"]
screen_contains = ("Zbbbbbbbbb",)
