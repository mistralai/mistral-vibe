"""Compare workload reports with the checked-in budgets.

``budgets.toml`` holds, per runtime and phase, ``limits`` (one counter each,
written by ``--update``) and ``rules`` (hand-written globs that bound the sum of
the counters they match), plus top-level ``rules`` for every phase, ``why``
texts, and per runtime the ``gaps`` it is known to refuse and the work it
``expects`` each phase to wait for (see ``Expected`` in the workload). Every counter a
phase produced must be bounded by a limit or a rule: a counter nothing bounds
fails as unbudgeted, so new work shows up as an explicit budget diff. A failed
request, a refusal that is not a known gap, expected work a phase gave up
waiting for, a phase that never settled and a budgeted phase the report lacks
always fail.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import fnmatch
import math
from pathlib import Path
import tomllib
from typing import Any

MIN_UPDATE_RUNS = 3
VARIABLE_HEADROOM = 1.25
STEADY_SLACK_DIVISOR = 10
BYTES_HEADROOM = 1.5
MEMORY_PREFIX = "memory:"
OUTSIDE_PREFIX = "outside:"
ERROR_PREFIX = "error:"
UNSUPPORTED_PREFIX = "unsupported:"
EXPECTED_PREFIX = "expected:"
DEFAULT_RUNTIME = "local"
ABSOLUTE_OUTSIDE = frozenset({"rss_kib"})
GATED_OUTSIDE = frozenset({"outside:bytes_written"})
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
# [runtimes.<runtime>.phases.<phase>.limits] is written by `--update` from runs on
# main: a counter that was the same in every run gets that number (+10 % from 10 up,
# for scheduling under load), one that varied gets headroom. [rules] and [runtimes.<runtime>.phases.<phase>.rules] are
# hand-written: a glob bounds the sum of the counters it matches that have no limit
# of their own (work that runs on timers). [why] explains, by glob, what a counter
# that goes over its budget costs. [runtimes.<runtime>.gaps] lists the requests a
# runtime is known to refuse, [runtimes.<runtime>.expects] the work it must show
# before a phase ends. Raising a number here is the reviewable part of a PR
# that adds work.
"""


@dataclass(frozen=True)
class Rule:
    pattern: str
    maximum: int
    why: str


@dataclass(frozen=True)
class Violation:
    phase: str
    counter: str
    budget: int | None
    actual: int
    why: str
    callers: dict[str, int] = field(default_factory=dict)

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
    return tomllib.loads(path.read_text())


def _rules(table: dict[str, Any]) -> list[Rule]:
    return [
        Rule(pattern, int(spec["max"]), str(spec.get("why", "")))
        for pattern, spec in table.items()
    ]


def _runtime(budgets: dict[str, Any], runtime: str) -> dict[str, Any]:
    return budgets.get("runtimes", {}).get(runtime, {})


def check(report: dict[str, Any], budgets: dict[str, Any]) -> list[Violation]:
    runtime = report.get("runtime", DEFAULT_RUNTIME)
    table = _runtime(budgets, runtime)
    phases = table.get("phases", {})
    stopped = report.get("stopped")
    violations = [
        Violation(
            f"{runtime}/{name}", "phase missing from the report", None, 0, stopped or ""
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
        violations.extend(
            _check_phase(
                label,
                phase,
                {key: int(value) for key, value in budget.get("limits", {}).items()},
                [*_rules(budgets.get("rules", {})), *_rules(budget.get("rules", {}))],
                budgets.get("why", {}),
                table.get("gaps", {}),
            )
        )
    return violations


def _check_phase(
    label: str,
    phase: dict[str, Any],
    limits: dict[str, int],
    rules: list[Rule],
    reasons: dict[str, str],
    gaps: dict[str, str],
) -> list[Violation]:
    counts, callers = phase_counts(phase)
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
                Violation(label, rule.pattern, rule.maximum, total, why, _top(merged))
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


def updated_limits(
    reports: list[dict[str, Any]], budgets: dict[str, Any]
) -> tuple[dict[str, dict[str, dict[str, int]]], list[str]]:
    """Per runtime and phase, a limit for every counter no rule bounds (see
    ``_limit``), and the ``runtime/phase`` names left as they were because
    fewer than ``MIN_UPDATE_RUNS`` runs of them are ``comparable``.
    """
    seen: dict[tuple[str, str], list[Counter[str]]] = {}
    for runtime in {report.get("runtime", DEFAULT_RUNTIME) for report in reports}:
        for name in _runtime(budgets, runtime).get("phases", {}):
            seen[runtime, name] = []
    for report in reports:
        runtime = report.get("runtime", DEFAULT_RUNTIME)
        table = _runtime(budgets, runtime)
        for name, phase in report["phases"].items():
            runs = seen.setdefault((runtime, name), [])
            if comparable(phase) and not _missed(phase, table):
                runs.append(phase_counts(phase)[0])
    limits: dict[str, dict[str, dict[str, int]]] = {}
    kept: list[str] = []
    for (runtime, name), runs in seen.items():
        if len(runs) < MIN_UPDATE_RUNS:
            kept.append(f"{runtime}/{name} ({len(runs)} comparable runs)")
            continue
        phase = _runtime(budgets, runtime).get("phases", {}).get(name, {})
        patterns = [*budgets.get("rules", {}), *phase.get("rules", {})]
        keys = sorted(
            key
            for key in set().union(*runs)
            if _limited(key)
            and not any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns)
        )
        limits.setdefault(runtime, {})[name] = {
            key: _limit(key, [run[key] for run in runs if key in run], len(runs))
            for key in keys
        }
    return limits, kept


def comparable(phase: dict[str, Any]) -> bool:
    """A phase that never settled or lost work to a failed request calibrates nothing."""
    return not phase["after"].get("unsettled") and not phase.get("errors")


def _limited(key: str) -> bool:
    if key.startswith(ERROR_PREFIX):
        return False
    return key in GATED_OUTSIDE or not key.startswith(REPORT_ONLY_PREFIXES)


def _limit(key: str, measured: list[int], runs: int) -> int:
    """A count that was the same in every run keeps that number (+10 % from 10
    up, for scheduling under load); one that varied, and every size, gets
    headroom on its worst value.
    """
    worst = max(measured)
    sized = "bytes" in key or key.startswith((MEMORY_PREFIX, OUTSIDE_PREFIX))
    if not sized and len(measured) == runs and min(measured) == worst:
        return worst + worst // STEADY_SLACK_DIVISOR
    factor = BYTES_HEADROOM if sized else VARIABLE_HEADROOM
    return max(worst + 1, math.ceil(worst * factor))


def render(
    budgets: dict[str, Any], limits: dict[str, dict[str, dict[str, int]]]
) -> str:
    """``budgets`` with the limits of the phases in ``limits`` replaced."""
    lines = [HEADER.rstrip(), ""]
    if budgets.get("why"):
        lines.append("[why]")
        lines.extend(
            f"{_quote(pattern)} = {_quote(why)}"
            for pattern, why in budgets["why"].items()
        )
        lines.append("")
    lines.extend(_render_rules("rules", budgets.get("rules", {})))
    runtimes = budgets.get("runtimes", {})
    for runtime in [*runtimes, *(r for r in limits if r not in runtimes)]:
        table = runtimes.get(runtime, {})
        for kind in ("gaps", "expects"):
            if table.get(kind):
                lines.append(f"[runtimes.{_bare(runtime)}.{kind}]")
                lines.extend(
                    f"{_quote(name)} = {_quote(why)}"
                    for name, why in table[kind].items()
                )
                lines.append("")
        phases = table.get("phases", {})
        current = {
            **{name: phase.get("limits", {}) for name, phase in phases.items()},
            **limits.get(runtime, {}),
        }
        for name in [*current, *(n for n in phases if n not in current)]:
            prefix = f"runtimes.{_bare(runtime)}.phases.{_bare(name)}"
            lines.extend(
                _render_rules(f"{prefix}.rules", phases.get(name, {}).get("rules", {}))
            )
            lines.append(f"[{prefix}.limits]")
            lines.extend(
                f"{_quote(key)} = {value}"
                for key, value in current.get(name, {}).items()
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
    ("refused", (UNSUPPORTED_PREFIX,)),
    ("errors", (ERROR_PREFIX,)),
)
_MIB_FROM_KIB = frozenset({"RSS MiB", "MiB/session"})
SIDE_BY_SIDE_TOLERANCE = 1.1


def summary(reports: list[dict[str, Any]], violations: list[Violation]) -> str:
    """Per phase, the runtime-agnostic totals of each report side by side; 🔺
    marks a total over the first report's by more than ``SIDE_BY_SIDE_TOLERANCE``.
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
            counts, _ = phase_counts(phase)
            totals = [
                sum(v for k, v in counts.items() if k.startswith(prefixes))
                for _, prefixes in FAMILIES
            ]
            cells = [
                _cell(label, total, None if baseline is None else baseline[index])
                for index, ((label, _), total) in enumerate(
                    zip(FAMILIES, totals, strict=True)
                )
            ]
            baseline = baseline or totals
            stalls = _stalls(phase)
            runtime = report.get("runtime", DEFAULT_RUNTIME)
            if phase.get("unsupported") or phase.get("errors"):
                runtime += " (partial)"
                partial = True
            lines.append(
                f"| {name} | {runtime} | " + " | ".join([*cells, stalls]) + " |"
            )
    if partial:
        lines.append(
            "\n(partial): the runtime refused or failed some of the phase's requests,"
            " so it did less work than the others."
        )
    if violations:
        lines += ["", "```", *(v.describe() for v in violations), "```"]
    return "\n".join(lines)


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
    else:
        text = str(total)
    if (
        baseline is not None
        and total > baseline * SIDE_BY_SIDE_TOLERANCE
        and total - baseline > 1
    ):
        text += " 🔺"
    return text
