"""Event-loop lag and busy time, slow loop steps, GIL overshoot, GC pauses and executor depth."""

# ruff: noqa: TID252 - the site shim loads this package under a private name

from __future__ import annotations

import asyncio
import asyncio.events
from collections import deque
from collections.abc import Callable
import concurrent.futures.thread as futures_thread
import functools
import gc
import os
import subprocess
import sys
import threading
import time
from types import FrameType
from typing import Any
import weakref

from ._osinfo import thread_cpu_clock
from ._stats import Histogram, pct

perf_counter = time.perf_counter
get_ident = threading.get_ident

TICK_S = 0.010
GIL_SLEEP_S = 0.005
SAMPLE_EVERY_S = 0.002
MAX_SAMPLES = 250
STACK_DEPTH = 40

THREAD_PREFIX = "vibe-perf-probe"
_EVENTS_PY = os.path.join("asyncio", "events.py")


class Shared:
    """State the features share: the watched loop and its thread, loop-thread GC/fork time."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.loop_ident: int = threading.main_thread().ident or 0
        self.loop_native_id: int | None = threading.main_thread().native_id
        self.loop_gc_s = 0.0
        self.loop_fork_s = 0.0
        self.loop_forks = 0
        self.active = True


class LoopWatch:
    """Finds the loop running on the main thread when it runs its first callback, then measures it.

    - lag: a ticker re-armed every 10 ms; lag = how late it ran.
    - busy: wall time the loop spent outside its selector's ``select``.
    - slow (``slow_ms`` not None): every callback on the loop thread that ran ``slow_ms`` or more,
      with GC and fork time inside it, stacks sampled every 2 ms once it ran 0.4 * slow_ms, and
      loop-thread CPU measured from the first sample on and scaled to the whole step.
    """

    def __init__(self, shared: Shared, *, lag: bool, slow_ms: float | None) -> None:
        self.shared = shared
        self.lag = lag
        self.slow_s = None if slow_ms is None else slow_ms / 1000
        self._orig_run: Callable[[asyncio.Handle], None] = asyncio.events.Handle._run
        self._lags: list[float] = []
        self._lag_hist = Histogram()
        self._idle_s = 0.0
        self._idle_prev = 0.0
        self._wall_prev = 0.0
        self._busy_s_total = 0.0
        self._watched_s_total = 0.0
        self._current = [0.0]
        self._samples: tuple[float, list[list[Any]]] = (0.0, [])
        self._cpu_clock: Callable[[], float] | None = None
        self._cpu_first: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._gc_start = 0.0
        self._gc_step: tuple[float, float] = (0.0, 0.0)
        self._fork_step: tuple[float, float, int] = (0.0, 0.0, 0)
        self.slow_steps: deque[dict[str, Any]] = deque()
        self._slow_n = 0
        self._slow_ms_total = 0.0
        self._slow_ms_max = 0.0
        self._sampler: threading.Thread | None = None
        self._undo: list[Callable[[], None]] = []
        self._selector_undo: Callable[[], None] | None = None

    def install(self) -> None:
        asyncio.events.Handle._run = self._make_first()  # pyright: ignore[reportAttributeAccessIssue]
        if self.slow_s is not None:
            self._cpu_clock = thread_cpu_clock(self.shared.loop_ident)
            gc.callbacks.append(self._on_gc)
            self._undo.append(lambda: gc.callbacks.remove(self._on_gc))
            self._patch_forks()
            self._sampler = threading.Thread(
                target=self._sample, name=f"{THREAD_PREFIX}-slow", daemon=True
            )
            self._sampler.start()

    def uninstall(self) -> None:
        asyncio.events.Handle._run = self._orig_run  # pyright: ignore[reportAttributeAccessIssue]
        self._detach()
        for undo in reversed(self._undo):
            undo()
        self._undo.clear()

    def watch(self, loop: asyncio.AbstractEventLoop, thread_ident: int) -> None:
        """Watch this loop (it must be running on ``thread_ident``) instead of discovering one."""
        self.shared.loop_ident = thread_ident
        if self.slow_s is not None:
            self._cpu_clock = thread_cpu_clock(thread_ident)
        for t in threading.enumerate():
            if t.ident == thread_ident:
                self.shared.loop_native_id = t.native_id
        loop.call_soon_threadsafe(self._attach, loop)

    def _make_first(self) -> Callable[[asyncio.Handle], None]:
        orig = self._orig_run
        shared = self.shared

        def _run(handle: asyncio.Handle) -> None:
            if (
                get_ident() == shared.loop_ident
                and shared.loop is None
                and shared.active
            ):
                self._attach(handle._loop)
                return asyncio.events.Handle._run(handle)
            return orig(handle)

        return _run

    def _attach(self, loop: asyncio.AbstractEventLoop) -> None:
        if self.shared.loop is loop:
            return
        self._detach()
        self.shared.loop = loop
        self._wall_prev = perf_counter()
        self._idle_prev = self._idle_s
        if self.lag:
            last = [perf_counter()]
            lags = self._lags

            def tick() -> None:
                if self.shared.loop is not loop:
                    return
                now = perf_counter()
                lags.append(now - last[0] - TICK_S)
                last[0] = now
                loop.call_later(TICK_S, tick)

            loop.call_later(TICK_S, tick)
            self._wrap_selector(loop)
        asyncio.events.Handle._run = (
            self._make_steady() if self.slow_s is not None else self._orig_run
        )  # pyright: ignore[reportAttributeAccessIssue]

    def _detach(self) -> None:
        if self._selector_undo is not None:
            self._selector_undo()
            self._selector_undo = None
        self.shared.loop = None

    def check(self) -> None:
        """Called from the flusher: if the watched loop ended, wait for the next one."""
        loop = self.shared.loop
        if loop is not None and (loop.is_closed() or not loop.is_running()):
            self._detach()
            asyncio.events.Handle._run = self._make_first()  # pyright: ignore[reportAttributeAccessIssue]

    def _wrap_selector(self, loop: asyncio.AbstractEventLoop) -> None:
        selector = getattr(loop, "_selector", None)
        if selector is None or not hasattr(selector, "select"):
            return
        orig_select = selector.select

        def select(timeout: float | None = None) -> Any:
            t0 = perf_counter()
            try:
                return orig_select(timeout)
            finally:
                self._idle_s += perf_counter() - t0

        try:
            selector.select = select
        except AttributeError:
            return

        def undo() -> None:
            try:
                del selector.select
            except AttributeError:
                pass

        self._selector_undo = undo

    def _make_steady(self) -> Callable[[asyncio.Handle], None]:
        orig = self._orig_run
        loop_ident = self.shared.loop_ident
        current = self._current
        threshold = self.slow_s or 0.0
        record = self._record_slow

        def _run(handle: asyncio.Handle) -> None:
            if get_ident() != loop_ident:
                return orig(handle)
            current[0] = t0 = perf_counter()
            try:
                return orig(handle)
            finally:
                current[0] = 0.0
                if perf_counter() - t0 >= threshold:
                    record(handle, t0, perf_counter() - t0)

        return _run

    def _record_slow(self, handle: asyncio.Handle, t0: float, wall: float) -> None:
        cpu_ms = None
        cpu_key, cpu_elapsed, cpu_first = self._cpu_first
        clock = self._cpu_clock
        if clock is not None and cpu_key == t0 and wall > cpu_elapsed:
            measured = clock() - cpu_first
            cpu_ms = round(measured * wall / (wall - cpu_elapsed) * 1000, 2)
        gc_key, gc_s = self._gc_step
        fork_key, fork_s, forks = self._fork_step
        samples_t0, samples = self._samples
        what, where = _describe(handle)
        self.slow_steps.append({
            "t": round(time.time() - wall, 4),
            "wall_ms": round(wall * 1000, 2),
            "cpu_ms": cpu_ms,
            "gc_ms": round(gc_s * 1000, 2) if gc_key == t0 else 0.0,
            "fork_ms": round(fork_s * 1000, 2) if fork_key == t0 else 0.0,
            "forks": forks if fork_key == t0 else 0,
            "what": what,
            "where": where,
            "samples": samples if samples_t0 == t0 else [],
        })
        self._slow_n += 1
        self._slow_ms_total += wall * 1000
        self._slow_ms_max = max(self._slow_ms_max, wall * 1000)

    def _on_gc(self, phase: str, info: dict[str, int]) -> None:
        if get_ident() != self.shared.loop_ident:
            return
        if phase == "start":
            self._gc_start = perf_counter()
            return
        step = self._current[0]
        if not step or not self._gc_start:
            return
        s = perf_counter() - self._gc_start
        self._gc_start = 0.0
        key, total = self._gc_step
        self._gc_step = (step, total + s if key == step else s)

    def _sample(self) -> None:
        threshold = self.slow_s or 0.0
        start_after = threshold * 0.4
        current = self._current
        shared = self.shared
        while shared.active:
            t0 = current[0]
            if not t0:
                time.sleep(start_after)
                continue
            elapsed = perf_counter() - t0
            if elapsed < start_after:
                time.sleep(max(start_after - elapsed, 0.001))
                continue
            if self._cpu_first[0] != t0 and self._cpu_clock is not None:
                self._cpu_first = (t0, perf_counter() - t0, self._cpu_clock())
            frame = sys._current_frames().get(shared.loop_ident)
            if frame is not None and current[0] == t0:
                if self._samples[0] != t0:
                    self._samples = (t0, [])
                samples = self._samples[1]
                if len(samples) < MAX_SAMPLES:
                    samples.append([round(elapsed * 1000, 1), *_stack(frame)])
            time.sleep(SAMPLE_EVERY_S)

    def _patch_forks(self) -> None:
        shared = self.shared
        current = self._current

        def timed(fn: Callable[..., Any]) -> Callable[..., Any]:
            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                if get_ident() != shared.loop_ident:
                    return fn(*args, **kwargs)
                t0 = perf_counter()
                try:
                    return fn(*args, **kwargs)
                finally:
                    s = perf_counter() - t0
                    shared.loop_fork_s += s
                    shared.loop_forks += 1
                    step = current[0]
                    if step:
                        key, total, n = self._fork_step
                        self._fork_step = (
                            (step, total + s, n + 1) if key == step else (step, s, 1)
                        )

            return wrapper

        targets: list[tuple[Any, str]] = [
            (subprocess, "_fork_exec"),
            (os, "posix_spawn"),
        ]
        try:
            import _posixsubprocess

            targets.append((_posixsubprocess, "fork_exec"))
        except ImportError:
            pass
        for owner, name in targets:
            orig = getattr(owner, name, None)
            if orig is None:
                continue
            setattr(owner, name, timed(orig))
            self._undo.append(functools.partial(setattr, owner, name, orig))

    def interval(self) -> dict[str, Any]:
        lags, self._lags[:] = sorted(max(x, 0.0) * 1000 for x in self._lags), []
        self._lag_hist.add_all(lags)
        now = perf_counter()
        busy_pct = None
        if self.shared.loop is not None and self._selector_undo is not None:
            wall = now - self._wall_prev
            idle = self._idle_s - self._idle_prev
            if wall > 0:
                busy_pct = round(100 * max(0.0, wall - idle) / wall, 1)
                self._busy_s_total += max(0.0, wall - idle)
                self._watched_s_total += wall
        self._wall_prev = now
        self._idle_prev = self._idle_s
        return {
            "watched": self.shared.loop is not None,
            "ticks": len(lags),
            "lag_p50_ms": pct(lags, 0.5),
            "lag_p99_ms": pct(lags, 0.99),
            "lag_max_ms": round(lags[-1], 3) if lags else None,
            "busy_pct": busy_pct,
        }

    def totals(self) -> dict[str, Any]:
        lag = {f"lag_{k}": v for k, v in self._lag_hist.summary().items()}
        busy = (
            round(100 * self._busy_s_total / self._watched_s_total, 1)
            if self._watched_s_total
            else None
        )
        out: dict[str, Any] = {
            **lag,
            "busy_pct": busy,
            "busy_s": round(self._busy_s_total, 3),
        }
        if self.slow_s is not None:
            out["slow"] = {
                "n": self._slow_n,
                "total_ms": round(self._slow_ms_total, 1),
                "max_ms": round(self._slow_ms_max, 1),
            }
        return out


def _stack(frame: FrameType | None) -> list[str]:
    out: list[str] = []
    while frame is not None and len(out) < STACK_DEPTH:
        code = frame.f_code
        if code.co_name == "_run" and code.co_filename.endswith(_EVENTS_PY):
            break
        out.append(f"{code.co_filename}:{frame.f_lineno}:{code.co_name}")
        frame = frame.f_back
    return out


def _innermost_await(coro: Any) -> str | None:
    where = None
    for _ in range(64):
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None)
        if frame is None:
            break
        where = f"{frame.f_code.co_filename}:{frame.f_lineno}:{frame.f_code.co_name}"
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None)
        if coro is None:
            break
    return where


def _describe(handle: asyncio.Handle) -> tuple[str, str | None]:
    """What a slow step ran: ``task <coroutine>`` and where it now waits, or the callback."""
    cb = handle._callback
    owner = getattr(cb, "__self__", None)
    if isinstance(owner, asyncio.Task):
        coro = owner.get_coro()
        name = getattr(coro, "__qualname__", None) or type(coro).__name__
        return f"task {name}", _innermost_await(coro)
    while isinstance(cb, functools.partial):
        cb = cb.func
    name = getattr(cb, "__qualname__", None) or type(cb).__qualname__
    code = getattr(cb, "__code__", None) or getattr(
        getattr(cb, "__func__", None), "__code__", None
    )
    where = f"{code.co_filename}:{code.co_firstlineno}" if code is not None else None
    return name, where


class GilWatch:
    """A thread that sleeps 5 ms in a loop; how late it wakes is the wait for the GIL (and CPU)."""

    def __init__(self, shared: Shared) -> None:
        self.shared = shared
        self._samples: list[float] = []
        self._hist = Histogram()

    def install(self) -> None:
        threading.Thread(
            target=self._run, name=f"{THREAD_PREFIX}-gil", daemon=True
        ).start()

    def uninstall(self) -> None:
        pass

    def _run(self) -> None:
        samples = self._samples
        shared = self.shared
        while shared.active:
            t0 = perf_counter()
            time.sleep(GIL_SLEEP_S)
            samples.append(perf_counter() - t0 - GIL_SLEEP_S)

    def interval(self) -> dict[str, Any]:
        values, self._samples[:] = sorted(max(x, 0.0) * 1000 for x in self._samples), []
        self._hist.add_all(values)
        return {
            "n": len(values),
            "p50_ms": pct(values, 0.5),
            "p99_ms": pct(values, 0.99),
            "max_ms": round(values[-1], 3) if values else None,
        }

    def totals(self) -> dict[str, Any]:
        return self._hist.summary()


class GcWatch:
    """Collector pauses from ``gc.callbacks``, by generation; loop-thread time goes to ``Shared``."""

    def __init__(self, shared: Shared) -> None:
        self.shared = shared
        self._start = 0.0
        self._n = 0
        self._total = 0.0
        self._max = 0.0
        self._by_gen = [0.0, 0.0, 0.0]
        self._collected = 0
        self._prev: tuple[int, float, list[float], int] = (0, 0.0, [0.0, 0.0, 0.0], 0)
        self._interval_max = 0.0

    def install(self) -> None:
        gc.callbacks.append(self._callback)

    def uninstall(self) -> None:
        if self._callback in gc.callbacks:
            gc.callbacks.remove(self._callback)

    def _callback(self, phase: str, info: dict[str, int]) -> None:
        if phase == "start":
            self._start = perf_counter()
            return
        if not self._start:
            return
        s = perf_counter() - self._start
        self._start = 0.0
        self._n += 1
        self._total += s
        self._max = max(self._max, s)
        self._interval_max = max(self._interval_max, s)
        self._by_gen[info.get("generation", 2)] += s
        self._collected += info.get("collected", 0)
        if get_ident() == self.shared.loop_ident:
            self.shared.loop_gc_s += s

    def interval(self) -> dict[str, Any]:
        n0, total0, gen0, collected0 = self._prev
        gen = list(self._by_gen)
        out = {
            "n": self._n - n0,
            "total_ms": round((self._total - total0) * 1000, 3),
            "max_ms": round(self._interval_max * 1000, 3),
            "by_gen": {str(g): round((gen[g] - gen0[g]) * 1000, 3) for g in range(3)},
            "collected": self._collected - collected0,
        }
        self._prev = (self._n, self._total, gen, self._collected)
        self._interval_max = 0.0
        return out

    def totals(self) -> dict[str, Any]:
        return {
            "n": self._n,
            "total_ms": round(self._total * 1000, 3),
            "max_ms": round(self._max * 1000, 3),
            "by_gen": {str(g): round(self._by_gen[g] * 1000, 3) for g in range(3)},
            "collected": self._collected,
            "loop_ms": round(self.shared.loop_gc_s * 1000, 3),
        }


class ExecutorWatch:
    """Queue depth and busy workers of every ``ThreadPoolExecutor``, sampled at 10 Hz."""

    def __init__(self, shared: Shared) -> None:
        self.shared = shared
        self._executors: weakref.WeakSet[futures_thread.ThreadPoolExecutor] = (
            weakref.WeakSet()
        )
        self._orig_init = futures_thread.ThreadPoolExecutor.__init__
        self._pools: dict[str, dict[str, int]] = {}
        self._depth_max = 0
        self._busy_max = 0
        self._depth_max_total = 0
        self._busy_max_total = 0

    def install(self) -> None:
        orig = self._orig_init
        executors = self._executors

        @functools.wraps(orig)
        def __init__(
            self: futures_thread.ThreadPoolExecutor, *args: Any, **kwargs: Any
        ) -> None:
            orig(self, *args, **kwargs)
            executors.add(self)

        futures_thread.ThreadPoolExecutor.__init__ = __init__  # type: ignore[method-assign]

    def uninstall(self) -> None:
        futures_thread.ThreadPoolExecutor.__init__ = self._orig_init  # type: ignore[method-assign]

    def sample(self) -> None:
        loop = self.shared.loop
        default = getattr(loop, "_default_executor", None) if loop is not None else None
        if isinstance(default, futures_thread.ThreadPoolExecutor):
            self._executors.add(default)
        depth_sum = busy_sum = 0
        for ex in list(self._executors):
            try:
                depth = ex._work_queue.qsize()
                threads = len(ex._threads)
                busy = threads - ex._idle_semaphore._value
            except AttributeError:
                continue
            name = (
                "default"
                if ex is default
                else (ex._thread_name_prefix or "?").rstrip("_")
            )
            pool = self._pools.setdefault(
                name, {"depth_max": 0, "busy_max": 0, "threads": 0}
            )
            pool["depth_max"] = max(pool["depth_max"], depth)
            pool["busy_max"] = max(pool["busy_max"], busy)
            pool["threads"] = max(pool["threads"], threads)
            depth_sum += depth
            busy_sum += max(busy, 0)
        self._depth_max = max(self._depth_max, depth_sum)
        self._busy_max = max(self._busy_max, busy_sum)

    def interval(self) -> dict[str, Any]:
        out = {
            "depth_max": self._depth_max,
            "busy": self._busy_max,
            "pools": self._pools,
        }
        self._depth_max_total = max(self._depth_max_total, self._depth_max)
        self._busy_max_total = max(self._busy_max_total, self._busy_max)
        self._pools = {}
        self._depth_max = self._busy_max = 0
        return out

    def totals(self) -> dict[str, Any]:
        return {
            "depth_max": max(self._depth_max_total, self._depth_max),
            "busy_max": max(self._busy_max_total, self._busy_max),
        }
