"""Scenario: emphasis delimiters inside a bare URL stay part of its link instead of cutting it or italicising it."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_PROMPT = "where are the pages"
_URLS = (
    "https://example.com/hello/_somepage/123",
    "https://example.com/hello/_somepage/another_page/123",
    "https://example.com/hello/_somepage_/123",
    "https://example.com/a*b*/__init__/~c~/d",
)
# One URL per paragraph, then real emphasis around and next to a URL.
_ANSWER = (
    "\n\n".join(_URLS) + "\n\n**https://example.com/bold_url** and _real_ emphasis."
)
screen_contains = (*_URLS, "real emphasis.")
screen_hyperlinks = (
    *((url, url) for url in _URLS),
    ("https://example.com/bold_url", "https://example.com/bold_url"),
)

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
]
