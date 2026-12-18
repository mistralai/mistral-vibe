from __future__ import annotations

import os
from pathlib import Path

from vibe.core.paths._vibe_home import GlobalPath

_DEFAULT_AGENTS_HOME = Path.home() / ".agents"


def _get_agents_home() -> Path:
    # The cross-tool home (~/.agents) is shared, so a test harness or a
    # container that must not see the developer's own skills points processes
    # at an isolated directory with this override.
    override = os.environ.get("AGENTS_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return _DEFAULT_AGENTS_HOME


AGENTS_HOME = GlobalPath(_get_agents_home)
