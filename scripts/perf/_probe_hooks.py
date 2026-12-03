"""Shared low-overhead hooks used by ``counters.py`` and ``shared_probe.py``."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from types import ModuleType
from typing import Any
import weakref

HTTP_MODULES = frozenset({"httpx", "httpx2"})
HTTP_CLASSES = ("AsyncClient", "Client")


def open_fd_count() -> int | None:
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        try:
            return max(0, len(os.listdir(fd_dir)) - 1)
        except OSError:
            continue
    return None


class PostImportLoader(importlib.abc.Loader):
    def __init__(
        self, wrapped: importlib.abc.Loader, on_load: Callable[[ModuleType], None]
    ) -> None:
        self._wrapped = wrapped
        self._on_load = on_load

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        return self._wrapped.create_module(spec)

    def exec_module(self, module: ModuleType) -> None:
        self._wrapped.exec_module(module)
        self._on_load(module)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class PostImportFinder(importlib.abc.MetaPathFinder):
    def __init__(
        self, names: frozenset[str], on_load: Callable[[ModuleType], None]
    ) -> None:
        self._names = names
        self._on_load = on_load
        self._in_progress: set[str] = set()

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname not in self._names or fullname in self._in_progress:
            return None
        self._in_progress.add(fullname)
        try:
            spec = importlib.util.find_spec(fullname)
        finally:
            self._in_progress.discard(fullname)
        if spec is None or spec.loader is None:
            return None
        spec.loader = PostImportLoader(spec.loader, self._on_load)
        return spec


_http_watchers: weakref.WeakSet[Any] = weakref.WeakSet()
_http_hook_installed = False


def _patch_http_module(module: ModuleType) -> None:
    mod_name = module.__name__
    for cls_name in HTTP_CLASSES:
        cls = getattr(module, cls_name, None)
        if cls is None or getattr(cls, "_vibe_perf_http_wrapped", False):
            continue
        orig_init = cls.__init__
        label = f"{mod_name}.{cls_name}"

        def _make_init(orig: Callable[..., Any], key: str) -> Callable[..., Any]:
            def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
                result = orig(self, *args, **kwargs)
                for watcher in list(_http_watchers):
                    with suppress(Exception):
                        watcher._on_http_client_created(key)
                return result

            return _wrapped

        cls.__init__ = _make_init(orig_init, label)
        cls._vibe_perf_http_wrapped = True


def register_http_watcher(watcher: Any) -> None:
    global _http_hook_installed
    _http_watchers.add(watcher)
    for name in HTTP_MODULES:
        if (module := sys.modules.get(name)) is not None:
            _patch_http_module(module)
    if not _http_hook_installed:
        sys.meta_path.insert(0, PostImportFinder(HTTP_MODULES, _patch_http_module))
        _http_hook_installed = True
