"""In-process probe for the shared-resources benchmark.

Installed inside the app server before ``main()`` starts via ``install_from_env()``.
Never enables ``tracemalloc`` unless ``traced=True`` so primary footprint and CPU
measurements stay undistorted.
"""

from __future__ import annotations

from collections import Counter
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
})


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


class SharedProbe:
    def __init__(self, *, traced: bool = False) -> None:
        self.traced = traced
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

    def take_snapshot(self) -> dict[str, Any]:
        ru_start = resource.getrusage(resource.RUSAGE_SELF)
        cpu_user_s = max(0.0, ru_start.ru_utime - self._probe_user_s)
        cpu_sys_s = max(0.0, ru_start.ru_stime - self._probe_sys_s)
        self._step += 1

        gc_t0 = time.monotonic()
        gc.collect()
        gc_collect_ms = round((time.monotonic() - gc_t0) * 1000, 2)

        objs = gc.get_objects()
        gc_objects = len(objs)
        class_counts = Counter(
            type(obj).__name__ for obj in objs if type(obj).__name__ in TRACKED_CLASSES
        )
        del objs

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
            "gc_collect_ms": gc_collect_ms,
            "cpu_user_s": round(cpu_user_s, 4),
            "cpu_sys_s": round(cpu_sys_s, 4),
            "cpu_total_s": round(cpu_user_s + cpu_sys_s, 4),
            "http_client_creations": http_creations,
            "class_counts": dict(sorted(class_counts.items())),
            **self._collect_traced(),
        }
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
            json.loads(request.read_text())
        except (OSError, ValueError):
            continue
        answered.add(request.name)
        try:
            payload = probe.take_snapshot()
        except Exception as error:
            payload = {"error": f"snapshot failed: {type(error).__name__}: {error}"}
        target = control_dir / request.name.replace("request-", "snapshot-")
        partial = target.with_suffix(".partial")
        partial.write_text(json.dumps(payload))
        os.replace(partial, target)


_active: SharedProbe | None = None


def install_from_env() -> SharedProbe | None:
    global _active
    control = os.environ.get("VIBE_SHARED_PROBE_DIR")
    if not control:
        return None
    if _active is None:
        traced = os.environ.get("VIBE_SHARED_PROBE_TRACED") == "1"
        _active = SharedProbe(traced=traced)
        _active.install()
        serve_snapshots(_active, Path(control))
    return _active
