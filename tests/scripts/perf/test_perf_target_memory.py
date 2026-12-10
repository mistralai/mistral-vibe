"""The target-memory guard's measurement, summary and budgets, without a real app server."""

from __future__ import annotations

import asyncio
import errno
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tomllib
from types import ModuleType, SimpleNamespace
from typing import Any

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


def test_the_meter_sees_a_transient_that_is_freed_before_the_next_sample() -> None:
    result = memory_probe.calibrate(24)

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

    result = memory_probe.calibrate(24)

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


def test_a_report_with_all_its_repeats_sets_limits_a_lane_run_stays_under() -> None:
    scenario = _scenario_with_runs(
        small=[100, 100, 100, 100, 100], big=[200, 200, 200, 400, 400]
    )
    report = {
        "runtime": "target",
        "scenarios": {
            "target_memory": {"name": "target_memory", "status": "ok", **scenario}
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


def test_the_calibration_reads_its_level_after_the_reset_not_before() -> None:
    """The kernel may reclaim a few pages between two reads of an idle child (seen on CI:
    20.46 MiB of 24): the peak is the one the reset started from, so the level is read there.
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
