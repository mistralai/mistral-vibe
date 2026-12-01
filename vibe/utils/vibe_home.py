from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path

# Stdlib-only: the `vibe` launcher imports this before choosing the Rust or Python TUI.
_DEFAULT_VIBE_HOME = Path.home() / ".vibe"


def get_vibe_home() -> Path:
    if vibe_home := os.getenv("VIBE_HOME"):
        return _resolve(vibe_home)
    return _DEFAULT_VIBE_HOME


# Every path under the Vibe home is derived from this, many times per request.
@lru_cache(maxsize=8)
def _resolve(vibe_home: str) -> Path:
    return Path(vibe_home).expanduser().resolve()
