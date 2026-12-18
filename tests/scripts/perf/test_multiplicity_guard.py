"""The multiplicity guard and the shared budgets, on real app servers (about two minutes)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from scripts.perf import multiplicity, shared, shared_budget
from scripts.perf.launch import Launcher, Variant

VIBE_DIR = Path(__file__).resolve().parents[3]
REPORT_DIR_ENV = "VIBE_PERF_SHARED_REPORT_DIR"
SERVER_PYTHONPATH_ENV = "VIBE_PERF_SERVER_PYTHONPATH"
SPEC = shared.SharedSpec(
    scenarios=("empty", "history", "first_send", "stdio_mcp", "subagents", "resident"),
    counts=(1, 3),
    turns=20,
    mcp_counts=(1, 3),
    mcp_servers=2,
    subagent_counts=(1, 3),
    subagents=2,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("VIBE_PERF_SMOKE") != "1",
    reason="starts real app servers for about two minutes; set VIBE_PERF_SMOKE=1",
)


@pytest.fixture(scope="module", params=["local", "target"])
def report(request: pytest.FixtureRequest) -> dict[str, Any]:
    runtime: str = request.param
    launcher = Launcher(
        Variant(str(VIBE_DIR), runtime),
        VIBE_DIR,
        "0" * 40,
        python=sys.executable,
        pythonpath=os.environ.get(SERVER_PYTHONPATH_ENV, ""),
    )
    result = asyncio.run(shared.run_variant(launcher, SPEC))
    if report_dir := os.environ.get(REPORT_DIR_ENV):
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        (Path(report_dir) / f"shared-{runtime}.json").write_text(json.dumps(result))
    return result


def test_every_scenario_ran(report: dict[str, Any]) -> None:
    ran = {
        name: scenario.get("status") for name, scenario in report["scenarios"].items()
    }

    expected_skip = (
        {"stdio_mcp", "first_send"} if report["runtime"] == "target" else set()
    )
    assert {n for n, status in ran.items() if status == "skipped"} == expected_skip
    assert {n for n, status in ran.items() if status == "ok"} == set(SPEC.scenarios) - (
        expected_skip
    )


def test_singletons_stay_single_and_per_session_classes_follow_the_sessions(
    report: dict[str, Any],
) -> None:
    assert multiplicity.check_report(report) == []


def test_the_shared_budgets_hold(report: dict[str, Any]) -> None:
    assert shared_budget.check(report, shared_budget.load()) == []
