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

from mistralai_vibe_local_harness.vibe._storage import SessionPin
from vibe.utils.io import atomic_replace, file_write_lock

_PINS = Path("target") / "pins.json"
_KEPT = tuple(SessionPin)


def read_target_pins(session_dir: Path) -> dict[SessionPin, str | None]:
    """The pins saved in ``session_dir``; None for each pin it lacks."""
    try:
        saved = json.loads((session_dir / _PINS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    pins = dict.fromkeys(SessionPin)
    for pin in _KEPT:
        value = saved.get(pin.value)
        if isinstance(value, str):
            pins[pin] = value
    return pins


class TargetSessionPins:
    """One target Session's pins, written once the Session has started."""

    def __init__(
        self, session_dir: Path, saved: dict[SessionPin, str | None] | None
    ) -> None:
        """``saved`` is what a started Session saved; None for a new Session."""
        self._path = session_dir / _PINS
        self._values = dict.fromkeys(SessionPin) if saved is None else saved
        # What ``pins.json`` holds; None until the Session has started.
        self._written = None if saved is None else dict(saved)

    @classmethod
    async def load(cls, session_dir: Path, *, create: bool) -> TargetSessionPins:
        if create:
            return cls(session_dir, None)
        return cls(session_dir, await asyncio.to_thread(read_target_pins, session_dir))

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
        await atomic_replace(self._path, json.dumps(saved))


__all__ = ["TargetSessionPins", "read_target_pins"]
