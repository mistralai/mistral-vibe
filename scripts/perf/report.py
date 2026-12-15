"""Before/after tables with noise bands.

Each side of a comparison is a set of runs of one variant (same scenario, seed and store). A cell
shows the median and, with several runs, the range ``[min–max]``. The change is called real only
when it exceeds the noise: 10 % and the larger of the two sides' relative spreads. With one run per
side only the 10 % floor applies, so treat single-run verdicts as hints.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import statistics
from typing import Any

METRICS: list[tuple[str, str, str]] = [
    ("cpu_per_active_min", "CPU s / active session·min", ""),
    ("server_cpu_pct", "server CPU % of a core", ""),
    ("lag_p95_ms", "loop lag p95", "ms"),
    ("lag_max_ms", "loop lag max", "ms"),
    ("send_model_p50_ms", "send → model p50", "ms"),
    ("send_model_p95_ms", "send → model p95", "ms"),
    ("tool_turnaround_p50_ms", "tool turnaround p50", "ms"),
    ("tool_turnaround_p95_ms", "tool turnaround p95", "ms"),
    ("turn_wall_p50_s", "turn wall p50", "s"),
    ("session_list_p95_ms", "session/list p95", "ms"),
    ("first_send_after_restart_p50_ms", "1st send after restart p50", "ms"),
    ("first_send_after_restart_p95_ms", "1st send after restart p95", "ms"),
    ("big_view_ms", "big session view", "ms"),
    ("big_attach_ms", "big session attach", "ms"),
    ("big_click_model_ms", "big session click → model (attach incl.)", "ms"),
    ("footprint_per_held_mb", "memory per held session", "MB"),
    ("rss_sum_startup_mb", "RSS, all processes, 1st sample of each", "MB"),
    ("rss_sum_busy_p50_mb", "RSS, all processes, busy p50", "MB"),
    ("rss_sum_peak_mb", "RSS, all processes, peak", "MB"),
    ("footprint_sum_startup_mb", "footprint, all processes, 1st sample of each", "MB"),
    ("footprint_sum_busy_p50_mb", "footprint, all processes, busy p50", "MB"),
    ("footprint_sum_peak_mb", "footprint, all processes, peak", "MB"),
    ("kids_n_peak", "peak child processes", ""),
    ("disk_mb_min", "disk written", "MB/min"),
    ("fsyncs_min", "fsyncs", "/min"),
    ("quiet_cpu_pct", "quiet-phase CPU", "%"),
]
CONTEXT = [
    ("load", "machine load"),
    ("active_mean", "active sessions"),
    ("loops_due", "store loops made due"),
    ("big_store_mb", "big session size (MB)"),
]
# Smallest change called real, per metric. On a shared machine the same build measured twice differs
# by about 25 % on latency percentiles (machine load drives it), and by a few % on CPU per session.
LATENCY_FLOOR = 0.30
FLOOR = 0.10


def floor_of(key: str) -> float:
    return LATENCY_FLOOR if key.endswith("_ms") or key.endswith("_s") else FLOOR


def values(runs: Sequence[Mapping[str, Any]], key: str) -> list[float]:
    return [float(r[key]) for r in runs if r.get(key) is not None]


def summarize(vals: Sequence[float]) -> tuple[float, float, float] | None:
    if not vals:
        return None
    return statistics.median(vals), min(vals), max(vals)


def spread(summary: tuple[float, float, float] | None) -> float:
    if summary is None or summary[0] == 0:
        return 0.0
    med, lo, hi = summary
    return (hi - lo) / 2 / abs(med)


def fmt(value: float, unit: str) -> str:
    if abs(value) >= 100:  # noqa: PLR2004 - digits shown by magnitude
        text = f"{value:.0f}"
    elif abs(value) >= 10:  # noqa: PLR2004
        text = f"{value:.1f}".rstrip("0").rstrip(".")
    else:
        text = f"{value:.2f}".rstrip("0").rstrip(".")
    if not unit:
        return text
    return f"{text}{unit}" if unit in {"/min", "%"} else f"{text} {unit}"


def cell(summary: tuple[float, float, float] | None, unit: str, n: int) -> str:
    if summary is None:
        return "–"
    med, lo, hi = summary
    if n > 1 and hi != lo:
        return f"{fmt(med, unit)} [{fmt(lo, '')}–{fmt(hi, '')}]"
    return fmt(med, unit)


def verdict(
    a: tuple[float, float, float] | None,
    b: tuple[float, float, float] | None,
    floor: float = FLOOR,
) -> tuple[str, str]:
    if a is None or b is None or a[0] == 0:
        return "", ""
    change = (b[0] - a[0]) / abs(a[0])
    noise = max(floor, spread(a), spread(b))
    mark = "≈" if abs(change) <= noise else ("✅" if change < 0 else "🔺")
    return f"{change:+.0%}", mark


def compare_table(
    name_a: str,
    runs_a: Sequence[Mapping[str, Any]],
    name_b: str,
    runs_b: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        f"| metric | {name_a} (n={len(runs_a)}) | {name_b} (n={len(runs_b)}) | change | |",
        "|---|---|---|---|---|",
    ]
    for key, label in CONTEXT:
        a, b = summarize(values(runs_a, key)), summarize(values(runs_b, key))
        lines.append(
            f"| {label} | {cell(a, '', len(runs_a))} | {cell(b, '', len(runs_b))} | | |"
        )
    for key, label, unit in METRICS:
        a, b = summarize(values(runs_a, key)), summarize(values(runs_b, key))
        if a is None and b is None:
            continue
        change, mark = verdict(a, b, floor_of(key))
        lines.append(
            f"| {label} | {cell(a, unit, len(runs_a))} | {cell(b, unit, len(runs_b))} | {change} | {mark} |"
        )
    lines.append("")
    lines.append(
        "✅ better, 🔺 worse, ≈ within noise: a latency must move by 30 % and a resource or CPU "
        "figure by 10 %, or by more than the runs' own spread. Lower is better for every metric."
    )
    return "\n".join(lines)
