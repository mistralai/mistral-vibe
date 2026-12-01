"""`--setup` theme selection: dragging across the preview copies markdown without structural borders."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}
client_args = ("--setup",)
request_methods = {"setup/status"}

# Drag across the title, theme list, and preview pane on the 120x40 terminal.
_DRAG_THEME = "\x1b[<0;20;2M\x1b[<32;100;38M\x1b[<0;100;38m"

clipboard_contains = (
    "Select your preferred theme",
    "Heading",
    "Bullet point",
    'def greet(name: str = "World") -> str:\n    return f"Hello, {name}!"',
    "Blockquote",
)
clipboard_excludes = ("┌", "┐", "└", "┘", "─", "│", "▌")
screen_contains = ("Copied",)

timeline: Timeline = [
    "\r",  # welcome -> theme
    _DRAG_THEME,
    take_snapshot("theme_selected"),
]
