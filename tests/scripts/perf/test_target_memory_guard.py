"""The target runtime's per-phase memory budgets, on real app servers (a few minutes).

Run by the ``vibe-perf-target-memory`` lane; ``scripts/perf/README.md`` says how to reproduce and
ratchet it.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from scripts.perf import shared, shared_budget, shared_target_memory
from scripts.perf.launch import Launcher, Variant

VIBE_DIR = Path(__file__).resolve().parents[3]
REPORT_DIR_ENV = "VIBE_PERF_SHARED_REPORT_DIR"
SERVER_PYTHONPATH_ENV = "VIBE_PERF_SERVER_PYTHONPATH"
SPEC = shared.SharedSpec(
    scenarios=("target_memory",),
    target_memory=shared.TargetMemorySpec(
        shapes_turns=(12, 96), repeats=3, work_repeats=2
    ),
)

pytestmark = pytest.mark.skipif(
    os.environ.get("VIBE_PERF_SMOKE") != "1",
    reason="starts real app servers for several minutes; set VIBE_PERF_SMOKE=1",
)


@pytest.fixture(scope="module")
def report() -> dict[str, Any]:
    launcher = Launcher(
        Variant(str(VIBE_DIR), "target"),
        VIBE_DIR,
        "0" * 40,
        python=sys.executable,
        pythonpath=os.environ.get(SERVER_PYTHONPATH_ENV, ""),
    )
    result = asyncio.run(shared.run_variant(launcher, SPEC))
    if report_dir := os.environ.get(REPORT_DIR_ENV):
        out = Path(report_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "target-memory.json").write_text(json.dumps(result))
        scenario = result["scenarios"]["target_memory"]
        limits = shared_budget.load()["runtimes"]["target"]["target_memory"]
        lines = shared.render_run_markdown(result).splitlines()
        lines += ["", *shared_target_memory.render_budget_table(scenario, limits)]
        (out / "target-memory.md").write_text("\n".join(lines) + "\n")
    return result


def test_the_scenario_ran_on_the_target_runtime(report: dict[str, Any]) -> None:
    assert report["runtime"] == "target"
    assert report["scenarios"]["target_memory"]["status"] == "ok"


def test_every_phase_stays_within_its_memory_budget(report: dict[str, Any]) -> None:
    problems = shared_budget.check(report, shared_budget.load())

    assert not problems, "\n".join(["target-runtime memory guard failed:", *problems])
