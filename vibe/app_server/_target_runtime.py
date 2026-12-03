"""Run Sessions on the target runtime.

Operations not yet routed to the target runtime are refused rather than sent
to the local one. The store loads only to start, reopen, delete or title a
Session, to find the folder of one it saved, or to read the model of one saved
without its model pin.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Never, cast

from mistralai_vibe_local_harness.session_protocol import (
    SessionReadParams as HarnessSessionReadParams,
)
from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
from mistralai_vibe_local_harness.vibe._session_id import generate_session_id
from mistralai_vibe_local_harness.vibe._storage import SessionPin
from vibe.app_server._execution import raise_if_cancelled
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    LocalOnlyOperation,
    OpenedSession,
    OpenRequest,
    RuntimeType,
    sessions_dir,
    target_unsupported,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._target_session_pins import read_target_pins
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_protocol import SessionSnapshot
    from vibe.app_server._http_pool import SharedHttpTransportPool
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._session_api_commands import SessionApiCommands
    from vibe.app_server._target_session_store import TargetSessionStore


class TargetRuntimeHost:
    """The target runtime's Sessions in one store."""

    def __init__(
        self, storage_root: str, *, http_pool: SharedHttpTransportPool | None = None
    ) -> None:
        self._storage_root = storage_root
        self._http_pool = http_pool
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
        Without a folder recorded in ``meta.json`` (see ``session_cwd``), the
        tools would run in the caller's folder, so it is refused.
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
        if self._store is not None:
            await self._store.close_session(session)

    async def rename(self, session_id: str, title: str) -> Never:
        target_unsupported("Renaming a Session")

    async def write_title(self, session_id: str, title: str) -> None:
        await self._loaded().write_title(session_id, title)

    async def read_closed(
        self,
        params: HarnessSessionReadParams,
        *,
        resuming_owner: object = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> Never:
        target_unsupported("Reading a closed Session")

    async def delete(
        self, session_id: str, *, owner: object | None = None
    ) -> list[str]:
        return await self._loaded().delete(session_id, owner=owner)

    async def session_cwd(self, session_id: str) -> str | None:
        metadata = await asyncio.to_thread(
            read_session_metadata, sessions_dir(self._storage_root) / session_id
        )
        if metadata is None:
            return None
        return metadata.environment.get("working_directory")

    async def reopen_cwd(self, session_id: str) -> str | None:
        """The folder the runtime saved for the Session, else ``meta.json``'s.

        A move writes the runtime's folder first and ``meta.json`` after it,
        best effort: the runtime's is the one its tools run in. ``None``, as
        ``session_cwd``, when ``meta.json`` names no folder.
        """
        recorded = await self.session_cwd(session_id)
        journal = sessions_dir(self._storage_root) / session_id / TARGET_JOURNAL
        if recorded is None or not await asyncio.to_thread(journal.is_file):
            return recorded
        return await self._loaded().saved_workdir(session_id) or recorded

    async def move_closed(
        self, session_id: str, workdir: Path, request: OpenRequest
    ) -> SessionSnapshot:
        """Move ``session_id``, which no client has open, to ``workdir``; return it
        as the move left it.

        It opens with ``request``, the new folder's context and settings, moves
        as an open Session does (``SessionApiCommands.move_to``), and closes as
        an adapter closes it. A Turn its last process left running refuses the
        move, as a Turn running in an open Session does, before the open: the
        open would carry that Turn on with no client following it.
        """
        if (turn := await self._loaded().saved_running_turn(session_id)) is not None:
            raise HarnessTurnConflictError(turn)
        opened = await self.reopen(session_id, request)
        commands = cast("SessionApiCommands", opened.commands)
        try:
            await commands.move_to(str(workdir), request.derivation.session_config)
            read = await opened.session.read(
                HarnessSessionReadParams(
                    session_id=session_id, history_limit=request.history_limit
                )
            )
            return read.snapshot
        finally:
            # Logged, not raised: the move has landed by then, and a failed
            # close must not roll back the Vibe side of it.
            try:
                await commands.close()
            except Exception:
                logger.warning(
                    "Could not close target Session %s after its move",
                    session_id,
                    exc_info=True,
                )
            finally:
                try:
                    await self.close_session(opened.session)
                except Exception:
                    logger.warning(
                        "Could not unload target Session %s after its move",
                        session_id,
                        exc_info=True,
                    )

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        """The saved pins, the model one filled from what the target runs.

        A Session saved before it kept a model pin would otherwise reopen on
        the default, which the next model write sends to it. That pin names
        the model by its provider's name, not by a Vibe alias.
        """
        pins = await asyncio.to_thread(
            read_target_pins, sessions_dir(self._storage_root) / session_id
        )
        if pins[SessionPin.ACTIVE_MODEL] is None:
            pins[SessionPin.ACTIVE_MODEL] = await self._loaded().running_model(
                session_id
            )
        return pins

    async def close(self) -> None:
        if self._store is not None:
            await self._store.close()

    def _loaded(self) -> TargetSessionStore:
        if self._store is None:
            from vibe.app_server._target_session_store import TargetSessionStore

            self._store = TargetSessionStore(
                self,
                sessions_dir(self._storage_root),
                http_transport_pool=(
                    self._http_pool.target if self._http_pool is not None else None
                ),
            )
        return self._store


class TargetRuntimeHosts:
    def __init__(self, *, http_pool: SharedHttpTransportPool | None = None) -> None:
        self._http_pool = http_pool
        self._hosts: dict[Path, TargetRuntimeHost] = {}

    def for_storage_root(self, storage_root: str) -> TargetRuntimeHost:
        key = Path(storage_root).expanduser().resolve()
        host = self._hosts.get(key)
        if host is None:
            host = self._hosts[key] = TargetRuntimeHost(
                str(key), http_pool=self._http_pool
            )
        return host

    async def close(self) -> None:
        hosts, self._hosts = self._hosts, {}
        errors: list[BaseException] = []
        for host in hosts.values():
            try:
                await host.close()
            except BaseException as exc:
                errors.append(exc)
        raise_if_cancelled(errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Failed to close target runtime hosts", errors)


__all__ = ["TargetRuntimeHost", "TargetRuntimeHosts"]
