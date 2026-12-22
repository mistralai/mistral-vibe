"""Budgets for the shared-resources benchmark (``shared_budgets.toml``).

Each ``[runtimes.<runtime>.<scenario>]`` table gives ceilings for summary metrics of a
``shared.run_variant`` report. They are deterministic counts and per-session growth rather
than wall time, so they gate on shared CI agents. A scenario with no table fails as unbudgeted.

    uv run python -m scripts.perf.shared_budget check <report.json>...
    uv run python -m scripts.perf.shared_budget update <report.json>...
    uv run python -m scripts.perf.shared_budget lower <report.json>...   # only lowers
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
import tomllib
from typing import Any

BUDGETS = Path(__file__).with_name("shared_budgets.toml")
MIN_MEMORY_REPEATS = 3
MIN_CPU_REPEATS = 9
MIN_WORK_REPEATS = 2
MEMORY_HEADROOM = (1.1, 8)
CPU_HEADROOM = (1.5, 0.2)
WORK_BYTES_HEADROOM = (1.01, 0)
WORK_JSON_HEADROOM = (1.05, 2)
WORK_RESTORE_HEADROOM = (1.0, 0)
WORK_COUNT_HEADROOM = (1.02, 0)
HEADROOM = {
    "total_http_clients": (1.0, 0),
    "post_close_live_children": (1.0, 1),
    "peak_open_fds": (1.0, 4),
    "post_close_open_fds": (1.0, 4),
    "steady_open_fds_per_session": (1.0, 2),
    "steady_gc_objects_per_session": (1.25, 0),
    "post_close_read_store_bytes": (1.0, 0),
    "steady_bytes_per_session": (0.0, 1 << 20),
    "post_close_chunk_body_bytes": (1.0, 0),
    "resident_sessions_after_release": (1.0, 0),
}
FLOORS = {"post_close_live_children": 2}
WORK_BYTES_SUFFIXES = ("_store_read_mib", "_store_written_mib")
WORK_COUNT_SUFFIXES = ("_store_writes", "_fsyncs")
WORK_RESTORE_SUFFIXES = ("_core_restores", "_worker_restores")
COUNT_SUFFIXES = (*WORK_COUNT_SUFFIXES, *WORK_RESTORE_SUFFIXES)
WORK_ROW_SUFFIXES = (*WORK_BYTES_SUFFIXES, "_json_dump_kib", *COUNT_SUFFIXES)
TENTHS_SUFFIXES = ("_cpu_s", "_store_read_mib", "_store_written_mib")
# Metrics of the opt-in subagent scenarios are named `<history>_<children>_<metric>`: each table
# below applies to every combo.
SUFFIX_HEADROOM = {
    "_gc_objects_per_child_loaded": (1.25, 0),
    "_open_fds_per_child_loaded": (1.0, 2),
    "_children_loaded_after_close": (1.0, 0),
    "_cpu_s": CPU_HEADROOM,
    "_json_dump_kib": WORK_JSON_HEADROOM,
    **dict.fromkeys(WORK_BYTES_SUFFIXES, WORK_BYTES_HEADROOM),
    **dict.fromkeys(WORK_COUNT_SUFFIXES, WORK_COUNT_HEADROOM),
    **dict.fromkeys(WORK_RESTORE_SUFFIXES, WORK_RESTORE_HEADROOM),
    "_peak_mib": MEMORY_HEADROOM,
    "_held_mib": MEMORY_HEADROOM,
}
SPEC_KEYS = (
    "counts",
    "subagents",
    "mcp_servers",
    "turns",
    "shapes_turns",
    "histories",
    "large_rounds",
    "large_reply_bytes",
    "idle_s",
    "idle_unload_s",
    "relief",
    "resident_sessions",
    "resident_cap",
)
# CPU, loop lag and GIL wait vary with the machine: nothing to ceil. subagent_cycles has no
# budget rows: --check reports the combos its own pass rule failed (README, "subagent_cycles").
UNBUDGETED = ("subagent_busy", "subagent_cycles")
# Budgeted on the local runtime, whose table must exist; the other runtimes have none.
BUDGETED_LOCAL_ONLY = ("subagent_memory",)
# Metrics that only some scenarios guard; the others are not budgeted for them.
SCENARIO_METRICS = {
    "steady_bytes_per_session": ("first_send",),
    "post_close_chunk_body_bytes": ("first_send",),
}
MEMORY_HINT = (
    "target_memory: t[N]_[phase]_[metric], for a session of N turns (each writes 250 KB): "
    "[peak|held]_mib is MiB of the app server's memory over its "
    "level before the session was touched (held; peak is the highest level of the phase over it, "
    "or over the phase's start for idle, close and reopen_close); cpu_s is CPU "
    "seconds; store_read_mib, store_written_mib, fsyncs, json_dump_kib, core_restores and "
    "worker_restores count the work the phase did (store_read_mib and store_written_mib: 1 % over the highest seen; "
    "json_dump_kib: 5 %; store_writes and fsyncs: 2 %; restores: exact). flat_* "
    "(the 96-turn session's value over the 12-turn one's, the smaller counted as at least 20 MiB) is reported, and budgeted only once a phase "
    "reaches 1.25. The limits are Linux CI numbers (resident set): a Mac measures the physical "
    "footprint, so a local run only shows the direction. Reproduce: from vibe/, `uv run python "
    "-m scripts.perf shared run .@target --scenarios target_memory --check`. A change that "
    "adds memory on purpose raises the limit in shared_budgets.toml in its own PR; one that "
    "removes memory lowers it with `shared_budget lower` (scripts/perf/README.md, "
    '"Target-runtime memory guard").'
)
HEADER = """\
# Ceilings for `python -m scripts.perf.shared_budget check`. Written by `shared_budget update`.
# Seeded from macOS runs; Linux CI build 422438 of dashboard-prs agreed within 2 fds and 1 %
# gc objects. Re-ratchet from the lane's `perf-budget/shared-*.json` artifacts (README, "Ratcheting
# budgets"). `post_close_live_children` has a floor of 2: one transient child.
# `target_memory` (target runtime only): Linux CI build 439333 of dashboard-prs (9 repeats),
# limits at the worst median of 3 repeats plus headroom; `shared_budget lower` only lowers them.
# Its CPU and work rows: Linux CI builds 440649 (9 repeats, 3 work runs) and 440634 (lane run).
# Lowered once #95722 and #95724 landed: lane build 443228 (three reports of one head) and five
# earlier lane attempts on main, pooled, worst median of 3 plus headroom; the two turn `fsyncs`
# rows were raised to what main does (README, "Main moved").
# The six `store_read_mib` rows of attach, turn and reopen were raised for the bounded reopen
# (#95886): the history stays on disk and a record save copies the cold range; lane builds 447498,
# 448675 and 448693 (six reports, worst of the pooled medians plus headroom). They go back to
# their old values when the history log replaces those saves (each row's reason is in [why]).
# Re-baselined for the one-arena server (MALLOC_ARENA_MAX=1, HAR-1898) from 5 lane reports of one head (15
# repeats, builds 474552, 474700, 474807, 474918, 475043): the attach, turn and reopen peaks, every
# held row and the turn CPU rows come down to the worst median of 3 plus headroom (CPU: x 1.5 and
# 0.2 s); no limit was raised (README, "A steady measurement").
# `t12_reopen_store_read_mib` was raised once more for the input read-back of a window that
# starts inside a Turn (#97535): dashboard-prs build 457493 measured 61.2; limit at that plus 1 %.
# Target Sessions save a large tool result to a file (large-output handling turned on for the target
# runtime). In the one `turn` phase (a turn with big tool outputs) the 12-turn session is saved 54 times,
# not 50 (one more Core action per result, and its file's fsync). The 96-turn session sits just under the
# 800,000-token compaction threshold (about 750,000 tokens of context): the three outputs, inline,
# pushed it over, so the turn compacted it (15 more model calls, 83 saves, the Core checkpoint
# `session.json` cut from 12.8 MiB to 0.4 MiB); as receipts they do not, so it saves 54 times and the
# reopen rewrites the 12.8 MiB checkpoint three times (49 MiB, not 25.6). Measured in build 504036 and
# its retry (identical counts) and in a local A/B of the one policy switch. `t12_turn_fsyncs`,
# `_store_writes`, `_store_written_mib` and `t96_reopen_store_written_mib` are raised to those counts
# plus the row's headroom; the `t96_turn` work rows are lowered with `shared_budget lower`.
# `[target/subagents] peak_open_fds` was raised for the released-session collector (VIBE-6483):
# its full collection after sessions close costs two file descriptors at the subagents peak,
# measured 30.
# `[runtimes.target.history] steady_gc_objects_per_session` was raised with Harness 0.1.44 for #98493:
# a reopened target Session holds its newest saved events (up to 2,000) as a live one does, and
# frees them on close. dashboard-prs builds 475504 and 473484 measured 9548 and 9522, four local
# runs 9511 to 9542 (0.1.40: 7464); limit at the worst plus 25 %.
# The turn and reopen peak rows changed meaning (the highest level over the level before the session
# was touched, not the rise over the phase's start) and were metered again: 3 lane reports of one
# head (build 477979, 9 repeats), worst median of 3 plus headroom. The attach rows, the quiet-phase
# peaks and the held, CPU and work rows are as before.
# With the held levels read after a full collection (memory meter 3): dashboard-prs builds 494600,
# 495246 and 495457 (9 repeats, one measured code), worst median of 3 plus headroom, lowered only
# where 85 main lane reports (14-16 Dec) would not fail the new limit either (for the 96-turn turn
# and idle rows, with the 62.5 MiB the collection freed taken off each repeat of their higher
# group): the 96-turn held rows after turn, idle, close, reopen and reopen_close, and the attach
# and turn peaks. The 12-turn attach, reopen and reopen_close held rows and the 96-turn attach held
# row keep their limits (on main, 32, 4, 3 and 1 of the 85 reports would fail the limit the 9
# repeats give); a collection before a reading lowers it, and the level before the session, read
# after one too, sits 1.1 to 1.6 MiB under main's (284.2 to 284.7 MiB, median 285.8), which
# raises a held or peak reading by that much at most. Main's worst report stays at least 7.3 MiB
# under each lowered limit (attach peaks 59.3 and 158.7 against 67 and 166, turn peak 436.5
# against 471, held 222.5 and 222.9 against 241 to 242 and 235) and each kept held limit has
# more room. The two attach held rows sat above their peak rows (67 and 166) and so failed
# nothing: the peak rows guarded attach until main reports of this meter lowered the 12-turn one
# (below); the 96-turn row keeps 172, still above its peak row. The 12-turn reopen peak keeps 75,
# the 96-turn one 272.
# `[target/empty] peak_open_fds` was raised for the background worker's stderr pipe (VIBE-7476):
# one file descriptor while a worker runs, measured 23 on dashboard-prs build 500179.
# Lowered with Harness 0.1.49 (#105665: shared HTTP pool, MCP loaded lazily) and HAR-1784 (#105360):
# `shared_budget lower` over three builds of one head (dashboard-prs 499417, 499781, 501368; 9
# target_memory repeats). Down: target `total_http_clients` (empty 1, history 0 and subagents 1,
# as measured in every report), subagents `peak_open_fds`, the 12-turn reopen `json_dump_kib`
# row and the 96-turn attach `json_dump_kib` row. Kept: the 12-turn and 96-turn attach and
# reopen `store_read_mib` rows and the 12-turn attach and 96-turn reopen `json_dump_kib` rows
# (the builds differ by up to 25 %, more than their headroom; the 12-turn reopen read 41 MiB on
# dashboard-prs 505795, over the 39.1 that `lower` gave), the
# 12-turn close, reopen and reopen_close held rows (single repeats reach 105 MiB when no
# collection has run yet), and the attach held rows (above). The six rows `lower` would add for
# the target `resident` scenario are left out.
# `t12_attach_held_mib` was lowered to 62 from 126 main lane reports of memory meter 3, under its
# peak row (README, "18 Dec: the 12-turn attach held limit comes down").
# Memory meter 4 (held levels after the free heap is given back): the absolute peak and held rows
# were set again from 3 lane reports of one head (README, "18 Dec: memory meter 4").
"""


def _limit(metric: str, worst: float) -> float:
    mult, add = _headroom(metric) or (1.0, 0)
    if metric.endswith(TENTHS_SUFFIXES):
        return round(math.ceil(round(worst * mult * 10, 6)) / 10 + add, 1)
    if metric.endswith(COUNT_SUFFIXES):
        # Rounded, not ceiled: 2 % of a count under 25 must not become one more of it.
        return math.floor(round(worst * mult, 6) + 0.5) + add
    return max(math.ceil(round(worst * mult, 6)) + add, FLOORS.get(metric, 0))


def _headroom(metric: str) -> tuple[float, float] | None:
    if metric in HEADROOM:
        return HEADROOM[metric]
    return next(
        (rule for suffix, rule in SUFFIX_HEADROOM.items() if metric.endswith(suffix)),
        None,
    )


def _why(why: dict[str, str], metric: str) -> str | None:
    """The reason for a metric, or for the combo-less metric a subagent combo's ends with."""
    if metric in why:
        return why[metric]
    return next((text for key, text in why.items() if metric.endswith(f"_{key}")), None)


def load(path: Path = BUDGETS) -> dict[str, Any]:
    return tomllib.loads(path.read_text())


def _cycles_rule_problems(where: str, scenario: dict[str, Any]) -> list[str]:
    """The combos that fail subagent_cycles' pass rule, computed by the scenario itself."""
    problems = []
    for name, combo in scenario.get("combos", {}).items():
        verdict, why = (combo.get("checks") or {}).get("rule") or ("n/a", "")
        if verdict == "fail":
            problems.append(f"{where} {name}: pass rule failed: {why}")
    return problems


def _memory_meter() -> int:
    from scripts.perf import memory_probe

    return memory_probe.MEMORY_METER


def check(report: dict[str, Any], budgets: dict[str, Any]) -> list[str]:
    runtime = report.get("runtime", "local")
    tables = budgets.get("runtimes", {}).get(runtime, {})
    why = budgets.get("why", {})
    problems: list[str] = []
    memory_problem = False
    for name, scenario in report.get("scenarios", {}).items():
        if scenario.get("status") != "ok":
            continue
        where = f"[{runtime}/{name}]"
        if name == "subagent_cycles":
            problems += _cycles_rule_problems(where, scenario)
            continue
        if name in UNBUDGETED:
            continue
        if name not in tables:
            if name not in BUDGETED_LOCAL_ONLY or runtime == "local":
                problems.append(f"{where}: no budget (unbudgeted scenario)")
            continue
        summary = scenario["summary"]
        if name == "target_memory" and scenario.get("repeats", 0) < MIN_MEMORY_REPEATS:
            problems.append(
                f"{where}: the limits are for {MIN_MEMORY_REPEATS} repeats, "
                f"the report ran {scenario.get('repeats')} (--tm-repeats {MIN_MEMORY_REPEATS})"
            )
            continue
        if name == "target_memory" and scenario.get("memory_meter") != _memory_meter():
            problems.append(
                f"{where}: the limits are for memory meter {_memory_meter()}, "
                f"the report was made with {scenario.get('memory_meter')}"
            )
            continue
        spec = {k: v for k, v in tables[name].items() if k in SPEC_KEYS}
        ran = {k: scenario[k] for k in SPEC_KEYS if k in scenario}
        if spec != ran:
            problems.append(
                f"{where}: budgeted for {spec}, the report ran {ran} "
                "(rerun with the budget's session and subagent counts)"
            )
            continue
        for metric, limit in tables[name].items():
            if metric in SPEC_KEYS:
                continue
            value = summary.get(metric)
            if value is None:
                problems.append(f"{where} {metric}: not measured, budget {limit}")
            elif value > limit:
                reason = _why(why, metric)
                note = f" ({reason})" if reason else ""
                problems.append(f"{where} {metric}: {value}, budget {limit}{note}")
                if name == "target_memory":
                    memory_problem = True
    if memory_problem:
        problems.append(MEMORY_HINT)
    return problems


def _too_thin_to_set(metric: str, repeats: int, work_repeats: int) -> bool:
    """A CPU row needs ``MIN_CPU_REPEATS`` repeats, a work row ``MIN_WORK_REPEATS`` work runs.

    ``repeats`` and ``work_repeats`` are those of the pooled reports of the scenario: three lane
    reports of one head give 9 repeats.
    """
    if metric.endswith("_cpu_s"):
        return repeats < MIN_CPU_REPEATS
    if metric.endswith(WORK_ROW_SUFFIXES):
        return work_repeats < MIN_WORK_REPEATS
    return False


def _unset_notes(rows: dict[str, float], repeats: int, work_repeats: int) -> list[str]:
    """One line for each kind of row (CPU, work) that the pooled reports could not set."""
    notes = []
    for kind, unit, suffixes, have, need in (
        ("CPU", "repeats", ("_cpu_s",), repeats, MIN_CPU_REPEATS),
        ("work", "work runs", WORK_ROW_SUFFIXES, work_repeats, MIN_WORK_REPEATS),
    ):
        if have < need:
            notes.append(f"{kind} rows not set: {have} {unit} pooled, {need} needed")
        elif not any(m.endswith(suffixes) for m in rows):
            notes.append(
                f"{kind} rows not set: a pooled report has none ({kind} figures)"
            )
    return notes


def _is_memory_row(metric: str) -> bool:
    return metric.endswith(("_peak_mib", "_held_mib"))


def _depends_on_server_setting(metric: str) -> bool:
    return _is_memory_row(metric) or metric.endswith("_cpu_s")


def _made_with_current_server(scenario: dict[str, Any]) -> bool:
    from scripts.perf import shared_target_memory

    return scenario.get("server_env") == shared_target_memory.SERVER_ENV


def _made_for(metric: str, scenario: dict[str, Any]) -> bool:
    """Whether ``scenario`` was measured the way the guard now measures ``metric``.

    The memory and CPU rows depend on how the server is run (``SERVER_ENV``), and the memory rows
    on what a peak and a held level measure (``MEMORY_METER``): a report made another way, or with
    nothing recorded, would set a limit for something else.
    """
    from scripts.perf import memory_probe, shared_target_memory

    if not _depends_on_server_setting(metric):
        return True
    if scenario.get("server_env") != shared_target_memory.SERVER_ENV:
        return False
    return not _is_memory_row(metric) or (
        scenario.get("memory_meter") == memory_probe.MEMORY_METER
    )


def _pooled_server_rows(
    scenarios: list[dict[str, Any]], notes: list[str] | None
) -> dict[str, float]:
    """The memory and CPU rows of the reports measured the way the guard now measures them."""
    from scripts.perf import memory_probe, shared_target_memory

    with_server = [
        s for s in scenarios if s.get("server_env") == shared_target_memory.SERVER_ENV
    ]
    with_meter = [
        s for s in with_server if s.get("memory_meter") == memory_probe.MEMORY_METER
    ]
    if notes is not None:
        if len(with_server) < len(scenarios):
            notes.append(
                f"memory and CPU rows: {len(scenarios) - len(with_server)} report(s) skipped, they "
                f"were not made with the guard's malloc arena setting {shared_target_memory.SERVER_ENV}"
            )
        if len(with_meter) < len(with_server):
            notes.append(
                f"memory rows: {len(with_server) - len(with_meter)} report(s) skipped, they were "
                f"not made with memory meter {memory_probe.MEMORY_METER}"
            )
    rows: dict[str, float] = {}
    for pool, memory in ((with_server, False), (with_meter, True)):
        if not pool:
            continue
        for metric, value in shared_target_memory.calibration(
            _pool_repeats(pool)
        ).items():
            if _depends_on_server_setting(metric) and _is_memory_row(metric) == memory:
                rows[metric] = value
    return rows


def _pool_repeats(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    runs: dict[str, list[Any]] = {}
    work: dict[str, list[Any]] = {}
    for scenario in scenarios:
        key = json.dumps([scenario["runs"], scenario.get("work", {})], sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        for turns, repeats in scenario["runs"].items():
            runs.setdefault(turns, []).extend(repeats)
        for turns, repeats in scenario.get("work", {}).items():
            work.setdefault(turns, []).extend(repeats)
    return {"runs": runs, "work": work}


def _pooled_target_memory(
    scenarios: list[dict[str, Any]], notes: list[str] | None = None
) -> dict[str, float]:
    """The figures of the repeats of several reports of ``target_memory``, as one report's.

    The repeats are pooled before ``calibration`` takes the worst figure of 3, so three lane
    reports give the limits of one report of 9 repeats, whichever report each repeat fell in.
    Two reports with the same repeats count once. ``notes`` gets one line for each kind of row the
    pool could not set.
    """
    from scripts.perf import shared_target_memory

    pooled = _pool_repeats(scenarios)
    runs, work = pooled["runs"], pooled["work"]
    figures = shared_target_memory.calibration({"runs": runs, "work": work})
    figures = {m: v for m, v in figures.items() if not _depends_on_server_setting(m)}
    figures.update(_pooled_server_rows(scenarios, notes))
    current = [s for s in scenarios if _made_with_current_server(s)]
    current_runs = _pool_repeats(current)["runs"]
    repeats = min((len(r) for r in current_runs.values()), default=0)
    work_repeats = min((len(w) for w in work.values()), default=0)
    rows = {
        metric: value
        for metric, value in figures.items()
        if not _too_thin_to_set(metric, repeats, work_repeats)
    }
    if notes is not None:
        notes.extend(_unset_notes(rows, repeats, work_repeats))
    return rows


def updated(
    reports: list[dict[str, Any]], notes: list[str] | None = None
) -> dict[str, Any]:
    """Ceilings from the worst value of each metric over ``reports`` plus its headroom.

    For ``target_memory`` the value of a report is the worst figure of 3 repeats over all the
    repeats it holds (``shared_target_memory.calibration``): a report of 9 repeats gives limits
    that a lane run of 3 stays under. The repeats of the reports are pooled first.

    The CPU rows of ``target_memory`` only come from ``MIN_CPU_REPEATS`` repeats in all (one
    report of 9, or three lane reports of 3): CPU seconds move 20 % within a build, and a limit
    set from the median of 3 of a quiet pod would fail the unrelated PRs that follow. Its work
    rows need ``MIN_WORK_REPEATS`` work runs in all: one run cannot show that a count is steady.
    Only the reports that count (``ok``, the spec of the first one, not repeated) are pooled.

    A report run with other counts than the first one of its scenario is skipped.
    """
    runtimes: dict[str, dict[str, dict[str, Any]]] = {}
    specs: dict[tuple[str, str], dict[str, Any]] = {}
    pooled: dict[str, list[dict[str, Any]]] = {}
    for report in reports:
        for name, scenario in report.get("scenarios", {}).items():
            if scenario.get("status") != "ok" or name in UNBUDGETED:
                continue
            if (
                name == "target_memory"
                and scenario.get("repeats", 0) < MIN_MEMORY_REPEATS
            ):
                raise ValueError(
                    f"[{report['runtime']}/{name}] a report of {scenario.get('repeats')} "
                    f"repeat(s) cannot set limits for {MIN_MEMORY_REPEATS} repeats"
                )
            spec = {k: scenario[k] for k in SPEC_KEYS if k in scenario}
            if specs.setdefault((report["runtime"], name), spec) != spec:
                continue
            table = runtimes.setdefault(report["runtime"], {}).setdefault(name, {})
            table.update(spec)
            if name == "target_memory" and "runs" in scenario:
                pooled.setdefault(report["runtime"], []).append(scenario)
                continue
            for metric, value in scenario["summary"].items():
                if name not in SCENARIO_METRICS.get(metric, (name,)):
                    continue
                if name == "target_memory" and not _made_for(metric, scenario):
                    continue
                if name == "target_memory" and _too_thin_to_set(
                    metric, scenario.get("repeats", 0), scenario.get("work_repeats", 0)
                ):
                    continue
                if value is not None and _headroom(metric) is not None:
                    table[metric] = max(table.get(metric, 0), value)
    for runtime, scenarios in pooled.items():
        table = runtimes[runtime]["target_memory"]
        for metric, value in _pooled_target_memory(scenarios, notes).items():
            if (
                metric in SCENARIO_METRICS
                and "target_memory" not in SCENARIO_METRICS[metric]
            ):
                continue
            if value is not None and _headroom(metric) is not None:
                table[metric] = max(table.get(metric, 0), value)
    return {
        runtime: {
            name: {
                metric: worst if metric in SPEC_KEYS else _limit(metric, worst)
                for metric, worst in table.items()
            }
            for name, table in scenarios.items()
        }
        for runtime, scenarios in runtimes.items()
    }


def _keeping_unset_rows(
    existing: dict[str, Any], scenarios: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """``scenarios`` with the rows no report of the current setting set (too thin, or made another way) kept."""
    kept = {}
    for name, table in scenarios.items():
        old = existing.get(name, {})
        shapes = tuple(f"t{turns}_" for turns in table.get("shapes_turns", []))
        thin = {
            metric: limit
            for metric, limit in old.items()
            if name == "target_memory"
            and metric.startswith(shapes)
            and metric not in table
            and (
                _depends_on_server_setting(metric) or metric.endswith(WORK_ROW_SUFFIXES)
            )
        }
        kept[name] = {**table, **thin}
    return kept


def _parse_only(only: list[str]) -> list[tuple[str, str]]:
    rules = []
    for item in only:
        scenario, colon, suffix = item.partition(":")
        if not (colon and scenario and suffix):
            raise SystemExit(f"--only takes SCENARIO:SUFFIX, got {item!r}")
        rules.append((scenario, suffix))
    return rules


def _refuse_other_specs(
    existing: dict[str, Any], reports: list[dict[str, Any]], named: set[str]
) -> None:
    """Refuse any report of a named scenario that ran with other counts than the others.

    The reference is the budgeted spec, or the first report when the budget has none yet.
    ``updated`` skips a report with another spec; for ``--only`` that would rewrite rows from
    the rest, whichever came first.
    """
    first: dict[tuple[str, str], dict[str, Any]] = {}
    for report in reports:
        runtime = report["runtime"]
        for name, scenario in report.get("scenarios", {}).items():
            if name not in named or scenario.get("status") != "ok":
                continue
            budgeted = existing.get(runtime, {}).get(name, {})
            reference = first.setdefault((runtime, name), scenario)
            for key in SPEC_KEYS:
                if key not in scenario:
                    continue
                if key in budgeted and budgeted[key] != scenario[key]:
                    raise SystemExit(
                        f"[{runtime}/{name}] {key}: budgeted for {budgeted[key]}, "
                        f"a report ran {scenario[key]}"
                    )
                if key not in budgeted and reference.get(key) != scenario[key]:
                    raise SystemExit(
                        f"[{runtime}/{name}] {key}: the first report ran {reference.get(key)}, "
                        f"another ran {scenario[key]}"
                    )


def _updated_only(
    existing: dict[str, Any],
    reports: list[dict[str, Any]],
    rules: list[tuple[str, str]],
    notes: list[str],
) -> dict[str, Any]:
    """``existing`` with the rows ``rules`` name replaced by the reports' (up or down)."""
    merged = {
        runtime: {n: dict(t) for n, t in s.items()} for runtime, s in existing.items()
    }
    matched: set[tuple[str, str]] = set()
    named = {scenario for scenario, _ in rules}
    _refuse_other_specs(existing, reports, named)
    for runtime, scenarios in updated(reports, notes).items():
        for name, table in scenarios.items():
            if name not in named:
                continue
            current = merged.setdefault(runtime, {}).setdefault(name, {})
            for key in SPEC_KEYS:
                if key in table and key in current and current[key] != table[key]:
                    raise SystemExit(
                        f"[{runtime}/{name}] {key}: budgeted for {current[key]}, "
                        f"the reports ran {table[key]}"
                    )
            for key in SPEC_KEYS:
                if key in table:
                    current[key] = table[key]
            for metric, limit in table.items():
                for rule in rules:
                    if (
                        rule[0] == name
                        and metric not in SPEC_KEYS
                        and metric.endswith(rule[1])
                    ):
                        current[metric] = limit
                        matched.add(rule)
    if unmatched := [rule for rule in rules if rule not in matched]:
        names = ", ".join(f"{scenario}:{suffix}" for scenario, suffix in unmatched)
        why = "".join(f"; {note}" for note in notes)
        raise SystemExit(f"--only matched no row of the reports: {names}{why}")
    return merged


def lowered(
    existing: dict[str, Any], reports: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    """``existing`` limits with every one the reports bring down; never raises a limit.

    A metric the table has no limit for yet is added at the reports' value plus headroom.
    Returns the new limits and one line per change.
    """
    merged = {
        runtime: {n: dict(t) for n, t in s.items()} for runtime, s in existing.items()
    }
    changes: list[str] = []
    notes: list[str] = []
    pooled_limits = updated(reports, notes)
    for runtime, scenarios in pooled_limits.items():
        for name, table in scenarios.items():
            current = merged.setdefault(runtime, {}).setdefault(name, {})
            for metric, new in table.items():
                old = current.get(metric)
                if metric in SPEC_KEYS:
                    if old is not None and old != new:
                        raise ValueError(
                            f"[{runtime}/{name}] {metric}: budgeted for {old}, the reports ran {new}"
                        )
                    current[metric] = new
                elif old is None:
                    current[metric] = new
                    changes.append(f"[{runtime}/{name}] {metric}: new limit {new}")
                elif new < old:
                    current[metric] = new
                    changes.append(f"[{runtime}/{name}] {metric}: {old} -> {new}")
    return merged, [*changes, *notes]


def render(limits: dict[str, Any], why: dict[str, str]) -> str:
    lines = [HEADER, "[why]"]
    lines += [f'{metric} = "{text}"' for metric, text in why.items()]
    for runtime in sorted(limits):
        for name in sorted(limits[runtime]):
            lines += ["", f"[runtimes.{runtime}.{name}]"]
            lines += [
                f"{m} = {json.dumps(v)}"
                for m, v in sorted(limits[runtime][name].items())
            ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or update the shared-resources budgets"
    )
    parser.add_argument("command", choices=("check", "update", "lower"))
    parser.add_argument("reports", nargs="+", type=Path)
    parser.add_argument("--budgets", type=Path, default=BUDGETS)
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="SCENARIO:SUFFIX",
        help="update: replace only the rows of SCENARIO whose name ends with SUFFIX "
        "(rows whose meter changed), as SCENARIO:SUFFIX",
    )
    args = parser.parse_args(argv)
    if args.only and args.command != "update":
        raise SystemExit("--only works only with `update`")
    reports = [json.loads(path.read_text()) for path in args.reports]
    budgets = load(args.budgets)
    if args.command == "lower":
        merged, changes = lowered(budgets.get("runtimes", {}), reports)
        args.budgets.write_text(render(merged, budgets.get("why", {})))
        print("\n".join(changes) or "No limit to lower")
        return 0
    if args.command == "update":
        notes: list[str] = []
        if args.only:
            merged = _updated_only(
                budgets.get("runtimes", {}), reports, _parse_only(args.only), notes
            )
        else:
            merged = budgets.get("runtimes", {})
            for runtime, scenarios in updated(reports, notes).items():
                merged[runtime] = {
                    **merged.get(runtime, {}),
                    **_keeping_unset_rows(merged.get(runtime, {}), scenarios),
                }
        args.budgets.write_text(render(merged, budgets.get("why", {})))
        if notes:
            print("\n".join(notes))
        print(f"Updated {args.budgets} (it can raise limits: `lower` only lowers them)")
        return 0
    problems = [p for report in reports for p in check(report, budgets)]
    print("\n".join(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
