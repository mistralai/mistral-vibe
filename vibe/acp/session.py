from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextlib import suppress
from pathlib import Path
import time
from typing import Any

from acp.schema import SessionInfoUpdate

from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.exceptions import TurnAlreadyRunningError, is_disk_full, is_disk_read_only
from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.protocol import AppServerResponseError
from vibe.app_server.session import AppServerSession
from vibe.observability.logging import logger

_TURN_RECHECK_SECONDS = 1.0
_ENDED_EVENTS_TURN_WAIT_SECONDS = 30.0


def resolve_app_server_cwd(app_server: AppServerSession) -> Path | None:
    state = getattr(app_server, "state", None)
    session = getattr(state, "session", None)
    cwd = getattr(session, "cwd", None)
    if isinstance(cwd, str) and cwd:
        return Path(cwd).expanduser().resolve()
    return None


class AcpSession:
    def __init__(
        self,
        *,
        session_id: str,
        app_server: AppServerSession,
        cwd: Path,
        commands: AcpCommandRegistry,
    ) -> None:
        self.id = session_id
        self.app_server = app_server
        self._cwd = cwd
        self.commands = commands
        self.last_update_at = time.monotonic()
        # The last title update sent to the client; None until one is sent.
        self.last_title: SessionInfoUpdate | None = None
        self._accepting_tasks = True
        self.closing = False
        self._closed = False
        self._close_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._prompt_in_flight = False
        self._cancels = 0
        self._cancels_before_prompt = 0
        self._session_changed = asyncio.Event()
        self._unsolicited_events_ended = False
        self.last_unauthenticated: tuple[str | None, str | None] | None = None

    @property
    def cwd(self) -> Path:
        return resolve_app_server_cwd(self.app_server) or self._cwd

    @property
    def cancel_count(self) -> int:
        return self._cancels

    def start_prompt(self, cancels_before: int) -> None:
        # `cancels_before` is `cancel_count` when the prompt request arrived.
        if self._prompt_in_flight:
            raise TurnAlreadyRunningError
        self._prompt_in_flight = True
        self._cancels_before_prompt = cancels_before

    def end_prompt(self) -> None:
        self._prompt_in_flight = False

    def unsolicited_event_arrived(self) -> None:
        self._session_changed.set()

    def unsolicited_events_ended(self) -> None:
        self._unsolicited_events_ended = True
        self._session_changed.set()

    @property
    def prompt_cancelled(self) -> bool:
        return self._prompt_in_flight and self._cancels != self._cancels_before_prompt

    async def wait_for_other_turn(self, *, backoff: float = 0.0) -> bool:
        # Waits out turns no ACP prompt started, and at least `backoff` seconds,
        # until session/cancel; True when such a turn ran meanwhile.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + backoff
        give_up_at: float | None = None
        other_turn_ran = False
        while not self.prompt_cancelled:
            turn_active = self.app_server.turn_active
            other_turn_ran = other_turn_ran or turn_active
            events_ended = self._unsolicited_events_ended
            # The other turn's last updates and usage land before this prompt starts.
            active = turn_active or (
                not events_ended and self.app_server.unsolicited_events_pending
            )
            remaining = deadline - loop.time()
            if not active and remaining <= 0:
                break
            timeout = _TURN_RECHECK_SECONDS if active else remaining
            if events_ended:
                # No event reports the turn's end anymore: poll it for a while only.
                if give_up_at is None:
                    give_up_at = loop.time() + _ENDED_EVENTS_TURN_WAIT_SECONDS
                if loop.time() >= give_up_at:
                    break
                timeout = min(timeout, give_up_at - loop.time())
            self._session_changed.clear()
            with suppress(TimeoutError):
                # Recheck: a turn can end without an unsolicited event waking this wait.
                async with asyncio.timeout(timeout):
                    await self._session_changed.wait()
        return other_turn_ran

    def spawn(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None] | None:
        if not self._accepting_tasks:
            coroutine.close()
            return None
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_finished)
        return task

    async def cancel_prompt(self) -> None:
        self._cancels += 1
        self._session_changed.set()
        if not self.app_server.turn_active:
            return
        try:
            await self.app_server.interrupt()
        except AppServerConnectionClosed:
            logger.debug("Cancel ignored: the session's connection is closed")
        except AppServerResponseError as exc:
            if not (is_disk_full(exc.error) or is_disk_read_only(exc.error)):
                raise
            logger.warning("Cancel failed: the disk is full or read-only: %s", exc)

    async def close(self) -> None:
        self.closing = True
        async with self._close_lock:
            if self._closed:
                return
            self._accepting_tasks = False
            current = asyncio.current_task()
            tasks = [task for task in self._tasks if task is not current]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.clear()
            await self.app_server.close()
            self._closed = True

    def _task_finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if isinstance(error, ConnectionError):
            logger.info(
                "ACP background task stopped, client disconnected session_id=%s error=%s",
                self.id,
                error,
            )
            return
        if error:
            logger.error(
                "ACP background task failed session_id=%s error=%s",
                self.id,
                error,
                exc_info=error,
            )
