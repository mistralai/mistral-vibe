"""The Session pins a target Session keeps, in ``target/pins.json``.

Every pin is kept, as a local Session keeps them: the agent and approval policy,
which the app server applies itself, and the model, its thinking level and the
model catalogue, so a reopened Session derives the model it ran rather than the
current default, which a model write would otherwise send to it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import threading

from mistralai_vibe_local_harness.vibe._storage import PluginLockV1, SessionPin
from vibe.utils.io import (
    FileSignature,
    FileStat,
    atomic_replace,
    file_signature,
    file_write_lock,
)

_PINS = Path("target") / "pins.json"
_INSTRUCTIONS_AGENT = "instructions_agent"
"""The ``pins.json`` key of the agent a Session's instructions were built for,
saved only while it runs another agent (``TargetSessionPins.instructions_agent``)."""
_MCP_NAMESPACES_KEY = "mcp_namespaces"
_PLUGIN_LOCK = Path("target") / "plugins.json"
_KEPT = tuple(SessionPin)
_PINS_CACHE_MAX = 64
_PINS_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class _TargetPinsRecord:
    pins: dict[SessionPin, str | None]
    mcp_namespaces: dict[str, str]
    instructions_agent: str | None = None
    agent_pin_unreadable: bool = False
    mcp_namespaces_unreadable: bool = False
    scalar_only: bool = False


_PINS_CACHE: dict[Path, tuple[FileSignature, _TargetPinsRecord]] = {}


def evict_target_pins_cache(session_dir: Path) -> None:
    with _PINS_CACHE_LOCK:
        _PINS_CACHE.pop(session_dir / _PINS, None)


def _store_target_pins_cache(
    path: Path, sig: FileSignature, record: _TargetPinsRecord
) -> None:
    with _PINS_CACHE_LOCK:
        if sig is None:
            _PINS_CACHE.pop(path, None)
            return
        existing = _PINS_CACHE.get(path)
        if (
            record.scalar_only
            and existing is not None
            and existing[0] == sig
            and not existing[1].scalar_only
        ):
            return
        if len(_PINS_CACHE) >= _PINS_CACHE_MAX and path not in _PINS_CACHE:
            _PINS_CACHE.pop(next(iter(_PINS_CACHE)))
        _PINS_CACHE[path] = (
            sig,
            _TargetPinsRecord(
                pins=dict(record.pins),
                mcp_namespaces=dict(record.mcp_namespaces),
                instructions_agent=record.instructions_agent,
                agent_pin_unreadable=record.agent_pin_unreadable,
                mcp_namespaces_unreadable=record.mcp_namespaces_unreadable,
                scalar_only=record.scalar_only,
            ),
        )


def _refresh_target_pins_cache(path: Path, record: _TargetPinsRecord) -> None:
    _store_target_pins_cache(path, file_signature(path), record)


def _parse_mcp_namespaces(saved: dict[object, object]) -> tuple[dict[str, str], bool]:
    if _MCP_NAMESPACES_KEY not in saved:
        # Older pins.json files did not carry MCP namespaces.
        return {}, False
    raw = saved[_MCP_NAMESPACES_KEY]
    if not isinstance(raw, dict):
        return {}, True
    namespaces: dict[str, str] = {}
    for server_name, namespace in raw.items():
        if (
            not isinstance(server_name, str)
            or not isinstance(namespace, str)
            or not server_name
            or not namespace
        ):
            return {}, True
        namespaces[server_name] = namespace
    return namespaces, False


def _decode_pins_record(raw: str) -> _TargetPinsRecord:
    try:
        saved = json.loads(raw)
    except ValueError:
        return _TargetPinsRecord(
            dict.fromkeys(SessionPin),
            {},
            agent_pin_unreadable=True,
            mcp_namespaces_unreadable=True,
        )
    if not isinstance(saved, dict):
        return _TargetPinsRecord(
            dict.fromkeys(SessionPin),
            {},
            agent_pin_unreadable=True,
            mcp_namespaces_unreadable=True,
        )
    pins = dict.fromkeys(SessionPin)
    agent_pin_unreadable = False
    for pin in _KEPT:
        value = saved.get(pin.value)
        if isinstance(value, str):
            pins[pin] = value
        elif pin is SessionPin.AGENT_NAME and value is not None:
            agent_pin_unreadable = True
    agent = saved.get(_INSTRUCTIONS_AGENT)
    instructions_agent = agent if isinstance(agent, str) else None
    mcp_namespaces, unreadable = _parse_mcp_namespaces(saved)
    return _TargetPinsRecord(
        pins=pins,
        mcp_namespaces=mcp_namespaces,
        instructions_agent=instructions_agent,
        agent_pin_unreadable=agent_pin_unreadable,
        mcp_namespaces_unreadable=unreadable,
    )


def _read_target_pins_record(session_dir: Path) -> _TargetPinsRecord:
    path = session_dir / _PINS
    try:
        st = path.stat()
    except FileNotFoundError:
        with _PINS_CACHE_LOCK:
            _PINS_CACHE.pop(path, None)
        return _TargetPinsRecord(dict.fromkeys(SessionPin), {})
    except OSError:
        return _TargetPinsRecord(
            dict.fromkeys(SessionPin),
            {},
            agent_pin_unreadable=True,
            mcp_namespaces_unreadable=True,
        )
    sig = FileStat(st.st_dev, st.st_ino, st.st_mode, st.st_mtime_ns, st.st_size)
    with _PINS_CACHE_LOCK:
        cached = _PINS_CACHE.get(path)
        if cached is not None and cached[0] == sig and not cached[1].scalar_only:
            return _TargetPinsRecord(
                pins=dict(cached[1].pins),
                mcp_namespaces=dict(cached[1].mcp_namespaces),
                instructions_agent=cached[1].instructions_agent,
                agent_pin_unreadable=cached[1].agent_pin_unreadable,
                mcp_namespaces_unreadable=cached[1].mcp_namespaces_unreadable,
            )
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        with _PINS_CACHE_LOCK:
            _PINS_CACHE.pop(path, None)
        return _TargetPinsRecord(dict.fromkeys(SessionPin), {})
    except OSError:
        return _TargetPinsRecord(
            dict.fromkeys(SessionPin),
            {},
            agent_pin_unreadable=True,
            mcp_namespaces_unreadable=True,
        )
    except UnicodeDecodeError:
        record = _TargetPinsRecord(
            dict.fromkeys(SessionPin),
            {},
            agent_pin_unreadable=True,
            mcp_namespaces_unreadable=True,
        )
    else:
        record = _decode_pins_record(raw)
    _store_target_pins_cache(path, sig, record)
    return record


def read_target_pins(
    session_dir: Path,
    *,
    cache: dict[Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]]
    | None = None,
) -> dict[SessionPin, str | None]:
    """The pins saved in ``session_dir``; None for each pin it lacks."""
    path = session_dir / _PINS
    sig = file_signature(path)
    if sig is None:
        with _PINS_CACHE_LOCK:
            _PINS_CACHE.pop(path, None)
            if cache is not None:
                cache.pop(path, None)
        return dict.fromkeys(SessionPin)
    with _PINS_CACHE_LOCK:
        if cache is not None:
            cached_scalar = cache.get(path)
            if cached_scalar is not None and cached_scalar[0] == sig:
                pins = dict(cached_scalar[1])
                existing = _PINS_CACHE.get(path)
                if existing is None or existing[0] != sig:
                    if len(_PINS_CACHE) >= _PINS_CACHE_MAX and path not in _PINS_CACHE:
                        _PINS_CACHE.pop(next(iter(_PINS_CACHE)))
                    _PINS_CACHE[path] = (
                        sig,
                        _TargetPinsRecord(
                            pins=dict(pins),
                            mcp_namespaces={},
                            instructions_agent=cached_scalar[2],
                            scalar_only=True,
                        ),
                    )
                return pins
        cached_record = _PINS_CACHE.get(path)
        if cached_record is not None and cached_record[0] == sig:
            pins = dict(cached_record[1].pins)
            if cache is not None:
                cache[path] = (sig, dict(pins), cached_record[1].instructions_agent)
            return pins
    record = _read_target_pins_record(session_dir)
    pins = dict(record.pins)
    if cache is not None:
        with _PINS_CACHE_LOCK:
            cached_after = _PINS_CACHE.get(path)
            if cached_after is not None and cached_after[0] == sig:
                cache[path] = (
                    sig,
                    dict(cached_after[1].pins),
                    cached_after[1].instructions_agent,
                )
            elif cached_after is None:
                cache.pop(path, None)
    return pins


def copy_session_record(source_dir: Path, fork_dir: Path, relative: Path) -> None:
    """Copy the ``relative`` file of a Session's folder to its fork's, if saved."""
    try:
        raw = (source_dir / relative).read_bytes()
    except FileNotFoundError:
        return
    path = fork_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def copy_target_pins(
    source_dir: Path,
    fork_dir: Path,
    *,
    extra_mcp_namespaces: Mapping[str, str] | None = None,
) -> None:
    """Give a fork the pins its source saved, so it reopens on what it ran."""
    copy_session_record(source_dir, fork_dir, _PINS)
    evict_target_pins_cache(fork_dir)
    if not extra_mcp_namespaces:
        return
    fork_path = fork_dir / _PINS
    try:
        raw = fork_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        record = _TargetPinsRecord(dict.fromkeys(SessionPin), {})
    except UnicodeDecodeError:
        return
    else:
        record = _decode_pins_record(raw)
        if record.mcp_namespaces_unreadable:
            return
    merged = {**extra_mcp_namespaces, **record.mcp_namespaces}
    if merged == record.mcp_namespaces and fork_path.is_file():
        return
    saved: dict[str, object] = {
        pin.value: value for pin in _KEPT if (value := record.pins[pin]) is not None
    }
    if record.instructions_agent is not None:
        saved[_INSTRUCTIONS_AGENT] = record.instructions_agent
    saved[_MCP_NAMESPACES_KEY] = dict(sorted(merged.items()))
    fork_path.parent.mkdir(parents=True, exist_ok=True)
    fork_path.write_text(json.dumps(saved), encoding="utf-8")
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
        *,
        agent_pin_unreadable: bool = False,
        mcp_namespaces: Mapping[str, str] | None = None,
        mcp_namespaces_unreadable: bool = False,
    ) -> None:
        """``saved`` is what a started Session saved; None for a new Session."""
        self._path = session_dir / _PINS
        self._values = dict.fromkeys(SessionPin) if saved is None else saved
        # What ``pins.json`` holds; None until the Session has started.
        self._written = None if saved is None else dict(saved)
        self._instructions_agent = instructions_agent
        # What ``pins.json`` holds of it: a failed write leaves them apart.
        self._instructions_agent_written = None if saved is None else instructions_agent
        self._instructions_agent_pending = False
        self._agent_pin_unreadable = agent_pin_unreadable
        self._mcp_namespaces = {} if mcp_namespaces is None else dict(mcp_namespaces)
        self._mcp_namespaces_unreadable = mcp_namespaces_unreadable
        self._written_mcp_namespaces: dict[str, str] | None = (
            None
            if saved is None or mcp_namespaces_unreadable
            else dict(self._mcp_namespaces)
        )

    @classmethod
    async def load(cls, session_dir: Path, *, create: bool) -> TargetSessionPins:
        if create:
            return cls(session_dir, None)
        record = await asyncio.to_thread(_read_target_pins_record, session_dir)
        return cls(
            session_dir,
            record.pins,
            record.instructions_agent,
            agent_pin_unreadable=record.agent_pin_unreadable,
            mcp_namespaces=record.mcp_namespaces,
            mcp_namespaces_unreadable=record.mcp_namespaces_unreadable,
        )

    @property
    def saved_agent_pin(self) -> str | None:
        return self._values[SessionPin.AGENT_NAME]

    @property
    def agent_pin_unreadable(self) -> bool:
        return self._agent_pin_unreadable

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
            self._instructions_agent_pending = True
            if self._written is None:
                return
            if self._mcp_namespaces_unreadable:
                await self._recheck_unreadable_locked(allow_missing=True)
            if agent == self._instructions_agent_written:
                self._instructions_agent_pending = False
                return
            await self._write(self._values, self._mcp_namespaces)
            if not self._mcp_namespaces_unreadable:
                self._written_mcp_namespaces = dict(self._mcp_namespaces)

    def get(self, pin: SessionPin) -> str | None:
        return self._values[pin]

    @property
    def mcp_namespaces(self) -> dict[str, str]:
        return dict(self._mcp_namespaces)

    @property
    def persisted_mcp_namespaces(self) -> dict[str, str]:
        return (
            {}
            if self._written_mcp_namespaces is None
            else dict(self._written_mcp_namespaces)
        )

    @property
    def mcp_namespaces_unreadable(self) -> bool:
        return self._mcp_namespaces_unreadable

    async def persist(self, pin: SessionPin, value: str) -> bool:
        if pin not in _KEPT:
            return False
        async with file_write_lock(self._path):
            if self._written is None:
                values = {**self._values, pin: value}
                changed = values != self._values
                self._values = values
                return changed
            if self._mcp_namespaces_unreadable:
                await self._recheck_unreadable_locked(allow_missing=True)
            values = {**self._values, pin: value}
            # A pin a failed write left out is written again.
            if values == self._written:
                return False
            await self._write(values, self._mcp_namespaces)
            self._values = self._written = values
            if not self._mcp_namespaces_unreadable:
                self._written_mcp_namespaces = dict(self._mcp_namespaces)
        return True

    async def _recheck_unreadable_locked(self, *, allow_missing: bool) -> None:
        """Re-read ``pins.json`` under the write lock before rewriting it.

        Prevents a transient read error at load from dropping untouched pins or
        replacing valid on-disk ``mcp_namespaces`` with ``null`` on the next
        write, and refuses to clobber a file that still fails with ``OSError``.
        """
        try:
            raw = await asyncio.to_thread(self._path.read_text, encoding="utf-8")
        except FileNotFoundError:
            if allow_missing:
                return
            raise
        except UnicodeDecodeError:
            return
        record = _decode_pins_record(raw)
        self._values = {
            pin: self._values[pin]
            if self._values[pin] is not None
            else record.pins[pin]
            for pin in SessionPin
        }
        self._written = dict(record.pins)
        self._instructions_agent_written = record.instructions_agent
        if not self._instructions_agent_pending and self._instructions_agent is None:
            self._instructions_agent = record.instructions_agent
        elif self._instructions_agent == self._instructions_agent_written:
            self._instructions_agent_pending = False
        if not record.mcp_namespaces_unreadable:
            self._mcp_namespaces = {**self._mcp_namespaces, **record.mcp_namespaces}
            self._mcp_namespaces_unreadable = False
            self._written_mcp_namespaces = dict(record.mcp_namespaces)

    async def recover_mcp_namespaces(self) -> None:
        """Re-read ``pins.json`` if its MCP namespaces were unreadable at load."""
        if not self._mcp_namespaces_unreadable:
            return
        async with file_write_lock(self._path):
            if self._mcp_namespaces_unreadable:
                await self._recheck_unreadable_locked(allow_missing=False)

    async def persist_mcp_namespaces(self, namespaces: Mapping[str, str]) -> bool:
        async with file_write_lock(self._path):
            if self._mcp_namespaces_unreadable:
                await self._recheck_unreadable_locked(allow_missing=False)
                if self._mcp_namespaces_unreadable:
                    return False
            updated = {**namespaces, **self._mcp_namespaces}
            if updated == self._written_mcp_namespaces:
                self._mcp_namespaces = updated
                return False
            # Before start, persist only MCP namespaces so unstarted SessionPin
            # picks stay in memory until save_started runs.
            started = self._written is not None
            values = self._values if started else dict.fromkeys(SessionPin)
            await self._write(values, updated, include_instructions_agent=started)
            self._mcp_namespaces = updated
            self._written_mcp_namespaces = dict(updated)
        return True

    async def save_started(
        self, *, mcp_namespaces: Mapping[str, str] | None = None
    ) -> None:
        """Write the pins picked before the Session started."""
        async with file_write_lock(self._path):
            if mcp_namespaces:
                self._mcp_namespaces = {**mcp_namespaces, **self._mcp_namespaces}
            self._written = dict.fromkeys(SessionPin)
            if self._written_mcp_namespaces is None:
                self._written_mcp_namespaces = {}
            if (
                self._values != self._written
                or self._mcp_namespaces != self._written_mcp_namespaces
                or self._instructions_agent != self._instructions_agent_written
            ):
                await self._write(self._values, self._mcp_namespaces)
                self._written = dict(self._values)
                self._written_mcp_namespaces = dict(self._mcp_namespaces)

    async def _write(
        self,
        values: dict[SessionPin, str | None],
        mcp_namespaces: Mapping[str, str],
        *,
        include_instructions_agent: bool = True,
    ) -> None:
        saved: dict[str, object] = {
            pin.value: value for pin in _KEPT if (value := values[pin]) is not None
        }
        instructions_agent = (
            self._instructions_agent if include_instructions_agent else None
        )
        if instructions_agent is not None:
            saved[_INSTRUCTIONS_AGENT] = instructions_agent
        if self._mcp_namespaces_unreadable:
            # Preserve fail-closed unreadable state if another pin writes while
            # MCP namespaces could not be read from disk.
            saved[_MCP_NAMESPACES_KEY] = None
        elif mcp_namespaces:
            saved[_MCP_NAMESPACES_KEY] = dict(sorted(mcp_namespaces.items()))
        await asyncio.to_thread(self._path.parent.mkdir, parents=True, exist_ok=True)
        await atomic_replace(self._path, json.dumps(saved))
        if include_instructions_agent:
            self._instructions_agent_written = instructions_agent
            self._instructions_agent_pending = False
        await asyncio.to_thread(
            _refresh_target_pins_cache,
            self._path,
            _TargetPinsRecord(
                pins=dict(values),
                mcp_namespaces=dict(mcp_namespaces),
                instructions_agent=instructions_agent,
                mcp_namespaces_unreadable=self._mcp_namespaces_unreadable,
            ),
        )


__all__ = [
    "TargetSessionPins",
    "copy_session_record",
    "copy_target_pins",
    "evict_target_pins_cache",
    "read_target_pins",
]
