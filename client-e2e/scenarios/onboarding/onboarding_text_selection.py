"""`--setup` text selection copies visible text without borders and shows the clipboard notice."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}
client_args = ("--setup",)
request_methods = {"setup/status"}

# Drag across the welcome box on the 120x40 terminal (1-based SGR coordinates).
_DRAG_WELCOME = "\x1b[<0;25;17M\x1b[<32;95;24M\x1b[<0;95;24m"
# Drag across the auth method title, subtitle, and option cards.
_DRAG_AUTH = "\x1b[<0;20;8M\x1b[<32;95;28M\x1b[<0;95;28m"

clipboard_contains = (
    "Welcome to Mistral Vibe",
    "Choose your sign in method",
    "Launch browser",
    "Recommended",
    "Use an API key",
)
clipboard_excludes = ("┌", "┐", "└", "┘", "─", "│")
screen_excludes = ("Copied",)

timeline: Timeline = [
    _DRAG_WELCOME,
    take_snapshot("welcome_selected"),
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    _DRAG_AUTH,
    take_snapshot("auth_selected"),
    advance(4000),  # copy notice expires after 4s
]
