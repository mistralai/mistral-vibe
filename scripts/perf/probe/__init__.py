"""In-process probe: CPU, event-loop health, GIL contention, GC, I/O and memory of one process.

It runs inside the measured process (the app server). As a library::

    from scripts.perf import probe

    p = probe.start(Path("out"), interval=1.0, features=probe.DEFAULT)
    ...
    totals = p.snapshot()  # cumulative counters so far
    p.stop()  # also runs at exit

For a process you start (the bench), put ``SITE_DIR`` on its ``PYTHONPATH`` and set
``VIBE_PERF_PROBE_DIR``: its ``sitecustomize`` starts the probe in processes that look like the
app server (``--multiplex`` in ``sys.argv``, or ``VIBE_PERF_PROBE_ALWAYS=1``), and then runs any
other ``sitecustomize`` later on ``sys.path``. Optional variables: ``VIBE_PERF_PROBE_FEATURES``
(comma list of feature names, ``default`` or ``all``), ``VIBE_PERF_PROBE_INTERVAL`` (s) and
``VIBE_PERF_PROBE_SLOW_MS``.

Only one probe runs per process: it patches process-wide functions. Only the standard library is
used, so it runs in any Python 3.12 the measured process uses.

Features (``DEFAULT`` is all but ``spans``):

- ``loop``: the loop that runs a callback on the main thread first is watched (``Probe.watch_loop``
  picks another): a 10 ms ticker measures lag, a wrapper on its selector's ``select`` measures
  busy time; also every ``ThreadPoolExecutor``'s queue depth and busy workers at 10 Hz.
- ``slow``: every callback on the loop thread that ran ``slow_ms`` or longer, with stacks.
- ``gil``: how late a thread sleeping 5 ms at a time wakes (waiting for the GIL or a CPU).
- ``gc``: collector pauses (``gc.callbacks``).
- ``threads``: CPU per OS thread (macOS: mach; Linux: ``/proc/self/task``; else none).
- ``process``: process CPU, memory and disk I/O as the OS counts it, native code included.
- ``io``: Python-level file I/O by file kind (see ``probe.io``).
- ``spans``: wall time of a few local-harness methods (see ``probe.spans``); local runtime only.

Output, in ``out_dir``, one line-buffered JSON Lines file per kind and process. All ``t`` are
``time.time()`` seconds, so they join with other processes' clocks.

``metrics-<pid>.jsonl``: one record per interval, a feature's key only when it is enabled::

    {"t": 1700000000.0, "dt": 1.0, "pid": 123,
     "loop": {"watched": true, "ticks": 98, "lag_p50_ms": 0.2, "lag_p99_ms": 3.1,
              "lag_max_ms": 4.0, "busy_pct": 12.5},  # values null when no loop is watched
     "executor": {"depth_max": 0, "busy": 1,  # max over 10 Hz samples, all pools summed
                  "pools": {"default": {"depth_max": 0, "busy_max": 1, "threads": 4}}},
     "gil": {"n": 180, "p50_ms": 0.05, "p99_ms": 2.0, "max_ms": 4.8},
     "gc": {"n": 3, "total_ms": 1.2, "max_ms": 0.9, "by_gen": {"0": 0.3, "1": 0.0, "2": 0.9},
            "collected": 10},
     "threads": {"LOOP": 120.5, "asyncio_N": 3.0, "vibe-perf-probe-gil": 1.0},  # CPU ms
     "process": {"cpu_s": 12.3, "cpu_interval_s": 0.15,  # cpu_s is cumulative
                 "rss_mb": 210.0, "footprint_mb": 180.0, "footprint_peak_mb": 200.0,
                 "disk_read_bytes": 1000, "disk_write_bytes": 2000,  # cumulative
                 "py_threads": 9},
     "io": {"by_kind": {"jsonl": {"write_bytes": 100, "writes": 2, "read_bytes": 0, "reads": 0,
                                  "fsyncs": 1, "fsync_ms": 0.4, "replaces": 0, "removes": 0,
                                  "opens": 1}},
            "on_loop": {...same shape, the loop thread's share...},
            "spawns": {"subprocess.Popen": {"n": 1, "on_loop": 1}}},
     "slow": {"n": 1}}

Counts in ``gc``, ``threads``, ``io`` and ``slow`` are for the interval; ``io`` lists only kinds
with activity. ``footprint_mb`` is macOS's physical footprint (Linux: anonymous RSS plus swap);
``footprint_peak_mb`` is the lifetime peak (Linux: peak RSS). Memory and disk values are null
where the platform does not tell.

``slow-<pid>.jsonl``: one record per slow loop step::

    {"t": 1700000000.0, "wall_ms": 45.2, "cpu_ms": 44.0, "gc_ms": 0.0, "fork_ms": 0.0,
     "forks": 0, "what": "task Server._handle", "where": "/path/x.py:12:_handle",
     "samples": [[8.1, "/path/x.py:40:inner", "/path/x.py:12:_handle", ...], ...]}

``t`` is when the step started; ``cpu_ms`` is the loop thread's CPU from the first sample on,
scaled to the whole step (null when the step ended before a sample or the platform cannot read
another thread's CPU); ``gc_ms``/``fork_ms`` are collector pauses and process spawns inside the
step; ``what`` is ``task <coroutine qualname>`` (``where``: where it
waits now) or the callback's qualname (``where``: its definition). ``samples`` are the loop
thread's stacks (innermost first, up to the loop's callback) every 2 ms once the step ran
``0.4 * slow_ms`` (further apart when the step holds the GIL), each led by the elapsed ms; at most
250 per step.

``spans-<pid>.jsonl``: one record per interval with spans that ended in it::

    {"t": 1700000000.0, "dt": 1.0, "pid": 123,
     "spans": {"store.load": {"n": 4, "total_ms": 3.2, "max_ms": 1.1, "loop_n": 4,
                              "loop_ms": 3.2}}}

``Probe.snapshot()`` returns the same groups as cumulative totals since start (loop and gil with
whole-run p50/p99 from a log histogram). Read the files with ``probe.read.load``.
"""

# ruff: noqa: TID252 - the site shim loads this package under a private name

from __future__ import annotations

import asyncio
import atexit
from collections.abc import Callable
import json
import os
from pathlib import Path
import threading
import time
from typing import IO, Any

from ._loop import THREAD_PREFIX, ExecutorWatch, GcWatch, GilWatch, LoopWatch, Shared
from ._system import ProcessWatch, ThreadWatch
from .io import IoWatch
from .spans import SpanWatch, available as spans_available

FEATURES = frozenset({"loop", "slow", "gil", "gc", "threads", "process", "io", "spans"})
DEFAULT = FEATURES - {"spans"}
SITE_DIR = Path(__file__).resolve().parent / "site"

_SAMPLE_S = 0.1
_current: Probe | None = None
_current_lock = threading.Lock()


class Probe:
    """A running probe; build it with ``start``."""

    def __init__(
        self,
        out_dir: Path,
        *,
        interval: float,
        slow_ms: float,
        features: frozenset[str],
    ) -> None:
        unknown = features - FEATURES
        if unknown:
            raise ValueError(f"unknown probe features: {sorted(unknown)}")
        self.out_dir = out_dir
        self.interval = interval
        self.slow_ms = slow_ms
        self.features = features
        self.pid = os.getpid()
        self.t_start = time.time()
        self._shared = Shared()
        self._files: dict[str, IO[str]] = {}
        self._lock = threading.Lock()
        self._stopped = False
        self._t_last = time.time()
        self._thread: threading.Thread | None = None
        self._slow_n = 0
        f = features
        self._loop = (
            LoopWatch(
                self._shared, lag="loop" in f, slow_ms=slow_ms if "slow" in f else None
            )
            if f & {"loop", "slow"}
            else None
        )
        self._executor = ExecutorWatch(self._shared) if "loop" in f else None
        self._gil = GilWatch(self._shared) if "gil" in f else None
        self._gc = GcWatch(self._shared) if "gc" in f else None
        self._threads = ThreadWatch(self._shared) if "threads" in f else None
        self._process = ProcessWatch() if "process" in f else None
        self._io = IoWatch(self._shared) if "io" in f else None
        self._spans = (
            SpanWatch(self._shared) if "spans" in f and spans_available() else None
        )

    def _components(self) -> list[Any]:
        items = [
            self._loop,
            self._executor,
            self._gil,
            self._gc,
            self._threads,
            self._process,
        ]
        return [c for c in (*items, self._io, self._spans) if c is not None]

    def _open(self, kind: str) -> IO[str]:
        path = self.out_dir / f"{kind}-{self.pid}.jsonl"
        f = open(path, "a", buffering=1, encoding="utf-8")
        self._files[kind] = f
        return f

    def _start(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._open("metrics")
        if "slow" in self.features:
            self._open("slow")
        if self._spans is not None:
            self._open("spans")
        for component in self._components():
            component.install()
        self._thread = threading.Thread(
            target=self._run, name=f"{THREAD_PREFIX}-metrics", daemon=True
        )
        self._thread.start()
        atexit.register(self.stop)

    def watch_loop(self, loop: asyncio.AbstractEventLoop, thread_ident: int) -> None:
        """Watch ``loop``, running on the thread ``thread_ident``, instead of the main thread's."""
        if self._loop is not None:
            self._loop.watch(loop, thread_ident)

    def _run(self) -> None:
        next_flush = time.monotonic() + self.interval
        while not self._stopped:
            time.sleep(_SAMPLE_S)
            try:
                if self._executor is not None:
                    self._executor.sample()
                self._drain_slow()
                if time.monotonic() >= next_flush:
                    next_flush += self.interval
                    self._flush()
            except Exception as exc:
                self._write(
                    "metrics", {"t": time.time(), "pid": self.pid, "error": repr(exc)}
                )

    def _write(self, kind: str, record: dict[str, Any]) -> None:
        f = self._files.get(kind)
        if f is not None and not f.closed:
            f.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")

    def _drain_slow(self) -> None:
        if self._loop is None:
            return
        steps = self._loop.slow_steps
        while steps:
            self._write("slow", steps.popleft())
            self._slow_n += 1

    @staticmethod
    def _safe(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:
            return {"error": repr(exc)}

    def _flush(self) -> None:
        with self._lock:
            now = time.time()
            record: dict[str, Any] = {
                "t": round(now, 3),
                "dt": round(now - self._t_last, 3),
            }
            record["pid"] = self.pid
            self._t_last = now
            if self._loop is not None:
                self._loop.check()
                if "loop" in self.features:
                    record["loop"] = self._safe(self._loop.interval)
            for key, component in (
                ("executor", self._executor),
                ("gil", self._gil),
                ("gc", self._gc),
                ("threads", self._threads),
                ("process", self._process),
                ("io", self._io),
            ):
                if component is not None:
                    record[key] = self._safe(component.interval)
            if "slow" in self.features:
                self._drain_slow()
                record["slow"] = {"n": self._slow_n}
                self._slow_n = 0
            self._write("metrics", record)
            if self._spans is not None:
                spans = self._safe(self._spans.interval)
                if spans:
                    self._write(
                        "spans",
                        {**{k: record[k] for k in ("t", "dt", "pid")}, "spans": spans},
                    )

    def snapshot(self) -> dict[str, Any]:
        """Cumulative counters since start, in the shape of a metrics record."""
        out: dict[str, Any] = {
            "t": round(time.time(), 3),
            "pid": self.pid,
            "uptime_s": round(time.time() - self.t_start, 3),
            "features": sorted(self.features),
        }
        if self._loop is not None:
            out["loop"] = self._safe(self._loop.totals)
        for key, component in (
            ("executor", self._executor),
            ("gil", self._gil),
            ("gc", self._gc),
            ("threads", self._threads),
            ("process", self._process),
            ("io", self._io),
            ("spans", self._spans),
        ):
            if component is not None:
                out[key] = self._safe(component.totals)
        return out

    def stop(self) -> None:
        """Write a last interval, undo every patch and close the files. Idempotent."""
        global _current
        if self._stopped:
            return
        try:
            self._flush()
        except Exception:
            pass
        self._stopped = True
        self._shared.active = False
        for component in reversed(self._components()):
            try:
                component.uninstall()
            except Exception:
                pass
        with self._lock:
            for f in self._files.values():
                f.close()
        atexit.unregister(self.stop)
        with _current_lock:
            if _current is self:
                _current = None


def start(
    out_dir: Path,
    *,
    interval: float = 1.0,
    slow_ms: float = 20.0,
    features: frozenset[str] = DEFAULT,
) -> Probe:
    """Start the probe in this process; raises ``RuntimeError`` if one is already running."""
    global _current
    with _current_lock:
        if _current is not None:
            raise RuntimeError("a perf probe is already running in this process")
        probe = Probe(
            Path(out_dir), interval=interval, slow_ms=slow_ms, features=features
        )
        probe._start()
        _current = probe
    return probe


def current() -> Probe | None:
    return _current


def parse_features(text: str) -> frozenset[str]:
    """``loop,gc`` -> those features; ``default`` and ``all`` are accepted as items."""
    out: set[str] = set()
    for item in (part.strip() for part in text.split(",")):
        if item == "default":
            out |= DEFAULT
        elif item == "all":
            out |= FEATURES
        elif item:
            out.add(item)
    return frozenset(out)


def start_from_env(environ: dict[str, str] | None = None) -> Probe | None:
    """Start as the ``VIBE_PERF_PROBE_*`` variables say; ``None`` when the directory is unset."""
    env = os.environ if environ is None else environ
    out_dir = env.get("VIBE_PERF_PROBE_DIR")
    if not out_dir:
        return None
    features = env.get("VIBE_PERF_PROBE_FEATURES")
    return start(
        Path(out_dir),
        interval=float(env.get("VIBE_PERF_PROBE_INTERVAL") or 1.0),
        slow_ms=float(env.get("VIBE_PERF_PROBE_SLOW_MS") or 20.0),
        features=parse_features(features) if features else DEFAULT,
    )
