from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from vibe.core.utils import process_tree


def test_kill_process_tree_runs_system_taskkill_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_tree, "is_windows", lambda: True)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    taskkill_calls: list[list[str]] = []

    def record_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        taskkill_calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", record_run)
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    process_tree.kill_process_tree(process)

    assert taskkill_calls == [
        [
            str(Path("C:\\Windows") / "System32" / "taskkill.exe"),
            "/PID",
            str(process.pid),
            "/T",
            "/F",
        ]
    ]
    assert process.returncode is not None
