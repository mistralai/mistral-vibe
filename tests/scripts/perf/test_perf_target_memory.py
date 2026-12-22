"""The target-memory guard's measurement, summary and budgets, without a real app server."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import errno
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import tomllib
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.perf import (
    cpu_probe,
    fake_model,
    memory_probe,
    shared,
    shared_budget,
    shared_target_memory,
    shared_target_work,
)

STATUS = """Name:\tpython3
VmPeak:\t  200000 kB
VmHWM:\t   51200 kB
VmRSS:\t   40960 kB
"""


def _run(
    base: float, **phases: tuple[float, float, float]
) -> shared_target_memory._Run:
    return shared_target_memory._Run(
        base_mib=base,
        phases={
            name: {"peak_mib": peak, "held_mib": held, "cpu_s": cpu, "wall_s": 1.0}
            for name, (peak, held, cpu) in phases.items()
        },
    )


def _all_phases(
    peak: float, held: float, cpu: float = 1.0
) -> dict[str, tuple[float, float, float]]:
    return {name: (peak, held, cpu) for name in shared_target_memory.PHASES}


def _report_of(
    summary: dict[str, float], repeats: int, work_repeats: int = 2
) -> dict[str, Any]:
    return {
        "variant": "x@target",
        "runtime": "target",
        "scenarios": {
            "target_memory": {
                "name": "target_memory",
                "status": "ok",
                "shapes_turns": [12, 96],
                "repeats": repeats,
                "work_repeats": work_repeats,
                "server_env": shared_target_memory.SERVER_ENV,
                "memory_meter": memory_probe.MEMORY_METER,
                "summary": summary,
            }
        },
    }


def _report(**summary: float) -> dict[str, Any]:
    return _report_of(summary, 3)


def test_peak_and_high_water_mark_are_read_from_the_proc_status_lines() -> None:
    assert memory_probe.parse_status_kib(STATUS, "VmHWM") == 51200
    assert memory_probe.parse_status_kib(STATUS, "VmRSS") == 40960
    with pytest.raises(memory_probe.MeterUnavailable):
        memory_probe.parse_status_kib(STATUS, "VmSwap")


def _scripted_status(rss_mib: list[float], hwm_mib: float) -> Callable[[], str]:
    """``/proc/<pid>/status`` text whose VmRSS follows ``rss_mib`` and whose VmHWM never moves."""
    readings = iter(rss_mib)
    last = [rss_mib[0]]

    def read() -> str:
        last[0] = next(readings, last[0])
        return f"VmHWM:\t{int(hwm_mib * 1024)} kB\nVmRSS:\t{int(last[0] * 1024)} kB\n"

    return read


def test_a_transient_the_high_water_mark_undercounts_is_still_seen_by_the_sampler() -> (
    None
):
    """On a many-CPU kernel VmHWM can read 3.5 MiB low for a burst; VmRSS is the exact sum."""
    meter = memory_probe._LinuxMeter(
        1, _scripted_status([100, 124, 100], hwm_mib=120.5)
    )

    meter._sampler.sample()  # 100
    meter._sampler.sample()  # 124: the high-water mark stayed at 120.5
    meter._sampler.sample()  # 100

    assert meter.hwm_mib() == 120.5
    assert meter.peak_mib() == 124


def test_the_high_water_mark_still_counts_what_the_sampler_missed() -> None:
    meter = memory_probe._LinuxMeter(1, _scripted_status([100, 100], hwm_mib=150))

    meter._sampler.sample()

    assert meter.peak_mib() == 150


def test_a_reset_forgets_the_sampled_peak_and_counts_samples_again() -> None:
    meter = memory_probe._LinuxMeter(1, _scripted_status([124, 100, 100], hwm_mib=100))
    meter._sampler.sample()
    assert meter._sampler.peak == 124
    assert meter._sampler.samples == 1

    meter._sampler.reset()
    meter._sampler.close()

    assert meter._sampler.peak == 100
    assert meter._sampler.samples >= 1


def test_a_sample_read_before_a_reset_is_not_stored_after_it() -> None:
    sampler: memory_probe._Sampler

    def read() -> float:
        sampler._generation += 1  # a reset lands while this read is in flight
        sampler.peak = 0.0
        return 500.0

    sampler = memory_probe._Sampler(read)

    sampler.sample()

    assert sampler.peak == 0.0
    assert sampler.samples == 0


def test_a_sampler_that_was_closed_starts_again_on_the_next_reset() -> None:
    sampler = memory_probe._Sampler(lambda: 7.0, interval_s=0.001)
    sampler.reset()
    sampler.close()
    sampler.reset()
    deadline = time.monotonic() + 2
    while sampler.samples < 5 and time.monotonic() < deadline:
        time.sleep(0.002)
    sampler.close()

    assert sampler.samples >= 5


def test_a_sampler_thread_that_reads_nothing_is_not_hidden_by_the_main_thread_s_reads() -> (
    None
):
    def read() -> float:
        if threading.current_thread() is not threading.main_thread():
            raise ValueError("the thread cannot read")
        return 100.0

    meter = memory_probe._LinuxMeter(1, _scripted_status([100] * 50, hwm_mib=100))
    meter._sampler = memory_probe._Sampler(read, interval_s=0.001)
    meter._sampler.reset()
    time.sleep(0.05)
    meter.peak_mib()
    meter.peak_mib()
    meter._sampler.close()

    assert meter._sampler.samples >= 2
    assert meter.thread_sample_count() == 0


@pytest.mark.asyncio
async def test_a_phase_needs_the_sampler_thread_to_have_polled_about_ten_times_a_second() -> (
    None
):
    class Quiet(_FakeMeter):
        def sample_count(self) -> int:
            return 99

        def thread_sample_count(self) -> int:
            return 3

    with pytest.raises(memory_probe.MeterUnavailable, match="sampler thread"):
        await shared_target_memory._phase(Quiet(), 100.0, None, settle_s=1.0)


def test_a_phase_whose_sampler_read_nothing_fails_instead_of_running_on_hwm_alone() -> (
    None
):
    class Blind(_FakeMeter):
        def thread_sample_count(self) -> int:
            return 0

    with pytest.raises(
        memory_probe.MeterUnavailable, match="sampler thread read 0 times"
    ):
        asyncio.run(shared_target_memory._phase(Blind(), 100.0, None, settle_s=0.0))


def test_the_sampler_thread_polls_until_it_is_closed() -> None:
    reads: list[float] = []

    def read() -> float:
        reads.append(1.0)
        return float(len(reads))

    sampler = memory_probe._Sampler(read, interval_s=0.001)
    sampler.reset()
    deadline = time.monotonic() + 2
    while len(reads) < 5 and time.monotonic() < deadline:
        time.sleep(0.002)
    sampler.close()
    seen = len(reads)
    time.sleep(0.02)

    assert seen >= 5
    assert len(reads) == seen
    assert sampler.peak >= 5


def test_a_cpu_list_is_counted() -> None:
    assert memory_probe._count_cpu_list("0-3,8,10-11\n") == 7
    assert memory_probe._count_cpu_list("0") == 1


def test_the_calibration_reports_the_burst_and_the_node_it_ran_on() -> None:
    result = memory_probe.calibrate(24, pin=memory_probe.pick_cpu())

    assert float(result["burst_peak_mib"]) > 0
    assert float(result["burst_hwm_mib"]) > 0
    diagnostics = result["diagnostics"]
    assert isinstance(diagnostics, dict)
    assert diagnostics["kernel"]


def test_the_calibration_command_pins_its_child_like_the_guard_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int | None] = []

    def fake_calibrate(
        mib: int = 24, meter_factory: object = None, pin: int | None = None
    ) -> dict[str, object]:
        seen.append(pin)
        return {
            "method": "fake",
            "allocated_mib": 24.0,
            "peak_mib": 24.0,
            "burst_hwm_mib": 24.0,
            "diagnostics": {"error_bound_mib": 1.25},
        }

    monkeypatch.setattr(memory_probe, "pick_cpu", lambda: 5)
    monkeypatch.setattr(memory_probe, "calibrate", fake_calibrate)

    assert memory_probe.main() == 0
    assert seen == [5]


def test_the_measured_process_is_pinned_to_one_cpu_where_taskset_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        os, "sched_getaffinity", lambda _pid: set(range(8)), raising=False
    )
    monkeypatch.setattr(memory_probe.shutil, "which", lambda _name: "/usr/bin/taskset")
    monkeypatch.setattr(memory_probe, "_idlest_cpu", lambda _a, _b, cpus: max(cpus))
    monkeypatch.setattr(memory_probe, "_cpu_times", lambda: "")
    assert memory_probe.pick_cpu() == 7
    assert memory_probe.pin_prefix(4) == ["taskset", "-c", "4"]

    monkeypatch.setattr(memory_probe.shutil, "which", lambda _name: None)
    assert memory_probe.pick_cpu() is None
    assert memory_probe.pin_prefix(None) == []


def test_the_kernel_error_bound_is_one_flush_batch_per_cpu_the_process_runs_on() -> (
    None
):
    assert memory_probe.error_bound_mib(online_cpus=160, cpus_used=1) == 1.25
    assert memory_probe.error_bound_mib(online_cpus=8, cpus_used=1) == pytest.approx(
        0.12, abs=0.01
    )
    assert memory_probe.error_bound_mib(online_cpus=160, cpus_used=14) == pytest.approx(
        17.45, abs=0.01
    )


def test_a_burst_that_reads_low_fails_the_calibration_whatever_the_bound() -> None:
    result = {
        "method": "linux_vmhwm_sampled",
        "allocated_mib": 24.0,
        "peak_mib": 24.0,
        "burst_hwm_mib": 20.56,
        "diagnostics": {"error_bound_mib": 1.25},
    }

    with pytest.raises(
        memory_probe.MeterUnavailable, match="saw 20.56 MiB of a 24.0 MiB burst"
    ):
        memory_probe.check_calibration(result)

    memory_probe.check_calibration({**result, "burst_hwm_mib": 23.0})


def test_idle_ties_are_broken_at_random_not_towards_cpu_zero() -> None:
    quiet = "cpu 0 0 0 0\n" + "".join(f"cpu{n} 0 0 0 100\n" for n in range(8))
    later = "cpu 0 0 0 0\n" + "".join(f"cpu{n} 0 0 0 110\n" for n in range(8))

    picks = {
        memory_probe._idlest_cpu(quiet, later, set(range(8)), choose=lambda c: c[-1]),
        memory_probe._idlest_cpu(quiet, later, set(range(8)), choose=lambda c: c[3]),
    }

    assert picks == {7, 3}


def test_the_idlest_cpu_is_picked_from_two_readings_of_proc_stat() -> None:
    before = (
        "cpu 0 0 0 0\ncpu0 100 0 100 1000\ncpu1 100 0 100 1000\ncpu2 100 0 100 1000\n"
    )
    after = (
        "cpu 0 0 0 0\ncpu0 150 0 150 1010\ncpu1 110 0 110 1090\ncpu2 140 0 140 1040\n"
    )

    assert memory_probe._idlest_cpu(before, after, {0, 1, 2}) == 1
    assert memory_probe._idlest_cpu(before, after, {0, 2}) == 2


def test_a_node_whose_error_bound_exceeds_the_tolerance_fails_instead_of_being_widened() -> (
    None
):
    result = {
        "method": "linux_vmhwm_sampled",
        "allocated_mib": 24.0,
        "peak_mib": 24.0,
        "diagnostics": {"error_bound_mib": 8.0},
    }

    with pytest.raises(memory_probe.MeterUnavailable, match="error bound 8.0 MiB"):
        memory_probe.check_calibration(result)


def _recorded_app(**kwargs: Any) -> MagicMock:
    app = MagicMock()
    app.command = kwargs["command"]
    app.start = AsyncMock()
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(("pin", "prefix"), [(3, ["taskset", "-c", "3"]), (None, [])])
async def test_the_server_is_started_under_taskset_when_it_is_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: int | None, prefix: list[str]
) -> None:
    launcher = SimpleNamespace(
        command=lambda: ["python", "-c", "main()"],
        env=lambda *_a, **_k: {},
        variant=SimpleNamespace(label="x"),
    )
    monkeypatch.setattr(shared, "AppServer", _recorded_app)

    driver = await shared._spawn_driver(
        launcher,  # type: ignore[arg-type]
        tmp_path / "home",
        tmp_path,
        tmp_path / "stderr",
        control_dir=None,
        traced=False,
        cpu_pin=pin,
    )

    assert driver.app.command == [*prefix, "python", "-c", "main()"]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_run_records_the_cpu_its_server_was_pinned_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    (store / "home").mkdir(parents=True)
    (store / "home" / "manifest.json").write_text(
        json.dumps({"big": "sid", "project": str(tmp_path)})
    )
    monkeypatch.setattr(shared_target_memory.store_gen, "MANIFEST", "manifest.json")

    async def run_phases(*_: Any, **__: Any) -> Any:
        return shared_target_memory._Run(base_mib=1.0, phases={})

    class _App(_StoppingApp):
        async def stop(self, **_: object) -> None:
            return None

    async def spawn_ok(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(app=_App())

    monkeypatch.setattr(shared, "_spawn_driver", spawn_ok)
    monkeypatch.setattr(shared_target_memory, "_run_phases", run_phases)

    run = await shared_target_memory._measure(
        None,  # type: ignore[arg-type]
        shared.TargetMemorySpec(),
        store,
        tmp_path / "run",
        cpu_pin=5,
    )

    assert run.cpu == 5


@pytest.mark.asyncio
async def test_the_measured_server_runs_with_one_malloc_arena(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    (store / "home").mkdir(parents=True)
    (store / "home" / "manifest.json").write_text(
        json.dumps({"big": "sid", "project": str(tmp_path)})
    )
    monkeypatch.setattr(shared_target_memory.store_gen, "MANIFEST", "manifest.json")
    seen: list[dict[str, str]] = []
    probes: list[Path | None] = []

    async def spawn(*_: Any, **kwargs: Any) -> Any:
        seen.append(dict(kwargs.get("extra_env") or {}))
        probes.append(kwargs.get("control_dir"))
        raise RuntimeError("stop here")

    monkeypatch.setattr(shared, "_spawn_driver", spawn)

    with pytest.raises(RuntimeError, match="stop here"):
        await shared_target_memory._measure(
            None,  # type: ignore[arg-type]
            shared.TargetMemorySpec(),
            store,
            tmp_path / "run",
        )

    assert seen == [{"MALLOC_ARENA_MAX": "1"}]
    assert probes == [tmp_path / "run" / "probe"]  # the probe that collects before held


@pytest.mark.asyncio
async def test_a_run_pins_its_server_to_the_cpu_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    (store / "home").mkdir(parents=True)
    (store / "home" / "manifest.json").write_text(
        json.dumps({"big": "sid", "project": str(tmp_path)})
    )
    monkeypatch.setattr(shared_target_memory.store_gen, "MANIFEST", "manifest.json")
    pins: list[int | None] = []

    async def spawn(*_: Any, **kwargs: Any) -> Any:
        pins.append(kwargs.get("cpu_pin"))
        raise RuntimeError("stop here")

    monkeypatch.setattr(shared, "_spawn_driver", spawn)

    with pytest.raises(RuntimeError, match="stop here"):
        await shared_target_memory._measure(
            None,  # type: ignore[arg-type]
            shared.TargetMemorySpec(),
            store,
            tmp_path / "run",
            cpu_pin=5,
        )

    assert pins == [5]


def test_the_meter_sees_a_transient_that_is_freed_before_the_next_sample() -> None:
    result = memory_probe.calibrate(24, pin=memory_probe.pick_cpu())

    assert result["peak_mib"] == pytest.approx(24, abs=3)
    assert float(result["after_free_mib"]) < 4
    memory_probe.check_calibration(result)


def test_the_calibration_waits_for_a_slow_booting_child_instead_of_a_fixed_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_boot = """
import mmap, time
time.sleep(0.8)
boot = mmap.mmap(-1, 40 << 20)
for offset in range(0, 40 << 20, 4096):
    boot[offset] = 1
"""
    monkeypatch.setattr(memory_probe, "_CHILD", slow_boot + memory_probe._CHILD)

    result = memory_probe.calibrate(24, pin=memory_probe.pick_cpu())

    assert result["peak_mib"] == pytest.approx(24, abs=3)
    memory_probe.check_calibration(result)


def test_a_meter_that_misses_the_transient_fails_the_guard_instead_of_passing_low() -> (
    None
):
    blind = {
        "method": "linux_vmhwm",
        "allocated_mib": 24.0,
        "peak_mib": 0.2,
        "after_free_mib": 0.0,
    }

    with pytest.raises(memory_probe.MeterUnavailable, match="saw 0.2 MiB of a 24.0"):
        memory_probe.check_calibration(blind)


def test_a_cheaper_session_still_has_its_own_peak_measured_over_the_current_level() -> (
    None
):
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; print('ready', flush=True); time.sleep(30)",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"
        meter = memory_probe.meter_for(child.pid)
        meter.reset_peak()

        current = meter.current_mib()
        assert meter.peak_mib() >= current - 1
    finally:
        child.kill()
        child.wait()


def test_summary_is_the_median_of_the_repeats_and_the_flatness_is_big_over_small() -> (
    None
):
    runs = {
        12: [_run(100, **_all_phases(p, 10)) for p in (100, 110, 400)],
        96: [_run(100, **_all_phases(p, 20)) for p in (400, 440, 450)],
    }

    summary = shared_target_memory.summarize(runs)

    assert summary["t12_attach_peak_mib"] == 110
    assert summary["t96_attach_peak_mib"] == 440
    assert summary["t96_close_held_mib"] == 20
    assert summary["flat_attach_peak_ratio"] == 4.0
    assert summary["flat_close_held_ratio"] == 1.0  # 20 over the 20 MiB floor


def test_flatness_counts_a_cheap_small_session_as_the_per_session_target() -> None:
    runs = {
        12: [_run(100, **_all_phases(0, 0))],
        96: [_run(100, **_all_phases(30, 30))],
    }

    assert shared_target_memory.summarize(runs)["flat_attach_peak_ratio"] == 1.5


def test_every_phase_and_shape_is_budgeted_with_the_flatness_ratios_that_mean_something() -> (
    None
):
    summary = shared_target_memory.summarize({
        12: [_run(100, **_all_phases(50, 5))],
        96: [_run(100, **_all_phases(60, 6))],
    })

    limits = shared_budget.updated([_report(**summary)])["target"]["target_memory"]

    phases = shared_target_memory.PHASES
    assert set(limits) == (
        {"shapes_turns"}
        | {
            f"t{turns}_{phase}_{kind}_mib"
            for turns in (12, 96)
            for phase in phases
            for kind in ("peak", "held")
        }
    )
    assert limits["t96_attach_peak_mib"] == 74  # 60 * 1.1 + 8
    assert not [metric for metric in limits if metric.startswith("flat_")]


def test_a_limit_the_report_goes_over_names_the_phase_the_numbers_and_the_repro() -> (
    None
):
    budgets = {
        "runtimes": {
            "target": {
                "target_memory": {"shapes_turns": [12, 96], "t96_attach_peak_mib": 500}
            }
        },
        "why": {"peak_mib": "the highest the process went during the phase"},
    }

    problems = shared_budget.check(_report(t96_attach_peak_mib=1592.4), budgets)

    assert problems[0] == (
        "[target/target_memory] t96_attach_peak_mib: 1592.4, budget 500 "
        "(the highest the process went during the phase)"
    )
    assert "shared run .@target --scenarios target_memory" in problems[1]


def test_a_report_of_other_shapes_is_refused_not_compared() -> None:
    budgets = {
        "runtimes": {
            "target": {"target_memory": {"shapes_turns": [12, 64], "t12_x": 1}}
        }
    }

    [problem] = shared_budget.check(_report(), budgets)

    assert "budgeted for {'shapes_turns': [12, 64]}" in problem


def test_lowering_takes_the_smaller_limit_adds_new_ones_and_never_raises() -> None:
    existing = {
        "target": {
            "target_memory": {
                "shapes_turns": [12, 96],
                "t96_attach_peak_mib": 500,
                "t96_turn_peak_mib": 100,
            }
        }
    }
    report = _report(
        t96_attach_peak_mib=200, t96_turn_peak_mib=300, t96_close_held_mib=10
    )

    merged, changes = shared_budget.lowered(existing, [report])

    table = merged["target"]["target_memory"]
    assert table["t96_attach_peak_mib"] == 228  # 200 * 1.1 + 8
    assert table["t96_turn_peak_mib"] == 100
    assert table["t96_close_held_mib"] == 19
    assert changes == [
        "[target/target_memory] t96_attach_peak_mib: 500 -> 228",
        "[target/target_memory] t96_close_held_mib: new limit 19",
    ]
    assert existing["target"]["target_memory"]["t96_attach_peak_mib"] == 500


def test_lowering_refuses_a_report_of_other_shapes() -> None:
    existing = {"target": {"target_memory": {"shapes_turns": [12, 64]}}}

    with pytest.raises(ValueError, match="shapes_turns"):
        shared_budget.lowered(existing, [_report(t96_attach_peak_mib=1)])


def test_the_scenario_is_opt_in_and_only_runs_on_the_target_runtime() -> None:
    assert "target_memory" not in shared.parse_scenarios(None)
    assert shared.parse_scenarios("target_memory") == ("target_memory",)
    with pytest.raises(ValueError, match="needs two or more sizes"):
        shared.TargetMemorySpec(shapes_turns=(8,))
    with pytest.raises(ValueError, match="repeats must be positive"):
        shared.TargetMemorySpec(repeats=0)
    with pytest.raises(ValueError, match="work_repeats must be positive"):
        shared.TargetMemorySpec(work_repeats=0)


def test_the_report_renders_a_table_with_the_meter_and_the_ratios() -> None:
    runs = {
        12: [_run(100, **_all_phases(50, 5))],
        96: [_run(100, **_all_phases(200, 20))],
    }
    scenario = {
        "shapes_turns": [12, 96],
        "repeats": 1,
        "method": {"method": "linux_vmhwm", "allocated_mib": 24.0, "peak_mib": 23.9},
        "summary": shared_target_memory.summarize(runs),
    }

    text = "\n".join(shared_target_memory.render_section("target_memory", scenario))

    assert "Meter `linux_vmhwm`: a 24 MiB transient reads 23.9 MiB" in text
    assert "| attach | 50 | 5 | 200 | 20 | 4 | 1 |" in text
    assert (
        "(the lowest for t12_reopen_peak_mib, t96_close_held_mib, t96_idle_held_mib, t96_reopen_peak_mib, t96_turn_held_mib)"
        in text
    )


class _FakeMeter:
    method = "fake"

    def __init__(self) -> None:
        self.level = 100.0
        self.peak = 100.0

    def current_mib(self) -> float:
        return self.level

    def peak_mib(self) -> float:
        return self.peak

    def reset_peak(self) -> None:
        self.peak = self.level

    def grow(self, to: float) -> None:
        self.level = to
        self.peak = max(self.peak, to)


@pytest.mark.asyncio
async def test_a_phase_counts_work_that_runs_on_after_the_request_returned() -> None:
    meter = _FakeMeter()

    async def action() -> None:
        async def deferred() -> None:
            await asyncio.sleep(0.02)
            meter.grow(400.0)
            meter.level = 130.0

        asyncio.get_running_loop().create_task(deferred())

    phase = await shared_target_memory._phase(meter, 100.0, action, settle_s=0.2)

    assert phase["peak_mib"] == 300.0
    assert phase["held_mib"] == 30.0


class _Heap(_FakeMeter):
    """A process whose allocator may keep freed memory resident, like glibc's arenas."""

    def __init__(self) -> None:
        super().__init__()
        self.level = 0.0
        self.peak = 0.0
        self.cached = 0.0

    def alloc(self, mib: float) -> None:
        reused = min(self.cached, mib)
        self.cached -= reused
        self.grow(self.level + mib - reused)

    def free(self, mib: float, *, to_os: bool) -> None:
        if to_os:
            self.level -= mib
        else:
            self.cached += mib


async def _attach_then_turn(*, attach_frees_to_os: bool) -> dict[str, dict[str, float]]:
    heap = _Heap()

    async def attach() -> None:
        heap.alloc(100.0)
        heap.free(60.0, to_os=attach_frees_to_os)

    async def turn() -> None:
        heap.alloc(50.0)
        heap.free(50.0, to_os=True)

    return {
        "attach": await shared_target_memory._phase(heap, 0.0, attach, settle_s=0.0),
        "turn": await shared_target_memory._phase(heap, 0.0, turn, settle_s=0.0),
    }


@pytest.mark.asyncio
async def test_a_lower_level_after_attach_does_not_raise_the_peak_of_the_next_phase() -> (
    None
):
    """The turn does the same allocations in both runs. When attach hands 60 MiB back to the OS
    instead of keeping it in the allocator, the turn grows the process by 50 MiB instead of 0, but
    the process never reaches more than it did: its peak must not read higher.
    """
    keeps = await _attach_then_turn(attach_frees_to_os=False)
    returns = await _attach_then_turn(attach_frees_to_os=True)

    assert returns["attach"]["held_mib"] < keeps["attach"]["held_mib"]
    assert returns["turn"]["peak_mib"] <= keeps["turn"]["peak_mib"]


@pytest.mark.asyncio
async def test_a_phase_reports_what_the_high_water_mark_and_the_sampler_each_saw() -> (
    None
):
    class Both(_FakeMeter):
        def hwm_mib(self) -> float:
            return self.peak - 3.0

        def sampled_mib(self) -> float:
            return self.peak

    meter = Both()

    async def action() -> None:
        meter.grow(150.0)

    phase = await shared_target_memory._phase(meter, 100.0, action, settle_s=0.0)

    assert phase["peak_mib"] == 50.0
    assert phase["peak_hwm_mib"] == 47.0
    assert phase["peak_sampled_mib"] == 50.0


@pytest.mark.asyncio
async def test_the_diagnostic_peaks_are_read_with_the_peak_not_after_the_held_sampling() -> (
    None
):
    class LateAllocation(_FakeMeter):
        reads_since_reset = 0

        def reset_peak(self) -> None:
            super().reset_peak()
            self.reads_since_reset = 0

        def current_mib(self) -> float:
            self.reads_since_reset += 1
            if (
                self.reads_since_reset == 2
            ):  # the 1st is check_reset's: this is the held sampling's
                self.peak += 40.0
            return self.level

        def hwm_mib(self) -> float:
            return self.peak - 3.0

        def sampled_mib(self) -> float:
            return self.peak

    meter = LateAllocation()

    async def action() -> None:
        meter.grow(150.0)

    phase = await shared_target_memory._phase(meter, 100.0, action, settle_s=0.0)

    assert phase["peak_mib"] == 50.0
    assert phase["peak_hwm_mib"] == 47.0
    assert phase["peak_sampled_mib"] == 50.0


@pytest.mark.asyncio
async def test_sampling_the_level_leaves_the_event_loop_free_for_the_app_server_reader() -> (
    None
):
    loop = asyncio.get_running_loop()
    ticks: list[float] = []
    done = asyncio.Event()

    async def ticker() -> None:
        while not done.is_set():
            ticks.append(loop.time())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.03)
    await shared_target_memory._phase(_FakeMeter(), 100.0, None, settle_s=0.0)
    done.set()
    await task

    assert max(b - a for a, b in zip(ticks, ticks[1:], strict=False)) < 0.1


class _StoppingApp:
    pid = None

    async def stop(self, **_: object) -> None:
        raise RuntimeError("stop failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("driver_fails", ["spawn", "stop"])
async def test_the_fake_model_is_closed_whichever_step_of_a_run_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver_fails: str
) -> None:
    store = tmp_path / "store"
    (store / "home").mkdir(parents=True)
    (store / "home" / "manifest.json").write_text(
        json.dumps({"big": "sid", "project": str(tmp_path)})
    )
    monkeypatch.setattr(shared_target_memory.store_gen, "MANIFEST", "manifest.json")
    servers: list[Any] = []
    serve = fake_model.serve

    async def tracking_serve(*args: Any, **kwargs: Any) -> Any:
        servers.append(await serve(*args, **kwargs))
        return servers[-1]

    async def spawn(*_: Any, **__: Any) -> Any:
        if driver_fails == "spawn":
            raise RuntimeError("spawn failed")
        return SimpleNamespace(app=_StoppingApp())

    monkeypatch.setattr(fake_model, "serve", tracking_serve)
    monkeypatch.setattr(shared, "_spawn_driver", spawn)

    with pytest.raises(RuntimeError, match="failed"):
        await shared_target_memory._measure(
            None,  # type: ignore[arg-type]
            shared.TargetMemorySpec(),
            store,
            tmp_path / "run",
        )

    assert len(servers) == 1
    assert not servers[0].is_serving()


@pytest.mark.asyncio
async def test_the_fake_model_listens_where_the_generated_session_saved_its_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    (store / "home").mkdir(parents=True)
    (store / "home" / "manifest.json").write_text(
        json.dumps({"big": "sid", "project": str(tmp_path)})
    )
    (store / "home" / "config.toml").write_text(
        '[[providers]]\nname = "perf-fake"\napi_base = "http://127.0.0.1:41873/v1"\n'
    )
    monkeypatch.setattr(shared_target_memory.store_gen, "MANIFEST", "manifest.json")
    calls: list[tuple[int, object]] = []

    async def serve(_host: str, port: int, *_: Any, **kwargs: Any) -> Any:
        calls.append((port, kwargs.get("text_ack_for")))
        raise RuntimeError("stop here")

    monkeypatch.setattr(fake_model, "serve", serve)

    with pytest.raises(RuntimeError, match="stop here"):
        await shared_target_memory._measure(
            None,  # type: ignore[arg-type]
            shared.TargetMemorySpec(),
            store,
            tmp_path / "run",
        )

    # A saved session keeps the port of the model it was generated against.
    [(port, text_ack)] = calls
    assert port == 41873
    assert text_ack is None


def test_a_peak_that_did_not_reset_fails_the_run_instead_of_hiding_a_later_phase() -> (
    None
):
    meter = _FakeMeter()
    meter.peak = 900.0

    with pytest.raises(memory_probe.MeterUnavailable, match="800.0 MiB above"):
        memory_probe.check_reset(meter)

    meter.reset_peak()
    memory_probe.check_reset(meter)


def _scenario_with_runs(small: list[float], big: list[float]) -> dict[str, Any]:
    def runs(values: list[float]) -> list[dict[str, Any]]:
        return [
            {
                "base_mib": 100,
                "phases": {
                    name: {
                        "peak_mib": v,
                        "held_mib": v,
                        "cpu_s": v / 100,
                        "wall_s": 1.0,
                    }
                    for name in shared_target_memory.PHASES
                },
            }
            for v in values
        ]

    return {
        "shapes_turns": [12, 96],
        "repeats": len(small),
        "runs": {"12": runs(small), "96": runs(big)},
        "summary": {},
    }


def test_calibration_is_the_worst_median_of_three_over_every_choice_of_repeats() -> (
    None
):
    scenario = _scenario_with_runs(
        small=[100, 100, 100, 100, 100], big=[200, 200, 200, 400, 400]
    )

    figures = shared_target_memory.calibration(scenario)

    assert figures["t12_attach_peak_mib"] == 100
    assert figures["t96_attach_peak_mib"] == 400  # the triple 200, 400, 400
    assert not [metric for metric in figures if metric.startswith("flat_")]
    assert figures["t96_attach_cpu_s"] == 4.0
    assert figures["t12_attach_cpu_s"] == 1.0
    assert (
        shared_target_memory.summarize({
            12: [_run(100, **_all_phases(100, 100))] * 5,
            96: [_run(100, **_all_phases(v, v)) for v in (200, 200, 200, 400, 400)],
        })["t96_attach_peak_mib"]
        == 200
    )


def test_the_reopen_peak_is_the_lowest_repeat_not_the_heap_a_close_kept() -> None:
    # On main a 12-turn close keeps about 100 MiB of freed heap in about 1 repeat of 6 and the
    # reopen runs inside it: 51 to 68 MiB, or the close's held plus about 6. A 96-turn close keeps
    # freed heap the allocator does not give back in about 1 repeat of 5 (VIBE-7342), and its
    # reopen peak reads that too.
    def repeat(reopen_peak: float) -> shared_target_memory._Run:
        return _run(100, **{**_all_phases(60, 30), "reopen": (reopen_peak, 60, 1.0)})

    runs = {
        12: [repeat(peak) for peak in (105, 58, 110)],
        96: [repeat(peak) for peak in (230, 140, 190)],
    }

    summary = shared_target_memory.summarize(runs)

    assert summary["t12_reopen_peak_mib"] == 58
    assert summary["t96_reopen_peak_mib"] == 140  # the lowest, not the median 190
    assert summary["t12_reopen_held_mib"] == 60
    assert summary["t12_attach_peak_mib"] == 60


def test_the_96_turn_held_rows_are_the_lowest_repeat_not_the_heap_a_close_kept() -> (
    None
):
    # VIBE-7342: on main the 96-turn turn, idle and close held rows sit inside the noise a close
    # leaves when the allocator keeps the heap it freed (98 to 305 MiB over 141 repeats against
    # the 241 limit, and a full collection does not release it), so their median fails about one
    # main attempt in seven. The lowest repeat is the one that gave the heap back. The reopen and
    # reopen_close held rows keep the median: their limits cover the noise.
    def repeat(held: float, reopen_peak: float) -> shared_target_memory._Run:
        return _run(
            100, **{**_all_phases(60, held), "reopen": (reopen_peak, held, 1.0)}
        )

    runs = {
        12: [repeat(held, 60) for held in (20, 30, 40)],
        96: [repeat(held, peak) for held, peak in ((250, 300), (190, 240), (210, 260))],
    }

    summary = shared_target_memory.summarize(runs)

    assert summary["t96_turn_held_mib"] == 190  # the lowest, not the median 210
    assert summary["t96_idle_held_mib"] == 190
    assert summary["t96_close_held_mib"] == 190
    assert summary["t96_reopen_peak_mib"] == 240  # the lowest, not the median 260
    assert summary["t96_reopen_held_mib"] == 210  # still the median
    assert summary["t96_reopen_close_held_mib"] == 210  # still the median
    assert summary["t96_attach_held_mib"] == 210  # still the median
    assert (
        summary["t12_close_held_mib"] == 30
    )  # a 12-turn held row keeps the median, not the lowest 20


def test_calibration_of_the_lowest_rows_is_the_worst_lowest_of_three() -> None:
    scenario = _scenario_with_runs(
        small=[58, 59, 105, 108, 110], big=[140, 150, 190, 230, 240]
    )

    figures = shared_target_memory.calibration(scenario)

    assert figures["t12_reopen_peak_mib"] == 105  # the triple 105, 108, 110
    assert (
        figures["t96_reopen_peak_mib"] == 190
    )  # a lowest row: the triple 190, 230, 240
    assert figures["t96_turn_held_mib"] == 190  # a lowest row too
    assert figures["t96_close_held_mib"] == 190
    assert figures["t12_attach_peak_mib"] == 108  # a median row: 59, 108, 110
    assert figures["t96_attach_peak_mib"] == 230  # a median row: 190, 230, 240


def test_a_report_with_all_its_repeats_sets_limits_a_lane_run_stays_under() -> None:
    scenario = _scenario_with_runs(
        small=[100, 100, 100, 100, 100], big=[200, 200, 200, 400, 400]
    )
    report = {
        "runtime": "target",
        "scenarios": {
            "target_memory": {
                "name": "target_memory",
                "status": "ok",
                "server_env": shared_target_memory.SERVER_ENV,
                "memory_meter": memory_probe.MEMORY_METER,
                **scenario,
            }
        },
    }

    limits = shared_budget.updated([report])["target"]["target_memory"]

    assert limits["t96_attach_peak_mib"] == 448  # 400 * 1.1 + 8


def test_the_committed_budgets_cover_every_phase_of_both_shapes() -> None:
    table = shared_budget.load()["runtimes"]["target"]["target_memory"]
    shapes = table["shapes_turns"]
    expected = {
        f"t{turns}_{phase}_{suffix}"
        for turns in shapes
        for phase in shared_target_memory.PHASES
        for suffix in ("peak_mib", "held_mib", "cpu_s", *shared_target_work.METRICS)
    }

    assert shapes == list(shared.TargetMemorySpec().shapes_turns)
    assert expected == {
        metric for metric in table if not metric.startswith("flat_")
    } - {"shapes_turns"}
    assert all(table[metric] > 0 for metric in expected if "_cpu_s" in metric)
    assert all(table[metric] > 0 for metric in expected if "_peak_mib" in metric)


def test_the_phases_that_must_not_touch_the_saved_session_have_zero_work_limits() -> (
    None
):
    table = shared_budget.load()["runtimes"]["target"]["target_memory"]

    for turns in table["shapes_turns"]:
        for phase in ("idle", "close", "reopen_close"):
            assert table[f"t{turns}_{phase}_store_read_mib"] == 0
            assert table[f"t{turns}_{phase}_store_written_mib"] == 0
            assert table[f"t{turns}_{phase}_core_restores"] == 0
        assert table[f"t{turns}_turn_core_restores"] == 0
        assert table[f"t{turns}_attach_core_restores"] == 2


def test_lowering_never_adds_a_flatness_ratio_the_table_does_not_have() -> None:
    summary = shared_target_memory.summarize({
        12: [_run(100, **_all_phases(50, 5))],
        96: [_run(100, **_all_phases(60, 6))],
    })
    existing = {"target": {"target_memory": {"shapes_turns": [12, 96]}}}

    merged, changes = shared_budget.lowered(existing, [_report(**summary)])

    assert not [m for m in merged["target"]["target_memory"] if m.startswith("flat_")]
    assert not [line for line in changes if "flat_" in line]


def test_sessions_that_are_not_the_size_the_shapes_claim_fail_the_run() -> None:
    mib = 1 << 20
    shared_target_memory.check_store_sizes({12: 9.8 * mib, 96: 38.2 * mib})

    with pytest.raises(RuntimeError, match="96-turn session is 24.0 MiB on disk"):
        shared_target_memory.check_store_sizes({12: 9.8 * mib, 96: 24 * mib})
    with pytest.raises(RuntimeError, match="12-turn session is 5.9 MiB on disk"):
        shared_target_memory.check_store_sizes({12: 5.9 * mib, 96: 38.2 * mib})
    with pytest.raises(RuntimeError, match="shapes do not differ in size"):
        shared_target_memory.check_store_sizes({12: 12.9 * mib, 96: 38.2 * mib})


def test_a_report_of_fewer_repeats_than_the_limits_are_for_is_refused() -> None:
    budgets = {
        "runtimes": {
            "target": {
                "target_memory": {"shapes_turns": [12, 96], "t96_attach_peak_mib": 1}
            }
        }
    }
    report = _report(t96_attach_peak_mib=0.5)
    report["scenarios"]["target_memory"]["shapes_turns"] = [12, 96]
    report["scenarios"]["target_memory"]["repeats"] = 1

    [problem] = shared_budget.check(report, budgets)

    assert "the report ran 1 (--tm-repeats 3)" in problem


def test_limits_are_never_set_from_a_report_of_fewer_repeats_than_the_lane_runs() -> (
    None
):
    summary = shared_target_memory.summarize({
        12: [_run(100, **_all_phases(1, 1))],
        96: [_run(100, **_all_phases(1, 1))],
    })
    report = _report(**summary)
    report["scenarios"]["target_memory"]["repeats"] = 1

    with pytest.raises(ValueError, match="1 repeat"):
        shared_budget.lowered({}, [report])
    with pytest.raises(ValueError, match="1 repeat"):
        shared_budget.updated([report])


def test_cpu_rows_come_from_a_report_of_nine_repeats_with_loose_headroom() -> None:
    summary = shared_target_memory.summarize({
        12: [_run(100, **_all_phases(50, 5, 0.4))],
        96: [_run(100, **_all_phases(60, 6, 2.3))],
    })

    limits = shared_budget.updated([_report_of(summary, 9)])["target"]["target_memory"]

    assert summary["t96_attach_cpu_s"] == 2.3
    assert limits["t96_attach_cpu_s"] == 3.7  # 2.3 * 1.5 rounded up to 0.1, + 0.2
    assert limits["t12_idle_cpu_s"] == 0.8  # 0.4 * 1.5 + 0.2


def test_update_keeps_the_cpu_and_work_rows_a_thin_report_cannot_set() -> None:
    runs = {
        12: [_run(100, **_all_phases(5, 5, 0.4))],
        96: [_run(100, **_all_phases(5, 5, 0.4))],
    }
    thin = shared_target_memory.summarize(runs, {12: [_work()], 96: [_work()]})
    existing_table = {
        "shapes_turns": [12, 96],
        "t12_attach_cpu_s": 0.9,
        "t12_turn_store_writes": 50,
    }

    limits = shared_budget.updated([_report_of(thin, 3, work_repeats=1)])
    kept = shared_budget._keeping_unset_rows(
        {"target_memory": existing_table}, limits["target"]
    )["target_memory"]

    assert not [m for m in limits["target"]["target_memory"] if m.endswith("_cpu_s")]
    assert not [
        m for m in limits["target"]["target_memory"] if m.endswith("_store_writes")
    ]
    assert kept["t12_attach_cpu_s"] == 0.9
    assert kept["t12_turn_store_writes"] == 50
    assert "t12_attach_peak_mib" in kept


def test_a_report_of_three_repeats_sets_no_cpu_limit() -> None:
    summary = shared_target_memory.summarize({
        12: [_run(100, **_all_phases(50, 5, 0.4))],
        96: [_run(100, **_all_phases(60, 6, 2.3))],
    })
    existing = {"target": {"target_memory": {"shapes_turns": [12, 96]}}}

    limits = shared_budget.updated([_report(**summary)])["target"]["target_memory"]
    merged, _ = shared_budget.lowered(existing, [_report(**summary)])

    assert not [m for m in limits if m.endswith("_cpu_s")]
    assert "t96_attach_peak_mib" in limits
    assert not [m for m in merged["target"]["target_memory"] if m.endswith("_cpu_s")]


def _work(**turn: float) -> dict[str, dict[str, float]]:
    zero = dict.fromkeys(shared_target_work.METRICS, 0)
    return {
        phase: {**zero, **(turn if phase == "turn" else {})}
        for phase in shared_target_memory.PHASES
    }


def test_work_rows_are_the_highest_count_of_the_repeats_with_little_headroom() -> None:
    runs = {
        12: [_run(100, **_all_phases(50, 5))],
        96: [_run(100, **_all_phases(60, 6))],
    }
    work = {
        12: [_work(fsyncs=86, store_written_mib=181.8), _work(fsyncs=87)],
        96: [_work(fsyncs=60, core_restores=2, store_writes=83)],
    }

    summary = shared_target_memory.summarize(runs, work)
    limits = shared_budget.updated([_report(**summary)])["target"]["target_memory"]

    assert summary["t12_turn_fsyncs"] == 87
    assert summary["t12_turn_store_written_mib"] == 181.8
    assert limits["t12_turn_fsyncs"] == 89  # 87 * 1.02, rounded
    assert limits["t96_turn_fsyncs"] == 61
    assert limits["t12_turn_store_written_mib"] == 183.7  # 1 % over
    assert (
        limits["t96_turn_core_restores"] == 2
    )  # a restore count has no headroom to hide in
    assert limits["t96_turn_store_writes"] == 85  # 83 * 1.02, rounded
    assert limits["t96_close_core_restores"] == 0
    assert limits["t12_idle_store_read_mib"] == 0
    assert "t12_turn_spawns" not in limits


def test_calibration_keeps_the_highest_work_count_of_a_report() -> None:
    scenario = {
        "runs": {
            "12": [_run(100, **_all_phases(5, 5)).__dict__] * 3,
            "96": [_run(100, **_all_phases(5, 5)).__dict__] * 3,
        },
        "work": {"12": [_work(fsyncs=22), _work(fsyncs=25)], "96": [_work(fsyncs=60)]},
    }

    figures = shared_target_memory.calibration(scenario)

    assert figures["t12_turn_fsyncs"] == 25
    assert figures["t96_turn_fsyncs"] == 60


def test_lower_takes_a_work_row_to_zero_and_never_raises_a_work_or_cpu_row() -> None:
    runs = {12: [_run(100, **_all_phases(5, 5))], 96: [_run(100, **_all_phases(5, 5))]}
    quiet = shared_target_memory.summarize(runs, {12: [_work()], 96: [_work()]})
    noisy = shared_target_memory.summarize(
        runs, {12: [_work(store_written_mib=9.0, core_restores=3)], 96: [_work()]}
    )
    existing = {
        "target": {
            "target_memory": {
                "shapes_turns": [12, 96],
                "t12_turn_store_written_mib": 9.1,
                "t12_turn_core_restores": 3,
                "t12_attach_cpu_s": 1.0,
            }
        }
    }

    lowered, changes = shared_budget.lowered(existing, [_report(**quiet)])
    kept, _ = shared_budget.lowered(lowered, [_report(**noisy)])

    table = kept["target"]["target_memory"]
    assert table["t12_turn_store_written_mib"] == 0
    assert table["t12_turn_core_restores"] == 0
    assert table["t12_attach_cpu_s"] == 1.0  # a 3-repeat report leaves CPU alone
    assert any("t12_turn_core_restores: 3 -> 0" in line for line in changes)


def test_a_report_that_lost_a_work_row_fails_the_check_by_name() -> None:
    runs = {12: [_run(100, **_all_phases(5, 5))], 96: [_run(100, **_all_phases(5, 5))]}
    summary = shared_target_memory.summarize(runs, {12: [_work()], 96: [_work()]})
    limits = shared_budget.updated([_report(**summary)])
    del summary["t96_attach_core_restores"]

    problems = shared_budget.check(_report(**summary), {"runtimes": limits, "why": {}})

    assert any("t96_attach_core_restores: not measured" in p for p in problems)


def test_the_report_shows_the_held_level_before_the_collection_next_to_the_limits() -> (
    None
):
    def repeat(uncollected: float) -> dict[str, Any]:
        run = _run(100, **_all_phases(300, 190))
        for phase in run.phases.values():
            phase["held_uncollected_mib"] = phase["held_mib"]
        run.phases["turn"]["held_uncollected_mib"] = uncollected
        return {"base_mib": run.base_mib, "phases": run.phases}

    runs = {
        12: [_run(100, **_all_phases(50, 5))],
        96: [_run(100, **_all_phases(300, 190))],
    }
    scenario = {
        "shapes_turns": [12, 96],
        "repeats": 3,
        "method": {"method": "m", "allocated_mib": 24, "peak_mib": 24},
        "summary": shared_target_memory.summarize(runs),
        "runs": {"12": [], "96": [repeat(190), repeat(253), repeat(196)]},
    }

    text = "\n".join(shared_target_memory.render_section("target_memory", scenario))

    assert "after a full garbage collection" in text
    assert "| turn | - | 196 |" in text


def test_the_report_shows_the_work_of_each_phase_next_to_the_memory() -> None:
    runs = {12: [_run(100, **_all_phases(5, 5))], 96: [_run(100, **_all_phases(5, 5))]}
    work = {12: [_work(fsyncs=53)], 96: [_work(store_writes=83)]}
    scenario = {
        "shapes_turns": [12, 96],
        "repeats": 1,
        "work_repeats": 1,
        "method": {"method": "m", "allocated_mib": 24, "peak_mib": 24},
        "cpu_method": {"method": "c", "burned_s": 0.4, "seen_s": 0.4},
        "summary": shared_target_memory.summarize(runs, work),
    }
    scenario["work"] = work

    text = "\n".join(shared_target_memory.render_section("target_memory", scenario))

    assert "| turn | 0 | 0 | 0 | 53 | 0 | 0 | 0 |" in text
    assert "saved session rewrites" in text


def test_a_report_from_before_the_cpu_rows_still_calibrates_the_memory_rows() -> None:
    def old_run(peak: float) -> dict[str, Any]:
        run = _run(100, **_all_phases(peak, 5)).__dict__
        for phase in run["phases"].values():
            del phase["cpu_s"]
        return run

    scenario = {"runs": {"12": [old_run(10)] * 3, "96": [old_run(20)] * 3}}

    figures = shared_target_memory.calibration(scenario)

    assert figures["t96_attach_peak_mib"] == 20
    assert not [metric for metric in figures if metric.endswith("_cpu_s")]


def test_a_report_whose_work_lacks_a_newer_metric_still_calibrates() -> None:
    work = {12: [_work()], 96: [_work()]}
    for shape in work.values():
        for phase in shape[0].values():
            del phase["json_dump_kib"]
    scenario = {
        "runs": {
            "12": [_run(100, **_all_phases(5, 5)).__dict__] * 3,
            "96": [_run(100, **_all_phases(5, 5)).__dict__] * 3,
        },
        "work": {str(shape): repeats for shape, repeats in work.items()},
    }

    figures = shared_target_memory.calibration(scenario)

    assert "t12_attach_core_restores" in figures
    assert not [metric for metric in figures if metric.endswith("_json_dump_kib")]


def test_the_cpu_meter_reads_back_the_cpu_a_child_burned() -> None:
    result = cpu_probe.calibrate(0.4)

    assert float(result["seen_s"]) == pytest.approx(0.4, abs=0.08)
    cpu_probe.check_calibration(result)


def test_a_cpu_meter_in_the_wrong_unit_fails_the_run() -> None:
    wrong = {"method": "darwin_rusage", "burned_s": 0.4, "seen_s": 16.7}

    with pytest.raises(memory_probe.MeterUnavailable, match="read 16.7 s"):
        cpu_probe.check_calibration(wrong)


def test_utime_and_stime_come_from_the_proc_stat_line_even_with_spaces_in_the_name() -> (
    None
):
    line = "42 (my (odd) name) S 1 42 42 0 -1 4194304 100 0 0 0 250 70 0 0 20 0 1 0"

    assert cpu_probe.parse_stat_ticks(line) == 320


def test_every_opt_in_scenario_is_served_by_one_registered_module() -> None:
    assert set(shared.OPT_IN_MODULES) == set(shared.OPT_IN_SCENARIOS)
    for module in set(shared.OPT_IN_MODULES.values()):
        loaded = importlib.import_module(module)
        for hook in ("run_scenario", "render_section", "render_compare"):
            assert callable(getattr(loaded, hook)), f"{module}.{hook}"


def test_a_registered_scenario_is_rendered_without_editing_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ModuleType("fake_scenario_module")
    fake.render_section = lambda name, sc: [f"section {name}", ""]  # type: ignore[attr-defined]
    fake.render_compare = lambda name, a, b, sa, sb: [f"compare {name}"]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_scenario_module", fake)
    monkeypatch.setitem(shared.OPT_IN_MODULES, "fake", "fake_scenario_module")
    monkeypatch.setattr(shared, "OPT_IN_SCENARIOS", (*shared.OPT_IN_SCENARIOS, "fake"))

    report = {"variant": "v", "scenarios": {"fake": {"status": "ok"}}}
    ok = {"status": "ok"}

    assert "section fake" in shared.render_run_markdown(report)
    assert shared._render_compare_section("fake", "a", "b", ok, ok) == ["compare fake"]


def test_every_why_entry_describes_a_metric_some_table_budgets() -> None:
    budgets = shared_budget.load()
    budgeted = {
        metric
        for scenarios in budgets["runtimes"].values()
        for table in scenarios.values()
        for metric in table
    }

    unused = [
        key
        for key in budgets["why"]
        if not any(metric == key or metric.endswith(f"_{key}") for metric in budgeted)
    ]

    assert not unused, f"descriptions of metrics no limit row exists for: {unused}"


@pytest.mark.asyncio
async def test_a_port_another_process_holds_for_a_moment_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[int] = []

    async def serve(_host: str, port: int, *_: Any, **__: Any) -> str:
        attempts.append(port)
        if len(attempts) < 3:
            raise OSError(errno.EADDRINUSE, "Address already in use")
        return "server"

    monkeypatch.setattr(fake_model, "serve", serve)

    result = await fake_model.serve_on(
        "127.0.0.1", 4242, tmp_path / "m.jsonl", 7, delay_s=0.0
    )

    assert result == "server"
    assert attempts == [4242, 4242, 4242]


@pytest.mark.asyncio
async def test_a_port_that_stays_taken_fails_naming_the_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def serve(*_: Any, **__: Any) -> str:
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(fake_model, "serve", serve)

    with pytest.raises(RuntimeError, match="port 4242"):
        await fake_model.serve_on(
            "127.0.0.1", 4242, tmp_path / "m.jsonl", 7, attempts=2, delay_s=0.0
        )


@pytest.mark.asyncio
async def test_another_error_than_a_taken_port_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def serve(*_: Any, **__: Any) -> str:
        nonlocal calls
        calls += 1
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(fake_model, "serve", serve)

    with pytest.raises(OSError, match="Permission denied"):
        await fake_model.serve_on("127.0.0.1", 4242, tmp_path / "m.jsonl", 7)

    assert calls == 1


def _lane_report(*cpus: float, shapes: tuple[int, ...] = (12, 96)) -> dict[str, Any]:
    cpus = cpus * 3 if len(cpus) == 1 else cpus or (0.5,) * 3
    runs = {
        turns: [_run(100, **_all_phases(50 + turns // 12, 5, cpu)) for cpu in cpus]
        for turns in shapes
    }
    work = {turns: [_work(), _work()] for turns in shapes}
    report = _report_of(shared_target_memory.summarize(runs, work), len(cpus))
    scenario = report["scenarios"]["target_memory"]
    scenario["shapes_turns"] = list(shapes)
    scenario["runs"] = {
        str(turns): [{"base_mib": r.base_mib, "phases": r.phases} for r in repeats]
        for turns, repeats in runs.items()
    }
    scenario["work"] = {str(turns): repeats for turns, repeats in work.items()}
    return report


def _cpu_rows(*reports: dict[str, Any]) -> dict[str, Any]:
    limits = shared_budget.updated(list(reports))["target"]["target_memory"]
    return {m: v for m, v in limits.items() if m.endswith("_cpu_s")}


def _made_another_way(reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for index, report in enumerate(reports):
        scenario = report["scenarios"]["target_memory"]
        del scenario["server_env"]
        scenario["runs"] = {
            turns: [{**r, "base_mib": r["base_mib"] + index + 1} for r in repeats]
            for turns, repeats in scenario["runs"].items()
        }
    return reports


def _server_rows(rows: dict[str, Any]) -> dict[str, Any]:
    return {
        m: v
        for m, v in rows.items()
        if m.endswith(("_peak_mib", "_held_mib", "_cpu_s"))
    }


def test_reports_of_another_server_configuration_set_no_memory_or_cpu_row() -> None:
    old = _made_another_way([_lane_report(0.4, 0.5, 0.45) for _ in range(3)])
    current = [_lane_report(0.5 + 0.05 * i, 0.6, 0.55) for i in range(3)]
    current_only = shared_budget.updated(current)["target"]["target_memory"]
    notes: list[str] = []

    mixed = shared_budget.updated([*old, *current], notes)["target"]["target_memory"]
    nothing = shared_budget.updated(old)["target"]["target_memory"]

    assert _server_rows(mixed) == _server_rows(current_only)
    assert "t12_attach_cpu_s" in mixed
    assert not _server_rows(nothing)
    assert any("malloc arena" in line for line in notes)


def test_update_keeps_the_rows_that_reports_of_another_setting_cannot_set(
    tmp_path: Path,
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\n"
        "shapes_turns = [12, 96]\n"
        "t12_attach_cpu_s = 5.0\n"
        "t12_attach_peak_mib = 10\n"
        "t96_idle_held_mib = 20\n"
    )
    files = [
        _write(tmp_path / f"r{i}.json", report)
        for i, report in enumerate(
            _made_another_way([_lane_report(0.4 + 0.05 * i) for i in range(3)])
        )
    ]

    assert (
        shared_budget.main(["update", *map(str, files), "--budgets", str(budgets)]) == 0
    )

    table = tomllib.loads(budgets.read_text())["runtimes"]["target"]["target_memory"]
    assert table["t12_attach_cpu_s"] == 5.0
    assert table["t12_attach_peak_mib"] == 10
    assert table["t96_idle_held_mib"] == 20


def test_update_drops_the_rows_of_a_shape_the_reports_no_longer_run() -> None:
    existing = {"target_memory": {"shapes_turns": [12, 96], "t96_attach_peak_mib": 50}}
    reports = [_lane_report(0.4 + 0.05 * i) for i in range(3)]
    for report in reports:
        scenario = report["scenarios"]["target_memory"]
        scenario["shapes_turns"] = [12]
        del scenario["runs"]["96"], scenario["work"]["96"]

    limits = shared_budget.updated(reports)["target"]
    kept = shared_budget._keeping_unset_rows(existing, limits)["target_memory"]

    assert not [m for m in kept if m.startswith("t96_")]


def test_the_checked_in_budgets_are_what_the_next_update_writes_back() -> None:
    budgets = shared_budget.load(shared_budget.BUDGETS)

    written = shared_budget.render(budgets["runtimes"], budgets["why"])

    assert written == shared_budget.BUDGETS.read_text()


def test_the_12_turn_attach_held_limit_is_under_its_peak_limit_so_it_can_fail() -> None:
    budgets = shared_budget.load(shared_budget.BUDGETS)

    limits = budgets["runtimes"]["target"]["target_memory"]

    assert limits["t12_attach_held_mib"] < limits["t12_attach_peak_mib"]


def test_cpu_rows_are_set_from_three_lane_reports_of_one_head_not_from_two() -> None:
    three = [
        _lane_report(0.4, 0.4, 0.4),
        _lane_report(0.5, 0.5, 0.5),
        _lane_report(0.45, 0.45, 0.45),
    ]

    two = _cpu_rows(*three[:2])
    limits = shared_budget.updated(three)["target"]["target_memory"]

    assert not two
    assert (
        limits["t12_attach_cpu_s"] == 1.0
    )  # the worst median of 3 of the 9 repeats, 0.5: 0.75 up to 0.8, plus 0.2
    assert limits["t96_attach_peak_mib"] == 72


def test_three_split_reports_give_the_limits_of_one_report_of_nine_repeats() -> None:
    values = (1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 2.0, 2.1, 2.2)
    nine = _cpu_rows(_lane_report(*values))

    split = _cpu_rows(
        _lane_report(*values[0::3]),
        _lane_report(*values[1::3]),
        _lane_report(*values[2::3]),
    )

    assert split == nine
    assert nine["t12_attach_cpu_s"] == 3.4  # 2.1 x 1.5 up to 3.2, plus 0.2


def test_the_same_report_three_times_does_not_make_nine_repeats() -> None:
    report = _lane_report(0.5, 0.5, 0.5)

    assert not _cpu_rows(report, report, report)


def test_an_errored_report_does_not_count_towards_the_nine_repeats() -> None:
    errored = _lane_report(0.9, 0.9, 0.9)
    errored["scenarios"]["target_memory"]["status"] = "error"

    rows = _cpu_rows(_lane_report(0.4, 0.4, 0.4), _lane_report(0.5, 0.5, 0.5), errored)

    assert not rows


def test_a_report_of_other_shapes_does_not_count_towards_the_nine_repeats() -> None:
    other = _lane_report(0.9, 0.9, 0.9, shapes=(12, 48))

    rows = _cpu_rows(_lane_report(0.4, 0.4, 0.4), _lane_report(0.5, 0.5, 0.5), other)

    assert not rows


def test_work_rows_are_set_from_two_work_runs_in_all_not_from_one() -> None:
    one = _lane_report(0.5, 0.5, 0.5)
    for turns in one["scenarios"]["target_memory"]["work"]:
        one["scenarios"]["target_memory"]["work"][turns] = one["scenarios"][
            "target_memory"
        ]["work"][turns][:1]
    one["scenarios"]["target_memory"]["work_repeats"] = 1

    rows = shared_budget.updated([one])["target"]["target_memory"]

    assert not [m for m in rows if m.endswith("_fsyncs")]


def test_lower_says_which_rows_a_pooled_report_could_not_set() -> None:
    no_cpu = _lane_report(0.4, 0.4, 0.4)
    for repeats in no_cpu["scenarios"]["target_memory"]["runs"].values():
        for repeat in repeats:
            for phase in repeat["phases"].values():
                del phase["cpu_s"]
    reports = [_lane_report(0.5), _lane_report(0.6), no_cpu]

    _, changes = shared_budget.lowered({}, reports)
    _, thin = shared_budget.lowered({}, reports[:2])

    assert any("CPU rows not set: a pooled report has none" in line for line in changes)
    assert any("CPU rows not set: 6 repeats pooled" in line for line in thin)


def _write(path: Path, report: dict[str, Any]) -> Path:
    path.write_text(json.dumps(report))
    return path


def test_the_lower_command_pools_three_report_files_and_never_raises(
    tmp_path: Path,
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\n"
        "shapes_turns = [12, 96]\n"
        "t12_attach_cpu_s = 5.0\n"
        "t96_attach_peak_mib = 10\n"
    )
    files = [
        _write(tmp_path / f"r{i}.json", _lane_report(0.4 + 0.05 * i)) for i in range(3)
    ]

    assert (
        shared_budget.main(["lower", *map(str, files[:2]), "--budgets", str(budgets)])
        == 0
    )
    two = tomllib.loads(budgets.read_text())["runtimes"]["target"]["target_memory"]
    assert (
        shared_budget.main(["lower", *map(str, files), "--budgets", str(budgets)]) == 0
    )
    three = tomllib.loads(budgets.read_text())["runtimes"]["target"]["target_memory"]

    assert two["t12_attach_cpu_s"] == 5.0
    assert three["t12_attach_cpu_s"] == 1.0  # 0.5 x 1.5 up to 0.8, plus 0.2
    assert three["t96_attach_peak_mib"] == 10  # a limit the reports would raise stays


def test_update_only_replaces_the_rows_it_is_told_to_meter_again(
    tmp_path: Path,
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\n"
        "shapes_turns = [12, 96]\n"
        "t12_turn_peak_mib = 10\n"
        "t12_turn_held_mib = 999\n"
        "t12_attach_cpu_s = 5.0\n"
    )
    files = [
        _write(tmp_path / f"r{i}.json", _lane_report(0.4 + 0.05 * i)) for i in range(3)
    ]

    code = shared_budget.main([
        "update",
        "--only",
        "target_memory:_peak_mib",
        *map(str, files),
        "--budgets",
        str(budgets),
    ])

    rows = tomllib.loads(budgets.read_text())["runtimes"]["target"]["target_memory"]
    assert code == 0
    assert rows["t12_turn_peak_mib"] == 65  # 51 x 1.1 up to 57, plus 8; it rose from 10
    assert rows["t12_turn_held_mib"] == 999
    assert rows["t12_attach_cpu_s"] == 5.0
    assert "t12_idle_peak_mib" in rows


def _only(budgets: Path, files: list[Path], only: str, command: str = "update") -> int:
    return shared_budget.main([
        command,
        "--only",
        only,
        *map(str, files),
        "--budgets",
        str(budgets),
    ])


def test_update_only_refuses_what_it_cannot_apply(tmp_path: Path) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\nshapes_turns = [12, 96]\nt12_turn_peak_mib = 10\n"
    )
    files = [_write(tmp_path / "r.json", _lane_report(0.5))]
    other_shapes = [_write(tmp_path / "o.json", _lane_report(0.5, shapes=(12, 48)))]

    with pytest.raises(SystemExit, match="matched no row"):
        _only(budgets, files, "target_memory:_peak_mb")
    with pytest.raises(SystemExit, match="budgeted for"):
        _only(budgets, other_shapes, "target_memory:_peak_mib")
    with pytest.raises(SystemExit, match="only with `update`"):
        _only(budgets, files, "target_memory:_peak_mib", command="lower")
    with pytest.raises(SystemExit, match="SCENARIO:SUFFIX"):
        _only(budgets, files, "_peak_mib")
    assert "t12_turn_peak_mib = 10" in budgets.read_text()


@pytest.mark.asyncio
async def test_a_quiet_phase_reads_the_rise_over_its_own_start() -> None:
    """Nothing in `idle` or `close` allocates on top of an earlier phase's leftovers, so a
    transient there is measured over the level it starts from.
    """
    heap = _Heap()
    heap.alloc(100.0)

    async def spike() -> None:
        heap.alloc(20.0)
        heap.free(20.0, to_os=True)

    quiet = await shared_target_memory._phase(
        heap, 0.0, spike, settle_s=0.0, rise_over_start=True
    )
    absolute = await shared_target_memory._phase(heap, 0.0, spike, settle_s=0.0)

    assert quiet["peak_mib"] == 20.0
    assert absolute["peak_mib"] == 120.0


@pytest.mark.asyncio
async def test_a_quiet_phase_peak_covers_the_rise_of_its_held_sampling() -> None:
    class Growing(_FakeMeter):
        def current_mib(self) -> float:
            self.grow(self.level + 1.0)
            return self.level

    phase = await shared_target_memory._phase(
        Growing(), 100.0, None, settle_s=0.0, rise_over_start=True
    )

    assert phase["peak_mib"] > 0.0


@pytest.mark.asyncio
async def test_held_is_the_level_after_a_full_collection_and_the_peak_covers_the_one_before() -> (
    None
):
    meter = _FakeMeter()

    async def turn() -> None:
        meter.grow(300.0)
        # Garbage made after the peak, which no collection has freed yet.
        meter.level = 360.0

    async def collect() -> dict[str, Any]:
        meter.level = 200.0
        return {"gc_objects": 1234, "gc_unreachable": 99, "heap_trimmed": True}

    phase = await shared_target_memory._phase(
        meter, 100.0, turn, settle_s=0.0, collect=collect
    )

    assert phase["held_mib"] == 100.0
    assert phase["held_uncollected_mib"] == 260.0
    assert phase["gc_objects"] == 1234
    assert phase["gc_unreachable"] == 99
    assert phase["heap_trimmed"] is True
    assert phase["peak_mib"] == 260.0


@pytest.mark.asyncio
async def test_the_level_a_session_is_measured_over_is_read_after_a_full_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meter = _FakeMeter()
    meter.level = 150.0  # the warm-up left garbage

    class Driver:
        app = SimpleNamespace(pid=1)

        async def init_channel(self, _channel: str) -> None:
            return None

        async def collect(self) -> dict[str, Any]:
            meter.level = 100.0
            return {"gc_objects": 1, "gc_unreachable": 7}

    async def drive(
        _driver: Any, _sid: str, _project: Path, _spec: Any, run_phase: Any
    ) -> dict[str, Any]:
        async def turn() -> None:
            meter.grow(180.0)

        return {"turn": await run_phase("turn", turn, 0.0)}

    async def no_warm_up(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_probe, "meter_for", lambda _pid: meter)
    monkeypatch.setattr(memory_probe, "close", lambda _meter: None)
    monkeypatch.setattr(memory_probe, "check_reset", lambda _meter: None)
    monkeypatch.setattr(memory_probe, "check_sampled", lambda _meter, _s: None)
    monkeypatch.setattr(cpu_probe, "cpu_seconds", lambda _pid: 0.0)
    monkeypatch.setattr(shared_target_memory, "drive_phases", drive)
    monkeypatch.setattr(shared_target_memory, "_warm_up", no_warm_up)
    monkeypatch.setattr(shared_target_memory, "WARM_UP_SETTLE_S", 0.0)

    driver: Any = Driver()
    spec: Any = SimpleNamespace()
    run = await shared_target_memory._run_phases(driver, spec, "s", Path())

    assert run.base_mib == 100.0
    assert run.base_uncollected_mib == 150.0
    assert run.phases["turn"]["held_uncollected_mib"] == 80.0
    assert run.phases["turn"]["held_mib"] == 0.0


@pytest.mark.asyncio
async def test_the_peak_covers_the_level_sampled_for_held() -> None:
    class Growing(_FakeMeter):
        def current_mib(self) -> float:
            self.grow(self.level + 1.0)
            return self.level

    phase = await shared_target_memory._phase(Growing(), 0.0, None, settle_s=0.0)

    assert phase["peak_mib"] >= phase["held_mib"]


def test_update_only_refuses_a_report_of_other_shapes_next_to_good_ones(
    tmp_path: Path,
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\nshapes_turns = [12, 96]\nt12_turn_peak_mib = 10\n"
    )
    files = [
        _write(tmp_path / "good.json", _lane_report(0.5)),
        _write(tmp_path / "other.json", _lane_report(0.6, shapes=(12, 48))),
    ]

    with pytest.raises(SystemExit, match="budgeted for"):
        _only(budgets, files, "target_memory:_peak_mib")

    assert "t12_turn_peak_mib = 10" in budgets.read_text()


@pytest.mark.parametrize("budgeted", ["", "[runtimes.target.target_memory]\n"])
@pytest.mark.parametrize("other_first", [False, True])
def test_update_only_refuses_mixed_shapes_when_the_budget_has_no_spec_yet(
    tmp_path: Path, budgeted: str, other_first: bool
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(budgeted)
    good = _write(tmp_path / "good.json", _lane_report(0.5))
    other = _write(tmp_path / "other.json", _lane_report(0.6, shapes=(12, 48)))

    with pytest.raises(SystemExit, match="budgeted for|first report ran"):
        _only(
            budgets,
            [other, good] if other_first else [good, other],
            "target_memory:_peak_mib",
        )

    assert budgets.read_text() == budgeted


def test_update_only_leaves_the_scenarios_it_does_not_name_alone(
    tmp_path: Path,
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\nshapes_turns = [12, 96]\nt12_turn_peak_mib = 10\n"
        "[runtimes.target.first_send]\ncounts = [1, 3]\n"
    )
    report = _lane_report(0.5)
    report["scenarios"]["first_send"] = {
        "name": "first_send",
        "status": "ok",
        "counts": [1, 5],
        "summary": {},
    }
    other = _lane_report(0.5)
    other["scenarios"]["history"] = {
        "name": "history",
        "status": "ok",
        "turns": 10,
        "summary": {},
    }

    _only(budgets, [_write(tmp_path / "r.json", report)], "target_memory:_peak_mib")
    _only(budgets, [_write(tmp_path / "o.json", other)], "target_memory:_peak_mib")

    tables = tomllib.loads(budgets.read_text())["runtimes"]["target"]
    assert tables["first_send"] == {"counts": [1, 3]}
    assert "history" not in tables


def test_the_quiet_phases_are_phases_and_are_the_rows_without_a_ratio() -> None:
    assert set(shared_target_memory.QUIET_PHASES) <= set(shared_target_memory.PHASES)
    assert shared_target_memory.FLAT_NONE == {
        (phase, "peak") for phase in shared_target_memory.QUIET_PHASES
    }


@pytest.mark.asyncio
async def test_the_run_measures_only_the_quiet_phases_as_a_rise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, bool] = {}

    async def phase(*_: Any, rise_over_start: bool, **__: Any) -> dict[str, float]:
        seen[current[0]] = rise_over_start
        return {}

    current = [""]

    async def drive(
        _driver: Any, _sid: str, _project: Path, _spec: Any, run_phase: Any
    ) -> dict[str, Any]:
        for name in shared_target_memory.PHASES:
            current[0] = name
            await run_phase(name, lambda: asyncio.sleep(0), 0.0)
        return {}

    class Driver:
        app = SimpleNamespace(pid=1)

        async def init_channel(self, _channel: str) -> None:
            return None

        async def collect(self) -> dict[str, Any]:
            return {}

    async def no_warm_up(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_probe, "meter_for", lambda _pid: _FakeMeter())
    monkeypatch.setattr(shared_target_memory, "_phase", phase)
    monkeypatch.setattr(shared_target_memory, "drive_phases", drive)
    monkeypatch.setattr(shared_target_memory, "_warm_up", no_warm_up)
    monkeypatch.setattr(shared_target_memory, "WARM_UP_SETTLE_S", 0.0)

    await shared_target_memory._run_phases(Driver(), SimpleNamespace(), "s", Path())  # type: ignore[arg-type]

    assert seen == {
        name: name in shared_target_memory.QUIET_PHASES
        for name in shared_target_memory.PHASES
    }


def test_reports_made_with_another_memory_meter_set_no_memory_row() -> None:
    old = _lane_report(0.5)
    del old["scenarios"]["target_memory"]["memory_meter"]
    older = _lane_report(0.6)
    older["scenarios"]["target_memory"]["memory_meter"] = memory_probe.MEMORY_METER - 1
    current = _lane_report(0.7)
    existing = {"target": {"target_memory": {"shapes_turns": [12, 96]}}}

    rows = shared_budget.updated([old, older])["target"]["target_memory"]
    merged, notes = shared_budget.lowered(existing, [old, current, older])
    memory = {
        m: v
        for m, v in merged["target"]["target_memory"].items()
        if m.endswith(("_peak_mib", "_held_mib"))
    }
    with_current = shared_budget.updated([current])["target"]["target_memory"]

    assert not [m for m in rows if m.endswith(("_peak_mib", "_held_mib"))]
    assert any("memory rows: 2 report(s) skipped" in line for line in notes)
    assert memory == {
        m: v for m, v in with_current.items() if m.endswith(("_peak_mib", "_held_mib"))
    }


def test_check_refuses_a_report_of_another_memory_meter() -> None:
    report = _report(t12_turn_held_mib=1.0)
    report["scenarios"]["target_memory"]["memory_meter"] = memory_probe.MEMORY_METER - 1
    limits = {"target": {"target_memory": {"t12_turn_held_mib": 100}}}

    problems = shared_budget.check(report, {"runtimes": limits, "why": {}})

    assert problems == [
        f"[target/target_memory]: the limits are for memory meter {memory_probe.MEMORY_METER}, "
        f"the report was made with {memory_probe.MEMORY_METER - 1}"
    ]


def test_a_summary_only_report_of_another_meter_sets_no_memory_row() -> None:
    old = _lane_report(0.5)
    old["scenarios"]["target_memory"]["memory_meter"] = memory_probe.MEMORY_METER - 1
    del old["scenarios"]["target_memory"]["runs"]
    current = _lane_report(0.5)
    del current["scenarios"]["target_memory"]["runs"]

    rows = shared_budget.updated([old])["target"]["target_memory"]
    with_current = shared_budget.updated([current])["target"]["target_memory"]

    assert not [m for m in rows if m.endswith(("_peak_mib", "_held_mib"))]
    assert [m for m in with_current if m.endswith(("_peak_mib", "_held_mib"))]


def _untagged(report: dict[str, Any]) -> dict[str, Any]:
    del report["scenarios"]["target_memory"]["memory_meter"]
    return report


def test_update_with_reports_of_another_meter_keeps_the_memory_limits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text(
        "[runtimes.target.target_memory]\nshapes_turns = [12, 96]\n"
        "t12_turn_peak_mib = 664\nt12_turn_held_mib = 999\n"
    )
    files = [
        _write(tmp_path / f"r{i}.json", _untagged(_lane_report(0.4 + 0.05 * i)))
        for i in range(3)
    ]

    assert (
        shared_budget.main(["update", *map(str, files), "--budgets", str(budgets)]) == 0
    )

    rows = tomllib.loads(budgets.read_text())["runtimes"]["target"]["target_memory"]
    assert rows["t12_turn_peak_mib"] == 664
    assert rows["t12_turn_held_mib"] == 999
    assert "memory rows: 3 report(s) skipped" in capsys.readouterr().out


def test_update_only_says_why_it_matched_nothing_when_reports_were_skipped(
    tmp_path: Path,
) -> None:
    budgets = tmp_path / "budgets.toml"
    budgets.write_text("[runtimes.target.target_memory]\nshapes_turns = [12, 96]\n")
    files = [_write(tmp_path / "r.json", _untagged(_lane_report(0.5)))]

    with pytest.raises(SystemExit, match="memory rows: 1 report"):
        _only(budgets, files, "target_memory:_turn_peak_mib")


def test_the_calibration_reads_its_level_after_the_reset_not_before() -> None:
    """The peak is the one the reset started from, so the level is read there, not before it.

    This is the right baseline; it does not explain the 20.5 MiB of 24 that CI read twice.
    """

    class Reclaiming:
        method = "fake"

        def __init__(self) -> None:
            self.level = 100.0
            self.peak = 100.0

        def current_mib(self) -> float:
            level, self.level = self.level, 96.0
            return level

        def reset_peak(self) -> None:
            self.level = 96.0
            self.peak = 96.0

        def peak_mib(self) -> float:
            return self.peak + 24.0

    meter = Reclaiming()

    result = memory_probe.calibrate(24, meter_factory=lambda _pid: meter)

    assert result["peak_mib"] == 24.0
