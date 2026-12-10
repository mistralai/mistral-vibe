"""Choosing "Update now" swaps the options for the spinner and the running command."""

from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import tempfile

from e2e.app_server.config import MINIMAL_HOME_CONFIG, REPLAY_NOW_MS, WHATS_NEW_FIXTURE
from e2e.app_server.scenario import Timeline, take_snapshot

_home = tempfile.mkdtemp(prefix="e2e_update_progress_")
atexit.register(shutil.rmtree, _home, True)
Path(_home, "config.toml").write_text(MINIMAL_HOME_CONFIG)
Path(_home, "cache.toml").write_text(
    "[update_cache]\n"
    'latest_version = "99.0.0"\n'
    f"stored_at_timestamp = {REPLAY_NOW_MS // 1000}\n"
    'seen_whats_new_version = "0.0.0"\n'
)

# Stand-in package managers that print nothing and never upgrade, so the real
# ones are never run and the dialog stays on its first step.
_bin = Path(_home, "bin")
_bin.mkdir()
for _manager in ("uv", "brew"):
    _script = _bin / _manager
    _script.write_text(
        '#!/bin/sh\n[ "$2" = mistral-vibe ] || [ "$3" = mistral-vibe ] && exec sleep 60\nexit 1\n'
    )
    _script.chmod(0o755)

env = {
    "VIBE_HOME": _home,
    "VIBE_WHATS_NEW_DIR": os.fspath(WHATS_NEW_FIXTURE),
    "PATH": f"{_bin}{os.pathsep}{os.environ['PATH']}",
}

timeline: Timeline = ["\r", take_snapshot()]

screen_contains = ("› $ uv tool upgrade mistral-vibe…",)
