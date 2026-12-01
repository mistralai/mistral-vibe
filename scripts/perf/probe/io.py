"""Python-level file I/O by coarse file kind, and on the loop thread.

Counted through audit hooks where CPython has an event (``open``, ``os.rename`` (both rename and
replace), ``os.remove``, ``subprocess.Popen``, ``os.fork``, ``os.forkpty``, ``os.posix_spawn``) and
through thin wrappers where it has none: ``open``/``io.open`` build the usual buffered/text stack
over a counting ``io.FileIO`` subclass, and ``os.open``, ``os.read``, ``os.write``, ``os.pipe``,
``os.close``, ``os.fsync``, ``os.fdatasync`` and ``fcntl.fcntl(F_FULLFSYNC)`` are wrapped.

I/O done by native code (C or Rust extensions, sqlite) is not seen here; the process feature's
disk counters are the authoritative totals.

A file's kind comes from its name (``kind_of``): the lower-case suffix (``json``, ``jsonl``,
``toml``, ...) after dropping temporary-file markers, an all-caps bare name as is (``CURRENT``),
``sqlite-wal``/``sqlite-shm``/``sqlite-journal``, ``dev`` for device files, ``(none)`` otherwise.
Descriptors not opened by a path are ``stdio``, ``pipe`` or ``fd?``.
"""

# ruff: noqa: TID252 - the site shim loads this package under a private name

from __future__ import annotations

import builtins
from collections.abc import Callable
import functools
import io
import os
import re
import sys
import threading
import time
from typing import Any, cast

from ._loop import Shared

FIELDS = (
    "write_bytes",
    "writes",
    "read_bytes",
    "reads",
    "fsyncs",
    "fsync_ms",
    "replaces",
    "removes",
    "opens",
)
_WB, _W, _RB, _R, _FS, _FSMS, _REP, _REM, _OP = range(len(FIELDS))
_SPAWN_EVENTS = ("subprocess.Popen", "os.fork", "os.forkpty", "os.posix_spawn")
_F_FULLFSYNC = 51
_MAX_SUFFIX = 8
_RANDOM_SUFFIX = 6

_TEMP = re.compile(
    r"(\.tmp|\.temp|\.part|~)[^/]*$|[.-][0-9a-f]{8,}$|\.[A-Za-z0-9_]{6,8}\.tmp$"
)


@functools.lru_cache(maxsize=4096)
def _kind_of_str(path: str) -> str:
    if path.startswith("/dev/"):
        return "dev"
    name = path.rsplit("/", 1)[-1]
    for tail in ("-wal", "-shm", "-journal"):
        if name.endswith(tail):
            return "sqlite" + tail
    name = _TEMP.sub("", name).lstrip(".")
    base, dot, ext = name.rpartition(".")
    if dot and base and len(ext) >= _RANDOM_SUFFIX and not ext.isalpha():
        base, dot, ext = base.rpartition(".")
    if (
        dot
        and base
        and 0 < len(ext) <= _MAX_SUFFIX
        and ext.isalnum()
        and not ext.isdigit()
    ):
        return ext.lower()
    if name.isupper():
        return name
    return "(none)"


def kind_of(path: Any) -> str:
    """The coarse kind of a path (str, bytes or path-like)."""
    try:
        return _kind_of_str(os.fsdecode(path))
    except TypeError:
        return "fd?"


_watch: IoWatch | None = None


def _audit(event: str, args: tuple[Any, ...]) -> None:
    watch = _watch
    if watch is None or event not in _AUDITED:
        return
    try:
        watch.on_audit(event, args)
    except Exception:
        pass


_AUDITED = frozenset({"open", "os.rename", "os.remove", *_SPAWN_EVENTS})
_audit_installed = False


class CountingFileIO(io.FileIO):
    """``io.FileIO`` that books raw reads and writes to the active ``IoWatch``."""

    def __init__(
        self,
        file: Any,
        mode: str = "r",
        closefd: bool = True,
        opener: Callable[[str, int], int] | None = None,
    ) -> None:
        super().__init__(file, mode, closefd, opener)
        watch = _watch
        if isinstance(file, int):
            self._probe_kind = watch.fd_kinds.get(file, "fd?") if watch else "fd?"
        else:
            self._probe_kind = kind_of(file)
            if watch is not None:
                watch.fd_kinds[self.fileno()] = self._probe_kind

    def write(self, b: Any) -> int | None:
        n = io.FileIO.write(self, b)
        watch = _watch
        if n and watch is not None:
            watch.bump(self._probe_kind, _WB, n, _W, 1)
        return n

    def read(self, size: int | None = -1) -> bytes | None:
        data = io.FileIO.read(self, size)
        watch = _watch
        if watch is not None and data is not None:
            watch.bump(self._probe_kind, _RB, len(data), _R, 1)
        return data

    def readall(self) -> bytes:
        data = io.FileIO.readall(self)
        watch = _watch
        if watch is not None:
            watch.bump(self._probe_kind, _RB, len(data), _R, 1)
        return data

    def readinto(self, buffer: Any) -> int | None:
        n = io.FileIO.readinto(self, buffer)
        watch = _watch
        if watch is not None and n is not None:
            watch.bump(self._probe_kind, _RB, n, _R, 1)
        return n

    def close(self) -> None:
        watch = _watch
        if watch is not None and not self.closed and self.closefd:
            watch.fd_kinds.pop(self.fileno(), None)
        io.FileIO.close(self)


def _check_args(
    file: Any, mode: str, buffering: int, encoding: Any, errors: Any, newline: Any
) -> tuple[Any, str]:
    """``io.open``'s argument checks; returns the file and the raw ``FileIO`` mode."""
    if not isinstance(file, int):
        file = os.fspath(file)
    for value, name, kinds in (
        (file, "file", (str, bytes, int)),
        (mode, "mode", (str,)),
        (buffering, "buffering", (int,)),
        (encoding, "encoding", (str, type(None))),
        (errors, "errors", (str, type(None))),
    ):
        if not isinstance(value, kinds):
            raise TypeError(
                f"open() argument {name!r} must be {kinds[0].__name__}, not {type(value).__name__}"
            )
    modes = set(mode)
    if modes - set("axrwb+t") or len(mode) > len(modes):
        raise ValueError(f"invalid mode: {mode!r}")
    access = [c for c in "xrwa" if c in modes]
    binary = "b" in modes
    if "t" in modes and binary:
        raise ValueError("can't have text and binary mode at once")
    if len(access) != 1:
        raise ValueError("must have exactly one of create/read/write/append mode")
    for value, name in (
        (encoding, "an encoding"),
        (errors, "an errors"),
        (newline, "a newline"),
    ):
        if binary and value is not None:
            raise ValueError(f"binary mode doesn't take {name} argument")
    if binary and buffering == 1:
        import warnings

        warnings.warn(
            "line buffering (buffering=1) isn't supported in binary mode, the default buffer"
            " size will be used",
            RuntimeWarning,
            3,
        )
    return file, access[0] + ("+" if "+" in modes else "")


def counting_open(
    file: Any,
    mode: str = "r",
    buffering: int = -1,
    encoding: str | None = None,
    errors: str | None = None,
    newline: str | None = None,
    closefd: bool = True,
    opener: Callable[[str, int], int] | None = None,
) -> Any:
    """``io.open`` with the same checks and stack, over ``CountingFileIO``."""
    file, raw_mode = _check_args(file, mode, buffering, encoding, errors, newline)
    binary = "b" in mode
    raw = CountingFileIO(file, raw_mode, closefd, opener=opener)
    result: Any = raw
    try:
        line_buffering = buffering == 1 or (buffering < 0 and raw.isatty())
        if buffering == 1 or buffering < 0:
            buffering = _buffer_size(raw)
        if buffering == 0:
            if binary:
                return result
            raise ValueError("can't have unbuffered text I/O")
        if "+" in raw_mode:
            buffer: Any = io.BufferedRandom(raw, buffering)
        elif raw_mode == "r":
            buffer = io.BufferedReader(cast(Any, raw), buffering)
        else:
            buffer = io.BufferedWriter(raw, buffering)
        result = buffer
        if binary:
            return result
        result = io.TextIOWrapper(
            buffer, io.text_encoding(encoding), errors, newline, line_buffering
        )
        result.mode = mode
        return result
    except BaseException:
        result.close()
        raise


def _buffer_size(raw: io.FileIO) -> int:
    try:
        size = os.fstat(raw.fileno()).st_blksize
    except (OSError, AttributeError):
        return io.DEFAULT_BUFFER_SIZE
    return size if size > 1 else io.DEFAULT_BUFFER_SIZE


class IoWatch:
    """Counts Python-level file I/O; only one is active per process."""

    def __init__(self, shared: Shared, kind: Callable[[Any], str] = kind_of) -> None:
        self.shared = shared
        self.kind = kind
        self.fd_kinds: dict[int, str] = {0: "stdio", 1: "stdio", 2: "stdio"}
        self._lock = threading.Lock()
        self._by_kind: dict[str, list[float]] = {}
        self._on_loop: dict[str, list[float]] = {}
        self._spawns: dict[str, list[int]] = {}
        self._prev: tuple[
            dict[str, list[float]], dict[str, list[float]], dict[str, list[int]]
        ] = ({}, {}, {})
        self._undo: list[Callable[[], None]] = []

    def bump(self, kind: str, i: int, n: float, j: int = -1, m: float = 0) -> None:
        on_loop = threading.get_ident() == self.shared.loop_ident
        with self._lock:
            c = self._by_kind.get(kind)
            if c is None:
                c = self._by_kind[kind] = [0] * len(FIELDS)
            c[i] += n
            if j >= 0:
                c[j] += m
            if on_loop:
                c = self._on_loop.get(kind)
                if c is None:
                    c = self._on_loop[kind] = [0] * len(FIELDS)
                c[i] += n
                if j >= 0:
                    c[j] += m

    def on_audit(self, event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            if args[0] is not None and not isinstance(args[0], int):
                self.bump(self.kind(args[0]), _OP, 1)
        elif event == "os.rename":
            self.bump(self.kind(args[1]), _REP, 1)
        elif event == "os.remove":
            self.bump(self.kind(args[0]), _REM, 1)
        else:
            on_loop = threading.get_ident() == self.shared.loop_ident
            with self._lock:
                c = self._spawns.setdefault(event, [0, 0])
                c[0] += 1
                c[1] += on_loop

    def install(self) -> None:
        global _watch, _audit_installed
        if not _audit_installed:
            sys.addaudithook(_audit)
            _audit_installed = True
        _watch = self
        self._patch(builtins, "open", counting_open)
        self._patch(io, "open", counting_open)
        self._wrap_os()

    def uninstall(self) -> None:
        global _watch
        if _watch is self:
            _watch = None
        for undo in reversed(self._undo):
            undo()
        self._undo.clear()

    def _patch(self, owner: Any, name: str, value: Any) -> None:
        orig = getattr(owner, name)
        setattr(owner, name, value)
        self._undo.append(functools.partial(setattr, owner, name, orig))

    def _fd_kind(self, fd: Any) -> str:
        if not isinstance(fd, int):
            try:
                fd = fd.fileno()
            except (AttributeError, ValueError, OSError):
                return "fd?"
        return self.fd_kinds.get(fd, "fd?")

    def _wrap_os(self) -> None:
        fd_kinds = self.fd_kinds
        bump = self.bump
        kind = self.kind
        orig_open, orig_write, orig_read = os.open, os.write, os.read
        orig_pipe, orig_close, orig_fsync = os.pipe, os.close, os.fsync

        @functools.wraps(orig_open)
        def os_open(
            path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> int:
            fd = orig_open(path, flags, mode, dir_fd=dir_fd)
            fd_kinds[fd] = kind(path)
            return fd

        @functools.wraps(orig_write)
        def os_write(fd: int, data: Any) -> int:
            n = orig_write(fd, data)
            bump(fd_kinds.get(fd, "fd?"), _WB, n, _W, 1)
            return n

        @functools.wraps(orig_read)
        def os_read(fd: int, length: int) -> bytes:
            data = orig_read(fd, length)
            bump(fd_kinds.get(fd, "fd?"), _RB, len(data), _R, 1)
            return data

        @functools.wraps(orig_pipe)
        def os_pipe() -> tuple[int, int]:
            r, w = orig_pipe()
            fd_kinds[r] = fd_kinds[w] = "pipe"
            return r, w

        @functools.wraps(orig_close)
        def os_close(fd: int) -> None:
            fd_kinds.pop(fd, None)
            orig_close(fd)

        def timed_sync(orig: Callable[[Any], None]) -> Callable[[Any], None]:
            @functools.wraps(orig)
            def sync(fd: Any) -> None:
                t0 = time.perf_counter()
                try:
                    orig(fd)
                finally:
                    bump(
                        self._fd_kind(fd),
                        _FS,
                        1,
                        _FSMS,
                        (time.perf_counter() - t0) * 1000,
                    )

            return sync

        self._patch(os, "open", os_open)
        self._patch(os, "write", os_write)
        self._patch(os, "read", os_read)
        self._patch(os, "pipe", os_pipe)
        self._patch(os, "close", os_close)
        self._patch(os, "fsync", timed_sync(orig_fsync))
        if hasattr(os, "fdatasync"):
            self._patch(os, "fdatasync", timed_sync(os.fdatasync))  # pyright: ignore[reportAttributeAccessIssue]
        if sys.platform == "darwin":
            import fcntl

            orig_fcntl = fcntl.fcntl

            @functools.wraps(orig_fcntl)
            def fcntl_(fd: Any, cmd: int, arg: Any = 0, /) -> Any:
                if cmd != _F_FULLFSYNC:
                    return orig_fcntl(fd, cmd, arg)
                t0 = time.perf_counter()
                try:
                    return orig_fcntl(fd, cmd, arg)
                finally:
                    bump(
                        self._fd_kind(fd),
                        _FS,
                        1,
                        _FSMS,
                        (time.perf_counter() - t0) * 1000,
                    )

            self._patch(fcntl, "fcntl", fcntl_)

    def _copy(
        self,
    ) -> tuple[dict[str, list[float]], dict[str, list[float]], dict[str, list[int]]]:
        with self._lock:
            return (
                {k: list(v) for k, v in self._by_kind.items()},
                {k: list(v) for k, v in self._on_loop.items()},
                {k: list(v) for k, v in self._spawns.items()},
            )

    @staticmethod
    def _render(
        cur: dict[str, list[float]], prev: dict[str, list[float]]
    ) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for k, v in cur.items():
            p = prev.get(k)
            d = [a - b for a, b in zip(v, p, strict=True)] if p else v
            if any(d):
                out[k] = {
                    name: round(x, 3) if name == "fsync_ms" else int(x)
                    for name, x in zip(FIELDS, d, strict=True)
                }
        return out

    def interval(self) -> dict[str, Any]:
        cur = self._copy()
        prev = self._prev
        self._prev = cur
        spawns = {
            k: {
                "n": v[0] - prev[2].get(k, [0, 0])[0],
                "on_loop": v[1] - prev[2].get(k, [0, 0])[1],
            }
            for k, v in cur[2].items()
        }
        return {
            "by_kind": self._render(cur[0], prev[0]),
            "on_loop": self._render(cur[1], prev[1]),
            "spawns": {k: v for k, v in spawns.items() if v["n"]},
        }

    def totals(self) -> dict[str, Any]:
        by_kind, on_loop, spawns = self._copy()
        return {
            "by_kind": self._render(by_kind, {}),
            "on_loop": self._render(on_loop, {}),
            "spawns": {k: {"n": v[0], "on_loop": v[1]} for k, v in spawns.items()},
        }
