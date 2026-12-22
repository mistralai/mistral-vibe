"""`--setup` theme screen: a click on the preview's scrollbar track below the thumb pages the preview down."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

client_args = ("--setup",)
request_methods = {"setup/status"}

# The preview's scrollbar sits in column 93, its thumb on rows 17-33; row 36 is track below it.
_TRACK_CLICK = "\x1b[<0;93;36M\x1b[<0;93;36m"

timeline: Timeline = ["\r", _TRACK_CLICK]
screen_contains = ("Blockquote",)
screen_excludes = ("Bold, italic, and inline code.",)
