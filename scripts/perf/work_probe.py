"""Counts the work an app server does, for the ``target_memory`` work pass.

Installed first in the server (``VIBE_PERF_WORK_PROBE=1``), it counts through
``sys.audit("vibe.perf.count", name, amount)``, which ``counters`` turns into ``probe:<name>``
counts: ``json_dumps``, ``json_dump_chars``, ``json_loads``, ``json_load_chars``,
``core_restores`` (the Core rebuilt from a saved record) and ``worker_restores`` (a Session
re-bound to its Runtime). A target that is not there is counted as
``work_probe_missing:<name>``, so the scenario fails on a renamed function instead of
measuring zero.
"""

from __future__ import annotations

from collections.abc import Callable
import functools
import importlib
import json
import os
import sys
import threading
from typing import Any

PROBE_EVENT = "vibe.perf.count"
ENV = "VIBE_PERF_WORK_PROBE"
PROBE_THREAD_PREFIX = "perf-"
TRANSACTION = "mistralai.vibe.harness.runtime.session.transaction"
EXECUTION = "mistralai.vibe.harness.app_server.session.local_execution"
JSON_FUNCTIONS = (
    ("dumps", "json_dumps", "json_dump_chars"),
    ("loads", "json_loads", "json_load_chars"),
)


def _emit(name: str, amount: int = 1) -> None:
    sys.audit(PROBE_EVENT, name, amount)


def _length(value: object) -> int:
    return len(value) if isinstance(value, str | bytes | bytearray) else 0


def _first(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    return args[0] if args else next(iter(kwargs.values()), None)


def _count_json() -> None:
    for function, calls, chars in JSON_FUNCTIONS:
        original = getattr(json, function)
        dumping = function == "dumps"

        def counting(
            *args: Any,
            _original: Callable[..., Any] = original,
            _calls: str = calls,
            _chars: str = chars,
            _dumping: bool = dumping,
            **kwargs: Any,
        ) -> Any:
            result = _original(*args, **kwargs)
            if threading.current_thread().name.startswith(PROBE_THREAD_PREFIX):
                return result
            _emit(_calls)
            _emit(_chars, _length(result if _dumping else _first(args, kwargs)))
            return result

        setattr(json, function, counting)


class _CountingCore:
    """The Core class as the transaction module sees it, counting ``restore``."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._real(*args, **kwargs)

    def restore(self, *args: Any, **kwargs: Any) -> Any:
        _emit("core_restores")
        return self._real.restore(*args, **kwargs)


def _count_core_restores() -> None:
    module = importlib.import_module(TRANSACTION)
    core = module.HarnessSession
    if not callable(getattr(core, "restore", None)):
        raise AttributeError(f"{core!r} has no restore to count")
    module.__dict__["HarnessSession"] = _CountingCore(core)


def _count_worker_restores() -> None:
    cls = importlib.import_module(EXECUTION).LocalSessionExecution
    original = cls.restore

    @functools.wraps(original)
    async def counting(self: Any, *args: Any, **kwargs: Any) -> Any:
        _emit("worker_restores")
        return await original(self, *args, **kwargs)

    cls.restore = counting


TARGETS: dict[str, Callable[[], None]] = {
    "json": _count_json,
    "core_restores": _count_core_restores,
    "worker_restores": _count_worker_restores,
}


def install() -> None:
    for name, apply in TARGETS.items():
        try:
            apply()
        except (ImportError, AttributeError):
            _emit(f"work_probe_missing:{name}")


def install_from_env() -> None:
    if os.environ.get(ENV) != "1":
        return
    import counters

    counters.install_from_env()
    install()
