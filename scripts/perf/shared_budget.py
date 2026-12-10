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
)
# CPU, loop lag and GIL wait vary with the machine: nothing to ceil.
UNBUDGETED = ("subagent_busy",)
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
    "level before the phase (peak) or before the session was touched (held); cpu_s is CPU "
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
        if name in UNBUDGETED:
            continue
        if name not in tables:
            if name not in BUDGETED_LOCAL_ONLY or runtime == "local":
                problems.append(f"{where}: no budget (unbudgeted scenario)")
            continue
        summary = scenario["summary"]
        if name == "target_memory" and scenario.get("repeats", 0) < MIN_MEMORY_REPEATS:
            problems.append(
                f"{where}: the limits are for the median of {MIN_MEMORY_REPEATS} repeats, "
                f"the report ran {scenario.get('repeats')} (--tm-repeats {MIN_MEMORY_REPEATS})"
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


def _pooled_target_memory(
    scenarios: list[dict[str, Any]], notes: list[str] | None = None
) -> dict[str, float]:
    """The figures of the repeats of several reports of ``target_memory``, as one report's.

    The repeats are pooled before ``calibration`` takes the worst median of 3, so three lane
    reports give the limits of one report of 9 repeats, whichever report each repeat fell in.
    Two reports with the same repeats count once. ``notes`` gets one line for each kind of row the
    pool could not set.
    """
    from scripts.perf import shared_target_memory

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
    figures = shared_target_memory.calibration({"runs": runs, "work": work})
    repeats = min((len(r) for r in runs.values()), default=0)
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

    For ``target_memory`` the value of a report is the worst median of 3 repeats over all the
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
                    f"repeat(s) cannot set limits for the median of {MIN_MEMORY_REPEATS}"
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
    """``scenarios`` with the CPU and work rows the reports were too thin to set kept as they are."""
    kept = {}
    for name, table in scenarios.items():
        old = existing.get(name, {})
        thin = {
            metric: limit
            for metric, limit in old.items()
            if name == "target_memory"
            and metric not in table
            and metric.endswith(("_cpu_s", *WORK_ROW_SUFFIXES))
        }
        kept[name] = {**table, **thin}
    return kept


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
    args = parser.parse_args(argv)
    reports = [json.loads(path.read_text()) for path in args.reports]
    budgets = load(args.budgets)
    if args.command == "lower":
        merged, changes = lowered(budgets.get("runtimes", {}), reports)
        args.budgets.write_text(render(merged, budgets.get("why", {})))
        print("\n".join(changes) or "No limit to lower")
        return 0
    if args.command == "update":
        merged = budgets.get("runtimes", {})
        for runtime, scenarios in updated(reports).items():
            merged[runtime] = {
                **merged.get(runtime, {}),
                **_keeping_unset_rows(merged.get(runtime, {}), scenarios),
            }
        args.budgets.write_text(render(merged, budgets.get("why", {})))
        print(f"Updated {args.budgets} (it can raise limits: `lower` only lowers them)")
        return 0
    problems = [p for report in reports for p in check(report, budgets)]
    print("\n".join(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
