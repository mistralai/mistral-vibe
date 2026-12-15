"""The Session pins a target Session keeps, in ``target/pins.json``.

Every pin is kept, as a local Session keeps them: the agent and approval policy,
which the app server applies itself, and the model, its thinking level and the
model catalogue, so a reopened Session derives the model it ran rather than the
current default, which a model write would otherwise send to it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading

from mistralai_vibe_local_harness.vibe._storage import PluginLockV1, SessionPin
from vibe.utils.io import FileSignature, atomic_replace, file_signature, file_write_lock

_PINS = Path("target") / "pins.json"
_INSTRUCTIONS_AGENT = "instructions_agent"
"""The ``pins.json`` key of the agent a Session's instructions were built for,
saved only while it runs another agent (``TargetSessionPins.instructions_agent``)."""
_PLUGIN_LOCK = Path("target") / "plugins.json"
_KEPT = tuple(SessionPin)
_PINS_CACHE_MAX = 64
_PINS_CACHE_LOCK = threading.Lock()
_PINS_CACHE: dict[
    Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]
] = {}


def evict_target_pins_cache(session_dir: Path) -> None:
    with _PINS_CACHE_LOCK:
        _PINS_CACHE.pop(session_dir / _PINS, None)


def _store_target_pins_cache(
    path: Path,
    sig: FileSignature,
    pins: dict[SessionPin, str | None],
    instructions_agent: str | None,
    cache: dict[
        Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]
    ] = _PINS_CACHE,
) -> None:
    with _PINS_CACHE_LOCK:
        if sig is None:
            cache.pop(path, None)
            return
        if cache is _PINS_CACHE and len(cache) >= _PINS_CACHE_MAX and path not in cache:
            cache.pop(next(iter(cache)))
        cache[path] = (sig, dict(pins), instructions_agent)


def _refresh_target_pins_cache(
    path: Path, pins: dict[SessionPin, str | None], instructions_agent: str | None
) -> None:
    _store_target_pins_cache(path, file_signature(path), pins, instructions_agent)


def read_target_pins(
    session_dir: Path,
    *,
    cache: dict[
        Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]
    ] = _PINS_CACHE,
) -> dict[SessionPin, str | None]:
    """The pins saved in ``session_dir``; None for each pin it lacks."""
    return _read_saved(session_dir, cache)[0]


def _read_saved(
    session_dir: Path,
    cache: dict[
        Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]
    ] = _PINS_CACHE,
) -> tuple[dict[SessionPin, str | None], str | None]:
    """The pins and the instructions agent saved in ``session_dir``."""
    path = session_dir / _PINS
    sig = file_signature(path)
    if sig is None:
        with _PINS_CACHE_LOCK:
            cache.pop(path, None)
        return dict.fromkeys(SessionPin), None
    with _PINS_CACHE_LOCK:
        cached = cache.get(path)
        if cached is None or cached[0] != sig:
            cached = _PINS_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            cache[path] = cached
        else:
            cached = None
    if cached is not None:
        if cache is not _PINS_CACHE:
            _store_target_pins_cache(path, sig, cached[1], cached[2])
        return dict(cached[1]), cached[2]
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        with _PINS_CACHE_LOCK:
            cache.pop(path, None)
        return dict.fromkeys(SessionPin), None
    except OSError:
        return dict.fromkeys(SessionPin), None
    try:
        saved = json.loads(raw)
    except ValueError:
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    pins = dict.fromkeys(SessionPin)
    for pin in _KEPT:
        value = saved.get(pin.value)
        if isinstance(value, str):
            pins[pin] = value
    agent = saved.get(_INSTRUCTIONS_AGENT)
    instructions_agent = agent if isinstance(agent, str) else None
    _store_target_pins_cache(path, sig, pins, instructions_agent, cache)
    if cache is not _PINS_CACHE:
        _store_target_pins_cache(path, sig, pins, instructions_agent)
    return pins, instructions_agent


def copy_session_record(source_dir: Path, fork_dir: Path, relative: Path) -> None:
    """Copy the ``relative`` file of a Session's folder to its fork's, if saved."""
    try:
        raw = (source_dir / relative).read_bytes()
    except FileNotFoundError:
        return
    path = fork_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def copy_target_pins(source_dir: Path, fork_dir: Path) -> None:
    """Give a fork the pins its source saved, so it reopens on what it ran."""
    copy_session_record(source_dir, fork_dir, _PINS)
    evict_target_pins_cache(fork_dir)


def read_target_plugin_lock(session_dir: Path) -> PluginLockV1 | None:
    """The plugin lock saved in ``session_dir``, or None if none was saved."""
    path = session_dir / _PLUGIN_LOCK
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return PluginLockV1.model_validate_json(raw)
    except ValueError:
        return None


async def write_target_plugin_lock(session_dir: Path, lock: PluginLockV1) -> None:
    """Persist ``lock`` for a started target Session."""
    path = session_dir / _PLUGIN_LOCK
    async with file_write_lock(path):
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await atomic_replace(path, lock.model_dump_json())


def copy_target_plugin_lock(source_dir: Path, fork_dir: Path) -> None:
    """Give a fork the plugin lock its source saved."""
    copy_session_record(source_dir, fork_dir, _PLUGIN_LOCK)


class TargetSessionPins:
    """One target Session's pins, written once the Session has started."""

    def __init__(
        self,
        session_dir: Path,
        saved: dict[SessionPin, str | None] | None,
        instructions_agent: str | None = None,
    ) -> None:
        """``saved`` is what a started Session saved; None for a new Session."""
        self._path = session_dir / _PINS
        self._values = dict.fromkeys(SessionPin) if saved is None else saved
        # What ``pins.json`` holds; None until the Session has started.
        self._written = None if saved is None else dict(saved)
        self._instructions_agent = instructions_agent
        # What ``pins.json`` holds of it: a failed write leaves them apart.
        self._instructions_agent_written = instructions_agent

    @classmethod
    async def load(cls, session_dir: Path, *, create: bool) -> TargetSessionPins:
        if create:
            return cls(session_dir, None)
        return cls(session_dir, *await asyncio.to_thread(_read_saved, session_dir))

    @property
    def instructions_agent(self) -> str | None:
        """The agent the Session's instructions were built for, while it runs
        another one; None when they were built for the agent it runs.
        """
        return self._instructions_agent

    async def persist_instructions_agent(self, agent: str | None) -> None:
        async with file_write_lock(self._path):
            # Held even when its write fails, as what the Session's
            # instructions are built for; the next call writes it again.
            self._instructions_agent = agent
            if agent == self._instructions_agent_written:
                return
            if self._written is not None:
                await self._write(self._values)

    def get(self, pin: SessionPin) -> str | None:
        return self._values[pin]

    async def persist(self, pin: SessionPin, value: str) -> bool:
        if pin not in _KEPT:
            return False
        async with file_write_lock(self._path):
            values = {**self._values, pin: value}
            if self._written is None:
                changed = values != self._values
                self._values = values
                return changed
            # A pin a failed write left out is written again.
            if values == self._written:
                return False
            await self._write(values)
            self._values = self._written = values
        return True

    async def save_started(self) -> None:
        """Write the pins picked before the Session started."""
        async with file_write_lock(self._path):
            self._written = dict.fromkeys(SessionPin)
            if self._values != self._written:
                await self._write(self._values)
                self._written = dict(self._values)

    async def _write(self, values: dict[SessionPin, str | None]) -> None:
        saved = {
            pin.value: value for pin in _KEPT if (value := values[pin]) is not None
        }
        instructions_agent = self._instructions_agent
        if instructions_agent is not None:
            saved[_INSTRUCTIONS_AGENT] = instructions_agent
        await atomic_replace(self._path, json.dumps(saved))
        self._instructions_agent_written = instructions_agent
        await asyncio.to_thread(
            _refresh_target_pins_cache, self._path, values, instructions_agent
        )


__all__ = [
    "TargetSessionPins",
    "copy_session_record",
    "copy_target_pins",
    "evict_target_pins_cache",
    "read_target_pins",
]
