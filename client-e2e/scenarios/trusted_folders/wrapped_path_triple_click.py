"""Triple-clicking the second row of a wrapped trust path, in a dialog that fits, selects the whole path."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize

env = {"SSH_TTY": "/dev/pts/0"}

_CWD = (
    "/home/user/projects/abcdefghijklmnopqrstuvwxyz0123456789/"
    "another-long-directory/workspace/abcdef"
)
expected_clipboard = _CWD

handshake = {
    "workspace/trust/status": {
        "status": "untrusted",
        "details": {
            "cwd": _CWD,
            "repoRoot": None,
            "detectedFiles": ["AGENTS.md"],
            "repoDetectedFiles": [],
            "repoExplicitlyUntrusted": False,
            "settingsPath": "/home/user/.vibe/trusted_folders.toml",
            "availableDecisions": ["trust_cwd", "decline"],
        },
    }
}

# The path's second row is row 23 (1-based SGR coordinates).
_TRIPLE_CLICK = "\x1b[<0;20;23M\x1b[<0;20;23m" * 3

timeline: Timeline = [resize(40, 60), _TRIPLE_CLICK]
