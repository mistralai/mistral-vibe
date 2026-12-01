"""Optional, local runtime only: wall time of a few well-known methods of the local harness.

When ``mistralai_vibe_local_harness`` is importable, the methods named in ``TARGETS`` are wrapped
as their module is imported (a meta-path hook), or at once if it already is. A target that does
not exist in this build is skipped, so the same probe runs on any build. Async methods are timed
from call to return, awaits included.
"""

# ruff: noqa: TID252 - the site shim loads this package under a private name

from __future__ import annotations

from collections.abc import Callable, Sequence
import functools
import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import sys
import threading
import time
from types import ModuleType
from typing import Any

from ._loop import Shared

_MARK = "_vibe_perf_span"
_H = "mistralai_vibe_local_harness.vibe"
TARGETS: dict[str, dict[str, str]] = {
    f"{_H}._storage": {
        "load": "store.load",
        "write_generation": "store.write_generation",
        "append_record": "store.append_record",
    },
    f"{_H}._host": {"resume": "host.resume", "read": "host.read", "_list": "host.list"},
    f"{_H}._session_catalog": {
        "_refresh": "catalog.refresh",
        "_sweep": "catalog.sweep",
    },
    f"{_H}._runtime": {
        "compact_context": "runtime.compact_context",
        "fold_idle_journal": "runtime.fold_idle_journal",
    },
}


def available() -> bool:
    try:
        return importlib.util.find_spec("mistralai_vibe_local_harness") is not None
    except (ImportError, ValueError):
        return False


class _Loader(importlib.abc.Loader):
    def __init__(
        self, inner: importlib.abc.Loader, patch: Callable[[ModuleType], None]
    ) -> None:
        self._inner = inner
        self._patch = patch

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        return self._inner.create_module(spec)

    def exec_module(self, module: ModuleType) -> None:
        self._inner.exec_module(module)
        try:
            self._patch(module)
        except Exception as exc:
            sys.stderr.write(
                f"vibe perf probe: spans for {module.__name__} skipped: {exc!r}\n"
            )


class _Finder(importlib.abc.MetaPathFinder):
    def __init__(
        self, targets: dict[str, dict[str, str]], patch: Callable[[ModuleType], None]
    ) -> None:
        self._targets = targets
        self._patch = patch

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname not in self._targets:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                if spec.loader is not None:
                    spec.loader = _Loader(spec.loader, self._patch)
                return spec
        return None


class SpanWatch:
    def __init__(
        self, shared: Shared, targets: dict[str, dict[str, str]] | None = None
    ) -> None:
        self.shared = shared
        self.targets = TARGETS if targets is None else targets
        self._stats: dict[str, list[float]] = {}
        self._prev: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._finder: _Finder | None = None
        self._undo: list[Callable[[], None]] = []
        self.patched: list[str] = []

    def install(self) -> None:
        self._finder = _Finder(self.targets, self._patch_module)
        sys.meta_path.insert(0, self._finder)
        for name in self.targets:
            module = sys.modules.get(name)
            if module is not None:
                self._patch_module(module)

    def uninstall(self) -> None:
        if self._finder in sys.meta_path:
            sys.meta_path.remove(self._finder)
        for undo in reversed(self._undo):
            undo()
        self._undo.clear()

    def _add(self, name: str, t0: float, on_loop: bool) -> None:
        s = time.perf_counter() - t0
        with self._lock:
            c = self._stats.get(name)
            if c is None:
                c = self._stats[name] = [0, 0.0, 0.0, 0, 0.0]
            c[0] += 1
            c[1] += s
            c[2] = max(c[2], s)
            if on_loop:
                c[3] += 1
                c[4] += s

    def _wrap(self, fn: Callable[..., Any], name: str) -> Callable[..., Any]:
        shared = self.shared
        add = self._add
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_span(*args: Any, **kwargs: Any) -> Any:
                on_loop = threading.get_ident() == shared.loop_ident
                t0 = time.perf_counter()
                try:
                    return await fn(*args, **kwargs)
                finally:
                    add(name, t0, on_loop)

            setattr(async_span, _MARK, True)
            return async_span

        @functools.wraps(fn)
        def span(*args: Any, **kwargs: Any) -> Any:
            on_loop = threading.get_ident() == shared.loop_ident
            t0 = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                add(name, t0, on_loop)

        setattr(span, _MARK, True)
        return span

    def _patch_module(self, module: ModuleType) -> None:
        wanted = self.targets.get(module.__name__, {})
        owners: list[Any] = [module]
        owners += [
            obj
            for obj in vars(module).values()
            if inspect.isclass(obj) and obj.__module__ == module.__name__
        ]
        for owner in owners:
            for attr, span in wanted.items():
                fn = vars(owner).get(attr)
                if not inspect.isfunction(fn) or getattr(fn, _MARK, False):
                    continue
                if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
                    continue
                setattr(owner, attr, self._wrap(fn, span))
                self._undo.append(functools.partial(setattr, owner, attr, fn))
                self.patched.append(
                    f"{module.__name__}.{getattr(owner, '__qualname__', '')}.{attr}"
                )

    @staticmethod
    def _render(
        stats: dict[str, list[float]], prev: dict[str, list[float]]
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, c in stats.items():
            p = prev.get(name, [0, 0.0, 0.0, 0, 0.0])
            n = int(c[0] - p[0])
            if n:
                out[name] = {
                    "n": n,
                    "total_ms": round((c[1] - p[1]) * 1000, 3),
                    "max_ms": round(c[2] * 1000, 3),
                    "loop_n": int(c[3] - p[3]),
                    "loop_ms": round((c[4] - p[4]) * 1000, 3),
                }
        return out

    def interval(self) -> dict[str, Any]:
        with self._lock:
            cur = {k: list(v) for k, v in self._stats.items()}
            for c in self._stats.values():
                c[2] = 0.0
        out = self._render(cur, self._prev)
        self._prev = cur
        return out

    def totals(self) -> dict[str, Any]:
        with self._lock:
            return {
                name: {
                    "n": int(c[0]),
                    "total_ms": round(c[1] * 1000, 3),
                    "loop_ms": round(c[4] * 1000, 3),
                }
                for name, c in self._stats.items()
            }
