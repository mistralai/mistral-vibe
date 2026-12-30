from __future__ import annotations

import inspect
import subprocess
import sys

from mistralai_vibe_local_harness.vibe import _posix_spawn as local_posix_spawn
from vibe.utils import _posix_spawn as vibe_posix_spawn


def test_vibe_and_local_harness_posix_spawn_modules_stay_identical() -> None:
    assert inspect.getsource(vibe_posix_spawn) == inspect.getsource(local_posix_spawn)


def test_vibe_posix_spawn_imports_without_local_runtime() -> None:
    script = """
import importlib.abc, sys

class BlockLocalRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] == "mistralai_vibe_local_harness":
            raise ImportError(f"local runtime imported: {fullname}")
        return None

sys.meta_path.insert(0, BlockLocalRuntime())
from vibe.utils import _posix_spawn
assert _posix_spawn.POSIX_RESTORE_SIGNAL_NAMES == ("SIGPIPE", "SIGXFSZ")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15.0,
    )
    assert completed.returncode == 0, completed.stderr
