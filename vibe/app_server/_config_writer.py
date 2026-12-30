"""Change one Session's ``AgentHarnessState`` through the Session API, one change at a time.

``config/write`` replaces the whole configuration, so every change reads the
current one, edits its own fields and writes it back. Two changes that ran at
once would each write back the other's previous value: ``SessionConfigWriter``
runs them one after the other, so a model switch and a change of the app
server's tools never undo each other.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Protocol

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentHarnessState,
    SessionModel,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    ConfigReadParams,
    ConfigReadResponse,
    ConfigWriteParams,
    ConfigWriteResponse,
)


class ConfigTransport(Protocol):
    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT: ...


class SessionConfigWriter:
    """The one path through which the app server writes a Session's configuration."""

    def __init__(self, transport: ConfigTransport, session_id: str) -> None:
        self._transport = transport
        self._session_id = session_id
        self._lock = asyncio.Lock()

    async def update(
        self,
        change: Callable[[AgentHarnessState], AgentHarnessState],
        *,
        admission: Callable[[], AbstractAsyncContextManager[None]] = nullcontext,
        force: bool = False,
    ) -> AgentHarnessState:
        """Write ``change`` of the current configuration; the written one is returned.

        Nothing is written when ``change`` leaves the configuration as it was,
        unless ``force`` is true (for example, to trigger a capability relist).
        A write runs inside ``admission``, which may refuse it. The runtime's
        refusal, such as ``SessionConfigRejectedError`` or a Turn conflict, is
        raised as it is.
        """
        async with self._lock:
            current = (
                await self._transport.request(
                    "app_server/session/config/read",
                    ConfigReadParams(session_id=self._session_id),
                    ConfigReadResponse,
                )
            ).config
            changed = change(current)
            if not force and changed == current:
                return current
            async with admission():
                return (
                    await self._transport.request(
                        "app_server/session/config/write",
                        ConfigWriteParams(session_id=self._session_id, config=changed),
                        ConfigWriteResponse,
                    )
                ).config


__all__ = ["ConfigTransport", "SessionConfigWriter"]
