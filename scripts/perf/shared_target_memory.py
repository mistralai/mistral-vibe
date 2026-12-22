"""The ``target_memory`` scenario: the target runtime's memory per phase of one big session.

Opt-in (``--scenarios target_memory``, target runtime only). Each shape is a session of
``shapes_turns`` turns, each writing a 250 KB file through a tool call, generated once by a real
app server. A fresh multiplexed app server, driven over stdio like Desktop, takes each shape
through the phases of a session's life, and the scenario reports for each phase:

- ``peak``: the highest the process got during the phase, over the level before the session was
  touched (``memory_probe``: the kernel's high-water mark, reset before the phase, so a transient
  that the allocator hands back right after still counts). It is an absolute mark, not a rise
  over the phase's own start: a phase that starts lower because the one before freed more
  would otherwise read a bigger peak for the same allocations. The quiet phases (``idle``,
  ``close``, ``reopen_close``) allocate nothing on top of an earlier phase's leftovers and keep
  the rise over their own start, which is what makes a few MiB of transient visible there;
- ``held``: its steady level after the phase, a full garbage collection in the server and the
  free heap given back to the OS (glibc's ``malloc_trim``; nothing on macOS), over the level
  before the session was touched (read after both too). The level before the collection
  is ``held_uncollected_mib``, with ``gc_unreachable`` (what the collection found in reference
  cycles) and ``gc_objects`` (live objects after it); no limit reads them. Without the collection,
  one 96-turn repeat in ten read about 60 MiB of garbage the server had not collected yet.

Each figure is the median of the repeats, except for the rows of ``LOWEST_OF_REPEATS``: the lowest
of them. A close keeps part of the heap it freed in some repeats — the allocator does not give it
back, and a full collection does not release it either — and the phases that run inside or after
it read what the close kept instead of what they reached or hold. The lowest repeat is the one
that gave the heap back. The rows that read it are the 12-turn reopen peak (a close keeps about
100 MiB in about one repeat in six) and, on the 96-turn shape, the turn, idle and close held rows
and the reopen peak (VIBE-7342: replayed over 47 main lane reports, their medians fail 14, their
lowest 3). Other rows keep the median: their limits cover that noise.

Phases: ``attach`` (``session/resume``), ``turn`` (one turn with big tool outputs), ``idle``,
``close`` (the client closes its channel), ``reopen`` (attach again), ``reopen_close``.
A warm-up session (start, a turn, close, resume, close) runs first, so imports and first-session
costs are in the baseline.

The summary holds ``<shape>_<phase>_<peak|held>_mib`` per shape (``t12_attach_peak_mib``) and
``flat_<phase>_<peak|held>_ratio``: the biggest shape's value over the smallest's, which is 1.0
when a phase costs the same for any session size. The smallest's value counts as at least
``FLATNESS_FLOOR_MIB`` (the per-session target), so a few MiB of noise on a session that costs
almost nothing does not swing the ratio. The peak of ``idle``, ``close`` and ``reopen_close``
is about 0 whatever the size: no ratio is made of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
from pathlib import Path
import re
import statistics
import time
from typing import Any

from scripts.perf import (
    cpu_probe,
    fake_model,
    home as home_mod,
    memory_probe,
    shared,
    shared_target_work,
    store_gen,
)
from scripts.perf.client import CATALOGUE_CHANNEL
from scripts.perf.launch import Launcher
from scripts.perf.workload import user_message

NAME = "target_memory"
PHASES = ("attach", "turn", "idle", "close", "reopen", "reopen_close")
HISTORY_LIMIT = 500
# glibc gives each thread that allocates its own arena, so the memory of a phase, and how much it
# varies from one server to the next, depends on which threads happened to run (README).
SERVER_ENV = {"MALLOC_ARENA_MAX": "1"}
WARM_UP_SETTLE_S = 2.0
GENERATION_SEED = 7
FLATNESS_FLOOR_MIB = 20.0
QUIET_PHASES = ("idle", "close", "reopen_close")
# Rows whose figure is the lowest repeat, not the median: a close keeps freed heap the allocator
# does not give back in some repeats (a full collection does not release it), and these rows read
# what the close kept. The lowest repeat is the one that gave the heap back. See README, "The
# 12-turn reopen peak is the lowest repeat" and the 18 Dec VIBE-7342 update.
LOWEST_OF_REPEATS = {
    "t12_reopen_peak_mib",
    "t96_turn_held_mib",
    "t96_idle_held_mib",
    "t96_close_held_mib",
    "t96_reopen_peak_mib",
}
FLAT_NONE = {(phase, "peak") for phase in QUIET_PHASES}
FLAT_PHASES = tuple(
    (phase, kind)
    for phase in PHASES
    for kind in ("peak", "held")
    if (phase, kind) not in FLAT_NONE
)
# At rest on Linux CI (within 0.2 % from a build to the next): 9.8 and 38.2 MB. A session under
# 70 % of that has lost history, and the guard would measure a half-empty one.
EXPECTED_MIB = {12: 9.3, 96: 36.4}
MIN_STORE_SHARE = 0.7
MIN_MIB_PER_TURN = 0.25
MIN_BIG_OVER_SMALL = 3.0
MIN_BIG_OVER_SMALL_OTHER = 2.0


@dataclass
class _Run:
    base_mib: float
    phases: dict[str, dict[str, float]]
    cpu: int | None = None
    # The level before the session was touched, read before the collection that precedes base_mib.
    base_uncollected_mib: float | None = None


def shape_label(turns: int) -> str:
    return f"t{turns}"


async def _phase(
    meter: memory_probe.Meter,
    base_mib: float,
    action: Callable[[], Awaitable[object]] | None,
    *,
    settle_s: float,
    cpu: Callable[[], float] | None = None,
    rise_over_start: bool = False,
    collect: Callable[[], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, float]:
    # A quiet phase's baseline is the median of steady samples, not the level the reset starts
    # from: pages the kernel reclaims in between lower a peak by a few MiB at most, which the
    # headroom covers.
    start_mib = (
        await memory_probe.steady_mib(meter, samples=3, gap_s=0.1)
        if rise_over_start
        else base_mib
    )
    meter.reset_peak()
    memory_probe.check_reset(meter)
    cpu_before = cpu() if cpu else 0.0
    t0 = time.monotonic()
    if action is not None:
        await action()
    wall_s = time.monotonic() - t0
    await asyncio.sleep(settle_s)
    memory_probe.check_sampled(meter, time.monotonic() - t0)
    peak = meter.peak_mib() - start_mib
    seen = {
        key: round(max(read() - start_mib, 0.0), 1)
        for key, reading in (
            ("peak_hwm_mib", "hwm_mib"),
            ("peak_sampled_mib", "sampled_mib"),
        )
        if (read := getattr(meter, reading, None)) is not None
    }
    cpu_s = cpu() - cpu_before if cpu else 0.0
    uncollected = await memory_probe.steady_mib(meter)
    collected = await collect() if collect else {}
    steady = await memory_probe.steady_mib(meter) if collect else uncollected
    phase = {
        "peak_mib": round(max(peak, uncollected - start_mib, 0.0), 1),
        "held_mib": round(steady - base_mib, 1),
        "held_uncollected_mib": round(uncollected - base_mib, 1),
        "cpu_s": round(max(cpu_s, 0.0), 2),
        "wall_s": round(wall_s, 2),
        **seen,
    }
    for key in ("gc_objects", "gc_unreachable", "heap_trimmed"):
        if key in collected:
            phase[key] = collected[key]
    return phase


async def _resume(driver: shared._SharedDriver, session_id: str, project: Path) -> str:
    channel = driver.app.new_channel()
    await driver.init_channel(channel)
    await driver.app.request(
        channel,
        "session/resume",
        {
            "sessionId": session_id,
            "historyLimit": HISTORY_LIMIT,
            "agentConfig": {"cwd": str(project)},
        },
        timeout=shared.RPC_TIMEOUT_S,
    )
    return channel


async def _warm_up(driver: shared._SharedDriver, project: Path) -> None:
    channel = driver.app.new_channel()
    await driver.init_channel(channel)
    started = await driver.app.request(
        channel,
        "session/start",
        {"agentConfig": {"cwd": str(project), "autoApprove": True}},
        timeout=shared.RPC_TIMEOUT_S,
    )
    session_id = str(started["state"]["session"]["id"])
    await driver.run_turn(
        channel, session_id, user_message("shell_quick", session_id[:8], 1)
    )
    await driver.close_channel(channel)
    await asyncio.sleep(shared.POST_CLOSE_DELAY_S)
    channel = await _resume(driver, session_id, project)
    await driver.close_channel(channel)


def _generation_port(home: Path) -> int:
    """The port of the fake model the sessions of ``home`` were generated against, or 0.

    A saved session keeps the provider it ran with (``session.json`` holds its address), so a
    resumed one calls that port again: a model on any other port would fail its turns with a
    connection error.
    """
    config = home / "config.toml"
    found = (
        re.search(r'api_base = "http://127\.0\.0\.1:(\d+)/v1"', config.read_text())
        if config.exists()
        else None
    )
    return int(found.group(1)) if found else 0


def _probe_dir(scratch: Path) -> Path:
    """Where the server's in-process probe answers: a full collection before each held sample."""
    control = scratch / "probe"
    control.mkdir(parents=True, exist_ok=True)
    return control


async def _measure(
    launcher: Launcher,
    spec: shared.TargetMemorySpec,
    store: Path,
    scratch: Path,
    cpu_pin: int | None = None,
) -> _Run:
    manifest = json.loads((store / "home" / store_gen.MANIFEST).read_text())
    session_id = str(manifest["big"])
    project = Path(manifest["project"])
    vibe_home = home_mod.generated_home(store)
    model = await fake_model.serve_on(
        "127.0.0.1",
        _generation_port(store / "home"),
        scratch / "model.jsonl",
        GENERATION_SEED,
        speed=spec.model_speed,
    )
    try:
        home_mod.set_port(vibe_home, fake_model.bound_port(model))
        driver = await shared._spawn_driver(
            launcher,
            vibe_home,
            project,
            scratch / "server.stderr",
            control_dir=_probe_dir(scratch),
            traced=False,
            cpu_pin=cpu_pin,
            extra_env=SERVER_ENV,
        )
        try:
            run = await _run_phases(driver, spec, session_id, project)
            run.cpu = cpu_pin
            return run
        finally:
            await driver.app.stop(close_first=True)
    finally:
        model.close()
        await model.wait_closed()


PhaseRunner = Callable[[str, Callable[[], Awaitable[object]], float], Awaitable[Any]]


async def drive_phases(
    driver: shared._SharedDriver,
    session_id: str,
    project: Path,
    spec: shared.TargetMemorySpec,
    run_phase: PhaseRunner,
) -> dict[str, Any]:
    """Take the session through ``PHASES``; ``run_phase`` measures each one."""
    channels: list[str] = []

    async def attach() -> None:
        channels.append(await _resume(driver, session_id, project))

    async def turn() -> None:
        await driver.run_turn(
            channels[-1], session_id, user_message("bigout", session_id[:8], 1)
        )

    async def close() -> None:
        await driver.close_channel(channels.pop())

    settle = spec.settle_s
    steps = (
        ("attach", attach, settle),
        ("turn", turn, settle),
        ("idle", lambda: asyncio.sleep(spec.idle_s), 0.0),
        ("close", close, settle),
        ("reopen", attach, settle),
        ("reopen_close", close, settle),
    )
    return {name: await run_phase(name, action, wait) for name, action, wait in steps}


async def _run_phases(
    driver: shared._SharedDriver,
    spec: shared.TargetMemorySpec,
    session_id: str,
    project: Path,
) -> _Run:
    pid = driver.app.pid
    assert pid is not None
    meter = memory_probe.meter_for(pid)
    try:
        await driver.init_channel(CATALOGUE_CHANNEL)
        await _warm_up(driver, project)
        await asyncio.sleep(WARM_UP_SETTLE_S)
        base_uncollected_mib = await memory_probe.steady_mib(meter)
        await driver.collect()
        base_mib = await memory_probe.steady_mib(meter)

        async def run_phase(
            name: str, action: Callable[[], Awaitable[object]], wait: float
        ) -> dict[str, float]:
            return await _phase(
                meter,
                base_mib,
                action,
                settle_s=wait,
                cpu=lambda: cpu_probe.cpu_seconds(pid),
                rise_over_start=name in QUIET_PHASES,
                collect=driver.collect,
            )

        phases = await drive_phases(driver, session_id, project, spec, run_phase)
    finally:
        memory_probe.close(meter)

    return _Run(
        base_mib=round(base_mib, 1),
        phases=phases,
        base_uncollected_mib=round(base_uncollected_mib, 1),
    )


async def _generate(
    launcher: Launcher, spec: shared.TargetMemorySpec, turns: int, root: Path
) -> dict[str, Any]:
    manifest = await store_gen.generate(
        root / "home",
        root / "project",
        launcher,
        store_gen.StoreSpec(
            seed=GENERATION_SEED,
            idle=0,
            loops=0,
            big_mb=0.0,
            big_turns=turns,
            model_speed=spec.model_speed,
        ),
        port=0,
        env={"HOME": str(root)},
    )
    return manifest


def _median(values: list[float]) -> float:
    return round(statistics.median(values), 1)


def _figure(row: str, values: list[float]) -> float:
    """The summary's figure of a row over the repeats: their median, or their lowest."""
    if row in LOWEST_OF_REPEATS:
        return round(min(values), 1)
    return _median(values)


def _worst_figure(row: str, values: list[float]) -> float:
    """The worst figure 3 of ``values`` can give: the second highest, or the third for a lowest."""
    rank = 3 if row in LOWEST_OF_REPEATS else 2
    return round(sorted(values)[-rank], 1)


def _work_rows(work: dict[int, list[dict[str, dict[str, float]]]]) -> dict[str, float]:
    """The highest of each work metric over the repeats: a count is exact, so no median.

    A metric a report does not hold (one from before it existed) gives no row.
    """
    return {
        f"{shape_label(turns)}_{phase}_{metric}": max(
            repeat[phase][metric] for repeat in repeats
        )
        for turns, repeats in work.items()
        for phase in PHASES
        for metric in shared_target_work.METRICS
        if all(metric in repeat[phase] for repeat in repeats)
    }


def summarize(
    runs: dict[int, list[_Run]],
    work: dict[int, list[dict[str, dict[str, float]]]] | None = None,
) -> dict[str, float]:
    """Each shape's phase metrics over the repeats (``_figure``), and the flatness ratios."""
    summary: dict[str, float] = _work_rows(work or {})
    for turns, repeats in runs.items():
        for phase in PHASES:
            for kind in ("peak", "held"):
                key = f"{kind}_mib"
                row = f"{shape_label(turns)}_{phase}_{kind}_mib"
                summary[row] = _figure(row, [r.phases[phase][key] for r in repeats])
            summary[f"{shape_label(turns)}_{phase}_cpu_s"] = round(
                statistics.median(r.phases[phase]["cpu_s"] for r in repeats), 2
            )
    small, large = min(runs), max(runs)
    for phase, kind in FLAT_PHASES:
        low = summary[f"{shape_label(small)}_{phase}_{kind}_mib"]
        high = summary[f"{shape_label(large)}_{phase}_{kind}_mib"]
        summary[f"flat_{phase}_{kind}_ratio"] = round(
            high / max(low, FLATNESS_FLOOR_MIB), 2
        )
    return summary


def check_store_sizes(sizes: dict[int, float]) -> None:
    """Fail when the generated sessions are not the sizes the shapes claim.

    The turns are counted from the spec, so only the bytes on disk say whether the sessions
    really hold what they should: with a tool or a store format that stopped persisting the
    files, both shrink, the memory falls and every limit passes. The default shapes have the
    sizes seen on CI; other shapes only get a loose floor.
    """
    known = all(turns in EXPECTED_MIB for turns in sizes)
    for turns, size in sizes.items():
        floor_mib = (
            MIN_STORE_SHARE * EXPECTED_MIB[turns]
            if turns in EXPECTED_MIB
            else MIN_MIB_PER_TURN * turns
        )
        if size < floor_mib * (1 << 20):
            raise RuntimeError(
                f"the {turns}-turn session is {size / (1 << 20):.1f} MiB on disk, under "
                f"{floor_mib:.1f} MiB: its history is not what the guard measures"
            )
    small, large = min(sizes), max(sizes)
    ratio = MIN_BIG_OVER_SMALL if known else MIN_BIG_OVER_SMALL_OTHER
    if sizes[large] < ratio * sizes[small]:
        raise RuntimeError(
            f"the {large}-turn session ({sizes[large]} bytes) is under {ratio}x "
            f"the {small}-turn one ({sizes[small]}): the shapes do not differ in size"
        )


def calibration(scenario: dict[str, Any]) -> dict[str, float]:
    """The worst figure of any 3 repeats of a report of 3 or more (``_worst_figure``).

    A run of the lane is the figure of 3 fresh app servers (``summarize``), so a limit has to hold
    for the worst such figure the noise can produce. A report of 3 repeats gives its own summary.
    """
    figures: dict[str, float] = {}
    for turns, repeats in scenario["runs"].items():
        for phase in PHASES:
            for kind in ("peak", "held"):
                row = f"{shape_label(int(turns))}_{phase}_{kind}_mib"
                figures[row] = _worst_figure(
                    row, [r["phases"][phase][f"{kind}_mib"] for r in repeats]
                )
    for turns, repeats in scenario["runs"].items():
        for phase in PHASES:
            if all("cpu_s" in r["phases"][phase] for r in repeats):
                values = sorted(r["phases"][phase]["cpu_s"] for r in repeats)
                figures[f"{shape_label(int(turns))}_{phase}_cpu_s"] = round(
                    values[-2], 2
                )
    work = {int(shape): reps for shape, reps in scenario.get("work", {}).items()}
    return {**_work_rows(work), **figures}


async def run_scenario(
    name: str,
    launcher: Launcher,
    workdir: Path,
    spec: shared.SharedSpec,
    *,
    scratch_root: Path,
) -> dict[str, Any]:
    del name, workdir
    tm = spec.target_memory
    scratch_root.mkdir(parents=True, exist_ok=True)
    pin = memory_probe.pick_cpu()
    calibration = memory_probe.calibrate(pin=pin)
    memory_probe.check_calibration(calibration)
    cpu_calibration = cpu_probe.calibrate()
    cpu_probe.check_calibration(cpu_calibration)
    runs: dict[int, list[_Run]] = {turns: [] for turns in tm.shapes_turns}
    work: dict[int, list[dict[str, dict[str, float]]]] = {
        turns: [] for turns in tm.shapes_turns
    }
    stores: dict[int, dict[str, Any]] = {}
    ports: dict[int, int] = {}
    t0 = time.monotonic()
    for turns in tm.shapes_turns:
        t_gen = time.monotonic()
        root = scratch_root / f"store_{turns}"
        stores[turns] = await _generate(launcher, tm, turns, root)
        stores[turns]["generation_wall_s"] = round(time.monotonic() - t_gen, 1)
        # Read before a run points the store's home at its own fake model.
        ports[turns] = _generation_port(root / "home")
    check_store_sizes({
        turns: int(manifest["sizes"][manifest["big"]])
        for turns, manifest in stores.items()
    })
    for repeat in range(tm.repeats):
        for turns in tm.shapes_turns:
            runs[turns].append(
                await _measure(
                    launcher,
                    tm,
                    scratch_root / f"store_{turns}",
                    scratch_root / f"run_{turns}_{repeat}",
                    cpu_pin=await asyncio.to_thread(memory_probe.pick_cpu),
                )
            )
    for repeat in range(tm.work_repeats):
        for turns in tm.shapes_turns:
            work[turns].append(
                await shared_target_work.measure(
                    launcher,
                    tm,
                    scratch_root / f"store_{turns}",
                    scratch_root / f"work_{turns}_{repeat}",
                    drive=drive_phases,
                    warm_up=_warm_up,
                    seed=GENERATION_SEED,
                    settle_s=WARM_UP_SETTLE_S,
                    port=ports[turns],
                )
            )
    return {
        "name": NAME,
        "status": "ok",
        "shapes_turns": list(tm.shapes_turns),
        "repeats": tm.repeats,
        "server_env": SERVER_ENV,
        "memory_meter": memory_probe.MEMORY_METER,
        "method": calibration,
        "cpu_method": cpu_calibration,
        "wall_s": round(time.monotonic() - t0, 1),
        "stores": {
            str(turns): {
                "bytes_on_disk": manifest["sizes"].get(manifest["big"]),
                "generation_wall_s": manifest["generation_wall_s"],
            }
            for turns, manifest in stores.items()
        },
        "runs": {
            str(turns): [
                {
                    "base_mib": r.base_mib,
                    "base_uncollected_mib": r.base_uncollected_mib,
                    "cpu": r.cpu,
                    "phases": r.phases,
                }
                for r in repeats
            ]
            for turns, repeats in runs.items()
        },
        "work_repeats": tm.work_repeats,
        "work": {str(turns): repeats for turns, repeats in work.items()},
        "summary": summarize(runs, work),
    }


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:g}"


def render_section(name: str, sc: dict[str, Any]) -> list[str]:
    summary = sc["summary"]
    shapes = sc["shapes_turns"]
    lines = [
        f"### Scenario: `{name}`",
        "",
        f"Meter `{sc['method']['method']}`: a {sc['method']['allocated_mib']:g} MiB transient "
        f"reads {sc['method']['peak_mib']:g} MiB. Median of {sc['repeats']} run(s) per shape "
        f"(the lowest for {', '.join(sorted(LOWEST_OF_REPEATS))}), "
        "MiB over the level before the session was touched: the highest level of the phase "
        "(peak; over the phase's start for idle, close and reopen_close) and its steady level "
        "after a full garbage collection and the free heap given back (held).",
        "",
        "| phase | "
        + " | ".join(f"{turns}-turn peak | {turns}-turn held" for turns in shapes)
        + f" | peak {shapes[-1]}/{shapes[0]} | held {shapes[-1]}/{shapes[0]} |",
        "|---|" + "---:|" * (2 * len(shapes) + 2),
    ]
    for phase in PHASES:
        cells = " | ".join(
            f"{_cell(summary.get(f'{shape_label(turns)}_{phase}_peak_mib'))} | "
            f"{_cell(summary.get(f'{shape_label(turns)}_{phase}_held_mib'))}"
            for turns in shapes
        )
        lines.append(
            f"| {phase} | {cells} | {_cell(summary.get(f'flat_{phase}_peak_ratio'))} | "
            f"{_cell(summary.get(f'flat_{phase}_held_ratio'))} |"
        )
    cpu = sc.get("cpu_method")
    if cpu:
        lines += [
            "",
            f"CPU `{cpu['method']}`: a child that burned {cpu['burned_s']:g} s reads "
            f"{cpu['seen_s']:g} s. Seconds of process CPU (user + system, all threads) in "
            "the phase, median of the same runs.",
            "",
            "| phase | " + " | ".join(f"{turns}-turn" for turns in shapes) + " |",
            "|---|" + "---:|" * len(shapes),
        ]
        for phase in PHASES:
            cells = " | ".join(
                _cell(summary.get(f"{shape_label(turns)}_{phase}_cpu_s"))
                for turns in shapes
            )
            lines.append(f"| {phase} | {cells} |")
    lines += _render_uncollected(sc)
    if sc.get("work"):
        lines += _render_work(sc)
    return [*lines, ""]


def _render_uncollected(sc: dict[str, Any]) -> list[str]:
    """The held level before the collection, which no limit reads: a leak into reference cycles
    shows here, and in the peak rows.
    """
    runs = sc.get("runs") or {}
    shapes = sc["shapes_turns"]

    def median(turns: int, phase: str) -> float | None:
        values = [
            r["phases"][phase]["held_uncollected_mib"]
            for r in runs.get(str(turns), [])
            if "held_uncollected_mib" in r["phases"].get(phase, {})
        ]
        return round(statistics.median(values), 1) if values else None

    if all(median(turns, "turn") is None for turns in shapes):
        return []
    lines = [
        "",
        "Held before the collection, median of the same runs: no limit reads it; a leak into "
        "reference cycles shows here and in the peak rows only.",
        "",
        "| phase | " + " | ".join(f"{turns}-turn" for turns in shapes) + " |",
        "|---|" + "---:|" * len(shapes),
    ]
    for phase in PHASES:
        cells = " | ".join(_cell(median(turns, phase)) for turns in shapes)
        lines.append(f"| {phase} | {cells} |")
    return lines


WORK_HEADINGS = {
    "store_read_mib": "saved session read (MiB)",
    "store_written_mib": "saved session written (MiB)",
    "store_writes": "saved session rewrites",
    "fsyncs": "fsyncs",
    "json_dump_kib": "JSON dumped (KiB)",
    "core_restores": "Core restores",
    "worker_restores": "Session restores",
}


def _render_work(sc: dict[str, Any]) -> list[str]:
    lines = [
        "",
        "Work of the phases (instrumented app server, highest of "
        f"{sc['work_repeats']} run(s)): exact counts, not timings.",
    ]
    for turns in sc["shapes_turns"]:
        lines += [
            "",
            f"{turns}-turn session:",
            "",
            "| phase | " + " | ".join(WORK_HEADINGS.values()) + " |",
            "|---|" + "---:|" * len(WORK_HEADINGS),
        ]
        for phase in PHASES:
            cells = " | ".join(
                _cell(sc["summary"].get(f"{shape_label(turns)}_{phase}_{metric}"))
                for metric in WORK_HEADINGS
            )
            lines.append(f"| {phase} | {cells} |")
    return lines


def render_compare(
    name: str, name_a: str, name_b: str, sc_a: dict[str, Any], sc_b: dict[str, Any]
) -> list[str]:
    lines = [
        f"### Scenario: `{name}`",
        "",
        f"| metric | {name_a} | {name_b} |",
        "|---|---:|---:|",
    ]
    for key in sc_a["summary"]:
        if key.endswith("_mib"):
            lines.append(
                f"| {key} | {_cell(sc_a['summary'][key])} | "
                f"{_cell(sc_b['summary'].get(key))} |"
            )
    return [*lines, ""]


def render_budget_table(sc: dict[str, Any], limits: dict[str, Any]) -> list[str]:
    """Every budgeted metric of the scenario: measured, limit, and a flag when it is over."""
    lines = ["| metric | measured | budget | |", "|---|---:|---:|---|"]
    for metric, limit in limits.items():
        value = sc["summary"].get(metric)
        if metric == "shapes_turns" or value is None:
            continue
        flag = "**over**" if value > limit else ""
        lines.append(f"| `{metric}` | {value:g} | {limit:g} | {flag} |")
    return [*lines, ""]
