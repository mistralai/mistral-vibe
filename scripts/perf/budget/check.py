"""Compare workload reports with the checked-in budgets.

Counters are checked at one of two levels. Work that runs on timers or in the
background lands in whichever phase is running, so the counters the
hand-written ``run.counters`` globs or ``run.rules`` keys match are checked on
their total over the whole run, against ``runtimes.<runtime>.run.limits`` and
``run.rules``. Every other counter is checked per phase, against
``runtimes.<runtime>.phases.<phase>.limits`` and ``rules`` (top-level ``rules``
apply to every phase). Limits hold one counter each and are written by
``--update``; rules are hand-written globs that bound the sum of the counters
they match. ``why`` explains what a counter costs, and per runtime ``gaps``
lists the requests it is known to refuse and ``expects`` the work each phase
waits for (see ``Expected`` in the workload). Every counter must be bounded at
its level by a limit or a rule: a counter nothing bounds fails as unbudgeted,
so new work shows up as an explicit budget diff. A failed request, a refusal
that is not a known gap, expected work a phase gave up waiting for, a phase
that never settled and a budgeted phase the report lacks always fail.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
import fnmatch
import math
from pathlib import Path
import tomllib
from typing import Any

MIN_UPDATE_RUNS = 3
VARIABLE_HEADROOM = 1.25
STEADY_SLACK_DIVISOR = 10
RUN_STEADY_SLACK = 4
RUN_BYTES_HEADROOM = 1.1
RUN_BYTES_SLACK = 64 * 1024
BYTES_HEADROOM = 1.5
WRITTEN_BYTES_FLOOR = 16 * 1024
MEMORY_PREFIX = "memory:"
OUTSIDE_PREFIX = "outside:"
ERROR_PREFIX = "error:"
UNSUPPORTED_PREFIX = "unsupported:"
EXPECTED_PREFIX = "expected:"
# The work a phase can wait for, by the name the workload reports it under
# (``Expected`` in the workload) and ``runtimes.<runtime>.expects`` lists.
LEFT_TURNS_CLAIM_NAME = "left-turns-claim"
EXPECTED_NAMES = frozenset({LEFT_TURNS_CLAIM_NAME})
DEFAULT_RUNTIME = "local"
WRITTEN_BYTES_KEY = "outside:bytes_written"
ABSOLUTE_OUTSIDE = frozenset({"rss_kib", "open_fds", "live_children"})
GATED_OUTSIDE = frozenset({
    WRITTEN_BYTES_KEY,
    "outside:open_fds",
    "outside:live_children",
})
RUN = "run"
PHASE_ONLY_PREFIXES = (ERROR_PREFIX, UNSUPPORTED_PREFIX, MEMORY_PREFIX)
_WRITTEN_MIB = "MiB written (Linux)"
REPORT_ONLY_PREFIXES = (
    OUTSIDE_PREFIX,
    "bytes_opened_read:",
    "loop:bytes_opened_read:",
    "open_read:project:",
    "open_dir:project:",
)
HEADER = """\
# App-server performance budgets, checked by scripts/perf/budget (see its README).
# Counters that [[run.counters]] globs or [run.rules] keys match (work on timers or in
# the background, which lands in whichever phase runs) are checked on their total over
# the whole run, against [runtimes.<runtime>.run.limits] and [run.rules]; the others
# per phase, against [runtimes.<runtime>.phases.<phase>.limits]. Limits are written by
# `--update` from at least 3 CI runs of the budget lanes on the PR head (Linux CI
# image): a counter that was the same in every run gets that number (+10 % from 10 up,
# at most +4 for a run total), one that varied gets headroom. [[run.counters]],
# [run.rules], [rules] and [runtimes.<runtime>.phases.<phase>.rules] are hand-written:
# a rule's glob bounds the sum of the counters it matches that have no limit of their
# own. [why] explains, by glob, what a counter that goes over its budget costs.
# [runtimes.<runtime>.gaps] lists the requests a runtime is known to refuse,
# [runtimes.<runtime>.expects] the work it must show before a phase ends. Raising a
# number here is the reviewable part of a PR that adds work.
"""


@dataclass(frozen=True)
class Rule:
    pattern: str
    maximum: int
    why: str


@dataclass(frozen=True)
class Update:
    """New limits per runtime and phase, and per runtime for the run, with
    the ``runtime/phase`` (or ``runtime/run``) names left as they were.
    """

    phases: dict[str, dict[str, dict[str, int]]]
    run: dict[str, dict[str, int]]
    kept: list[str]


@dataclass(frozen=True)
class Violation:
    phase: str
    counter: str
    budget: int | None
    actual: int
    why: str
    callers: dict[str, int] = field(default_factory=dict)
    phases: dict[str, int] = field(default_factory=dict)

    def describe(self) -> str:
        if self.budget is not None:
            bound = f"budget {self.budget}"
        elif self.counter.startswith(EXPECTED_PREFIX):
            bound = "expected but never seen"
        elif self.counter.startswith((ERROR_PREFIX, UNSUPPORTED_PREFIX, "phase ")):
            bound = "never allowed"
        else:
            bound = "no budget (unbudgeted counter)"
        lines = [f"[{self.phase}] {self.counter}: {self.actual}, {bound}"]
        if self.why:
            lines.append(f"    why: {self.why}")
        if self.phases:
            by_phase = ", ".join(
                f"{name} {count}" for name, count in self.phases.items()
            )
            lines.append(f"    by phase: {by_phase}")
        lines.extend(
            f"    {count:>6}  {caller}" for caller, count in self.callers.items()
        )
        return "\n".join(lines)


def phase_counts(phase: dict[str, Any]) -> tuple[Counter[str], dict[str, Counter[str]]]:
    """Counters and callers a phase added, with its outside-the-process counts,
    refused and failed requests, and memory per held session.
    """
    before = phase.get("before") or {"counts": {}, "callers": {}}
    after = phase["after"]
    counts = Counter(after["counts"])
    counts.subtract(before["counts"])
    callers: dict[str, Counter[str]] = {}
    for key, by_caller in after["callers"].items():
        diff = Counter(by_caller)
        diff.subtract(before["callers"].get(key, {}))
        callers[key] = +diff
    for method, refused in phase.get("unsupported", {}).items():
        counts[f"{UNSUPPORTED_PREFIX}{method}"] = refused
    for method, failed in phase.get("errors", {}).items():
        counts[f"{ERROR_PREFIX}{method}"] = failed
    before_outside = before.get("outside", {})
    for key, value in after.get("outside", {}).items():
        counts[f"{OUTSIDE_PREFIX}{key}"] = (
            value if key in ABSOLUTE_OUTSIDE else value - before_outside.get(key, 0)
        )
    held = phase.get("held_sessions")
    if held:
        objects = after["gc_objects"] - before.get("gc_objects", 0)
        counts[f"{MEMORY_PREFIX}gc_objects_per_session"] = max(0, objects) // held
        if after.get("traced_bytes") is not None:
            counts[f"{MEMORY_PREFIX}traced_kib_per_session"] = (
                after["traced_bytes"] // held // 1024
            )
    return +counts, callers


def load_budgets(path: Path) -> dict[str, Any]:
    """``budgets.toml``, parsed; a ``ValueError`` names what has the wrong shape."""
    budgets = tomllib.loads(path.read_text())
    _check_budgets_shape(budgets)
    return budgets


def _check_budgets_shape(budgets: dict[str, Any]) -> None:
    run = budgets.get(RUN, {})
    if not isinstance(run, dict):
        raise ValueError(f"{RUN} must be a table")
    groups = run.get("counters", [])
    if not isinstance(groups, list) or not all(isinstance(g, dict) for g in groups):
        raise ValueError(
            f"{RUN}.counters must be a list of tables ([[{RUN}.counters]])"
        )
    for index, group in enumerate(groups):
        globs = group.get("globs")
        if not (
            isinstance(globs, list) and globs and all(isinstance(g, str) for g in globs)
        ):
            raise ValueError(
                f"{RUN}.counters[{index}]: globs must be a non-empty list of strings"
            )
        if not isinstance(group.get("reason"), str):
            raise ValueError(f"{RUN}.counters[{index}]: reason must be a string")
    _check_rules_shape("rules", budgets.get("rules", {}))
    _check_rules_shape(f"{RUN}.rules", run.get("rules", {}))
    for runtime, table in budgets.get("runtimes", {}).items():
        for kind in ("gaps", "expects"):
            texts = table.get(kind, {})
            if not (
                isinstance(texts, dict)
                and all(isinstance(why, str) for why in texts.values())
            ):
                raise ValueError(
                    f"runtimes.{runtime}.{kind} must be a table of <name> = <why>"
                )
        for name in table.get("expects", {}):
            if name not in EXPECTED_NAMES:
                raise ValueError(
                    f"runtimes.{runtime}.expects.{name}: unknown expected work"
                    f" (known: {', '.join(sorted(EXPECTED_NAMES))})"
                )
        for name, phase in table.get("phases", {}).items():
            _check_rules_shape(
                f"runtimes.{runtime}.phases.{name}.rules", phase.get("rules", {})
            )


def _check_rules_shape(name: str, rules: object) -> None:
    if not isinstance(rules, dict):
        raise ValueError(f"{name} must be a table")
    for pattern, spec in rules.items():
        if not (
            isinstance(spec, dict)
            and type(spec.get("max")) is int
            and isinstance(spec.get("why", ""), str)
        ):
            raise ValueError(
                f"{name}.{pattern} must be {{ max = <integer>, why = <text> }}"
            )


def _rules(table: dict[str, Any]) -> list[Rule]:
    return [
        Rule(pattern, int(spec["max"]), str(spec.get("why", "")))
        for pattern, spec in table.items()
    ]


def _runtime(budgets: dict[str, Any], runtime: str) -> dict[str, Any]:
    return budgets.get("runtimes", {}).get(runtime, {})


def run_globs(budgets: dict[str, Any]) -> list[str]:
    """The globs of counters checked on their run total: ``run.counters`` and
    the keys of ``run.rules``.
    """
    run = budgets.get(RUN, {})
    return [
        *(pattern for group in run.get("counters", []) for pattern in group["globs"]),
        *run.get("rules", {}),
    ]


def run_level(key: str, globs: Sequence[str]) -> bool:
    if key.startswith(PHASE_ONLY_PREFIXES):
        return False
    if key.removeprefix(OUTSIDE_PREFIX) in ABSOLUTE_OUTSIDE:
        return False
    return any(fnmatch.fnmatchcase(key, pattern) for pattern in globs)


def check(report: dict[str, Any], budgets: dict[str, Any]) -> list[Violation]:
    runtime = report.get("runtime", DEFAULT_RUNTIME)
    table = _runtime(budgets, runtime)
    phases = table.get("phases", {})
    globs = run_globs(budgets)
    reasons = budgets.get("why", {})
    gaps = table.get("gaps", {})
    run_counts: Counter[str] = Counter()
    run_callers: dict[str, Counter[str]] = {}
    run_phases: dict[str, Counter[str]] = {}
    violations = [
        Violation(
            f"{runtime}/{name}",
            "phase missing from the report",
            None,
            0,
            report.get("stopped") or "",
        )
        for name in phases
        if name not in report["phases"]
    ]
    for name, phase in report["phases"].items():
        label = f"{runtime}/{name}"
        if phase["after"].get("unsettled"):
            violations.append(
                Violation(
                    label,
                    "phase never settled",
                    None,
                    0,
                    "Its counters still moved when the phase ended, so they are not comparable.",
                )
            )
        violations.extend(
            Violation(label, f"{EXPECTED_PREFIX}{missing}", None, 0, why)
            for missing, why in _missed(phase, table).items()
        )
        budget = phases.get(name, {})
        counts, callers = phase_counts(phase)
        own: Counter[str] = Counter()
        for key, value in counts.items():
            if run_level(key, globs):
                run_counts[key] += value
                run_callers.setdefault(key, Counter()).update(callers.get(key, {}))
                run_phases.setdefault(name, Counter())[key] = value
            else:
                own[key] = value
        violations.extend(
            _check_counts(
                label,
                own,
                callers,
                _int_limits(budget),
                [*_rules(budgets.get("rules", {})), *_rules(budget.get("rules", {}))],
                reasons,
                gaps,
            )
        )
    violations.extend(
        _check_counts(
            f"{runtime}/{RUN}",
            run_counts,
            run_callers,
            _int_limits(table.get(RUN, {})),
            _rules(budgets.get(RUN, {}).get("rules", {})),
            reasons,
            gaps,
            run_phases,
        )
    )
    return violations


def _int_limits(table: dict[str, Any]) -> dict[str, int]:
    return {key: int(value) for key, value in table.get("limits", {}).items()}


def _check_counts(
    label: str,
    counts: Counter[str],
    callers: dict[str, Counter[str]],
    limits: dict[str, int],
    rules: list[Rule],
    reasons: dict[str, str],
    gaps: dict[str, str],
    phases: dict[str, Counter[str]] | None = None,
) -> list[Violation]:
    """Violations of ``counts``; given ``phases`` (the per-phase counts of a run
    total), each one says which phases its count came from.
    """
    violations: list[Violation] = []
    unlimited = {key: value for key, value in counts.items() if key not in limits}
    covered: set[str] = set()
    for rule in rules:
        matched = [key for key in unlimited if fnmatch.fnmatchcase(key, rule.pattern)]
        covered.update(matched)
        total = sum(unlimited[key] for key in matched)
        if total > rule.maximum:
            merged: Counter[str] = Counter()
            for key in matched:
                merged.update(callers.get(key, {}))
            why = rule.why or _why(rule.pattern, reasons)
            violations.append(
                Violation(
                    label,
                    rule.pattern,
                    rule.maximum,
                    total,
                    why,
                    _top(merged),
                    _by_phase(phases, matched),
                )
            )
    for key, actual in sorted(counts.items()):
        if key.startswith(ERROR_PREFIX):
            violations.append(
                Violation(
                    label,
                    key,
                    None,
                    actual,
                    "A request failed: the work after it never ran.",
                )
            )
            continue
        if key.startswith(UNSUPPORTED_PREFIX) and (
            key.removeprefix(UNSUPPORTED_PREFIX) not in gaps
        ):
            violations.append(
                Violation(
                    label,
                    key,
                    None,
                    actual,
                    "The runtime refused a request that is not a known gap.",
                )
            )
            continue
        budget = limits.get(key)
        if key in covered or _report_only(key, budget):
            continue
        if budget is None or actual > budget:
            violations.append(
                Violation(
                    label,
                    key,
                    budget,
                    actual,
                    _why(key, reasons),
                    _top(callers.get(key, Counter())),
                    _by_phase(phases, [key]),
                )
            )
    return violations


def _missed(phase: dict[str, Any], table: dict[str, Any]) -> dict[str, str]:
    """The work the runtime ``expects`` that the phase gave up waiting for, with why."""
    expects = table.get("expects", {})
    return {
        name: str(expects[name])
        for name in phase["after"].get("expected_missing", [])
        if name in expects
    }


def _by_phase(
    phases: dict[str, Counter[str]] | None, keys: list[str]
) -> dict[str, int]:
    totals = {
        name: sum(counts[key] for key in keys)
        for name, counts in (phases or {}).items()
    }
    return {name: total for name, total in totals.items() if total}


def _report_only(key: str, budget: int | None) -> bool:
    if key in GATED_OUTSIDE:
        return budget is None
    return key.startswith(REPORT_ONLY_PREFIXES)


def _why(key: str, reasons: dict[str, str]) -> str:
    return next(
        (why for pattern, why in reasons.items() if fnmatch.fnmatchcase(key, pattern)),
        "",
    )


def _top(callers: Counter[str]) -> dict[str, int]:
    return dict(callers.most_common(3))


def updated_limits(reports: list[dict[str, Any]], budgets: dict[str, Any]) -> Update:
    """Per runtime and phase, a limit for every per-phase counter no rule bounds,
    and per runtime one for the run total of every run-level counter no run rule
    bounds (see ``_limit``). A phase calibrates from its ``comparable`` runs, the
    run from reports whose every budgeted phase is there and comparable; with
    fewer than ``MIN_UPDATE_RUNS`` of them, the limits stay as they were.
    """
    globs = run_globs(budgets)
    seen: dict[tuple[str, str], list[Counter[str]]] = {}
    totals: dict[str, list[Counter[str]]] = {}
    for runtime in {report.get("runtime", DEFAULT_RUNTIME) for report in reports}:
        for name in _runtime(budgets, runtime).get("phases", {}):
            seen[runtime, name] = []
        if globs:
            totals[runtime] = []
    for report in reports:
        runtime = report.get("runtime", DEFAULT_RUNTIME)
        table = _runtime(budgets, runtime)
        total: Counter[str] = Counter()
        for name, phase in report["phases"].items():
            counts = _measured_counts(phase)
            total.update({k: v for k, v in counts.items() if run_level(k, globs)})
            if calibrates(phase, table):
                seen.setdefault((runtime, name), []).append(
                    Counter({
                        k: v for k, v in counts.items() if not run_level(k, globs)
                    })
                )
        if globs and _whole(report, budgets):
            for key in GATED_OUTSIDE:
                if not all(
                    key.removeprefix(OUTSIDE_PREFIX)
                    in phase["after"].get("outside", {})
                    for phase in report["phases"].values()
                ):
                    total.pop(key, None)
            totals[runtime].append(total)
    update = Update({}, {}, [])
    for (runtime, name), runs in seen.items():
        if len(runs) < MIN_UPDATE_RUNS:
            update.kept.append(f"{runtime}/{name} ({len(runs)} comparable runs)")
            continue
        phase = _runtime(budgets, runtime).get("phases", {}).get(name, {})
        update.phases.setdefault(runtime, {})[name] = _limits(
            runs, [*budgets.get("rules", {}), *phase.get("rules", {})]
        )
    for runtime, runs in totals.items():
        if len(runs) < MIN_UPDATE_RUNS:
            update.kept.append(f"{runtime}/{RUN} ({len(runs)} comparable runs)")
            continue
        update.run[runtime] = _limits(
            runs, list(budgets.get(RUN, {}).get("rules", {})), whole_run=True
        )
    return update


def _measured_counts(phase: dict[str, Any]) -> Counter[str]:
    """``phase_counts``, with a zero for a ``GATED_OUTSIDE`` count measured as such."""
    counts = phase_counts(phase)[0]
    for key in GATED_OUTSIDE:
        if key.removeprefix(OUTSIDE_PREFIX) in phase["after"].get("outside", {}):
            counts.setdefault(key, 0)
    return counts


def _whole(report: dict[str, Any], budgets: dict[str, Any]) -> bool:
    """Every budgeted phase is in the report, and every phase ``calibrates``."""
    table = _runtime(budgets, report.get("runtime", DEFAULT_RUNTIME))
    phases = report["phases"]
    return all(name in phases for name in table.get("phases", {})) and all(
        calibrates(phase, table) for phase in phases.values()
    )


def _limits(
    runs: list[Counter[str]], patterns: list[str], *, whole_run: bool = False
) -> dict[str, int]:
    keys = sorted(
        key
        for key in set().union(*runs)
        if _limited(key)
        and not any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns)
    )
    return {
        key: _limit(
            key,
            [run[key] for run in runs if key in run],
            len(runs),
            whole_run=whole_run,
        )
        for key in keys
    }


def dropped_gates(budgets: dict[str, Any], update: Update) -> list[str]:
    """``runtime/phase`` (or ``runtime/run``) names whose new limits lose a
    ``outside:bytes_written`` limit the budgets have: the runs could not measure
    it (macOS has no ``/proc``).
    """
    globs = run_globs(budgets)
    dropped = [
        f"{runtime}/{name}"
        for runtime, phases in update.phases.items()
        for name, new in phases.items()
        if any(
            key == WRITTEN_BYTES_KEY and not run_level(key, globs) and key not in new
            for key in _runtime(budgets, runtime)
            .get("phases", {})
            .get(name, {})
            .get("limits", {})
        )
    ]
    dropped.extend(
        f"{runtime}/{RUN}"
        for runtime, new in update.run.items()
        if any(
            key == WRITTEN_BYTES_KEY and key not in new
            for key in _runtime(budgets, runtime).get(RUN, {}).get("limits", {})
        )
    )
    return dropped


def calibrates(phase: dict[str, Any], table: dict[str, Any]) -> bool:
    """Whether ``phase`` is comparable: it settled, had no failed request and saw
    the work its runtime (``table``) ``expects``. Any other phase calibrates
    nothing, and makes its run calibrate no run limit.
    """
    return (
        not phase["after"].get("unsettled")
        and not phase.get("errors")
        and not _missed(phase, table)
    )


def _limited(key: str) -> bool:
    if key.startswith(ERROR_PREFIX):
        return False
    return key in GATED_OUTSIDE or not key.startswith(REPORT_ONLY_PREFIXES)


def _limit(key: str, measured: list[int], runs: int, *, whole_run: bool = False) -> int:
    """A count that was the same in every run keeps that number (+10 % from 10
    up, for scheduling under load); one that varied, and every size, gets
    headroom on its worst value. Written bytes get at least
    ``WRITTEN_BYTES_FLOOR``: a timer's writes (about 10 KB) can land in any phase.

    A steady run total gets at most ``RUN_STEADY_SLACK`` instead of 10 %: one
    more timer batch (its largest count is 4 config.toml reads) in a slower run.
    Requests do most of these counts too (92 config.toml reads a run), and 10 %
    of the total would hide a few more reads per request in a small phase.

    A sized run total gets ``RUN_BYTES_HEADROOM`` (+10 %) instead of 50 %: run
    totals agree within 0.4 % between runs, and 50 % of about 2 MB written would
    let every journal append grow by half unnoticed. Only the process-wide
    written bytes (``GATED_OUTSIDE``) get at least ``RUN_BYTES_SLACK`` (+64 KiB,
    a few timer batches' writes) on top: on a single file's total that much
    would hide a rewrite growing several times over.
    """
    worst = max(measured)
    sized = "bytes" in key or key.startswith((MEMORY_PREFIX, OUTSIDE_PREFIX))
    if not sized and len(measured) == runs and min(measured) == worst:
        slack = worst // STEADY_SLACK_DIVISOR
        return worst + (min(slack, RUN_STEADY_SLACK) if whole_run else slack)
    if sized and whole_run:
        limit = max(worst + 1, math.ceil(worst * RUN_BYTES_HEADROOM))
        if key == WRITTEN_BYTES_KEY:
            limit = max(limit, worst + RUN_BYTES_SLACK)
    else:
        factor = BYTES_HEADROOM if sized else VARIABLE_HEADROOM
        limit = max(worst + 1, math.ceil(worst * factor))
    return max(limit, WRITTEN_BYTES_FLOOR) if key == WRITTEN_BYTES_KEY else limit


def render(budgets: dict[str, Any], update: Update) -> str:
    """``budgets`` with the limits ``update`` has replaced, and no per-phase
    limit for a run-level counter.
    """
    globs = run_globs(budgets)
    lines = [HEADER.rstrip(), ""]
    if budgets.get("why"):
        lines.append("[why]")
        lines.extend(
            f"{_quote(pattern)} = {_quote(why)}"
            for pattern, why in budgets["why"].items()
        )
        lines.append("")
    lines.extend(_render_rules("rules", budgets.get("rules", {})))
    for group in budgets.get(RUN, {}).get("counters", []):
        lines.append(f"[[{RUN}.counters]]")
        lines.append(f"reason = {_quote(str(group.get('reason', '')))}")
        lines.append("globs = [")
        lines.extend(f"  {_quote(pattern)}," for pattern in group.get("globs", []))
        lines.extend(["]", ""])
    lines.extend(_render_rules(f"{RUN}.rules", budgets.get(RUN, {}).get("rules", {})))
    runtimes = budgets.get("runtimes", {})
    added = [*update.phases, *update.run]
    for runtime in [*runtimes, *dict.fromkeys(r for r in added if r not in runtimes)]:
        table = runtimes.get(runtime, {})
        prefix = f"runtimes.{_bare(runtime)}"
        for kind in ("gaps", "expects"):
            if table.get(kind):
                lines.append(f"[{prefix}.{kind}]")
                lines.extend(
                    f"{_quote(name)} = {_quote(why)}"
                    for name, why in table[kind].items()
                )
                lines.append("")
        run: dict[str, int] = (
            update.run[runtime]
            if runtime in update.run
            else table.get(RUN, {}).get("limits", {})
        )
        if run or runtime in update.run:
            lines.append(f"[{prefix}.{RUN}.limits]")
            lines.extend(f"{_quote(key)} = {value}" for key, value in run.items())
            lines.append("")
        phases = table.get("phases", {})
        current = {
            **{name: phase.get("limits", {}) for name, phase in phases.items()},
            **update.phases.get(runtime, {}),
        }
        for name in [*current, *(n for n in phases if n not in current)]:
            phase_prefix = f"{prefix}.phases.{_bare(name)}"
            lines.extend(
                _render_rules(
                    f"{phase_prefix}.rules", phases.get(name, {}).get("rules", {})
                )
            )
            lines.append(f"[{phase_prefix}.limits]")
            lines.extend(
                f"{_quote(key)} = {value}"
                for key, value in current.get(name, {}).items()
                if not run_level(key, globs)
            )
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _bare(key: str) -> str:
    return key if key.replace("-", "").replace("_", "").isalnum() else _quote(key)


def _render_rules(table: str, rules: dict[str, Any]) -> list[str]:
    if not rules:
        return []
    lines = [f"[{table}]"]
    for pattern, spec in rules.items():
        why = _quote(str(spec.get("why", "")))
        lines.append(f"{_quote(pattern)} = {{ max = {int(spec['max'])}, why = {why} }}")
    return [*lines, ""]


def _quote(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("file opens", ("open_read:", "open_write:", "open_dir:")),
    ("replaces", ("replace:",)),
    (_WRITTEN_MIB, ("outside:bytes_written",)),
    ("fsyncs", ("fsync:",)),
    ("spawns", ("spawn:", "fork")),
    (
        "on the loop",
        (
            "loop:open",
            "loop:replace",
            "loop:fsync",
            "loop:spawn",
            "loop:fork",
            "loop:remove",
            "loop:listdir",
        ),
    ),
    ("notifications", ("client:notifications:",)),
    ("syscalls", ("outside:syscr", "outside:syscw")),
    ("RSS MiB", ("outside:rss_kib",)),
    ("MiB/session", ("memory:traced_kib_per_session",)),
    ("local: full loads", ("local:store_read:full:",)),
    ("HTTP clients", ("probe:http_client_created",)),
    ("FDs", ("outside:open_fds",)),
    ("children", ("outside:live_children",)),
    ("CPU ms", ("outside:cpu_ms",)),
    ("refused", (UNSUPPORTED_PREFIX,)),
    ("errors", (ERROR_PREFIX,)),
)
_MIB_FROM_KIB = frozenset({"RSS MiB", "MiB/session"})
_DASH_WHEN_ZERO = frozenset({"FDs", "CPU ms"})
SIDE_BY_SIDE_TOLERANCE = 1.1


def summary(
    reports: list[dict[str, Any]],
    violations: list[Violation],
    run_counters: Sequence[str] = (),
) -> str:
    """Per phase, the runtime-agnostic totals of each report side by side, then
    (given ``run_counters``, the ``run.counters`` globs) the run totals of the
    run-level counters; 🔺 marks a total over the first report's by more than
    ``SIDE_BY_SIDE_TOLERANCE``.
    """
    names = [name for name, _ in FAMILIES]
    lines = [
        "| phase | runtime | " + " | ".join([*names, "loop stalls"]) + " |",
        "|---|---|" + "---|" * (len(names) + 1),
    ]
    partial = False
    for name in dict.fromkeys(n for r in reports for n in r["phases"]):
        baseline: list[int] | None = None
        for report in reports:
            phase = report["phases"].get(name)
            if phase is None:
                continue
            totals = _family_totals(phase_counts(phase)[0])
            runtime = report.get("runtime", DEFAULT_RUNTIME)
            if phase.get("unsupported") or phase.get("errors"):
                runtime += " (partial)"
                partial = True
            lines.append(_row(name, runtime, totals, baseline, _stalls(phase)))
            baseline = baseline or totals
    if run_counters:
        baseline = None
        for report in reports:
            run: Counter[str] = Counter()
            for phase in report["phases"].values():
                run.update({
                    k: v
                    for k, v in phase_counts(phase)[0].items()
                    if run_level(k, run_counters)
                })
            totals = _family_totals(run)
            runtime = report.get("runtime", DEFAULT_RUNTIME)
            if any(
                p.get("unsupported") or p.get("errors")
                for p in report["phases"].values()
            ):
                runtime += " (partial)"
                partial = True
            lines.append(_row(RUN, runtime, totals, baseline, "–"))
            baseline = baseline or totals
        lines.append(
            "\nrun: the whole run's totals of the counters checked per run (work on"
            " timers and in the background, which lands in whichever phase runs);"
            " the phase rows count them too."
        )
    if partial:
        lines.append(
            "\n(partial): the runtime refused or failed some of the phase's requests,"
            " so it did less work than the others."
        )
    if violations:
        lines += ["", "```", *(v.describe() for v in violations), "```"]
    return "\n".join(lines)


def _family_totals(counts: Counter[str]) -> list[int]:
    return [
        sum(v for k, v in counts.items() if k.startswith(prefixes))
        for _, prefixes in FAMILIES
    ]


def _row(
    name: str, runtime: str, totals: list[int], baseline: list[int] | None, stalls: str
) -> str:
    cells = [
        _cell(label, total, None if baseline is None else baseline[index])
        for index, ((label, _), total) in enumerate(zip(FAMILIES, totals, strict=True))
    ]
    return f"| {name} | {runtime} | " + " | ".join([*cells, stalls]) + " |"


def _stalls(phase: dict[str, Any]) -> str:
    """Loop stalls that ended in the phase, and the longest."""
    before = len((phase.get("before") or {}).get("stalls", []))
    stalls = phase["after"]["stalls"][before:]
    if not stalls:
        return "0"
    return f"{len(stalls)} (max {max(stall['seconds'] for stall in stalls):.2f} s)"


def _cell(label: str, total: int, baseline: int | None) -> str:
    if label == _WRITTEN_MIB:
        text = f"{total / 1024 / 1024:.1f}" if total else "–"
    elif label in _MIB_FROM_KIB:
        text = f"{total / 1024:.1f}" if total else "–"
    elif label in _DASH_WHEN_ZERO and not total:
        text = "–"
    else:
        text = str(total)
    if (
        baseline is not None
        and total > baseline * SIDE_BY_SIDE_TOLERANCE
        and total - baseline > 1
    ):
        text += " 🔺"
    return text
