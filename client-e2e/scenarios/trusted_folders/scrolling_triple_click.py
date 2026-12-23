"""Triple-clicking a wrapped row in a scrolling trust dialog selects its whole line."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize

env = {"SSH_TTY": "/dev/pts/0"}

_CWD = (
    "/home/user/projects/abcdefghijklmnopqrstuvwxyz0123456789/"
    "another-long-directory/workspace/abcdef"
)

handshake = {
    "workspace/trust/status": {
        "status": "untrusted",
        "details": {
            "cwd": _CWD,
            "repoRoot": None,
            "detectedFiles": [f"file{index:02d}.md" for index in range(20)],
            "repoDetectedFiles": [],
            "repoExplicitlyUntrusted": False,
            "settingsPath": "/home/user/.vibe/trusted_folders.toml",
            "availableDecisions": ["trust_cwd", "decline"],
        },
    }
}

expected_clipboard = (
    "Malicious configs can modify AI behavior, exfiltrate data, run destructive commands,"
    " or silently alter your code."
)

# The warning's middle row is row 10, inside the scrolling list (1-based SGR coordinates).
_TRIPLE_CLICK = "\x1b[<0;20;10M\x1b[<0;20;10m" * 3

timeline: Timeline = [resize(40, 60), _TRIPLE_CLICK]
