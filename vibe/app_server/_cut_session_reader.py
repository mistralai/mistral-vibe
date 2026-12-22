"""Read only the roots the shared server recorded, never the whole catalogue."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from vibe.app_server._runtime_host import LocalRuntimeHost, stored_runtime_type
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._session_projection import public_session
from vibe.app_server._target_runtime import TargetRuntimeHost, read_interrupted_target
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.app_server.models import PublicSession


@asynccontextmanager
async def interrupted_sessions(
    store: Path,
) -> AsyncIterator[Callable[[str], Awaitable[PublicSession | None]]]:
    # A channel's local host may be bound to a project's different store.
    # Never reconfigure it, even temporarily, for a session-less read.
    target = TargetRuntimeHost(str(store))

    async def read(session_id: str) -> PublicSession | None:
        folder = unified_session_dir(store, session_id)
        if await stored_runtime_type(folder) == "target":
            result = await read_interrupted_target(target, session_id)
            if result is None:
                return None
            session = result.snapshot.state.session
        else:
            result = await asyncio.to_thread(
                LocalRuntimeHost.read_interrupted, store, session_id
            )
            if result is None:
                return None
            session = result.session
        return public_session(
            session,
            result.cwd,
            metadata=await asyncio.to_thread(read_session_metadata, folder),
            started_by_session_id=result.started_by_session_id,
        )

    try:
        yield read
    finally:
        await target.close()
