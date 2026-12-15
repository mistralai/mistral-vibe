from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

from vibe.core.utils._windows_file_security import (
    Ace,
    directory_state,
    security_info,
    sid_string,
)

_SYSTEM_SID = "S-1-5-18"
_ACCESS_ALLOWED = 0
_ACCESS_DENIED = 1


def test_only_access_denied_aces_deny() -> None:
    assert Ace(_ACCESS_DENIED, 0, 0x1F01FF, _SYSTEM_SID).denies is True
    assert Ace(_ACCESS_ALLOWED, 0, 0x1F01FF, _SYSTEM_SID).denies is False


@pytest.mark.skipif(sys.platform == "win32", reason="checks the non-Windows guard")
def test_win32_reads_raise_os_error_off_windows(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        directory_state(os.fspath(tmp_path))
    with pytest.raises(OSError):
        security_info(0, 1)
    with pytest.raises(OSError):
        sid_string(0)


@pytest.mark.skipif(sys.platform != "win32", reason="reads a real Windows DACL")
def test_directory_state_reads_a_real_directory(tmp_path: Path) -> None:
    state = directory_state(os.fspath(tmp_path))

    assert state.is_directory is True
    assert state.is_reparse_point is False
    assert state.security.owner.startswith("S-1-")
    assert state.security.dacl
