"""In-process probe for the shared-resources benchmark.

Installed inside the app server before ``main()`` starts via ``install_from_env()``.
Never enables ``tracemalloc`` unless ``traced=True`` so primary footprint and CPU
measurements stay undistorted.
"""

from __future__ import annotations

from collections import Counter
import ctypes
import gc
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
            else:
                ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            return None
        if self._osinfo is None:
            return None
        return self._osinfo.process_stats().get("footprint_mb")

    def take_snapshot(self, *, relief: bool = False) -> dict[str, Any]:
        ru_start = resource.getrusage(resource.RUSAGE_SELF)
        cpu_user_s = max(0.0, ru_start.ru_utime - self._probe_user_s)
        cpu_sys_s = max(0.0, ru_start.ru_stime - self._probe_sys_s)
        self._step += 1

        gc_t0 = time.monotonic()
        gc.collect()
        gc_collect_ms = round((time.monotonic() - gc_t0) * 1000, 2)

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
            "open_fds": _probe_hooks.open_fd_count(),
            "gc_objects": gc_objects,
            "bytes_total": bytes_total,
            "chunk_body_pool_bytes": _chunk_body_pool_bytes(),
            "gc_collect_ms": gc_collect_ms,
            "cpu_user_s": round(cpu_user_s, 4),
            "cpu_sys_s": round(cpu_sys_s, 4),
            "cpu_total_s": round(cpu_user_s + cpu_sys_s, 4),
            "http_client_creations": http_creations,
            "class_counts": dict(sorted(class_counts.items())),
            "read_stores": read_store_stats,
            **self._collect_traced(),
        }
        if relief:
            payload["phys_footprint_after_relief_mib"] = self._footprint_after_relief()
        ru_end = resource.getrusage(resource.RUSAGE_SELF)
        self._probe_user_s += max(0.0, ru_end.ru_utime - ru_start.ru_utime)
        self._probe_sys_s += max(0.0, ru_end.ru_stime - ru_start.ru_stime)
        return payload


def serve_snapshots(probe: SharedProbe, control_dir: Path) -> None:
    def loop() -> None:
        answered: set[str] = set()
        while True:
            answer_requests(probe, control_dir, answered)
            time.sleep(0.02)

    threading.Thread(target=loop, name="perf-shared-probe", daemon=True).start()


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
            payload = probe.take_snapshot(relief=bool(options.get("relief")))
        except Exception as error:
            payload = {"error": f"snapshot failed: {type(error).__name__}: {error}"}
        target = control_dir / request.name.replace("request-", "snapshot-")
        partial = target.with_suffix(".partial")
        partial.write_text(json.dumps(payload))
        os.replace(partial, target)


_active: SharedProbe | None = None


def _limit_idle_child_unload(seconds: str | None) -> None:
    """Set how long a settled subagent stays loaded, in a build that has that limit.

    The app server has no setting for it; a build without the limit, or without the module
    that builds it, is left as it is.
    """
    if not seconds:
        return
    try:
        from mistralai_vibe_local_harness.vibe._subagents import _configuration

        original = _configuration._adapter_limits
    except (ImportError, AttributeError):
        return
    if getattr(original, "limits_idle_unload", False):
        return

    def limits(adapter: Any) -> Any:
        result = original(adapter)
        if "idle_child_unload_s" in type(result).model_fields:
            return result.model_copy(update={"idle_child_unload_s": float(seconds)})
        return result

    limits.limits_idle_unload = True  # type: ignore[attr-defined]
    _configuration._adapter_limits = limits


def install_from_env() -> SharedProbe | None:
    global _active
    control = os.environ.get("VIBE_SHARED_PROBE_DIR")
    if not control:
        return None
    _limit_idle_child_unload(os.environ.get("VIBE_SHARED_PROBE_SUBAGENT_IDLE_UNLOAD_S"))
    if _active is None:
        traced = os.environ.get("VIBE_SHARED_PROBE_TRACED") == "1"
        count_bytes = os.environ.get("VIBE_SHARED_PROBE_BYTES") == "1"
        _active = SharedProbe(traced=traced, count_bytes=count_bytes)
        _active.install()
        serve_snapshots(_active, Path(control))
    return _active
