from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

VIBE_DIR = Path(__file__).resolve().parents[3]


@pytest.mark.skipif(
    os.environ.get("VIBE_PERF_SMOKE") != "1",
    reason="starts real app servers for about two minutes; set VIBE_PERF_SMOKE=1",
)
def test_the_smoke_scenario_runs_end_to_end(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.perf",
            "smoke",
            str(VIBE_DIR),
            "--root",
            str(tmp_path),
            "--python",
            sys.executable,
            "--lock",
            str(tmp_path / "lock"),
        ],
        cwd=VIBE_DIR,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-4000:]
    metrics = json.loads(result.stdout)
    assert metrics["cpu_per_active_min"] > 0
    assert metrics["send_model_p50_ms"] is not None
