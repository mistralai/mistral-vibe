"""`o` opens a read-only copy of the highlighted note in $VISUAL, and the app is back once the editor exits."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

# The editor reports what it was given through OSC 52: argument count, folder prefix, name, mode, writability, content.
# Writability comes from the permission bits, not `test -w`, which is always true for root (CI runs as root).
env = {
    "VISUAL": (
        "sh -c '"
        'mode=$(ls -l "$1" | cut -c1-10); '
        'case "$mode" in *w*) access=writable ;; *) access=read-only ;; esac; '
        'record="args=$# dir=$(basename "$(dirname "$1")" | cut -c1-16) file=$(basename "$1")'
        ' mode=$mode $access content=$(cat "$1")"; '
        'printf "\\033]52;c;%s\\007" "$(printf "%s" "$record" | base64 | tr -d "\\n")"'
        "' editor"
    ),
    "EDITOR": "false",
}

handshake = {
    "session/scratchpad/read": {
        "files": [
            {"path": "plan.md", "content": "Ship it", "truncated": False},
            {"path": "research/api.md", "content": "GET /v2/items", "truncated": False},
        ],
        "omittedFiles": 0,
    }
}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = ["/scratchpad\r", "j", "o"]

expected_clipboard = "args=1 dir=vibe-scratchpad- file=api.md mode=-r--r--r-- read-only content=GET /v2/items"
screen_contains = ("Scratchpad", "research/api.md", "o open in editor")
