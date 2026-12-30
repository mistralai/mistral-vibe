"""Deterministic work counters for an app-server process.

Install inside the process under test before the app server starts, with
``install_from_env()`` (see its docstring) or ``Counters(...).install()``. It
reads no runtime internals except the ``local:`` counters below, so the same
counts compare the local and the target runtime.

Counts, per event kind and per path pattern (relative to ``home``, id-like
segments replaced by ``{id}``):

- file opens for reading and writing, renames/replaces (with the bytes moved
  into place), removals, directory listings and fsyncs;
- process spawns and forks, by program and subcommand;
- ``probe:<name>``: what a runtime reports itself with
  ``sys.audit("vibe.perf.count", name, amount)``, a no-op unless a probe listens;
- local runtime only, under ``local:``: session store reads from its
  ``Session store read`` DEBUG line, by kind (``full``/``tail``) and caller, with
  their bytes;
- the same events again under ``loop:`` when they ran on an event-loop thread;
- event-loop stalls longer than a threshold, from a timer each loop runs
  (wall time: reported, not deterministic).

Each counter keeps its top callers: the innermost frames of the app server and
runtime packages. A driver asks for snapshots by writing
``<control_dir>/request-<n>.json``; the process answers with
``<control_dir>/snapshot-<n>.json``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
import gc
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import sys
import sysconfig
import threading
import time
import tracemalloc
from types import FrameType
from typing import Any
import weakref

try:
    from scripts.perf import _probe_hooks
except ImportError:
    import _probe_hooks  # type: ignore[no-redef]

STORE_LOGGER = "mistralai_vibe_local_harness.vibe._storage"
PROBE_EVENT = "vibe.perf.count"
HTTP_CLIENT_COUNTER = "probe:http_client_created"
_STORE_READ = re.compile(
    r"Session store read session=\S+ kind=(?P<kind>\S+) bytes=(?P<bytes>\d+)"
    r" caller=(?P<caller>\S+)(?P<outcome>.*)"
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ID_RUN = re.compile(
    r"(?<![A-Za-z])(?:tmp[a-z0-9_]{6,}|[0-9a-f]*[0-9][0-9a-f]*)(?![A-Za-z])"
)
_ID_RUNS = re.compile(r"\{id\}(?:[-_.]\{id\})+")
_SHARD = re.compile(r"[0-9a-f]{2}")
_TEMP_SUFFIX = re.compile(r"(\.[A-Za-z0-9_-]{6,})?\.(tmp|temp|partial)$")
_MKSTEMP = re.compile(r"(\..+\.[A-Za-z]{2,5})\.[a-z0-9_]{8}")
_PYTHON = re.compile(r"python[\d.]*")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_STDLIB_DIRS = tuple({
    sysconfig.get_paths()["stdlib"],
    sysconfig.get_paths()["platstdlib"],
})
_CALLER_DEPTH = 3
_TICK_S = 0.01
_SOURCE_PACKAGES = ("vibe", "mistralai_vibe_local_harness", "mistralai.vibe.harness")


def root_prefixes(roots: dict[str, Path]) -> list[tuple[str, str]]:
    """Each root as written and as resolved: audit events carry paths as the
    process wrote them, through a symlink or through its target.
    """
    return [
        (label, form)
        for label, root in roots.items()
        for form in dict.fromkeys((os.path.abspath(root), os.path.realpath(root)))
    ]


def path_pattern(path: str, prefixes: list[tuple[str, str]]) -> str:
    """``label:relative/pattern`` for the first of ``root_prefixes`` that
    ``path`` is under, else ``external``.
    """
    resolved = os.path.abspath(path)
    for label, prefix in prefixes:
        if resolved == prefix or resolved.startswith(prefix + os.sep):
            relative = resolved[len(prefix) + 1 :]
            parts = [_segment_pattern(part) for part in relative.split(os.sep) if part]
            return f"{label}:{'/'.join(parts) or '.'}"
    return "external"


def _segment_pattern(segment: str) -> str:
    mkstemp = _MKSTEMP.fullmatch(segment)
    if mkstemp:
        return f"{mkstemp[1]}.{{tmp}}"
    stripped = _TEMP_SUFFIX.sub("", segment)
    if stripped != segment:
        return f"{_segment_pattern(stripped)}.{{tmp}}" if stripped else "{tmp}"
    if _SHARD.fullmatch(segment):
        return "{id}"
    segment = _ID_RUN.sub("{id}", _UUID.sub("{id}", segment))
    return _ID_RUNS.sub("{id}", segment)


def program_of(args: Any, executable: Any = None) -> str:
    """``git status`` for ``git -C x status --short``; the program's name otherwise."""
    argv = [os.fsdecode(a) for a in args] if isinstance(args, list | tuple) else []
    if not argv and isinstance(args, str | bytes):
        argv = os.fsdecode(args).split()
    program = os.path.basename(
        os.fsdecode(executable) if executable else (argv[0] if argv else "?")
    )
    if program in _SHELLS:
        return "{shell}"
    if _PYTHON.fullmatch(program):
        return "python"
    if program != "git":
        return program
    skip = False
    for arg in argv[1:]:
        if skip:
            skip = False
            continue
        if arg in _GIT_VALUE_OPTIONS:
            skip = True
            continue
        if not arg.startswith("-"):
            return f"git {arg}"
    return "git"


class _Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.counts: Counter[str] = Counter()
        self.callers: dict[str, Counter[str]] = {}

    def add(self, key: str, amount: int, caller: str | None) -> None:
        with self.lock:
            self.counts[key] += amount
            if caller is not None:
                self.callers.setdefault(key, Counter())[caller] += amount


class Counters:
    def __init__(
        self,
        roots: dict[str, Path],
        *,
        stall_threshold_s: float = 0.1,
        source_roots: tuple[Path, ...] = (),
    ) -> None:
        self.roots = root_prefixes(roots)
        self.stall_threshold_s = stall_threshold_s
        self.source_roots = tuple(
            str(r.resolve()) for r in source_roots or _package_dirs()
        )
        self._store = _Store()
        self._inside = threading.local()
        self._stalls: list[dict[str, Any]] = []
        self._loop_runs: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, int] = (
            weakref.WeakKeyDictionary()
        )
        self._this_file = os.path.abspath(__file__)
        self._probe_cpu_s = 0.0

    def install(self) -> None:
        sys.addaudithook(self._audit)
        self._wrap_fsync()
        self._mark_popen_launches()
        self._watch_http_clients()
        self._watch_store_reads()
        self._track_loops()

    def snapshot(self) -> dict[str, Any]:
        ru_start = resource.getrusage(resource.RUSAGE_SELF)
        start_cpu_s = ru_start.ru_utime + ru_start.ru_stime
        cpu_ms = round(max(0.0, start_cpu_s - self._probe_cpu_s) * 1000)
        with self._store.lock:
            counts = dict(self._store.counts)
            callers = {k: dict(v) for k, v in self._store.callers.items()}
            stalls = [dict(stall) for stall in self._stalls]
        gc.collect()
        traced = (
            tracemalloc.get_traced_memory()[0] if tracemalloc.is_tracing() else None
        )
        result = {
            "counts": counts,
            "callers": callers,
            "stalls": stalls,
            "gc_objects": len(gc.get_objects()),
            "traced_bytes": traced,
            "cpu_ms": cpu_ms,
            "open_fds": _probe_hooks.open_fd_count(),
        }
        ru_end = resource.getrusage(resource.RUSAGE_SELF)
        self._probe_cpu_s += max(0.0, (ru_end.ru_utime + ru_end.ru_stime) - start_cpu_s)
        return result

    def _audit(self, event: str, args: tuple[Any, ...]) -> None:
        handler = _AUDITED.get(event)
        if handler is None or getattr(self._inside, "active", False):
            return
        self._inside.active = True
        try:
            handler(self, args)
        except Exception:
            pass
        finally:
            self._inside.active = False

    def _count(self, key: str, amount: int = 1) -> None:
        caller = self._caller(sys._getframe(1))
        self._store.add(key, amount, caller)
        if _on_event_loop():
            self._store.add(f"loop:{key}", amount, caller)

    def pattern(self, path: str) -> str:
        return path_pattern(path, self.roots)

    def _caller(
        self, frame: FrameType | None, skip_file: str | None = None
    ) -> str | None:
        """The innermost ``_CALLER_DEPTH`` source frames, innermost first."""
        chain: list[str] = []
        start = frame
        while frame is not None and len(chain) < _CALLER_DEPTH:
            filename = frame.f_code.co_filename
            if (
                filename != self._this_file
                and not filename.startswith(_STDLIB_DIRS)
                and not filename.startswith("<")
                and filename.startswith(self.source_roots)
                and filename != skip_file
            ):
                chain.append(
                    f"{self._short(filename)}:{frame.f_lineno} {frame.f_code.co_name}"
                )
            frame = frame.f_back
        if not chain and skip_file is not None:
            return self._caller(start, None)
        return " < ".join(chain) or None

    def _short(self, filename: str) -> str:
        for root in self.source_roots:
            if filename.startswith(root):
                return os.path.relpath(filename, os.path.dirname(root))
        return filename

    def _on_open(self, args: tuple[Any, ...]) -> None:
        """``open`` raises its own event (with a mode), then ``os.open`` (with
        none) when its ``opener`` calls it for the same path and flags: count
        the opening once, by the first.
        """
        path, mode, flags = args
        opening = getattr(self._inside, "opening", None)
        self._inside.opening = None
        if not isinstance(path, str | bytes | os.PathLike):
            return
        path = os.fsdecode(path)
        if mode is None and opening == (path, flags):
            return
        if mode is not None:
            self._inside.opening = (path, flags)
        pattern = self.pattern(path)
        if pattern == "external":
            return
        writes = any(c in (mode or "") for c in "wax+") or bool(
            (flags or 0) & _WRITE_FLAGS
        )
        if not writes and os.path.isdir(path):
            self._count(f"open_dir:{pattern}")
            return
        if not writes:
            self._count(f"open_read:{pattern}")
            self._count(f"bytes_opened_read:{pattern}", _size(path))
            return
        self._count(f"open_write:{pattern}")

    def _on_rename(self, args: tuple[Any, ...]) -> None:
        source, destination = os.fsdecode(args[0]), os.fsdecode(args[1])
        pattern = self.pattern(destination)
        if pattern == "external":
            return
        self._count(f"replace:{pattern}")
        self._count(f"bytes_replaced:{pattern}", _size(source))

    def _on_remove(self, args: tuple[Any, ...]) -> None:
        pattern = self.pattern(os.fsdecode(args[0]))
        if pattern != "external":
            self._count(f"remove:{pattern}")

    def _on_listdir(self, args: tuple[Any, ...]) -> None:
        if not args or not isinstance(args[0], str | bytes | os.PathLike):
            return
        pattern = self.pattern(os.fsdecode(args[0]))
        if pattern != "external":
            self._count(f"listdir:{pattern}")

    def _on_popen(self, args: tuple[Any, ...]) -> None:
        executable, argv = args[0], args[1]
        self._count(f"spawn:{program_of(argv, executable)}")

    def _on_posix_spawn(self, args: tuple[Any, ...]) -> None:
        if getattr(self._inside, "popen", False):
            return
        self._count(f"spawn:{program_of(args[1], args[0])}")

    def _on_probe(self, args: tuple[Any, ...]) -> None:
        name, amount = args
        self._count(f"probe:{name}", int(amount))

    def _on_fork(self, _args: tuple[Any, ...]) -> None:
        self._count("fork")

    def _on_system(self, args: tuple[Any, ...]) -> None:
        self._count(f"spawn:{program_of(args[0])}")

    def _wrap_fsync(self) -> None:
        fsync = os.fsync

        def counting_fsync(fd: Any) -> None:
            number = fd if isinstance(fd, int) else fd.fileno()
            path = _fd_path(number)
            pattern = self.pattern(path) if path else "external"
            if pattern != "external":
                self._count(f"fsync:{pattern}")
            fsync(fd)

        os.fsync = counting_fsync

    def _mark_popen_launches(self) -> None:
        """``subprocess.Popen`` raises its own event, then ``os.posix_spawn``
        when it takes that path: count the launch once, by the first.
        """
        execute_child = subprocess.Popen._execute_child  # type: ignore[attr-defined]
        inside = self._inside

        def marked_execute_child(popen: Any, *args: Any, **kwargs: Any) -> None:
            outer = getattr(inside, "popen", False)
            inside.popen = True
            try:
                execute_child(popen, *args, **kwargs)
            finally:
                inside.popen = outer

        subprocess.Popen._execute_child = marked_execute_child  # type: ignore[attr-defined]

    def _watch_http_clients(self) -> None:
        _probe_hooks.register_http_watcher(self)

    def _on_http_client_created(self, _label: str) -> None:
        caller = self._caller(sys._getframe(2))
        self._store.add(HTTP_CLIENT_COUNTER, 1, caller)

    def _watch_store_reads(self) -> None:
        counters = self

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                match = _STORE_READ.match(record.getMessage())
                if match is None:
                    return
                outcome = match["outcome"].strip() or "ok"
                key = f"local:store_read:{match['kind']}:{match['caller']}"
                if outcome != "ok":
                    key += f":{outcome.split('=')[0]}"
                caller = counters._caller(sys._getframe(1), skip_file=record.pathname)
                counters._store.add(key, 1, caller)
                counters._store.add(
                    f"local:store_read_bytes:{match['kind']}",
                    int(match["bytes"]),
                    caller,
                )

        logger = logging.getLogger(STORE_LOGGER)
        logger.addHandler(_Handler(level=logging.DEBUG))
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        parent = logging.getLogger(STORE_LOGGER.rsplit(".", 1)[0])

        class _Forward(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.levelno >= logging.INFO:
                    parent.handle(record)

        logger.addHandler(_Forward())

    def _track_loops(self) -> None:
        run_forever = asyncio.BaseEventLoop.run_forever
        counters = self

        def tracking_run_forever(loop: asyncio.BaseEventLoop) -> None:
            counters.watch_loop(loop)
            run_forever(loop)

        asyncio.BaseEventLoop.run_forever = tracking_run_forever  # type: ignore[method-assign]

    def watch_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Time ``loop`` from now until it stops: a tick every ``_TICK_S`` that
        wakes up ``stall_threshold_s`` late or more is a stall that long. Call it
        each time the loop starts running; time spent stopped is not counted.
        """
        run = self._loop_runs.get(loop, 0) + 1
        self._loop_runs[loop] = run
        loop.call_soon(self._tick, loop, run, time.monotonic())

    def _tick(self, loop: asyncio.AbstractEventLoop, run: int, due: float) -> None:
        if self._loop_runs.get(loop) != run:
            return
        now = time.monotonic()
        late = now - due
        if late >= self.stall_threshold_s:
            with self._store.lock:
                self._stalls.append({"seconds": round(late, 3)})
        loop.call_later(_TICK_S, self._tick, loop, run, now + _TICK_S)


_AUDITED: dict[str, Callable[[Counters, tuple[Any, ...]], None]] = {
    "open": Counters._on_open,
    "os.rename": Counters._on_rename,
    "os.remove": Counters._on_remove,
    "os.rmdir": Counters._on_remove,
    "os.listdir": Counters._on_listdir,
    "os.scandir": Counters._on_listdir,
    "subprocess.Popen": Counters._on_popen,
    "os.posix_spawn": Counters._on_posix_spawn,
    "os.fork": Counters._on_fork,
    "os.system": Counters._on_system,
    PROBE_EVENT: Counters._on_probe,
}


def _package_dirs() -> tuple[Path, ...]:
    dirs = []
    for name in _SOURCE_PACKAGES:
        try:
            spec = importlib.util.find_spec(name)
        except ImportError:
            continue
        if spec is not None and spec.submodule_search_locations:
            dirs.extend(Path(location) for location in spec.submodule_search_locations)
    return tuple(dirs)


def _loaded_sources() -> dict[str, str]:
    """Where each app-server or runtime package this process imported lives."""
    return {
        name: str(getattr(sys.modules[name], "__file__", None))
        for name in _SOURCE_PACKAGES
        if name in sys.modules
    }


def _on_event_loop() -> bool:
    return asyncio._get_running_loop() is not None


def _size(path: str) -> int:
    """A regular file's size; 0 for a directory, whose size depends on the file system."""
    try:
        status = os.stat(path)
    except OSError:
        return 0
    return status.st_size if stat.S_ISREG(status.st_mode) else 0


def _fd_path(fd: int) -> str | None:
    if sys.platform == "darwin":
        import fcntl

        try:
            raw = fcntl.fcntl(fd, 50, b"\0" * 1024)  # F_GETPATH
        except OSError:
            return None
        return raw.split(b"\0", 1)[0].decode(errors="replace")
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def serve_snapshots(counters: Counters, control_dir: Path) -> None:
    """Answer snapshot requests in ``control_dir`` until the process exits."""

    def loop() -> None:
        answered: set[str] = set()
        while True:
            answer_requests(counters, control_dir, answered)
            time.sleep(0.02)

    threading.Thread(target=loop, name="perf-counters-control", daemon=True).start()


def answer_requests(counters: Counters, control_dir: Path, answered: set[str]) -> None:
    """Answer each new ``request-<n>.json`` with ``snapshot-<n>.json``.

    Writers must put a request in place atomically (write elsewhere, then
    rename): a request that does not parse yet is read again on the next call.
    A request that is not a JSON object is answered with an ``error``.
    """
    for request in sorted(control_dir.glob("request-*.json")):
        if request.name in answered:
            continue
        try:
            command = json.loads(request.read_text())
        except (OSError, ValueError):
            continue
        answered.add(request.name)
        if not isinstance(command, dict):
            snapshot: dict[str, Any] = {"error": "a request must be a JSON object"}
        else:
            if command.get("tracemalloc") == "start" and not tracemalloc.is_tracing():
                tracemalloc.start()
            try:
                snapshot = counters.snapshot()
            except Exception as error:
                snapshot = {
                    "error": f"snapshot failed: {type(error).__name__}: {error}"
                }
            else:
                snapshot["pid"] = os.getpid()
                snapshot["sources"] = _loaded_sources()
        target = control_dir / request.name.replace("request-", "snapshot-")
        partial = target.with_suffix(".partial")
        partial.write_text(json.dumps(snapshot))
        os.replace(partial, target)


_active: Counters | None = None


def start(
    roots: dict[str, Path],
    control_dir: Path | None = None,
    *,
    stall_threshold_s: float = 0.1,
) -> Counters:
    """Count from now on in this process; answer snapshot requests in
    ``control_dir`` when given. Starting twice returns the running counters.
    """
    global _active
    if _active is None:
        _active = Counters(roots, stall_threshold_s=stall_threshold_s)
        _active.install()
        if control_dir is not None:
            serve_snapshots(_active, control_dir)
    return _active


def snapshot() -> dict[str, Any]:
    if _active is None:
        raise RuntimeError("counters.start() was not called in this process")
    return _active.snapshot()


def install_from_env() -> Counters | None:
    """Start when ``VIBE_PERF_COUNTERS_DIR`` is set: the control directory.
    ``VIBE_PERF_ROOTS`` names the roots paths are counted under, as
    ``label=path,...``; ``VIBE_PERF_STALL_S`` sets the stall threshold.
    """
    control = os.environ.get("VIBE_PERF_COUNTERS_DIR")
    if not control:
        return None
    roots = {}
    for item in os.environ.get("VIBE_PERF_ROOTS", "").split(","):
        if "=" in item:
            label, path = item.split("=", 1)
            roots[label] = Path(path)
    return start(
        roots,
        Path(control),
        stall_threshold_s=float(os.environ.get("VIBE_PERF_STALL_S", "0.1")),
    )
