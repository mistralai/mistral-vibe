"""Client event IDs that stay above every event ID an earlier app server streamed.

A client keeps its copy of a session, a root or a subagent, across an app
server restart, and drops any event whose ID it has already seen. The Runtime
watermark is no floor for that: one Runtime update can become several client
events. So each session records, in its own folder, a ceiling above every event
ID a client has received, a block ahead so that the file is written rarely, and
a restarted app server numbers from that ceiling. A client then sees the jump as
a gap and reads the session again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import os
from pathlib import Path

from vibe.utils.io import atomic_write_bytes, read_safe

logger = logging.getLogger(__name__)

CEILING_FILENAME = "client-event-id-ceiling.json"
BLOCK = 1000


class EventIdCeilings:
    def __init__(self, session_dir: Callable[[str], Path]) -> None:
        self._session_dir = session_dir
        self._ceilings: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def floor(self, session_id: str) -> int:
        """An ID at or above every one a client received for ``session_id``.

        ``load`` it first, in the async caller: a session not loaded is read
        here, on the event loop.
        """
        ceiling = self._ceilings.get(session_id)
        if ceiling is not None:
            return ceiling
        logger.warning(
            "Client event ID ceiling of %s read on the event loop: not loaded",
            session_id,
        )
        return self._ceilings.setdefault(session_id, self._read(session_id))

    async def load(self, session_id: str) -> None:
        """Read the ceiling in a thread, for ``floor``."""
        if session_id not in self._ceilings:
            ceiling = await asyncio.to_thread(self._read, session_id)
            self._ceilings.setdefault(session_id, ceiling)

    async def cover(self, session_id: str, event_id: int) -> None:
        """Record ``event_id`` before a client receives it.

        Writes once per block, in a thread; the ceiling is raised only once
        the write is done.
        """
        ceiling = self._ceilings.get(session_id)
        if ceiling is not None and event_id <= ceiling:
            return
        # A new session has no folder until its first turn: its IDs are
        # recorded from its first event once it does, so until then each
        # event stats the folder on the loop, a few microseconds.
        if not os.path.isdir(self._session_dir(session_id)):
            return
        async with self._lock:
            await self.load(session_id)
            if event_id <= self._ceilings[session_id]:
                return
            # Kept even when the write fails, so a failing disk is retried once
            # per block rather than on every event.
            self._ceilings[session_id] = await asyncio.to_thread(
                self._write, session_id, event_id + BLOCK
            )

    def _path(self, session_id: str) -> Path:
        return self._session_dir(session_id) / CEILING_FILENAME

    def _read(self, session_id: str) -> int:
        try:
            raw = json.loads(read_safe(self._path(session_id)).text)
        except FileNotFoundError:
            return 0
        except (OSError, ValueError):
            logger.warning("Unreadable client event ID ceiling of %s", session_id)
            return 0
        ceiling = raw.get("ceiling") if isinstance(raw, dict) else None
        return ceiling if isinstance(ceiling, int) and ceiling > 0 else 0

    def _write(self, session_id: str, ceiling: int) -> int:
        path = self._path(session_id)
        # Another app server, or another adapter of this one, may have raised it.
        ceiling = max(ceiling, self._read(session_id))
        try:
            atomic_write_bytes(path, json.dumps({"ceiling": ceiling}).encode())
        except OSError:
            logger.warning(
                "Could not record the client event ID ceiling of %s",
                session_id,
                exc_info=True,
            )
        return ceiling
