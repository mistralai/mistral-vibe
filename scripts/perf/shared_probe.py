"""In-process probe for the shared-resources benchmark.

Installed inside the app server before ``main()`` starts via ``install_from_env()``.
Never enables ``tracemalloc`` unless ``traced=True`` so primary footprint and CPU
measurements stay undistorted.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
import ctypes
import errno
import gc
import heapq
import importlib.util
import json
import os
from pathlib import Path
import resource
import sys
import threading
import time
import tracemalloc
from types import ModuleType
from typing import Any

try:
    from scripts.perf import _probe_hooks
except ImportError:
    import _probe_hooks  # type: ignore[no-redef]

TRACKED_CLASSES = frozenset({
    "ProcessServices",
    "HarnessProcess",
    "UnifiedHarnessSessionBackendHost",
    "TargetRuntimeHost",
    "TargetSessionStore",
    "LocalSessionManager",
    "SessionConfigCache",
    "MCPAuthenticationService",
    "MCPStdioPool",
    "UnifiedSessionContext",
    "ConfigOrchestrator",
    "AgentManager",
    "ToolManager",
    "ApiHistoryProjection",
    "ApiSessionState",
    "SessionApiStreams",
    "SessionApiFeed",
    "SessionProcessManager",
    "LocalSessionRecord",
    "TargetRuntimeHosts",
    "PluginPackageStore",
    "PluginPackageStores",
    "SharedReadStores",
    "WorkspaceAssetsCache",
    "SharedHttpTransportPool",
    "HttpTransportPool",
    "CoreHttpTransportPool",
    "MCPStdioPoolService",
    "UnifiedHarnessSessionBackend",
    "LocalSessionApiTransport",
    "DurableSessionRuntime",
    "SubagentController",
    "SessionLease",
})
# The target runtime's HTTP pools share their class names with the local runtime's: both
# runtimes' pools can live in one process, one each, so the target's are counted apart.
PER_RUNTIME_CLASSES = frozenset({"HttpTransportPool", "CoreHttpTransportPool"})
TARGET_RUNTIME_MODULE = "mistralai.vibe.harness."


def tracked_name(cls: type) -> str:
    """The name a live instance of ``cls`` is counted under."""
    name = cls.__name__
    if name in PER_RUNTIME_CLASSES and cls.__module__.startswith(TARGET_RUNTIME_MODULE):
        return f"target:{name}"
    return name


def _load_osinfo() -> ModuleType | None:
    osinfo_path = Path(__file__).resolve().parent / "probe" / "_osinfo.py"
    if not osinfo_path.exists():
        return None
    name = "_vibe_shared_probe_osinfo"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, osinfo_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_TRACEMALLOC_FILTERS = (
    tracemalloc.Filter(False, tracemalloc.__file__),
    tracemalloc.Filter(False, __file__),
)


def _snapshot_lineno_stats(snap: tracemalloc.Snapshot) -> dict[str, tuple[int, int]]:
    filtered = snap.filter_traces(_TRACEMALLOC_FILTERS)
    return {
        str(stat.traceback[0]): (stat.size, stat.count)
        for stat in filtered.statistics("lineno")
    }


def _top_stat_diffs(
    current: dict[str, tuple[int, int]],
    previous: dict[str, tuple[int, int]],
    limit: int = 20,
) -> list[dict[str, Any]]:
    diffs: list[tuple[int, int, str]] = []
    for loc in set(current) | set(previous):
        c_size, c_count = current.get(loc, (0, 0))
        p_size, p_count = previous.get(loc, (0, 0))
        size_diff = c_size - p_size
        count_diff = c_count - p_count
        if size_diff or count_diff:
            diffs.append((size_diff, count_diff, loc))
    diffs.sort(key=lambda item: (-abs(item[0]), -abs(item[1]), item[2]))
    return [
        {
            "loc": loc,
            "size_diff_kib": round(size_diff / 1024, 1),
            "count_diff": count_diff,
        }
        for size_diff, count_diff, loc in diffs[:limit]
    ]


def _chunk_body_roots() -> list[Any]:
    """The dict of the process's chunk-body pool, in a build that has one. The app
    server freezes the collector after its imports, so ``gc.get_objects()`` never
    returns it nor the bodies it holds. Read as the pool holds it: asking the pool
    for its size would first drop the bodies of collected stores.
    """
    storage = sys.modules.get("mistralai_vibe_local_harness.vibe._storage")
    bodies = getattr(getattr(storage, "_CHUNK_BODIES", None), "_bodies", None)
    return [] if bodies is None else [bodies]


def _chunk_body_pool_bytes() -> int | None:
    roots = _chunk_body_roots()
    if not roots:
        return None
    return sum(len(ref) for ref in gc.get_referents(roots[0]) if type(ref) is bytes)


def _bytes_total(objs: list[Any]) -> int:
    """Bytes held by the ``bytes`` objects the process refers to. The collector
    tracks neither ``bytes`` nor the containers that hold only atoms, so those
    are followed from the tracked objects that refer to them.
    """
    seen: set[int] = set()
    total = 0
    pending = objs
    while pending:
        found: list[Any] = []
        for obj in pending:
            for ref in gc.get_referents(obj):
                if id(ref) in seen:
                    continue
                if type(ref) is bytes:
                    seen.add(id(ref))
                    total += len(ref)
                elif not gc.is_tracked(ref) and type(ref) in _CONTAINERS:
                    seen.add(id(ref))
                    found.append(ref)
        pending = found
    return total


_CONTAINERS = (dict, list, tuple, set, frozenset)
DRAIN_TIMEOUT_S = 10.0


def _running_loops() -> list[asyncio.BaseEventLoop]:
    """The running event loops of the process.

    The app server freezes the collector from inside its running loop, so ``gc.get_objects()``
    misses that loop: the frames of ``run_forever`` on every thread's stack name it too.
    """
    found: dict[int, asyncio.BaseEventLoop] = {}
    for obj in gc.get_objects():
        if isinstance(obj, asyncio.BaseEventLoop):
            found[id(obj)] = obj
    run_forever = asyncio.BaseEventLoop.run_forever.__code__
    for frame in sys._current_frames().values():
        current = frame
        while current is not None:
            if current.f_code is run_forever:
                loop = current.f_locals.get("self")
                if isinstance(loop, asyncio.BaseEventLoop):
                    found[id(loop)] = loop
            current = current.f_back
    return [
        loop for loop in found.values() if loop.is_running() and not loop.is_closed()
    ]


def _drop_cancelled_timers(loop: asyncio.BaseEventLoop) -> int | None:
    """On the loop's thread: what ``BaseEventLoop._run_once`` does once cancelled handles
    exceed half its heap (CPython 3.12). None when the loop has no such internals.
    """
    scheduled = getattr(loop, "_scheduled", None)
    if not isinstance(scheduled, list) or not hasattr(loop, "_timer_cancelled_count"):
        return None
    new_scheduled = []
    for handle in scheduled:
        if handle._cancelled:
            handle._scheduled = False
        else:
            new_scheduled.append(handle)
    heapq.heapify(new_scheduled)
    loop._scheduled = new_scheduled  # type: ignore[attr-defined]
    loop._timer_cancelled_count = 0  # type: ignore[attr-defined]
    return len(scheduled) - len(new_scheduled)


def _drop_counted(loop: asyncio.BaseEventLoop) -> tuple[int, int] | None:
    """On the loop's thread, so the loop cannot run in between: the cancelled handles dropped,
    and the gc objects that dropping them freed (0 when none was dropped).
    """
    gc.collect()
    before = len(gc.get_objects())
    dropped = _drop_cancelled_timers(loop)
    if dropped is None:
        return None
    if not dropped:
        return 0, 0
    gc.collect()
    return dropped, before - len(gc.get_objects())


def drain_cancelled_timers() -> tuple[int, int] | None:
    """Drop the cancelled timer handles of every running loop: how many it dropped, and the gc
    objects they held.

    A cancelled handle never runs, but asyncio drops it only from the head of its heap or once
    cancelled handles exceed half of it, so it keeps its context (and what the context refers
    to) until its deadline, up to 720 s for the target runtime's stream guard. Only handles that
    can never run are removed. None when no loop has the internals, or one did not answer.
    """
    loops = _running_loops()
    if not loops:
        return None
    dropped = held = 0
    for loop in loops:
        counted = _drain_on_loop_thread(loop)
        if counted is None:
            return None
        dropped += counted[0]
        held += counted[1]
    return dropped, held


def _drain_on_loop_thread(loop: asyncio.BaseEventLoop) -> tuple[int, int] | None:
    done = threading.Event()
    counted: list[tuple[int, int] | None] = []

    def drain() -> None:
        try:
            counted.append(_drop_counted(loop))
        finally:
            done.set()

    loop.call_soon_threadsafe(drain)
    if not done.wait(DRAIN_TIMEOUT_S) or not counted:
        return None
    return counted[0]


def _class_counts(objs: list[Any]) -> dict[str, int]:
    counts = Counter(
        tracked_name(type(obj)) for obj in objs if type(obj).__name__ in TRACKED_CLASSES
    )
    return dict(sorted(counts.items()))


def _drain_fields(drain: bool) -> dict[str, Any]:
    """A snapshot's timer-drop fields. The tracked classes are also counted before the drop:
    an instance that only a cancelled timer keeps alive still lives for minutes.
    """
    if not drain:
        return {
            "timers_drained": 0,
            "gc_objects_held_by_timers": None,
            "class_counts_before_drain": None,
        }
    gc.collect()
    before = _class_counts(gc.get_objects())
    drop = drain_cancelled_timers()
    return {
        "timers_drained": None if drop is None else drop[0],
        "gc_objects_held_by_timers": None if drop is None else drop[1],
        "class_counts_before_drain": before,
    }


def _server_fds(open_fds: int | None, own_fds: int) -> int | None:
    return open_fds - own_fds if open_fds is not None else None


def _timed_collect() -> dict[str, Any]:
    """A full collection: how long it took and how many unreachable objects (cycles) it found."""
    start = time.monotonic()
    unreachable = gc.collect()
    return {
        "gc_collect_ms": round((time.monotonic() - start) * 1000, 2),
        "gc_unreachable": unreachable,
    }


def _glibc() -> Any:
    return ctypes.CDLL("libc.so.6")


def release_free_heap(load_libc: Callable[[], Any] = _glibc) -> bool:
    """Give the allocator's free heap back to the OS (glibc's ``malloc_trim(0)``).

    glibc keeps heap that the process freed and reuses it later, so the resident set after a
    phase depends on how the freed blocks happened to lie: on CI the 96-turn turn held 111 to 227
    MiB over 24 repeats, and 83 to 85 once trimmed. False, and nothing done, where the C library
    has no ``malloc_trim`` (macOS, musl).
    """
    try:
        trim = load_libc().malloc_trim
    except (OSError, AttributeError):
        return False
    trim(0)
    return True


class SharedProbe:
    def __init__(self, *, traced: bool = False, count_bytes: bool = False) -> None:
        self.traced = traced
        self.count_bytes = count_bytes
        self._lock = threading.Lock()
        self._http_creations: Counter[str] = Counter()
        self._step = 0
        self._tracemalloc_started = False
        self._base_stats: dict[str, tuple[int, int]] | None = None
        self._prev_stats: dict[str, tuple[int, int]] | None = None
        self._traced_peak_bytes = 0
        self._probe_user_s = 0.0
        self._probe_sys_s = 0.0
        # The fds the probe itself holds open, which are not the server's.
        self.own_fds = 0
        self._osinfo = _load_osinfo()

    def install(self) -> None:
        _probe_hooks.register_http_watcher(self)

    def _on_http_client_created(self, label: str) -> None:
        with self._lock:
            self._http_creations[label] += 1

    def _collect_traced(self) -> dict[str, Any]:
        if not self.traced:
            return {
                "traced_mib": None,
                "traced_peak_mib": None,
                "top_traced_diff_prev": [],
                "top_traced_diff_base": [],
            }
        if not self._tracemalloc_started:
            # Start after step 1 (0_sessions) so import baseline is excluded.
            tracemalloc.start(1)
            self._tracemalloc_started = True
            snap = tracemalloc.take_snapshot()
            stats = _snapshot_lineno_stats(snap)
            del snap
            self._base_stats = stats
            self._prev_stats = stats
            return {
                "traced_mib": 0.0,
                "traced_peak_mib": 0.0,
                "top_traced_diff_prev": [],
                "top_traced_diff_base": [],
            }
        snap = tracemalloc.take_snapshot()
        stats = _snapshot_lineno_stats(snap)
        del snap
        cur_bytes = sum(size for size, _ in stats.values())
        self._traced_peak_bytes = max(self._traced_peak_bytes, cur_bytes)
        top_prev = (
            _top_stat_diffs(stats, self._prev_stats)
            if self._prev_stats is not None
            else []
        )
        top_base = (
            _top_stat_diffs(stats, self._base_stats)
            if self._base_stats is not None
            else []
        )
        self._prev_stats = stats
        return {
            "traced_mib": round(cur_bytes / (1024 * 1024), 2),
            "traced_peak_mib": round(self._traced_peak_bytes / (1024 * 1024), 2),
            "top_traced_diff_prev": top_prev,
            "top_traced_diff_base": top_base,
        }

    def _footprint_after_relief(self) -> float | None:
        """Footprint once the allocator gives back what it can (``malloc_trim`` or zone relief)."""
        try:
            if sys.platform == "darwin":
                libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
                libc.malloc_zone_pressure_relief(None, 0)
            elif not release_free_heap():
                return None
        except (OSError, AttributeError):
            return None
        if self._osinfo is None:
            return None
        return self._osinfo.process_stats().get("footprint_mb")

    def collect(self) -> dict[str, Any]:
        """A full collection, the free heap given back, and the live object count (no walk)."""
        collected = _timed_collect()
        return {
            **collected,
            "heap_trimmed": release_free_heap(),
            "gc_objects": len(gc.get_objects()),
        }

    def take_snapshot(
        self, *, relief: bool = False, drain_timers: bool = False
    ) -> dict[str, Any]:
        ru_start = resource.getrusage(resource.RUSAGE_SELF)
        cpu_user_s = max(0.0, ru_start.ru_utime - self._probe_user_s)
        cpu_sys_s = max(0.0, ru_start.ru_stime - self._probe_sys_s)
        self._step += 1
        drain = _drain_fields(drain_timers)

        collected = _timed_collect()

        objs = gc.get_objects()
        gc_objects = len(objs)
        bytes_total = (
            _bytes_total([*objs, *_chunk_body_roots()]) if self.count_bytes else None
        )
        class_counts: Counter[str] = Counter()
        read_stores = []
        for obj in objs:
            name = type(obj).__name__
            if name in TRACKED_CLASSES:
                class_counts[tracked_name(type(obj))] += 1
                if name == "SharedReadStores":
                    read_stores.append(obj)
        read_store_stats = {
            "count": sum(len(pool) for pool in read_stores),
            "bytes": sum(pool.retained_bytes() for pool in read_stores),
        }
        del objs, read_stores

        os_stats = self._osinfo.process_stats() if self._osinfo is not None else {}
        threads_map = self._osinfo.thread_cpu() if self._osinfo is not None else None
        with self._lock:
            http_creations = dict(sorted(self._http_creations.items()))

        payload = {
            "step": self._step,
            "pid": os.getpid(),
            "traced": self.traced,
            "phys_footprint_mib": os_stats.get("footprint_mb"),
            "resident_mib": os_stats.get("rss_mb"),
            "threads": len(threads_map) if threads_map is not None else None,
            "open_fds": _server_fds(_probe_hooks.open_fd_count(), self.own_fds),
            "gc_objects": gc_objects,
            "bytes_total": bytes_total,
            "chunk_body_pool_bytes": _chunk_body_pool_bytes(),
            **collected,
            "cpu_user_s": round(cpu_user_s, 4),
            "cpu_sys_s": round(cpu_sys_s, 4),
            "cpu_total_s": round(cpu_user_s + cpu_sys_s, 4),
            "http_client_creations": http_creations,
            "class_counts": dict(sorted(class_counts.items())),
            "read_stores": read_store_stats,
            "idle_unload_applied": _idle_unload_applied,
            **drain,
            **self._collect_traced(),
        }
        if relief:
            payload["phys_footprint_after_relief_mib"] = self._footprint_after_relief()
        ru_end = resource.getrusage(resource.RUSAGE_SELF)
        self._probe_user_s += max(0.0, ru_end.ru_utime - ru_start.ru_utime)
        self._probe_sys_s += max(0.0, ru_end.ru_stime - ru_start.ru_stime)
        return payload


# A pipe the driver writes a byte to after each request. The probe's thread sleeps on it, so the
# measured server spends no CPU on the probe while nothing is asked (a poll every 20 ms did).
DOORBELL = "doorbell"


def serve_snapshots(probe: SharedProbe, control_dir: Path) -> None:
    doorbell = control_dir / DOORBELL
    os.mkfifo(doorbell)
    # Read-write, so the open does not wait for a writer and a ring never finds no reader.
    bell = os.open(doorbell, os.O_RDWR)
    probe.own_fds += 1

    def loop() -> None:
        answered: set[str] = set()
        while True:
            answer_requests(probe, control_dir, answered)
            os.read(bell, 4096)

    threading.Thread(target=loop, name="perf-shared-probe", daemon=True).start()


def ring(control_dir: Path) -> None:
    """Wake the probe serving ``control_dir`` to answer the requests written there."""
    try:
        bell = os.open(control_dir / DOORBELL, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        if error.errno not in {errno.ENOENT, errno.ENXIO}:
            raise
        # No probe has opened its doorbell yet; it answers every request there once it has.
        return
    try:
        os.write(bell, b"\0")
    except BlockingIOError:
        pass  # A full pipe wakes the probe already.
    finally:
        os.close(bell)


def answer_requests(probe: SharedProbe, control_dir: Path, answered: set[str]) -> None:
    for request in sorted(control_dir.glob("request-*.json")):
        if request.name in answered:
            continue
        try:
            options = json.loads(request.read_text())
        except (OSError, ValueError):
            continue
        answered.add(request.name)
        try:
            payload = (
                probe.collect()
                if options.get("collect_only")
                else probe.take_snapshot(
                    relief=bool(options.get("relief")),
                    drain_timers=bool(options.get("drain_timers")),
                )
            )
        except Exception as error:
            payload = {"error": f"snapshot failed: {type(error).__name__}: {error}"}
        target = control_dir / request.name.replace("request-", "snapshot-")
        partial = target.with_suffix(".partial")
        partial.write_text(json.dumps(payload))
        os.replace(partial, target)


_active: SharedProbe | None = None
# Whether the unload delay reached a subagent's limits: None when none was asked for, False
# until a build that has the limit builds one.
_idle_unload_applied: bool | None = None


def _limit_idle_child_unload(seconds: str | None) -> None:
    """Set how long a settled subagent stays loaded, in a build that has that limit.

    The app server has no setting for it; a build without the limit, or without the module
    that builds it, is left as it is, and snapshots report ``idle_unload_applied`` False.
    """
    global _idle_unload_applied
    if not seconds:
        return
    if _idle_unload_applied is None:
        _idle_unload_applied = False
    try:
        from mistralai_vibe_local_harness.vibe._subagents import _configuration

        original = _configuration._adapter_limits
    except (ImportError, AttributeError):
        return
    if getattr(original, "limits_idle_unload", False):
        return

    def limits(adapter: Any) -> Any:
        global _idle_unload_applied
        result = original(adapter)
        if "idle_child_unload_s" in type(result).model_fields:
            _idle_unload_applied = True
            return result.model_copy(update={"idle_child_unload_s": float(seconds)})
        return result

    limits.limits_idle_unload = True  # type: ignore[attr-defined]
    _configuration._adapter_limits = limits


def _shorten_resident_min_idle() -> None:
    min_idle = os.environ.get("VIBE_SHARED_PROBE_RESIDENT_MIN_IDLE_S")
    if not min_idle:
        return
    from vibe.app_server import _resident_sessions

    _resident_sessions.RESIDENT_MIN_IDLE_S = float(min_idle)
    _resident_sessions.RESIDENT_RECHECK_S = float(min_idle)


def install_from_env() -> SharedProbe | None:
    global _active
    control = os.environ.get("VIBE_SHARED_PROBE_DIR")
    if not control:
        return None
    _shorten_resident_min_idle()
    _limit_idle_child_unload(os.environ.get("VIBE_SHARED_PROBE_SUBAGENT_IDLE_UNLOAD_S"))
    if _active is None:
        traced = os.environ.get("VIBE_SHARED_PROBE_TRACED") == "1"
        count_bytes = os.environ.get("VIBE_SHARED_PROBE_BYTES") == "1"
        _active = SharedProbe(traced=traced, count_bytes=count_bytes)
        _active.install()
        serve_snapshots(_active, Path(control))
    return _active
