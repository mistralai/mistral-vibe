"""The fixed metric set of one scenario run, from its run directory.

Windows: ``busy`` is phase A from 90 s after the catalogue started to 5 s before the quit (the
sessions are all running by then); ``restart`` is phase B; ``quiet`` is phase Q from 30 s in.

| key | meaning |
| --- | --- |
| ``cpu_per_active_min`` | app-server CPU seconds per active session per minute (busy; every phase-A process; tool processes excluded) |
| ``lag_p95_ms`` / ``lag_max_ms`` | event-loop lag (busy, worst process): p95 of the per-second p99, and the max |
| ``send_model_p50_ms`` / ``_p95_ms`` | a user send to the fake model receiving that turn's first request (busy) |
| ``tool_turnaround_p50_ms`` / ``_p95_ms`` | a tool call's answer finished streaming to the next model request of that turn, tool run time included (busy) |
| ``turn_wall_p50_s`` | a scripted turn from send to completion (busy) |
| ``session_list_p95_ms`` | the user probe's ``session/list`` (busy) |
| ``first_send_after_restart_p50_ms`` / ``_p95_ms`` | after the restart, each scripted session's reattach plus its first send to the model request |
| ``big_view_ms`` / ``big_attach_ms`` / ``big_click_model_ms`` | the big session after the restart: its view (``session/read``), its attach (``session/resume``), and the click on send to the model request, the attach included (a client attaches a session on its first send) |
| ``footprint_per_held_mb`` | the restarted process's memory (physical footprint where known, else RSS) at the end, per session it holds |
| ``rss_sum_startup_mb`` / ``_busy_p50_mb`` / ``_peak_mb`` | the phase-A processes' RSS (``ps``, each server process without its child processes) summed: each process's first sample from the catalogue's ready on, however late the process spawned; the median over the busy window; the max from the catalogue's ready to the quit |
| ``footprint_sum_startup_mb`` / ``_busy_p50_mb`` / ``_peak_mb`` | the same for the probe's ``footprint_mb`` (physical footprint on macOS, anonymous RSS plus swap on Linux); none without the probe, or when the processes with footprint samples are not the ones with RSS samples |
| ``disk_mb_min`` / ``fsyncs_min`` | bytes the app server wrote to disk and its fsync calls per minute (busy) |
| ``quiet_cpu_pct`` | the restarted process's CPU in the quiet phase, in % of a core |
| ``load`` / ``active_mean`` | machine load and mean active sessions in the busy window, to judge comparability |
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable
import json
from pathlib import Path
import statistics
from typing import Any

from scripts.perf import workload

BUSY_SKIP_S = 90.0
# Shorter windows hold too few process samples and turns to give a number worth comparing.
MIN_BUSY_WINDOW_S = 30.0
# The last seconds before the quit, excluded: turns cut by the quit would skew them.
BUSY_TAIL_S = 5.0
QUIET_SKIP_S = 30.0


def load(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for file in sorted(path.parent.glob(path.name)):
        with file.open() as handle:
            for line in handle:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def pct(values: Iterable[float | None], p: float) -> float | None:
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    return v[min(len(v) - 1, round(p * (len(v) - 1)))]


def cputime_s(text: str) -> float:
    days, _, clock = text.rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + (float(days) * 86400 if days else 0.0)


def _first(meta: list[dict[str, Any]], event: str, **match: Any) -> float | None:
    return next(
        (
            r["t"]
            for r in meta
            if r.get("event") == event and all(r.get(k) == v for k, v in match.items())
        ),
        None,
    )


def _cpu_s(ps: list[dict[str, Any]], lo: float, hi: float) -> float:
    """CPU seconds of each process over [lo, hi], from its ``ps`` cputime samples."""
    total = 0.0
    by_pid: dict[int, list[dict[str, Any]]] = {}
    for r in ps:
        if lo <= r["t"] <= hi and cputime_s(r["cputime"]) > 0:
            by_pid.setdefault(r["pid"], []).append(r)
    for rows in by_pid.values():
        if len(rows) > 1:
            total += cputime_s(rows[-1]["cputime"]) - cputime_s(rows[0]["cputime"])
    return total


def _active_mean(turns: list[dict[str, Any]], lo: float, hi: float) -> float:
    intervals = [(r["t"] - r["wall_ms"] / 1000, r["t"]) for r in turns]
    steps = max(1, int(hi - lo))
    covered = 0
    for i in range(steps):
        t = lo + i
        covered += sum(1 for a, b in intervals if a <= t <= b)
    return covered / steps


def _summed(
    samples: list[tuple[float, int, float]], times: Iterable[float]
) -> list[float]:
    """The processes' ``(t, pid, value)`` samples summed at each of ``times``.

    The processes are sampled one after the other (``ps`` every 2 s, the probe every second on
    each process's own clock), so a process counts with its latest sample, from its first sample to
    its last: a process not started yet or gone counts for nothing.
    """
    by_pid: dict[int, tuple[list[float], list[float]]] = {}
    for t, pid, value in sorted(samples):
        ts, vs = by_pid.setdefault(pid, ([], []))
        ts.append(t)
        vs.append(value)
    out = []
    for t in times:
        live = [
            vs[bisect.bisect_right(ts, t) - 1]
            for ts, vs in by_pid.values()
            if ts[0] <= t <= ts[-1]
        ]
        if live:
            out.append(sum(live))
    return out


def _pids(
    samples: list[tuple[float, int, float]], start: float, end: float
) -> set[int]:
    return {pid for t, pid, _value in samples if start <= t <= end}


def _memory_sums(
    samples: list[tuple[float, int, float]],
    start: float,
    lo: float,
    hi: float,
    end: float,
) -> tuple[float | None, float | None, float | None]:
    """Summed memory: each process's first sample from ``start`` on, the busy-window median on a
    1 s grid (so it weighs time, not samples), and the max at every sample time up to ``end``.
    """
    run = [s for s in samples if start <= s[0] <= end]
    if not run:
        return None, None, None
    first: dict[int, float] = {}
    for _t, pid, value in sorted(run):
        first.setdefault(pid, value)
    busy = _summed(run, (lo + i for i in range(int(hi - lo) + 1)))
    peak = _summed(run, sorted({t for t, _pid, _value in run}))
    return sum(first.values()), pct(busy, 0.5), max(peak)


def _probe_metrics(run: Path, tags: Iterable[str]) -> list[dict[str, Any]]:
    out = []
    for tag in tags:
        for r in load(run / f"probe-{tag}" / "metrics-*.jsonl"):
            r["_tag"] = tag
            out.append(r)
    return out


def compute(run: Path, busy_skip_s: float = BUSY_SKIP_S) -> dict[str, Any]:  # noqa: PLR0912, PLR0914, PLR0915
    meta = load(run / "meta.jsonl")
    t_a = _first(meta, "catalogue_ready", tag="A")
    t_quit = _first(meta, "quit")
    if t_a is None or t_quit is None:
        raise ValueError(f"{run}: no busy phase recorded")
    t_b = _first(meta, "catalogue_ready", tag="B")
    t_q = _first(meta, "quiet")
    t_end = _first(meta, "end") or t_quit
    lo, hi = t_a + busy_skip_s, t_quit - BUSY_TAIL_S
    if hi - lo < MIN_BUSY_WINDOW_S:
        raise ValueError(
            f"{run}: the busy phase ({t_quit - t_a:.0f} s) leaves under {MIN_BUSY_WINDOW_S:.0f} s "
            f"after its warm-up ({busy_skip_s:.0f} s); lower --busy-skip or raise --busy"
        )
    minutes = (hi - lo) / 60
    m: dict[str, Any] = {}

    actors = load(run / "actors.jsonl")
    turns_a = [r for r in actors if r.get("event") == "turn" and r.get("phase") == "A"]
    busy_turns = [
        r for r in turns_a if lo <= r["t"] - r["wall_ms"] / 1000 and r["t"] <= hi
    ]
    m["active_mean"] = round(_active_mean(turns_a, lo, hi), 1)
    ps = load(run / "ps.jsonl")
    ps_a = [r for r in ps if r.get("phase") == "A"]
    loads = [r["load"] for r in ps_a if lo <= r["t"] <= hi]
    m["load"] = round(statistics.mean(loads), 1) if loads else None
    cpu = _cpu_s(ps_a, lo, hi)
    m["cpu_per_active_min"] = (
        round(cpu / m["active_mean"] / minutes, 2) if m["active_mean"] > 0 else None
    )
    m["server_cpu_pct"] = round(100 * cpu / (hi - lo))
    kids = [
        int(r["kids_n"])
        for r in ps_a
        if lo <= r["t"] <= hi and r.get("kids_n") is not None
    ]
    m["kids_n_peak"] = max(kids) if kids else None

    tags_a = sorted({
        str(r["tag"])
        for r in meta
        if r.get("event") == "server_spawned"
        and r.get("phase") in {"A", "setup"}
        and str(r["tag"]).startswith("A")
    })
    probe_a = _probe_metrics(run, tags_a)
    probe = [r for r in probe_a if lo <= r["t"] <= hi]
    worst_p95, worst_max = None, None
    for tag in tags_a:
        lags = [
            ((r.get("loop") or {}).get("lag_p99_ms")) for r in probe if r["_tag"] == tag
        ]
        p95 = pct(lags, 0.95)
        mx = max((x for x in lags if x is not None), default=None)
        if p95 is not None and (worst_p95 is None or p95 > worst_p95):
            worst_p95 = p95
        maxes = [
            ((r.get("loop") or {}).get("lag_max_ms")) for r in probe if r["_tag"] == tag
        ]
        mx = max((x for x in maxes if x is not None), default=mx)
        if mx is not None and (worst_max is None or mx > worst_max):
            worst_max = mx
    m["lag_p95_ms"] = None if worst_p95 is None else round(worst_p95)
    m["lag_max_ms"] = None if worst_max is None else round(worst_max)
    rss = [(r["t"], r["pid"], r["rss_mb"]) for r in ps_a if r.get("rss_mb")]
    footprint = [
        (r["t"], r["pid"], r["process"]["footprint_mb"])
        for r in probe_a
        if (r.get("process") or {}).get("footprint_mb")
    ]
    # A process without footprint samples (no probe directory, every probe record failed) would
    # drop out of the footprint sums and make them look smaller than the RSS sums.
    if _pids(footprint, t_a, t_quit) != _pids(rss, t_a, t_quit):
        footprint = []
    for name, samples in (("rss", rss), ("footprint", footprint)):
        sums = _memory_sums(samples, t_a, lo, hi, t_quit)
        for point, value in zip(("startup", "busy_p50", "peak"), sums, strict=True):
            m[f"{name}_sum_{point}_mb"] = _r(value)

    model = load(run / "model.jsonl")
    first_request: dict[str, float] = {}
    done: dict[tuple[str, int], float] = {}
    for r in model:
        marker = r.get("marker")
        if not marker:
            continue
        if r.get("kind") == "request" and r.get("round") == 0:
            first_request.setdefault(marker, r["t"])
        if r.get("kind") == "done" and r.get("finish") == "tool_calls":
            done[marker, r["round"]] = r["t"]
    send_model = []
    for r in busy_turns:
        key = workload.marker(r["role"], r["session"][:8], r["turn"])
        if key in first_request:
            send_model.append(
                (first_request[key] - (r["t"] - r["wall_ms"] / 1000)) * 1000
            )
    m["send_model_p50_ms"] = _r(pct(send_model, 0.5))
    m["send_model_p95_ms"] = _r(pct(send_model, 0.95))
    turnaround = []
    for r in model:
        if (
            r.get("kind") == "request"
            and r.get("marker")
            and r.get("round", 0) > 0
            and lo <= r["t"] <= hi
        ):
            t0 = done.get((r["marker"], r["round"] - 1))
            if t0 is not None:
                turnaround.append((r["t"] - t0) * 1000)
    m["tool_turnaround_p50_ms"] = _r(pct(turnaround, 0.5))
    m["tool_turnaround_p95_ms"] = _r(pct(turnaround, 0.95))
    m["turn_wall_p50_s"] = _r(pct((r["wall_ms"] / 1000 for r in busy_turns), 0.5), 1)

    user = load(run / "user.jsonl")
    m["session_list_p95_ms"] = _r(
        pct(
            (
                r["ms"]
                for r in user
                if r.get("probe") == "session/list"
                and r.get("phase") == "A"
                and lo <= r["t"] <= hi
            ),
            0.95,
        )
    )

    if t_b is not None:
        opened = {
            r["session"]: r
            for r in actors
            if r.get("event") == "opened"
            and r.get("phase") == "B"
            and r.get("session")
            and r.get("role") != "hold"
        }
        first_sends = []
        for r in actors:
            if (
                r.get("event") == "sent"
                and r.get("phase") in {"B", "Q"}
                and r["session"] in opened
            ):
                op = opened.pop(r["session"])
                key = workload.marker(r["role"], r["session"][:8], r["turn"])
                later = [
                    x["t"]
                    for x in model
                    if x.get("kind") == "request"
                    and x.get("marker") == key
                    and x["t"] >= r["t_send"]
                ]
                if later:
                    first_sends.append(op["ms"] + (min(later) - r["t_send"]) * 1000)
        m["first_send_after_restart_p50_ms"] = _r(pct(first_sends, 0.5))
        m["first_send_after_restart_p95_ms"] = _r(pct(first_sends, 0.95))
        big = next(
            (r for r in load(run / "big.jsonl") if r.get("event") == "first_send"), None
        )
        if big:
            m["big_view_ms"], m["big_attach_ms"] = big["view_ms"], big["attach_ms"]
            reqs = [
                x["t"]
                for x in model
                if x.get("kind") == "request"
                and str(x.get("marker", "")).endswith(big["marker"])
                and x["t"] >= big["t_click"]
            ]
            if reqs:
                m["big_click_model_ms"] = round((min(reqs) - big["t_click"]) * 1000)
        ps_b = [r for r in ps if r.get("server") == "B"]
        if ps_b:
            last = ps_b[-1]
            held = max(1, _held_b(actors) + (1 if load(run / "big.jsonl") else 0))
            footprint = [
                (r.get("process") or {}).get("footprint_mb")
                for r in _probe_metrics(run, ["B"])
            ]
            footprint = [x for x in footprint if x]
            mem = footprint[-1] if footprint else last["rss_mb"]
            m["footprint_per_held_mb"] = round(mem / held)
        if t_q is not None:
            quiet = [r for r in ps_b if t_q + QUIET_SKIP_S <= r["t"] <= t_end]
            if len(quiet) > 1:
                m["quiet_cpu_pct"] = round(
                    100
                    * _cpu_s(quiet, quiet[0]["t"], quiet[-1]["t"])
                    / (quiet[-1]["t"] - quiet[0]["t"])
                )

    disk = [
        r for r in probe if (r.get("process") or {}).get("disk_write_bytes") is not None
    ]
    if disk:
        by_tag: dict[str, list[dict[str, Any]]] = {}
        for r in disk:
            by_tag.setdefault(r["_tag"], []).append(r)
        written = sum(
            rows[-1]["process"]["disk_write_bytes"]
            - rows[0]["process"]["disk_write_bytes"]
            for rows in by_tag.values()
            if len(rows) > 1
        )
        m["disk_mb_min"] = round(written / 1e6 / minutes, 1)
    fsyncs = sum(
        kind.get("fsyncs", 0)
        for r in probe
        for kind in ((r.get("io") or {}).get("by_kind") or {}).values()
    )
    if probe:
        m["fsyncs_min"] = round(fsyncs / minutes)
    return m


def _held_b(actors: list[dict[str, Any]]) -> int:
    return len({
        r["session"]
        for r in actors
        if r.get("event") == "opened" and r.get("phase") == "B" and r.get("session")
    })


def _r(value: float | None, digits: int = 0) -> float | None:
    if value is None:
        return None
    return round(value, digits) if digits else round(value)
