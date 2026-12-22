"""Dragging the trust dialog's scrollbar thumb scrolls its detected files."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "workspace/trust/status": {
        "status": "untrusted",
        "details": {
            "cwd": "/home/user/untrusted",
            "repoRoot": None,
            "detectedFiles": [f"file{i:02d}.md" for i in range(30)],
            "repoDetectedFiles": [],
            "repoExplicitlyUntrusted": False,
            "settingsPath": "/home/user/.vibe/trusted_folders.toml",
            "availableDecisions": ["trust_cwd", "decline"],
        },
    }
}

# The scroll region's thumb covers rows 10-12 of column 89; the drag ends below its last row, 19.
_DRAG = "\x1b[<0;89;11M\x1b[<32;89;25M\x1b[<0;89;25m"

timeline: Timeline = [_DRAG]

screen_contains = ("file29.md",)
screen_excludes = ("Malicious configs",)
