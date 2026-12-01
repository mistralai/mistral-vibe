from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"clientInfo": {"name": "test", "version": "0"}, "capabilities": {}},
}

_SERVE_AND_REPORT_GC = """
import atexit, gc, json, sys
atexit.register(lambda: print(json.dumps({
    "threshold": gc.get_threshold(), "frozen": gc.get_freeze_count()
}), file=sys.stderr))
from vibe.app_server.stdio import main
main()
"""


@pytest.mark.timeout(60)
def test_the_app_server_process_freezes_its_startup_heap_and_collects_less_often(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "VIBE_HOME": str(home / ".vibe"),
        "VIBE_TEST_DISABLE_KEYRING": "1",
    }

    result = subprocess.run(
        [sys.executable, "-c", _SERVE_AND_REPORT_GC],
        input=json.dumps(_INITIALIZE) + "\n",
        capture_output=True,
        text=True,
        env=env,
        cwd=home,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout.splitlines()[0])
    assert response["result"]["serverInfo"]["name"] == "vibe-app-server"
    report = json.loads(result.stderr.strip().splitlines()[-1])
    # The serving modules are out of every collection (main freezes 375 objects).
    assert report["frozen"] > 10_000
    assert report["threshold"][0] >= 10 * gc.get_threshold()[0]
