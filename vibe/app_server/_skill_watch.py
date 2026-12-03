"""OS file events on sessions' skill folders, so new skills need no /reload.

One OS watch per process covers every session's skill folders: each watch
holds a worker thread, and on macOS even a flat watch receives every event
below its folder. Parents that could grow a skill folder or a ``skills.toml``
are polled with a few stats instead.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
import stat
from typing import NamedTuple

import watchfiles

from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.harness_files._paths import (
    GLOBAL_AGENTS_SKILLS_DIR,
    GLOBAL_SKILLS_DIR,
)
from vibe.core.paths import VIBE_HOME
from vibe.observability.logging import logger

SKILL_WATCH_DEBOUNCE_MS = 300
SKILL_WATCH_POLL_S = 1.0
# Re-reads the roots of a session that has no folder to watch or poll yet.
SKILL_WATCH_IDLE_POLL_S = 5.0
SKILL_WATCH_RETRY_INITIAL_S = 1.0
SKILL_WATCH_RETRY_MAX_S = 60.0

_SKILL_FILE = "SKILL.md"
_REGISTRY_MANIFEST = "skills.toml"
_SKILLS_DIR_NAME = "skills"
_CONFIG_DIR_NAMES = frozenset({".vibe", ".agents"})
_GROWN_NAMES = (_REGISTRY_MANIFEST, _SKILLS_DIR_NAME, *sorted(_CONFIG_DIR_NAMES))


class SkillWatchRoots(NamedTuple):
    recursive: list[Path]
    polled: list[Path]
    # Configured ``skill_paths`` not created yet, polled like the parents.
    awaited: list[Path]


def skill_watch_roots(
    harness_files: HarnessFilesManager, configured: Iterable[Path] = ()
) -> SkillWatchRoots:
    """``project_roots`` already excludes untrusted ones."""
    recursive: list[Path] = []
    configured = [path.expanduser() for path in configured]
    awaited = [path.resolve() for path in configured if not path.is_dir()]
    polled = [path.parent for path in configured if not path.is_dir()]
    candidates = [*configured]
    for root in harness_files.project_roots:
        polled.append(root)
        for config_dir in _CONFIG_DIR_NAMES:
            polled.append(root / config_dir)
            candidates.append(root / config_dir / _SKILLS_DIR_NAME)
    if "user" in harness_files.sources:
        polled.extend([VIBE_HOME.path, GLOBAL_AGENTS_SKILLS_DIR.path.parent])
        candidates.extend([GLOBAL_SKILLS_DIR.path, GLOBAL_AGENTS_SKILLS_DIR.path])
    for candidate in candidates:
        if candidate.is_dir():
            recursive.append(candidate.resolve())
    watched = set(recursive)
    # Not cached: a link retargeted since must be watched at its target.
    polled = [
        resolved
        for path in dict.fromkeys(polled)
        if path.is_dir() and (resolved := path.resolve()) not in watched
    ]
    return SkillWatchRoots(recursive, polled, awaited)


def is_skill_change(
    path: str, recursive: Iterable[Path], awaited: Iterable[Path] = ()
) -> bool:
    changed = Path(path)
    if changed.name in {_SKILL_FILE, _REGISTRY_MANIFEST}:
        return True
    if changed.name in _CONFIG_DIR_NAMES or changed.name == _SKILLS_DIR_NAME:
        return True
    if changed in awaited:
        return True
    return any(changed.parent == root for root in recursive)


type _StatKey = tuple[str, int, int] | None


@dataclass(eq=False)
class _Watcher:
    read_roots: Callable[[], SkillWatchRoots]
    roots: SkillWatchRoots = field(default_factory=lambda: SkillWatchRoots([], [], []))
    read_at: float = 0.0
    signature: tuple[_StatKey, ...] | None = None
    error: BaseException | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    # What ``changed`` was set for: a change to report, roots to read again.
    dirty: bool = False
    stale: bool = False
    # Reads started: only the latest one's result is kept.
    reads: int = 0

    def polled_paths(self) -> list[Path]:
        return _polled_paths(self.roots)

    def wants(self, path: str) -> bool:
        changed = Path(path)
        return any(
            changed.is_relative_to(root) for root in self.roots.recursive
        ) and is_skill_change(path, self.roots.recursive, self.roots.awaited)

    def is_idle(self) -> bool:
        return not (self.roots.recursive or self.roots.polled or self.roots.awaited)

    def mark_changed(self) -> None:
        self.dirty = True
        self.changed.set()

    def fail(self, error: BaseException) -> None:
        self.error = error
        self.changed.set()


def _polled_paths(roots: SkillWatchRoots) -> list[Path]:
    return [
        *(folder / name for folder in roots.polled for name in _GROWN_NAMES),
        *roots.awaited,
        *roots.recursive,
    ]


def _signature(roots: SkillWatchRoots) -> tuple[_StatKey, ...]:
    return tuple(_stat_key(path) for path in _polled_paths(roots))


def _stat_key(path: Path) -> _StatKey:
    """A folder counts by identity, not mtime, which moves on any new entry."""
    try:
        info = path.stat()
    except OSError:
        return None
    if stat.S_ISDIR(info.st_mode):
        return ("folder", info.st_dev, info.st_ino)
    return ("file", info.st_mtime_ns, info.st_size)


class SharedSkillWatch:
    """The process's one OS watch over every session's skill folders."""

    def __init__(
        self,
        *,
        debounce_ms: int = SKILL_WATCH_DEBOUNCE_MS,
        poll_s: float = SKILL_WATCH_POLL_S,
        idle_poll_s: float = SKILL_WATCH_IDLE_POLL_S,
    ) -> None:
        self._debounce_ms = debounce_ms
        self._idle_poll_s = idle_poll_s
        self._tick_s = min(poll_s, idle_poll_s)
        self._watchers: set[_Watcher] = set()
        # What the OS watch should cover, and what it covers while it runs.
        self._target: list[Path] = []
        self._watching: list[Path] = []
        self._root_keys: dict[Path, _StatKey] = {}
        self._missing_roots: set[Path] = set()
        self._rewatch = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._change_listeners: list[Callable[[Path | None], None]] = []

    def on_change(self, listener: Callable[[Path | None], None]) -> None:
        self._change_listeners.append(listener)

    def notify_change(self, path: Path | None = None) -> None:
        for listener in self._change_listeners:
            try:
                listener(path)
            except Exception:
                logger.warning("Skill watch change listener failed", exc_info=True)

    @property
    def watching(self) -> tuple[Path, ...]:
        return tuple(self._watching)

    async def changes(
        self, roots: Callable[[], SkillWatchRoots]
    ) -> AsyncGenerator[None]:
        """Yield once per debounced batch of changes; ``roots`` is re-read after each."""
        watcher = _Watcher(roots)
        await self._read(watcher)
        self._watchers.add(watcher)
        self._follow_paths()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run(), name="vibe-shared-skill-watch"
            )
        try:
            while True:
                await watcher.changed.wait()
                watcher.changed.clear()
                if watcher.stale and watcher.error is None:
                    watcher.stale = False
                    await self._read(watcher)
                    self._follow_paths()
                if watcher.error is not None:
                    raise RuntimeError(
                        "The skill folder watch failed"
                    ) from watcher.error
                if not watcher.dirty:
                    continue
                watcher.dirty = False
                yield
                await self._read(watcher)
                self._follow_paths()
        finally:
            self._watchers.discard(watcher)
            self._follow_paths()

    def reread(self, roots: Callable[[], SkillWatchRoots]) -> bool:
        """Have the subscription that reads ``roots`` read them again, in a
        thread, and follow them, reporting no change for it.

        False when no subscription reads them, such as while one starts or
        waits to retry: the caller subscribes afresh.
        """
        for watcher in self._watchers:
            if watcher.read_roots == roots:
                watcher.stale = True
                watcher.changed.set()
                return True
        return False

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _read(self, watcher: _Watcher) -> bool:
        """Whether the roots changed; a failed read fails only that session.

        Reads can overlap (an idle poll's and a re-read's): a read started
        later saw the newer roots, so an earlier one that ends after it is
        dropped.
        """
        watcher.reads += 1
        read = watcher.reads
        watcher.read_at = asyncio.get_running_loop().time()

        def read_roots_and_signature() -> tuple[SkillWatchRoots, tuple[_StatKey, ...]]:
            roots = watcher.read_roots()
            return roots, _signature(roots)

        try:
            roots, signature = await asyncio.to_thread(read_roots_and_signature)
        except Exception as error:
            if read != watcher.reads:
                return False
            watcher.roots = SkillWatchRoots([], [], [])
            watcher.signature = None
            watcher.fail(error)
            return False
        if read != watcher.reads or roots == watcher.roots:
            return False
        watcher.roots = roots
        watcher.signature = signature
        return True

    def _follow_paths(self) -> None:
        """Restart the OS watch only when the set of watched folders changes."""
        if self._watched_paths() != self._target:
            self._rewatch.set()

    def _watched_paths(self) -> list[Path]:
        """Folders the last poll found deleted are left out: some OS watches
        refuse a missing folder.
        """
        return sorted({
            root
            for watcher in self._watchers
            for root in watcher.roots.recursive
            if root not in self._missing_roots
        })

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        retry_at = 0.0
        delay = SKILL_WATCH_RETRY_INITIAL_S
        try:
            while self._watchers:
                await self._poll()
                self._target = self._watched_paths()
                # Cleared only now: the poll asks for a restart onto the very
                # target taken here, which must not stop the watch it starts.
                self._rewatch.clear()
                if not self._target or loop.time() < retry_at:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self._rewatch.wait(), self._tick_s)
                    continue
                try:
                    await self._watch(self._target)
                except Exception:
                    # Sessions keep their polled folders meanwhile; failing them
                    # would make each one retry a watch the others share.
                    logger.warning(
                        "Skill folder watch failed; retrying in %ss",
                        delay,
                        exc_info=True,
                    )
                    retry_at = loop.time() + delay
                    delay = min(delay * 2, SKILL_WATCH_RETRY_MAX_S)
                    continue
                delay = SKILL_WATCH_RETRY_INITIAL_S
        except asyncio.CancelledError:
            raise
        except Exception as error:
            for watcher in self._watchers:
                watcher.fail(error)
        finally:
            self._target = []

    async def _watch(self, paths: list[Path]) -> None:
        try:
            async for changes in watchfiles.awatch(
                *paths,
                debounce=self._debounce_ms,
                recursive=True,
                rust_timeout=max(1, int(self._tick_s * 1000)),
                yield_on_timeout=True,
                stop_event=self._rewatch,
                ignore_permission_denied=True,
            ):
                self._watching = paths
                seen_paths: set[str] = set()
                for _change, path in changes:
                    if path not in seen_paths:
                        seen_paths.add(path)
                        self.notify_change(Path(path))
                    for watcher in self._watchers:
                        if watcher.wants(path):
                            watcher.mark_changed()
                await self._poll()
        finally:
            self._watching = []

    async def _poll(self) -> None:
        now = asyncio.get_running_loop().time()
        changed = False
        for watcher in list(self._watchers):
            if watcher.is_idle() and now - watcher.read_at >= self._idle_poll_s:
                # A folder that appeared may already hold skills.
                if await self._read(watcher):
                    watcher.mark_changed()
                    changed = True
        polled = {path for watcher in self._watchers for path in watcher.polled_paths()}
        keys = await asyncio.to_thread(
            lambda: {path: _stat_key(path) for path in polled}
        )
        for watcher in self._watchers:
            paths = watcher.polled_paths()
            if any(path not in keys for path in paths):
                continue
            signature = tuple(keys[path] for path in paths)
            if watcher.signature is not None and signature != watcher.signature:
                watcher.mark_changed()
                changed = True
            watcher.signature = signature
        if changed:
            self.notify_change(None)
        recursive = {
            root
            for watcher in self._watchers
            for root in watcher.roots.recursive
            if root in keys
        }
        self._missing_roots = {root for root in recursive if keys[root] is None}
        roots = {root: keys[root] for root in recursive if keys[root] is not None}
        # An OS watch can stay on a watched folder that was replaced.
        if any(
            path in self._root_keys and self._root_keys[path] != key
            for path, key in roots.items()
        ):
            self._rewatch.set()
        self._root_keys = roots
        self._follow_paths()
