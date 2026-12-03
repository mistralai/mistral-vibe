"""The local runtime host, and where a stored Session's runtime is recorded.

Each Session's ``RuntimeHost`` is picked once: from the opt-in for a new one,
from ``meta.json`` for a stored one. Listing and Host configuration stay local.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
import json
from pathlib import Path
from typing import TYPE_CHECKING

from mistralai_vibe_local_harness.session_protocol import (
    SessionStartParams as HarnessSessionStartParams,
)
from mistralai_vibe_local_harness.vibe import HarnessReplayDivergenceError
from vibe.app_server._harness_errors import harness_call
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    TARGET_RUNTIME_UNSUPPORTED,
    LocalOnlyOperation,
    OpenedSession,
    OpenRequest,
    RuntimeType,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.session.session_loader import METADATA_FILENAME
from vibe.utils.io import read_safe

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_protocol import (
        JsonValue,
        SessionReadParams as HarnessSessionReadParams,
        SessionSnapshot,
    )
    from mistralai_vibe_local_harness.vibe import (
        HarnessSessionReadResult,
        UnifiedHarnessSessionBackend,
        UnifiedHarnessSessionBackendHost,
    )
    from mistralai_vibe_local_harness.vibe._storage import SessionPin
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._session_api_commands import SessionApiCommands
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )


class LocalRuntimeHost:
    """The local runtime's Sessions, via its process-wide Host (one store at a time)."""

    def __init__(
        self,
        host: UnifiedHarnessSessionBackendHost,
        *,
        prepare_context: Callable[
            [UnifiedSessionContext, bool], Awaitable[UnifiedSessionContext | None]
        ],
        client_owner: Callable[[], JsonValue],
        session_api_commands: Callable[
            [UnifiedHarnessSessionBackend, UnifiedRuntimeDerivation],
            SessionApiCommands | None,
        ],
    ) -> None:
        """``prepare_context`` sets the connector catalog (cached only if the flag
        is true) and returns the new context, or None if unchanged.
        """
        self.host = host
        self._prepare_context = prepare_context
        self._client_owner = client_owner
        self._session_api_commands = session_api_commands

    @property
    def runtime_type(self) -> RuntimeType:
        return "local"

    def require(self, operation: LocalOnlyOperation) -> None:
        return None

    async def start(
        self, request: OpenRequest, *, prepare_context: bool = True
    ) -> OpenedSession:
        """``prepare_context`` is false when reusing another's context."""
        context = request.context
        if prepare_context:
            context = await self._prepare_context(context, True) or context
        session = await harness_call(
            self.host.start(
                HarnessSessionStartParams(history_limit=request.history_limit),
                cwd=request.cwd,
                ephemeral=True,
                hook_bindings=context.hooks.bindings,
                hook_handlers=context.hooks.handlers,
                plugin_lock=request.plugin_lock,
                started_by_session_id=request.started_by_session_id,
            )
        )
        return self.opened(session, context, request.derivation)

    async def reopen(self, session_id: str, request: OpenRequest) -> OpenedSession:
        """Reopen with the connector catalog in place, refetching it if needed.

        A store written before capability baselines were journalled replays
        connector inputs against the resume's capabilities, so it diverges
        unless the catalog is in place first.
        """
        session, context = await harness_call(self._resume(session_id, request))
        return self.opened(session, context, request.derivation)

    async def _resume(
        self, session_id: str, request: OpenRequest
    ) -> tuple[UnifiedHarnessSessionBackend, UnifiedSessionContext]:
        context = await self._prepare_context(request.context, True) or request.context

        async def resume(
            context: UnifiedSessionContext,
        ) -> UnifiedHarnessSessionBackend:
            return await self.host.resume(
                session_id,
                history_limit=request.history_limit,
                hook_bindings=context.hooks.bindings,
                hook_handlers=context.hooks.handlers,
                owner=self._client_owner(),
                interrupt_left_turn=request.interrupt_left_turn,
                interrupt_unrecoverable_left_turn=(
                    request.interrupt_unrecoverable_left_turn
                ),
            )

        try:
            return await resume(context), context
        except HarnessReplayDivergenceError as exc:
            if not exc.details or exc.details.get("capabilities_required") is not True:
                raise
            fetched = await self._prepare_context(context, False)
            if fetched is None:
                raise
            return await resume(fetched), fetched

    async def close_session(self, session: RuntimeSessionPort) -> None:
        # The Host checks at runtime that it opened this Session.
        await self.host.close_session(session)  # pyright: ignore[reportArgumentType]

    async def rename(self, session_id: str, title: str) -> SessionSnapshot:
        return await harness_call(self.host.rename(session_id, title))

    async def write_title(self, session_id: str, title: str) -> None:
        await harness_call(self.host.rename(session_id, title, source="auto"))

    async def delete(
        self, session_id: str, *, owner: object | None = None
    ) -> list[str]:
        del owner
        # Lazy: the direct path never loads the Session API.
        from mistralai_vibe_local_harness.vibe._session_api_transport import (
            LocalSessionApiHost,
        )
        from vibe.app_server._session_api_commands import delete_session

        deleted = await harness_call(
            delete_session(LocalSessionApiHost(self.host), session_id)
        )
        return deleted.tree_session_ids

    async def read_closed(
        self,
        params: HarnessSessionReadParams,
        *,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionReadResult:
        if resuming_owner is None and not resuming_session_ids:
            return await harness_call(self.host.read(params))
        return await harness_call(
            self.host.read(
                params,
                resuming_owner=resuming_owner,
                resuming_session_ids=resuming_session_ids,
            )
        )

    async def session_cwd(self, session_id: str) -> str | None:
        return await harness_call(self.host.session_cwd(session_id))

    async def reopen_cwd(self, session_id: str) -> str | None:
        return await self.session_cwd(session_id)

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        return await harness_call(self.host.session_pins(session_id))

    def opened(
        self,
        session: UnifiedHarnessSessionBackend,
        context: UnifiedSessionContext,
        derivation: UnifiedRuntimeDerivation,
    ) -> OpenedSession:
        """Wrap a Session opened outside ``start``/``reopen`` (fork, rewind, clear)."""
        return OpenedSession(
            host=self,
            session=session,
            context=context,
            commands=self._session_api_commands(session, derivation),
            deferred_turns=session,
            harness_host=self.host,
        )


def stored_metadata(folder: Path) -> dict[str, object] | None:
    """A stored Session's ``meta.json`` as JSON, unvalidated."""
    try:
        raw = json.loads(read_safe(folder / METADATA_FILENAME).text)
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


async def stored_runtime_type(folder: Path) -> RuntimeType:
    """The runtime a stored Session runs on; refuses an unknown one.

    Read raw, since validation would drop an unknown runtime. Missing means
    local; unreadable means target only if the target runtime saved it.
    """
    raw = await asyncio.to_thread(stored_metadata, folder)
    if raw is None:
        saved = await asyncio.to_thread((folder / TARGET_JOURNAL).is_file)
        return "target" if saved else "local"
    match raw.get("runtime"):
        case None | "local":
            return "local"
        case "target":
            return "target"
        case runtime:
            raise SessionBackendError(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                f"Session {folder.name} runs on the {runtime} runtime, which this "
                "version of Vibe cannot open.",
                {"reason": TARGET_RUNTIME_UNSUPPORTED},
                expected=True,
            )


__all__ = ["LocalRuntimeHost", "stored_metadata", "stored_runtime_type"]
