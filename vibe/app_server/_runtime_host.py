"""The local runtime host, and where a stored Session's runtime is recorded.

Each Session's ``RuntimeHost`` is picked once: from the opt-in for a new one,
from ``meta.json`` for a stored one. Host configuration stays local; listings
add the target runtime's Sessions (``TargetRuntimeHost.list_sessions``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import replace
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from mistralai_vibe_local_harness.session_protocol import (
    SessionReadParams as HarnessSessionReadParams,
    SessionStartParams as HarnessSessionStartParams,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessReplayDivergenceError,
    HarnessSessionListItem,
)
from mistralai_vibe_local_harness.vibe._hook_config import (
    CompiledHooks as LocalCompiledHooks,
)
from mistralai_vibe_local_harness.vibe._projection import with_session_preview
from mistralai_vibe_local_harness.vibe._recovery_attempts import recovery_exhausted
from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore
from vibe.app_server._harness_errors import harness_call
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    TARGET_RUNTIME_UNSUPPORTED,
    ClosedContext,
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
    from mistralai_vibe_local_harness.session_protocol import JsonValue, SessionSnapshot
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
        local_hooks = cast(LocalCompiledHooks, context.hooks)
        session = await harness_call(
            self.host.start(
                HarnessSessionStartParams(history_limit=request.history_limit),
                cwd=request.cwd,
                ephemeral=True,
                hook_bindings=local_hooks.bindings,
                hook_handlers=local_hooks.handlers,
                plugin_lock=request.plugin_lock,
                started_by_session_id=request.started_by_session_id,
                session_id=request.session_id,
            ),
            model=_model_alias(request),
        )
        return self.opened(session, context, request.derivation)

    async def reopen(self, session_id: str, request: OpenRequest) -> OpenedSession:
        """Reopen with the connector catalog in place, refetching it if needed.

        A store written before capability baselines were journalled replays
        connector inputs against the resume's capabilities, so it diverges
        unless the catalog is in place first.
        """
        session, context = await harness_call(
            self._resume(session_id, request), model=_model_alias(request)
        )
        return self.opened(session, context, request.derivation)

    async def fork(
        self, source_id: str, request: OpenRequest, *, entry_id: str | None
    ) -> tuple[OpenedSession, UnifiedRuntimeDerivation]:
        context, derivation = request.context, request.derivation
        local_hooks = cast(LocalCompiledHooks, context.hooks)
        result = await harness_call(
            self.host.fork(
                source_id,
                entry_id=entry_id,
                history_limit=request.history_limit,
                session_config=derivation.session_config,
                hook_bindings=local_hooks.bindings,
                hook_handlers=local_hooks.handlers,
            )
        )
        if (fork_local := result.session.adapter_config) is not None:
            # The Harness folds unsaved live overrides into the target
            # workspace configuration. Adopt that exact pair so later
            # app-server derivations start from what the fork is running.
            derivation = replace(
                derivation,
                core_config=result.session._fork_configuration_over(
                    derivation.core_config
                ),
                adapter_config=fork_local,
            )
        return self.opened(result.session, context, derivation), derivation

    async def _resume(
        self, session_id: str, request: OpenRequest
    ) -> tuple[UnifiedHarnessSessionBackend, UnifiedSessionContext]:
        context = await self._prepare_context(request.context, True) or request.context
        await _ensure_local_resume_client_hooks(
            self.host,
            session_id,
            context,
            interrupt_left_turn=request.interrupt_left_turn,
            interrupt_unrecoverable_left_turn=(
                request.interrupt_unrecoverable_left_turn
            ),
        )

        async def resume(
            context: UnifiedSessionContext,
        ) -> UnifiedHarnessSessionBackend:
            local_hooks = cast(LocalCompiledHooks, context.hooks)
            return await self.host.resume(
                session_id,
                history_limit=request.history_limit,
                hook_bindings=local_hooks.bindings,
                hook_handlers=local_hooks.handlers,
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

    async def rename(
        self, session_id: str, title: str, *, closed_context: ClosedContext
    ) -> SessionSnapshot:
        del closed_context
        return await harness_call(self.host.rename(session_id, title))

    async def write_title(self, session_id: str, title: str) -> None:
        await harness_call(self.host.rename(session_id, title, source="auto"))

    async def stamp_owner(
        self, session_id: str, owner: JsonValue, *, only_unstamped: bool = False
    ) -> bool:
        return await self.host.stamp_owner(
            session_id, owner, only_unstamped=only_unstamped
        )

    async def archive(
        self, session_id: str, archived: bool, *, closed_context: ClosedContext
    ) -> None:
        del closed_context
        # ``meta.json`` is a local Session's only record of an archive.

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

    @staticmethod
    def read_interrupted(store: Path, session_id: str) -> HarnessSessionListItem | None:
        """Inspect the saved tree before a closed read settles exhausted turns
        to idle. As in the interrupted catalogue, one exhausted member rules
        out the entire root, even if another member could still recover.
        """
        pending = [session_id]
        seen: set[str] = set()
        root = None
        interrupted = False
        while pending:
            member = pending.pop()
            if member in seen:
                continue
            seen.add(member)
            source = UnifiedSessionStore(store, member)
            if not source.exists:
                continue
            tail = source.read_projection_tail(0)
            if tail is None or (
                member == session_id
                and not tail.projection_state.snapshot.session.preview
                and tail.before is not None
            ):
                saved = source.load()
                if saved.is_log:
                    continue
                state = saved.projection_state.snapshot
                metadata = saved.runtime_state.session_metadata
                subagents = saved.runtime_state.subagents
            else:
                if tail.is_log:
                    continue
                state = tail.projection_state.snapshot
                metadata = tail.session_metadata
                subagents = tail.subagents
            if member == session_id:
                if metadata.parent_session_id is not None:
                    return None
                root = HarnessSessionListItem(
                    session=with_session_preview(state).session,
                    cwd=metadata.cwd,
                    started_by_session_id=metadata.started_by_session_id,
                )
            turn = state.latest_turn
            if (
                state.session.status.type in {"running", "blocked"}
                and turn is not None
                and turn.status == "in_progress"
            ):
                if recovery_exhausted(source.session_root, turn.id):
                    return None
                interrupted = True
            if subagents is not None:
                pending.extend(
                    child.child_session_id
                    for child in subagents.children.values()
                    if child.state.type == "running"
                )
        return root if interrupted else None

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

    async def started_by_session_id(self, session_id: str) -> str | None:
        try:
            read = await self.read_closed(
                HarnessSessionReadParams(session_id=session_id, history_limit=0)
            )
        except SessionBackendError as exc:
            if exc.code is not ProtocolErrorCode.NOT_FOUND:
                raise
            return None
        return read.started_by_session_id

    async def session_cwd(self, session_id: str) -> str | None:
        return await harness_call(self.host.session_cwd(session_id))

    async def reopen_cwd(self, session_id: str) -> str | None:
        return await self.session_cwd(session_id)

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        return await harness_call(self.host.session_pins(session_id))

    async def check_summarizable(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: Any,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any:
        return await self.host.check_summarizable(
            session_id, entry_id, scope=scope, running_processes=running_processes
        )

    async def summarize(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: Any,
        summary: str,
        message: str,
        expected_last_entry_id: str | None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any:
        return await self.host.summarize(
            session_id,
            entry_id,
            scope=scope,
            summary=summary,
            message=message,
            expected_last_entry_id=expected_last_entry_id,
            running_processes=running_processes,
        )

    def turn_limit(self, session_id: str) -> int | None:
        # The Session's context derives it from the options it was opened with.
        del session_id
        return None

    def set_turn_limit(self, session_id: str, turn_limit: int | None) -> None:
        del session_id, turn_limit

    async def rewrite_session_plugins(self, session_id: str, requested: Any) -> Any:
        return await self.host.rewrite_session_plugins(session_id, requested)

    def opened(
        self,
        session: UnifiedHarnessSessionBackend,
        context: UnifiedSessionContext,
        derivation: UnifiedRuntimeDerivation,
    ) -> OpenedSession:
        """Wrap a Session a rewind or a clear opened."""
        return OpenedSession(
            host=self,
            session=session,
            context=context,
            commands=self._session_api_commands(session, derivation),
            deferred_turns=session,
            harness_host=self.host,
        )


def _resolve_local_resume_session_id(
    host: UnifiedHarnessSessionBackendHost, session_id: str
) -> tuple[str, str]:
    """Mirror ``host.resume`` session ID resolution for unified and imported legacy IDs."""
    resolved_unified_id = host._resolve_unified_session_id(session_id)
    legacy_reference = None
    legacy_resolver = host._legacy_source_resolver
    if resolved_unified_id is None and legacy_resolver is not None:
        legacy_reference = legacy_resolver(session_id)
    legacy_session_id = (
        legacy_reference.session_id if legacy_reference is not None else session_id
    )
    resolved_import = host._resolve_legacy_import_id(legacy_session_id)
    resolved = resolved_unified_id or resolved_import or legacy_session_id
    return resolved, legacy_session_id


def _verify_local_resume_client_hooks(
    persisted_bindings: Sequence[Any],
    has_active_work: bool,
    context: UnifiedSessionContext,
) -> None:
    """Refuse local resume when registered client hooks differ from saved active bindings."""
    if not has_active_work:
        return
    local_hooks = cast(LocalCompiledHooks, context.hooks)
    requested_client_bindings = [
        (binding.id, binding.point, binding.selector)
        for binding in local_hooks.bindings
        if binding.id.startswith("client:")
    ]
    persisted_client_bindings = [
        (binding.id, binding.point, binding.selector)
        for binding in persisted_bindings
        if binding.id.startswith("client:")
    ]
    if persisted_client_bindings != requested_client_bindings:
        names = ", ".join(
            binding_id
            for binding_id, _, _ in (
                requested_client_bindings or persisted_client_bindings
            )
        )
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT,
            "Cannot resume an interrupted session when client hooks differ "
            f"from the session's saved bindings ({names}); recover or settle "
            "the session before changing client hooks.",
            expected=True,
        )


def _check_stored_local_client_hooks(
    stored: Any, context: UnifiedSessionContext
) -> None:
    if stored.is_log:
        return
    _verify_local_resume_client_hooks(
        stored.runtime_state.session_metadata.hook_bindings,
        not stored.runtime_state.quiescent or bool(stored.journal),
        context,
    )


def _live_session_client_hook_state(session: Any) -> tuple[Sequence[Any], bool]:
    """Read in-memory bindings and active-work flag from an open local session.

    Accesses harness internals directly so any internal rename fails closed
    instead of silently skipping strict client hooks.
    """
    persisted = session._hook_bindings()
    if session._holds_left_turn:
        return persisted, True
    if session.ephemeral:
        return persisted, False
    runtime = session._runtime_for_host()
    return persisted, not runtime.runtime_state.quiescent


def _has_requested_client_hooks(context: UnifiedSessionContext) -> bool:
    return any(binding.id.startswith("client:") for binding in context.hooks.bindings)


def _store_exists(store: Any) -> bool:
    return bool(store.exists)


def _stored_may_have_active_client_hooks(store: Any) -> bool:
    """Lock-free pre-check; re-verifies under lease on torn reads and fails closed on drift."""
    if not store.exists:
        return False
    try:
        stored = store.load()
    except (OSError, json.JSONDecodeError):
        return True
    if stored.is_log or (stored.runtime_state.quiescent and not stored.journal):
        return False
    return any(
        binding.id.startswith("client:")
        for binding in stored.runtime_state.session_metadata.hook_bindings
    )


async def _ensure_local_resume_client_hooks(
    host: UnifiedHarnessSessionBackendHost,
    session_id: str,
    context: UnifiedSessionContext,
    *,
    interrupt_left_turn: bool = False,
    interrupt_unrecoverable_left_turn: bool = False,
) -> None:
    """Refuse local resume when registered client hooks differ from saved active bindings.

    The local durable harness keeps persisted hook bindings when resuming a
    non-quiescent session or one with a non-empty recovery journal so replay
    stays deterministic, and does not rebind them after settling an interrupted
    left turn. A caller with no client hooks (for example ``vibe --resume`` or
    Desktop recovering a crashed session) may interrupt the left turn and
    recover the session; a caller that registers client hooks still requires
    those hooks to match persisted bindings so a newly registered strict hook
    can never be silently skipped on the next turn. Already-open sessions are
    checked in memory; cold sessions without requested client hooks first do a
    lock-free worker-thread check so normal resumes without client hooks incur
    no extra lease I/O, and re-verify under the resume lease whenever client
    hooks are requested, persisted ``client:*`` bindings are found, or a torn
    read occurs.
    """
    has_requested = _has_requested_client_hooks(context)
    resolved_id, legacy_session_id = await asyncio.to_thread(
        _resolve_local_resume_session_id, host, session_id
    )
    entry = host._sessions.get(resolved_id)
    if entry is not None and entry.state == "open":
        persisted, has_active_work = _live_session_client_hook_state(entry.session)
        if not has_requested and has_active_work and entry.session._holds_left_turn:
            exhausted = interrupt_unrecoverable_left_turn and await asyncio.to_thread(
                host._left_turn_exhausted,
                resolved_id,
                await asyncio.to_thread(
                    entry.session._runtime_for_host().stored_session
                ),
            )
            if interrupt_left_turn or exhausted:
                return
        _verify_local_resume_client_hooks(persisted, has_active_work, context)
        return

    if not has_requested:
        if interrupt_left_turn:
            return
        store = host._read_store(resolved_id)
        if not await asyncio.to_thread(_stored_may_have_active_client_hooks, store):
            return

    while True:
        lease = await host._acquire_session_lease(resolved_id)
        try:
            store = host._read_store(resolved_id)
            if not await asyncio.to_thread(_store_exists, store):
                imported_id = await asyncio.to_thread(
                    host._resolve_legacy_import_id, legacy_session_id
                )
                if imported_id is not None and imported_id != resolved_id:
                    resolved_id = imported_id
                    continue
                return
            stored = await asyncio.to_thread(store.load)
            if not (
                not has_requested
                and interrupt_unrecoverable_left_turn
                and not stored.is_log
                and await asyncio.to_thread(
                    host._left_turn_exhausted, resolved_id, stored
                )
            ):
                _check_stored_local_client_hooks(stored, context)
            return
        finally:
            await asyncio.to_thread(lease.release)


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


def _model_alias(request: OpenRequest) -> str:
    return request.derivation.runtime.config.active_model.alias
