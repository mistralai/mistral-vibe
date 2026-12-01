"""Run Sessions on the target runtime.

Operations not yet routed to the target runtime are refused rather than sent
to the local one. The store loads only to start, reopen, delete or title a
Session.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Never

from mistralai_vibe_local_harness.vibe._session_id import generate_session_id
from mistralai_vibe_local_harness.vibe._storage import SessionPin
from vibe.app_server._runtime_host_port import (
    LocalOnlyOperation,
    OpenedSession,
    OpenRequest,
    RuntimeType,
    sessions_dir,
    target_unsupported,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server.protocol import ProtocolErrorCode

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_protocol import (
        SessionReadParams as HarnessSessionReadParams,
    )
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._target_session_store import TargetSessionStore


class TargetRuntimeHost:
    """The target runtime's Sessions in one store."""

    def __init__(self, storage_root: str) -> None:
        self._storage_root = storage_root
        self._store: TargetSessionStore | None = None

    @property
    def runtime_type(self) -> RuntimeType:
        return "target"

    def require(self, operation: LocalOnlyOperation) -> Never:
        target_unsupported(operation)

    async def start(self, request: OpenRequest) -> OpenedSession:
        """A new Session, created in the runtime on its first command.

        Its Agent is built from Vibe's settings then; until then nothing is saved.
        """
        return await self._loaded().open(generate_session_id(), request, create=True)

    async def reopen(self, session_id: str, request: OpenRequest) -> OpenedSession:
        """Reopen ``session_id`` with the Agent it was saved with.

        Loads it and takes its lock now, so a broken or locked Session fails here.
        Its folder is known only from ``meta.json``: without it, the tools would
        run in the caller's folder, so it is refused.
        """
        if await self.session_cwd(session_id) is None:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR,
                f"Session {session_id} cannot be opened: it has no recorded "
                "folder (its meta.json is missing, unreadable or has no "
                "working directory).",
                expected=True,
            )
        return await self._loaded().open(session_id, request, create=False)

    async def close_session(self, session: RuntimeSessionPort) -> None:
        # Its manager keeps it until the host closes.
        return None

    async def rename(self, session_id: str, title: str) -> Never:
        target_unsupported("Renaming a Session")

    async def write_title(self, session_id: str, title: str) -> None:
        await self._loaded().write_title(session_id, title)

    async def read_closed(self, params: HarnessSessionReadParams) -> Never:
        target_unsupported("Reading a closed Session")

    async def delete(self, session_id: str) -> list[str]:
        return await self._loaded().delete(session_id)

    async def session_cwd(self, session_id: str) -> str | None:
        metadata = await asyncio.to_thread(
            read_session_metadata, sessions_dir(self._storage_root) / session_id
        )
        if metadata is None:
            return None
        return metadata.environment.get("working_directory")

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        # A target Session keeps the Agent it was saved with: no pin to restore.
        return dict.fromkeys(SessionPin)

    async def close(self) -> None:
        if self._store is not None:
            await self._store.close()

    def _loaded(self) -> TargetSessionStore:
        if self._store is None:
            from vibe.app_server._target_session_store import TargetSessionStore

            self._store = TargetSessionStore(self, sessions_dir(self._storage_root))
        return self._store


__all__ = ["TargetRuntimeHost"]
