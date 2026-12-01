"""Per-thread CPU by thread name, and process CPU, memory and disk I/O."""

# ruff: noqa: TID252 - the site shim loads this package under a private name

from __future__ import annotations

import re
import threading
from typing import Any

from ._loop import Shared
from ._osinfo import process_stats, thread_cpu

_DIGITS = re.compile(r"\d+")
_MIN_REPORTED_S = 0.0005


class ThreadWatch:
    """CPU of every OS thread, summed by name: the Python thread name with digits replaced by
    ``N`` (``asyncio_N``), the OS name for native threads, ``LOOP`` for the watched loop's thread.
    """

    def __init__(self, shared: Shared) -> None:
        self.shared = shared
        self._lock = threading.Lock()
        self._prev: dict[int, tuple[str, float]] = {}
        self._totals: dict[str, float] = {}
        self.supported = thread_cpu() is not None

    def install(self) -> None:
        self._prev = thread_cpu() or {}

    def uninstall(self) -> None:
        pass

    def _deltas(self, snap: dict[int, tuple[str, float]]) -> dict[str, float]:
        names = {t.native_id: t.name for t in threading.enumerate()}
        loop_native = self.shared.loop_native_id
        out: dict[str, float] = {}
        for nid, (os_name, cpu) in snap.items():
            prev = self._prev.get(nid)
            d = cpu - prev[1] if prev is not None else cpu
            if d <= 0:
                continue
            if nid == loop_native:
                name = "LOOP"
            else:
                name = _DIGITS.sub("N", names.get(nid) or os_name or "(native)")
            out[name] = out.get(name, 0.0) + d
        return out

    def interval(self) -> dict[str, float] | None:
        snap = thread_cpu()
        if snap is None:
            return None
        with self._lock:
            deltas = self._deltas(snap)
            self._prev = snap
            for name, d in deltas.items():
                self._totals[name] = self._totals.get(name, 0.0) + d
        return {
            name: round(d * 1000, 1)
            for name, d in sorted(deltas.items(), key=lambda kv: -kv[1])
            if d >= _MIN_REPORTED_S
        }

    def totals(self) -> dict[str, float] | None:
        snap = thread_cpu()
        if snap is None:
            return None
        with self._lock:
            out = dict(self._totals)
            for name, d in self._deltas(snap).items():
                out[name] = out.get(name, 0.0) + d
        return {
            name: round(v * 1000, 1)
            for name, v in sorted(out.items(), key=lambda kv: -kv[1])
        }


class ProcessWatch:
    def __init__(self) -> None:
        self._start_cpu = 0.0
        self._prev_cpu = 0.0

    def install(self) -> None:
        self._start_cpu = self._prev_cpu = float(process_stats()["cpu_s"] or 0.0)

    def uninstall(self) -> None:
        pass

    def interval(self) -> dict[str, Any]:
        stats = process_stats()
        cpu = float(stats["cpu_s"] or 0.0)
        out: dict[str, Any] = {
            **stats,
            "cpu_interval_s": round(cpu - self._prev_cpu, 3),
            "py_threads": threading.active_count(),
        }
        self._prev_cpu = cpu
        return out

    def totals(self) -> dict[str, Any]:
        stats = process_stats()
        return {
            **stats,
            "cpu_since_start_s": round(
                float(stats["cpu_s"] or 0.0) - self._start_cpu, 3
            ),
            "py_threads": threading.active_count(),
        }
