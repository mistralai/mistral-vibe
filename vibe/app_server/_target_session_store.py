"""The target runtime's Sessions of one store (``mistralai.vibe.harness``).

Each Session uses the usual ``unified/<id>/`` folder and keeps the runtime's
files in ``target/``; so does each of its subagents. Sessions are core-only:
file tools, host ``bash``, background processes and plain subagents, no MCP,
connectors, skills, hooks or declared agent types. Each
Session's model and tool facts reach the app server in process
(``_target_observations``), and so do its GenAI spans when the user turns them
on (``_target_genai_spans``). Importing this module loads the target runtime,
so ``TargetRuntimeHost`` imports it lazily.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import timedelta
from functools import cache, partial
from pathlib import Path
import shutil
from typing import TYPE_CHECKING, Any, cast

from mistralai.vibe.harness import sandbox_helpers
from mistralai.vibe.harness.app_server.session import (
    AgentConfig,
    PermissionPolicy,
    SubagentPolicy,
    procedures as target_procedures,
)
from mistralai.vibe.harness.app_server.session.local import (
    LocalManagerAttachment,
    LocalSessionTransport,
)
from mistralai.vibe.harness.app_server.session.local_manager import (
    LocalSessionBinding,
    LocalSessionManager,
    LocalSessionWorkspace,
)
from mistralai.vibe.harness.app_server.session.local_saved import (
    SavedSessionsPolicy,
    load_saved_journal,
    with_committed_config,
)
from mistralai.vibe.harness.app_server.session.local_store import load_saved_snapshot
from mistralai.vibe.harness.app_server.session.models import (
    ListPageRequest,
    PageRequest,
)
from mistralai.vibe.harness.app_server.session.models.history import MessageHistoryEntry
from mistralai.vibe.harness.app_server.session.transport import SessionTurnConflictError
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime.agents.control_plane import SessionControlPlaneError
from mistralai.vibe.harness.runtime.agents.models import RunningChild
from mistralai.vibe.harness.runtime.completion import credentials as target_credentials
from mistralai.vibe.harness.runtime.completion.budget import CompletionBudgetStop
from mistralai.vibe.harness.runtime.hosts.local import (
    LOCAL_PROCESS_WAIT_SLICE_MS,
    LocalBackgroundProcessTransport,
)
from mistralai.vibe.harness.runtime.hosts.local.journal import JsonFileSessionJournal
from mistralai.vibe.harness.runtime.observability import fan_out
from mistralai.vibe.harness.runtime.process_transport import (
    TransportBackgroundProcessGateway,
)
from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
from mistralai.vibe.harness.runtime.tools.models import (
    ToolExecutionResult,
    ToolExecutionResultAdapter,
)
from mistralai.vibe.harness.runtime.tools.processes import (
    BackgroundProcessToolHandler,
    build_background_process_tool_handlers,
)
from mistralai.vibe.harness.runtime.tools.sandbox import (
    SandboxFilesystemHandler,
    SandboxToolRequest,
    build_sandbox_tool_handlers,
)
from pydantic import JsonValue

from mistralai_vibe_local_harness.protocol import RustTokenUsage
from mistralai_vibe_local_harness.vibe import (
    HarnessConfigurationRejectedError,
    ProviderAuthRequired,
)
from vibe.app_server._execution import raise_if_cancelled
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    OpenedSession,
    OpenRequest,
    RuntimeHost,
    target_unsupported,
)
from vibe.app_server._session_api_commands import SessionApiCommands, TargetModelWrite
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_genai_spans import TargetGenAISpans, _Destination
from vibe.app_server._target_observations import (
    TargetObservationQueue,
    TargetObservations,
)
from vibe.app_server._target_runtime_session import (
    TargetRuntimeSession,
    model_change_refusal,
)
from vibe.app_server._target_session_errors import approval_transport, session_refusals
from vibe.app_server._target_session_pins import TargetSessionPins
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server.approvals import TARGET_PERMISSION_POLICY
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.types import Backend
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

    from mistralai.vibe.harness.runtime.completion.config import CompletionConfig
    from mistralai.vibe.harness.runtime.completion.models import CompletionUsage

    from mistralai_vibe_local_harness.vibe import (
        CompletionPricing,
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
        ProviderCredentialProvider,
        SessionConfig,
        SharedCompletionBudget,
    )
    from vibe.app_server._http_pool import TargetHttpTransportPool
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.models import ProviderConfig
    from vibe.core.config.orchestrator import ConfigOrchestrator

_PROVIDER = Path("target") / "provider"
"""The name of the provider the Session started with, whose credential it uses."""
_PROCESSES = Path("target") / "processes"
"""The process server's state for the Session's background processes."""

_LEFT_TURN_INTERRUPTED = "Interrupted after the app server restarted"
"""As the local runtime names it."""

_APPROVAL_DEADLINE = timedelta(hours=24)
"""How long an approval waits before the call fails; the runtime needs a limit."""

# Non-Mistral ``api_style`` to the target's completion type.
_COMPLETION_TYPES = {
    "openai": "openai",
    "openai-responses": "openai_responses",
    "anthropic": "anthropic",
}
# As the local runtime's Responses adapter: other models (gpt-5, the o-series)
# refuse a temperature.
_RESPONSES_SAMPLED_MODELS = ("gpt-4", "gpt-3.5")


class TargetSessionStore:
    """The target runtime's Sessions in one store's ``unified/`` folder."""

    def __init__(
        self,
        host: RuntimeHost,
        sessions: Path,
        *,
        http_transport_pool: TargetHttpTransportPool | None = None,
    ) -> None:
        self._host = host
        self._sessions = sessions
        self._observations = TargetObservations()
        self._genai_spans = TargetGenAISpans(
            self._config, roots=self._observations.root_of
        )
        manager_kwargs: dict[str, Any] = (
            {"http_transport_pool": http_transport_pool}
            if http_transport_pool is not None
            else {}
        )
        self._manager = LocalSessionManager(
            binding_factory=self._bind,
            journal_factory=lambda session_id: JsonFileSessionJournal(
                sessions / session_id / TARGET_JOURNAL
            ),
            saved_sessions=SavedSessionsPolicy(
                session_ids=lambda: _saved_session_ids(sessions)
            ),
            callback_timeout=_APPROVAL_DEADLINE,
            # `_bind` runs a Session's tools in its `workdir`: a `config/write`
            # that changes it moves the Session.
            binds_workdir=True,
            sink=fan_out(self._observations, self._genai_spans),
            completion_observation_contexts=self._observations.context,
            genai_trace_parents=self._genai_spans.trace_parent,
            **manager_kwargs,
        )
        self._session_locks: dict[str, _SessionLock] = {}
        self._open_stack: dict[str, list[_OpenRecord]] = {}
        self._open: dict[str, _OpenState] = {}
        self._runtime: dict[str, _RuntimeState] = {}
        self._bound: dict[str, _BoundConfig] = {}
        # The records a start saves, which outlive a cancelled start: a delete
        # and the close wait for them.
        self._start_records: dict[str, asyncio.Future[None]] = {}
        self._deferred_unloads: dict[str, asyncio.Task[None]] = {}

    @asynccontextmanager
    async def _session_lock(self, session_id: str) -> AsyncIterator[None]:
        entry = self._session_locks.get(session_id)
        if entry is None:
            entry = self._session_locks[session_id] = _SessionLock()
        entry.waiters += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.waiters -= 1
            if entry.waiters == 0 and self._session_locks.get(session_id) is entry:
                del self._session_locks[session_id]

    def _require_unowned(self, session_id: str, owner: object | None) -> None:
        existing = self._open.get(session_id)
        if existing is not None and (owner is None or existing.owner is not owner):
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Session is already open: {session_id}",
                {"harnessCode": "session_busy"},
                expected=True,
            )

    async def open(
        self, session_id: str, request: OpenRequest, *, create: bool
    ) -> OpenedSession:
        async with self._session_lock(session_id):
            return await self._open_locked(session_id, request, create=create)

    async def _prepare_open(
        self,
        session_id: str,
        request: OpenRequest,
        *,
        create: bool,
        turn_limit: int | None,
    ) -> tuple[str | None, _TargetCredentials | None]:
        if not create:
            self._require_unowned(session_id, request.owner)
        self._refuse_turn_limit_change(session_id, turn_limit)
        bound = self._bound.get(session_id)
        config = request.context.config_orchestrator.config
        provider = (
            None
            if create
            else await asyncio.to_thread(self._started_provider, session_id)
        )
        credentials = self._build_credentials(request.context, config, provider)
        if (
            not create
            and bound is not None
            and bound.has_credentials != (credentials is not None)
        ):
            if session_id in self._open or not await self._unload_session(session_id):
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    f"Session is already active with different credentials: {session_id}",
                    {"harnessCode": "session_busy"},
                    expected=True,
                )
        return provider, credentials

    async def _open_locked(
        self, session_id: str, request: OpenRequest, *, create: bool
    ) -> OpenedSession:
        cwd = request.cwd or str(Path.cwd())
        # The open's turn limit, read at each bind. 0 sets none, like no limit
        # (Core refuses 0). Locally both fall back to a 1,000 default; target
        # Sessions have no default limit, before and after this one was added.
        turn_limit = request.options.max_turns or None
        provider, credentials = await self._prepare_open(
            session_id, request, create=create, turn_limit=turn_limit
        )

        # Set below; the attribution and the budget read them at each model call.
        opened: TargetRuntimeSession | None = None
        transport: TargetSessionApiTransport | None = None
        saved_message_id: str | None = None
        # A view of the Session still open here keeps its own until this one
        # opens: its running Turn may call the model meanwhile.
        earlier = self._observations.host_context_source(session_id)

        def derived() -> LocalRuntimeAdapterConfig:
            return (
                request.derivation.adapter_config
                if opened is None
                else opened.derived.local
            )

        def attribution() -> dict[str, str]:
            if opened is None and earlier is not None:
                return dict(earlier())
            return _attribution(
                derived(),
                sent_message_id=None if transport is None else transport.message_id,
                saved_message_id=saved_message_id,
            )

        prior_runtime = self._runtime.get(session_id)
        observations = TargetObservationQueue()
        attachment = await self._admit_open_record(
            session_id,
            request=request,
            cwd=cwd,
            turn_limit=turn_limit,
            credentials=credentials,
            observations=observations,
            attribution=attribution,
            derived=derived,
            prior_runtime=prior_runtime,
        )

        ended_left_turn = False
        left_turn: str | None = None
        try:
            if not create:
                saved_message_id = await self._saved_message_id(session_id)
                with session_refusals(session_id):
                    # Takes the lock, so a Session another process holds fails here.
                    async with self._manager.following(session_id):
                        pass
                    left_turn = await self._learn_left_turn(attachment, session_id)
                if request.interrupt_left_turn:
                    # The root's Turn and its subagents' each run on their own:
                    # a root left idle still carries on its subagents' Turns.
                    ended_left_turn = await _interrupt_left_turns(
                        attachment,
                        [
                            *([(session_id, left_turn)] if left_turn else []),
                            *await self._learn_left_subagent_turns(
                                attachment, session_id
                            ),
                        ],
                    )
            pins = await TargetSessionPins.load(
                self._sessions / session_id, create=create
            )
        except BaseException:
            self._rollback_open_record(session_id, observations, prior_runtime)
            await attachment.close()
            raise
        transport = TargetSessionApiTransport(
            attachment,
            session_id,
            start=(
                (
                    # Called at the first command, once ``transport`` is set.
                    lambda: self._start(
                        attachment,
                        session,
                        cast(TargetSessionApiTransport, transport),
                        opened_in=Path(cwd),
                        opened_instructions=request.derivation.core_config.system_instructions,
                    )
                )
                if create
                else None
            ),
            # A Turn the stopped process left, unless this open ended it.
            running_turn_id=None if ended_left_turn else left_turn,
        )
        session = TargetRuntimeSession(
            transport,
            cwd=cwd,
            ephemeral=create,
            started_by_session_id=request.started_by_session_id,
            ended_left_turn=ended_left_turn,
            on_shutdown=lambda: self._forget(session_id, observations),
            derived=request.derivation.session_config,
            provider=provider,
            observations=observations,
            pins=pins,
        )
        session.context = request.context
        opened = session

        return OpenedSession(
            host=self._host,
            session=session,
            context=request.context,
            commands=_commands(session, transport),
        )

    async def _start(
        self,
        attachment: LocalManagerAttachment,
        session: TargetRuntimeSession,
        transport: TargetSessionApiTransport,
        *,
        opened_in: Path,
        opened_instructions: str,
    ) -> str:
        """Start ``session`` in the target; return its start's event ID.

        One moved before its first message starts in the folder it opened in,
        then moves as an open Session does: the runtime records the move in its
        history, and nothing is saved before that first message.
        """
        session_id = session.session_id
        # Model and credential come from one config read, at start, in the
        # folder the Session last moved to, if any.
        context, derived = session.context, session.derived
        agent_config, started_on = _agent_config(context, derived, workdir=session.cwd)
        moved = Path(session.cwd) != opened_in
        if moved and not await asyncio.to_thread(Path(session.cwd).is_dir):
            # Refused before it starts, as a start in a missing folder is.
            raise HarnessConfigurationRejectedError(
                f"The folder this Session moved to is gone: {session.cwd}."
                " Move it to another folder to continue."
            )
        started_in = (
            agent_config.model_copy(
                update={"workdir": str(opened_in), "instructions": opened_instructions}
            )
            if moved
            else agent_config
        )
        self._set_credentials(session_id, context, started_on)
        # Known from here, so a pick of another provider made while it starts
        # is refused (``check_config_fits``).
        session.provider = started_on
        try:
            with session_refusals(session_id):
                started = await attachment.request(
                    "app_server/session/start",
                    target_procedures.SessionStartParams(agent_config=started_in),
                    target_procedures.SessionStartResponse,
                )
        except BaseException:
            session.provider = None
            raise
        try:
            try:
                if moved:
                    # To its end, as the start's records are: a first message
                    # cancelled meanwhile must not leave the move unsent.
                    await _to_the_end(_write_move(attachment, session_id, agent_config))
            except Exception:
                # Refused: the Session started where it opened and stays
                # there, its tools in that folder while Vibe shows the new one.
                logger.warning(
                    "Target Session %s started in %s but could not move to %s",
                    session_id,
                    opened_in,
                    session.cwd,
                    exc_info=True,
                )
                raise
            finally:
                await self._finish_start(
                    attachment, session, context, agent_config, derived
                )
        finally:
            # The target holds the Session from here, even when this is
            # cancelled: the next command must not start it again.
            transport.mark_started(started.last_event_id)
        return started.last_event_id

    async def _finish_start(
        self,
        attachment: LocalManagerAttachment,
        session: TargetRuntimeSession,
        context: UnifiedSessionContext,
        agent: AgentConfig,
        derived: SessionConfig,
    ) -> None:
        """Record what ``session`` started on and write a pick made meanwhile.

        The target holds the Session from here: each step's failure is
        logged, not raised, so the next command does not start it again, and
        does not keep the other steps from running. The records are saved even
        when the start is cancelled: the Session is never started again, so a
        pin it takes later would otherwise stay in memory only.
        """
        session_id, provider = session.session_id, session.provider
        assert provider is not None
        records = asyncio.ensure_future(
            _run_start_steps(
                session_id,
                {
                    "save its provider": lambda: asyncio.to_thread(
                        self._save_provider, session_id, provider
                    ),
                    "save its pins": lambda: session.save_pins(derived),
                },
            )
        )
        self._start_records[session_id] = records
        records.add_done_callback(lambda _: self._start_records.pop(session_id, None))
        await asyncio.shield(records)
        await _run_start_steps(
            session_id,
            {
                "write a model picked while it started": lambda: (
                    _write_picks_during_start(
                        attachment, session, context, agent, derived, provider
                    )
                )
            },
        )

    async def delete(
        self, session_id: str, *, owner: object | None = None
    ) -> list[str]:
        """Delete the Session and its subagents, then its folder.

        A Session the target never started has only the app server's files.
        """
        async with self._session_lock(session_id):
            self._require_unowned(session_id, owner)
            if (records := self._start_records.get(session_id)) is not None:
                await asyncio.wait({records})
            if (self._sessions / session_id / TARGET_JOURNAL).is_file():
                attachment = LocalSessionTransport.attach(self._manager)
                try:
                    with session_refusals(session_id):
                        deleted = await attachment.request(
                            "app_server/catalog/delete",
                            target_procedures.CatalogDeleteParams(
                                session_id=session_id
                            ),
                            target_procedures.CatalogDeleteResponse,
                        )
                finally:
                    await attachment.close()
                tree = deleted.tree_session_ids
            else:
                tree = [session_id]
            for deleted_id in tree:
                self._cancel_deferred_unload(deleted_id)
                self._forget(deleted_id)
                self._drop_bound_state(deleted_id, force=True)
                await asyncio.to_thread(
                    shutil.rmtree,
                    self._sessions / deleted_id,
                    onexc=_log_removal_failure,
                )
            return tree

    async def write_title(self, session_id: str, title: str) -> None:
        async with self._session_lock(session_id):
            attachment = LocalSessionTransport.attach(self._manager)
            try:
                with session_refusals(session_id):
                    await attachment.request(
                        "app_server/catalog/rename",
                        target_procedures.CatalogRenameParams(
                            session_id=session_id, title=title.strip()
                        ),
                        target_procedures.CatalogRenameResponse,
                    )
            finally:
                await attachment.close()
                if session_id not in self._open:
                    try:
                        if not await self._unload_session(session_id):
                            self._schedule_deferred_unload(session_id)
                    except asyncio.CancelledError:
                        self._schedule_deferred_unload(session_id)
                        raise
                    except Exception:
                        logger.warning(
                            "Failed to unload closed target Session %s after title write",
                            session_id,
                            exc_info=True,
                        )
                        self._schedule_deferred_unload(session_id)

    async def close_session(self, session: RuntimeSessionPort) -> None:
        session_id = session.session_id

        async def _close() -> None:
            async with self._session_lock(session_id):
                try:
                    await session.shutdown()
                finally:
                    if session_id not in self._open:
                        if (records := self._start_records.get(session_id)) is not None:
                            await asyncio.wait({records})
                        if not await self._unload_session(session_id):
                            self._schedule_deferred_unload(session_id)

        task = asyncio.create_task(_close())
        cancelled = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
        finally:
            if not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
        if cancelled:
            raise asyncio.CancelledError

    def _cancel_deferred_unload(self, session_id: str) -> None:
        task = self._deferred_unloads.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_deferred_unload(self, session_id: str) -> None:
        if self._manager._close_task is not None:
            return
        existing = self._deferred_unloads.get(session_id)
        if existing is not None and not existing.done():
            return
        logger.debug(
            "Deferring target Session %s unload until residency is unwatched",
            session_id,
        )
        task = asyncio.create_task(
            self._unload_when_unwatched(session_id),
            name=f"target-session-unload:{session_id}",
        )
        self._deferred_unloads[session_id] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._deferred_unloads.get(session_id) is done:
                self._deferred_unloads.pop(session_id, None)
            if not done.cancelled() and (exc := done.exception()) is not None:
                logger.warning(
                    "Deferred unload of target Session %s failed",
                    session_id,
                    exc_info=exc,
                )

        task.add_done_callback(_cleanup)

    async def _unload_when_unwatched(self, session_id: str) -> None:
        manager = self._manager
        while manager._close_task is None:
            if (
                session_id in self._open
                or session_id in manager._cancels
                or session_id in manager._deletes
            ):
                return
            if session_id not in manager._sessions.records:
                self._drop_bound_state(session_id)
                return
            residencies = [
                manager._sessions.residency(record.session_id)
                for record in manager._sessions.tree(session_id)
            ]
            waiting_follower = next((r for r in residencies if r.followers), None)
            if waiting_follower is not None:
                await waiting_follower.unfollowed.wait()
                continue
            waiting_user = next((r for r in residencies if r.users), None)
            if waiting_user is not None:
                await waiting_user.released.wait()
                continue
            async with self._session_lock(session_id):
                if session_id in self._open:
                    return
                if await self._unload_session(session_id):
                    return

    async def _unload_session(self, session_id: str) -> bool:
        """Unload ``session_id``'s tree from the manager without ending it on disk.

        Returns ``True`` when the session is no longer resident (already absent
        or unloaded) and ``False`` when active ownership, followers, users, or
        a concurrent lifecycle operation keeps it resident.
        """
        manager = self._manager
        if manager._close_task is not None:
            self._drop_bound_state(session_id)
            return True
        tree_lock = manager._sessions.find_tree_lock(session_id)
        if tree_lock is None:
            self._drop_bound_state(session_id)
            return True
        async with tree_lock:
            if (
                session_id in self._open
                or manager._close_task is not None
                or session_id in manager._cancels
                or session_id in manager._deletes
            ):
                return session_id not in manager._sessions.records
            if session_id not in manager._sessions.records:
                self._drop_bound_state(session_id)
                return True
            records = list(manager._sessions.tree(session_id))
            tree = [record.session_id for record in records]
            residencies = [manager._sessions.residency(member) for member in tree]
            async with AsyncExitStack() as stack:
                for residency in residencies:
                    await stack.enter_async_context(residency.lock)
                if any(
                    residency.followers or residency.users for residency in residencies
                ):
                    return False
                for residency in residencies:
                    if residency.idle_task is not None:
                        residency.idle_task.cancel()
                        residency.idle_task = None
                errors: list[BaseException] = []
                try:
                    for residency in reversed(residencies):
                        try:
                            await manager._close_residency(residency, "unload")
                        except BaseException as error:
                            errors.append(error)
                finally:
                    manager._forget(tree)
                    manager._completion_budgets.pop(session_id, None)
                    for member in tree:
                        self._drop_bound_state(member)
                raise_if_cancelled(errors)
                if len(errors) == 1:
                    raise errors[0]
                if errors:
                    raise BaseExceptionGroup("Local Session unload failed", errors)
                return True

    def _drop_bound_state(self, session_id: str, *, force: bool = False) -> None:
        self._bound.pop(session_id, None)
        if force or session_id not in self._open:
            self._runtime.pop(session_id, None)

    async def close(self) -> None:
        """Saved Sessions stay as their files hold them."""
        deferred = list(self._deferred_unloads.values())
        self._deferred_unloads.clear()
        for task in deferred:
            task.cancel()
        if deferred:
            await asyncio.gather(*deferred, return_exceptions=True)
        if self._start_records:
            await asyncio.wait(set(self._start_records.values()))
        try:
            await self._manager.close()
        finally:
            # The app server exits without flushing: send the queued spans.
            await asyncio.to_thread(self._genai_spans.flush)

    def _config(self, session_id: str) -> VibeConfigSchema | None:
        state = self._open.get(session_id)
        return None if state is None else state.config.config

    @staticmethod
    def _build_credentials(
        context: UnifiedSessionContext, config: VibeConfigSchema, provider: str | None
    ) -> _TargetCredentials | None:
        if (
            context.provider_credentials is None
            or provider is None
            or provider not in {configured.name for configured in config.providers}
        ):
            return None
        return _TargetCredentials(context.provider_credentials(provider))

    def _set_credentials(
        self, session_id: str, context: UnifiedSessionContext, provider: str
    ) -> None:
        if context.provider_credentials is None:
            return
        current = self._runtime.get(session_id)
        updated = _RuntimeState(
            credentials=_TargetCredentials(context.provider_credentials(provider)),
            budget=None if current is None else current.budget,
        )
        self._runtime[session_id] = updated
        if stack := self._open_stack.get(session_id):
            stack[-1].runtime = updated

    def _save_provider(self, session_id: str, provider: str) -> None:
        path = self._sessions / session_id / _PROVIDER
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(provider, encoding="utf-8")

    def _started_provider(self, session_id: str) -> str | None:
        try:
            return (self._sessions / session_id / _PROVIDER).read_text(encoding="utf-8")
        except OSError:
            return None

    def _prune_released(self) -> None:
        held = {*self._manager.listed_session_ids(), *self._open}
        for released in (self._bound.keys() | self._runtime.keys()) - held:
            self._drop_bound_state(released)

    def _refuse_turn_limit_change(
        self, session_id: str, turn_limit: int | None
    ) -> None:
        self._prune_released()
        bound = self._bound.get(session_id)
        if bound is not None and bound.turn_limit != turn_limit:
            target_unsupported(
                "Changing the turn limit (--max-turns) of a Session this app "
                "server still holds"
            )

    async def _admit_open_record(
        self,
        session_id: str,
        *,
        request: OpenRequest,
        cwd: str,
        turn_limit: int | None,
        credentials: _TargetCredentials | None,
        observations: TargetObservationQueue,
        attribution: Callable[[], Mapping[str, str]],
        derived: Callable[[], LocalRuntimeAdapterConfig],
        prior_runtime: _RuntimeState | None,
    ) -> LocalManagerAttachment:
        prior_genai = self._genai_spans.snapshot(session_id)
        if stack := self._open_stack.get(session_id):
            stack[-1].genai = prior_genai
        pushed = False
        try:
            await asyncio.to_thread(
                self._genai_spans.open,
                session_id,
                request.context.config_orchestrator.config,
            )
            existing = self._open.get(session_id)
            open_state = _OpenState(
                owner=(
                    existing.owner
                    if existing is not None
                    else (request.owner if request.owner is not None else object())
                ),
                workspace=Path(cwd),
                turn_limit=turn_limit,
                config=request.context.config_orchestrator,
            )
            budget_source = request.derivation.adapter_config.completion_budget
            runtime_state = _RuntimeState(
                credentials=credentials,
                budget=(
                    _TargetBudget(budget_source, derived)
                    if budget_source is not None
                    else None
                ),
            )
            record = _OpenRecord(
                observations=observations,
                open=open_state,
                runtime=runtime_state,
                genai=self._genai_spans.snapshot(session_id),
            )
            self._observations.follow(session_id, observations, attribution)
            self._open_stack.setdefault(session_id, []).append(record)
            self._open[session_id] = open_state
            self._runtime[session_id] = runtime_state
            self._cancel_deferred_unload(session_id)
            pushed = True
            return LocalSessionTransport.attach(
                self._manager, session_id_factory=lambda: session_id
            )
        except BaseException:
            if pushed:
                self._rollback_open_record(session_id, observations, prior_runtime)
            else:
                self._genai_spans.restore(session_id, prior_genai)
            raise

    def _pop_open_record(
        self, session_id: str, observations: TargetObservationQueue | None
    ) -> bool:
        if observations is None:
            self._open_stack.pop(session_id, None)
            return True
        stack = self._open_stack.get(session_id)
        if not stack:
            return True
        was_top = stack[-1].observations is observations
        stack[:] = [rec for rec in stack if rec.observations is not observations]
        if not stack:
            self._open_stack.pop(session_id, None)
            return True
        if was_top:
            top = stack[-1]
            self._open[session_id] = top.open
            self._runtime[session_id] = top.runtime
            self._genai_spans.restore(session_id, top.genai)
        return False

    def _rollback_open_record(
        self,
        session_id: str,
        observations: TargetObservationQueue,
        prior_runtime: _RuntimeState | None,
    ) -> None:
        self._observations.forget(session_id, observations)
        if not self._pop_open_record(session_id, observations):
            return
        self._clear_open_state(session_id)
        if session_id in self._manager._sessions.records:
            if prior_runtime is None:
                self._runtime.pop(session_id, None)
            else:
                self._runtime[session_id] = prior_runtime
            self._schedule_deferred_unload(session_id)

    def _clear_open_state(self, session_id: str) -> None:
        # Before its config goes: a Turn still running keeps exporting with it.
        self._genai_spans.forget(session_id)
        self._open.pop(session_id, None)
        if session_id not in self._manager._sessions.records:
            self._runtime.pop(session_id, None)

    def _forget(
        self, session_id: str, observations: TargetObservationQueue | None = None
    ) -> None:
        """Drop what the Session's open set.

        With ``observations``, only that open ends, and the rest goes only when
        no other open of the Session is left: the same Session reopened
        meanwhile, or a reopen that failed, keeps what its open set and sends
        its own attribution.
        """
        obs_empty = self._observations.forget(session_id, observations)
        stack_empty = self._pop_open_record(session_id, observations)
        if not (obs_empty and stack_empty):
            return
        self._clear_open_state(session_id)

    async def _learn_left_turn(
        self, attachment: LocalManagerAttachment, session_id: str
    ) -> str | None:
        """Learn the reopened Session's latest Turn; the one it runs, if any.

        The reopen carries on a Turn a stopped process left, or ends it, with
        the outcome of a tool it abandons. Neither starts again, and a tool
        outcome names only its Turn.
        """
        # Without pages the target answers every entry (see the transport's
        # `_paged`); only the latest Turn counts here.
        read = await attachment.request(
            "app_server/session/read",
            target_procedures.SessionReadParams(
                session_id=session_id,
                history=PageRequest(limit=1),
                turns=PageRequest(limit=1),
            ),
            target_procedures.SessionReadResponse,
        )
        running = read.state.active_turn_id
        latest = read.state.turns.items if read.state.turns is not None else []
        for turn in latest:
            self._observations.remember_turn(session_id, turn.id)
        if running is not None:
            self._observations.remember_turn(session_id, running)
        return running

    async def _learn_left_subagent_turns(
        self, attachment: LocalManagerAttachment, session_id: str
    ) -> list[tuple[str, str]]:
        """The Turn each subagent of the reopened Session runs, by subagent.

        The reopen carries them on too, also when the root is idle.
        """
        left: list[tuple[str, str]] = []
        cursor: str | None = None
        with session_refusals(session_id):
            while True:
                page = await attachment.request(
                    "app_server/subagents/list",
                    target_procedures.SubagentsListParams(
                        parent_session_id=session_id,
                        page=ListPageRequest(cursor=cursor),
                    ),
                    target_procedures.SubagentsListResponse,
                )
                for item in page.items:
                    read = await attachment.request(
                        "app_server/session/read",
                        target_procedures.SessionReadParams(
                            session_id=item.session.id,
                            history=PageRequest(limit=1),
                            turns=PageRequest(limit=1),
                        ),
                        target_procedures.SessionReadResponse,
                    )
                    if (running := read.state.active_turn_id) is not None:
                        self._observations.remember_turn(item.session.id, running)
                        left.append((item.session.id, running))
                cursor = page.next_cursor
                if cursor is None:
                    return left

    def _completion_metadata(self, session_id: str) -> dict[str, str]:
        """The attribution of the Session's latest open still live."""
        return self._observations.host_context_of(session_id)

    async def saved_running_turn(self, session_id: str) -> str | None:
        """The Turn the saved Session ran when its process stopped, else one of
        its subagents', if any; read from its files, without taking the Session.

        A reopen carries a subagent's Turn on also when the root is idle.
        """
        journal = self._sessions / session_id / TARGET_JOURNAL
        snapshot = await load_saved_snapshot(journal, session_id)
        if snapshot is None:
            return None
        if snapshot.state.active_turn_id is not None:
            return snapshot.state.active_turn_id
        try:
            state = await load_saved_journal(
                JsonFileSessionJournal(journal), session_id
            )
        except SessionControlPlaneError:
            # Unreadable: the reopen itself refuses it.
            return None
        children = state.children.values() if state is not None else ()
        return min(
            (child.turn_id for child in children if isinstance(child, RunningChild)),
            default=None,
        )

    async def saved_workdir(self, session_id: str) -> str | None:
        """The folder a reopen binds the saved Session to; ``None`` without one.

        Read as a reopen reads it: the read model, with what the journal
        committed after it. A move commits its folder in the journal first.
        """
        journal = self._sessions / session_id / TARGET_JOURNAL
        snapshot = await load_saved_snapshot(journal, session_id)
        if snapshot is None:
            return None
        try:
            state = await load_saved_journal(
                JsonFileSessionJournal(journal), session_id
            )
        except SessionControlPlaneError:
            # Unreadable: the reopen itself refuses it.
            state = None
        if state is not None:
            snapshot = with_committed_config(snapshot, state, binds_workdir=True)
        return snapshot.agent_config.workdir

    async def running_model(self, session_id: str) -> str | None:
        """The name of the model the target saved ``session_id`` running.

        None for a Session the target never started, or whose saved state it
        cannot read: its reopen reports that.
        """
        try:
            snapshot = await load_saved_snapshot(
                self._sessions / session_id / TARGET_JOURNAL, session_id
            )
        except SessionControlPlaneError:
            logger.warning(
                "Could not read the model of target Session %s",
                session_id,
                exc_info=True,
            )
            return None
        model = snapshot.agent_config.completion.get("model") if snapshot else None
        return model if isinstance(model, str) else None

    async def _saved_message_id(self, session_id: str) -> str | None:
        """The user message the saved history names last.

        A Turn left running calls the model before this open's transport
        exists, which is what names the message of a Turn sent from here.
        """
        snapshot = await load_saved_snapshot(
            self._sessions / session_id / TARGET_JOURNAL, session_id
        )
        history = snapshot.state.history if snapshot is not None else None
        if history is None:
            return None
        for entry in reversed(history.items):
            if isinstance(entry, MessageHistoryEntry) and entry.role == "user":
                return entry.id
        return None

    async def _bind(
        self, definition: SessionDefinition, root: LocalSessionWorkspace | None
    ) -> LocalSessionBinding:
        """The host resources of a Session the manager opens: a root, or one
        of its subagents.

        A subagent shares its root's: the root's open registered them. It runs
        in the root's folder, on its credential, budget, turn limit and
        attribution, and keeps its own background processes.
        """
        session_id = definition.session_id
        root_id = root.definition.session_id if root is not None else None
        if session_id is not None and root_id is not None:
            self._observations.adopt(session_id, root_id)
        owner = root_id or session_id
        open_state = self._open.get(owner) if owner else None
        workspace = None if open_state is None else open_state.workspace
        # Its folder, where a move puts it; one saved without it keeps the
        # folder it opened in.
        if definition.agent_config.workdir is not None:
            workspace = Path(definition.agent_config.workdir)
        if session_id is None or owner is None or workspace is None:
            raise RuntimeError(f"No folder was set for target Session {session_id!r}")
        # The Session runs under the definition its binding returns, so each bind
        # applies the last open's limit: one without lifts the limit a start saved.
        turn_limit = None if open_state is None else open_state.turn_limit
        definition = definition.with_agent_config(
            definition.agent_config.model_copy(update={"max_iterations": turn_limit})
        )
        executor = _HostTools(workspace)
        # Reported to clients, which list, follow and stop them.
        processes = BackgroundProcessToolHandler(
            TransportBackgroundProcessGateway(
                LocalBackgroundProcessTransport(
                    self._sessions / session_id / _PROCESSES
                ),
                wait_slice_ms=LOCAL_PROCESS_WAIT_SLICE_MS,
            ),
            report_to_clients=True,
        )
        runtime_state = self._runtime.get(owner)
        has_credentials = (
            runtime_state is not None and runtime_state.credentials is not None
        )
        self._bound[session_id] = _BoundConfig(
            turn_limit=turn_limit, has_credentials=has_credentials
        )
        provider_name = str(definition.agent_config.completion.get("type") or "")
        return LocalSessionBinding(
            definition=definition,
            runtime_builtin_tools={
                **build_sandbox_tool_handlers(executor),
                **build_background_process_tool_handlers(processes),
            },
            command_environment=core_protocol.UnixCommandEnvironment(),
            filesystem=SandboxFilesystemHandler(executor),
            background_process_handler=processes,
            provider_credentials=(
                _SessionCredentials(self._runtime, owner, provider_name)
                if has_credentials
                else None
            ),
            completion_metadata=lambda: self._completion_metadata(owner),
            completion_budget=_SessionBudget(self._runtime, owner),
        )


def _attribution(
    derived: LocalRuntimeAdapterConfig,
    *,
    sent_message_id: str | None,
    saved_message_id: str | None,
) -> dict[str, str]:
    """Vibe's attribution of a model call, as local Sessions send it.

    Read at each call, from the Session's latest settings. The message is the
    one last sent as a Turn's input, else the one the saved history names; the
    runtime sets ``call_type`` per call.
    """
    source = derived.completion_metadata
    if source is None:
        return {}
    metadata = {
        key: value for key, value in source("agent", 0).items() if key != "call_type"
    }
    named = sent_message_id
    if named is None and "message_id" not in metadata:
        named = saved_message_id
    if named is not None:
        metadata["message_id"] = named
    return metadata


async def _interrupt_left_turn(
    attachment: LocalManagerAttachment, session_id: str, turn_id: str
) -> bool:
    """End, as interrupted, the Turn a stopped process left running; whether
    it was still running.

    The runtime carries it on when the Session reopens, so this follows right
    after: a model call it already resent is not taken back.
    """
    with session_refusals(session_id):
        # A Turn that ended meanwhile has nothing left to stop.
        with suppress(SessionTurnConflictError):
            await attachment.request(
                "app_server/session/turn/interrupt",
                target_procedures.TurnInterruptParams(
                    session_id=session_id,
                    expected_turn_id=turn_id,
                    reason=_LEFT_TURN_INTERRUPTED,
                ),
                target_procedures.TurnInterruptResponse,
            )
            return True
        return False


async def _interrupt_left_turns(
    attachment: LocalManagerAttachment, turns: list[tuple[str, str]]
) -> bool:
    """End each ``(Session, Turn)`` a stopped process left running; whether
    any was still running.
    """
    ended = False
    for session_id, turn_id in turns:
        ended = await _interrupt_left_turn(attachment, session_id, turn_id) or ended
    return ended


def _saved_session_ids(sessions: Path) -> list[str]:
    if not sessions.is_dir():
        return []
    return [
        folder.name
        for folder in sessions.iterdir()
        if (folder / TARGET_JOURNAL).is_file()
    ]


def _log_removal_failure(function: object, path: str, exc: BaseException) -> None:
    if isinstance(exc, FileNotFoundError):
        return
    logger.warning(
        "Could not remove %s of a deleted target Session", path, exc_info=exc
    )


def _agent_config(
    context: UnifiedSessionContext, derived: SessionConfig, *, workdir: str
) -> tuple[AgentConfig, str]:
    """The Agent a Session starts with, or switches its model to, and its provider.

    Skills are off: nothing binds them. Programmatic tool calling is on, as on
    local Sessions: background processes and subagents need it, and Vibe's
    settings turn them off. Subagents keep Vibe's limits: one level, and
    ``max_concurrent_subagents`` Turns at once. The approval gate decides
    every permission-checked call. ``derived`` is the configuration being
    applied: its provider,
    models, their settings, output caps, windows and thresholds, and the
    instructions of ``workdir``, the folder its tools run in. It is read
    instead of the shared config, which a value from the server only holds
    once the Session runs it.
    """
    config = context.config_orchestrator.config
    limits = derived.local
    provider = next(
        (known for known in config.providers if known.name == limits.provider), None
    )
    if provider is None:
        raise ValueError(f"Provider '{limits.provider}' not found in configuration.")
    models = _model_fields(
        derived, _completion_type(provider), _compaction_window(context, derived)
    )
    agent = AgentConfig(
        completion={**_completion(provider, limits.active_model), **models.completion},
        # Vibe's compaction model, the agent's own unless the config names
        # another: without it, compaction would run on ``completion`` and
        # inherit the agent's cap.
        compaction_completion={
            **_completion(provider, limits.compaction_model),
            **models.compaction_completion,
        },
        auto_compact_threshold=models.auto_compact_threshold,
        name="vibe",
        instructions=derived.core.system_instructions,
        workdir=workdir,
        sandbox_access="full",
        # 0 means "as long as the whole request may take".
        stream_idle_timeout_seconds=config.api_stream_idle_timeout
        or config.api_timeout
        or None,
        builtins={
            "skills": False,
            "subagents": config.enable_subagents,
            "background_processes": config.enable_background_processes,
        },
        # Vibe's limits on local Sessions: one level of subagents, and at most
        # this many of them running a Turn at once.
        subagent_policy=SubagentPolicy(
            max_depth=1, concurrent_child_turn_limit=config.max_concurrent_subagents
        )
        if config.enable_subagents
        else None,
        permission_policy=PermissionPolicy.model_validate(TARGET_PERMISSION_POLICY),
    )
    return agent, provider.name


def _held_cap(
    cap: int | None, route: LocalModelRoute, limits: LocalRuntimeAdapterConfig
) -> int | None:
    """``cap`` held to the model's bounds, as the local runtime holds it per request.

    The bounds are the model's max output, the room its window leaves above the
    compaction threshold, and the Session's own limit; an unknown one bounds
    nothing. Without ``cap``, the Session's own limit is sent as is, as the local
    runtime sends it. The target runtime sends ``max_tokens`` as written.
    """
    if cap is None:
        return limits.max_tokens
    for bound in (route.max_output_tokens, route.output_room, limits.max_tokens):
        if bound is not None:
            cap = min(cap, bound)
    return cap


@dataclass(frozen=True, slots=True)
class _ModelFields:
    """What a model write sets on a target Session's Agent."""

    completion: dict[str, JsonValue]
    compaction_completion: dict[str, JsonValue]
    auto_compact_threshold: int | None

    def update(self) -> dict[str, JsonValue]:
        """The fields as an ``AgentConfig`` update; an unknown threshold clears
        the previous model's, as the start leaves it unset.
        """
        return {
            "completion": self.completion,
            "compaction_completion": self.compaction_completion,
            "auto_compact_threshold": self.auto_compact_threshold,
        }


def _model_fields(
    derived: SessionConfig, completion_type: str | None, compaction_window: int | None
) -> _ModelFields:
    """What a model write sets: the agent's and the compaction model's
    ``completion`` keys (each model, its thinking level and sampling, its cap
    and its window) and the compaction threshold, as the local runtime applies
    them.

    The window and threshold are Vibe's, which clients show: a threshold fitted
    to Vibe's window can fall outside the range of the window the target would
    find, which fails the write.
    """
    limits = derived.local
    facts = derived.core.settings.context.model_facts
    agent_cap = _held_cap(limits.agent_max_tokens, limits.active_model, limits)
    compaction_cap = _held_cap(
        limits.compaction_max_tokens, limits.compaction_model, limits
    )
    return _ModelFields(
        completion=_limited(
            _route_fields(limits.active_model, completion_type),
            max_tokens=agent_cap,
            context_window=facts.context_window,
        ),
        compaction_completion=_limited(
            _route_fields(limits.compaction_model, completion_type),
            max_tokens=compaction_cap,
            context_window=compaction_window,
        ),
        auto_compact_threshold=facts.compaction_threshold,
    )


def _compaction_window(
    context: UnifiedSessionContext, derived: SessionConfig
) -> int | None:
    """The compaction model's window: the agent's when it is the same model.

    A separate one is read from the config, as the start reads it: Vibe's
    derivation carries no compaction model window.
    """
    limits = derived.local
    if limits.compaction_model.model == limits.active_model.model:
        return derived.core.settings.context.model_facts.context_window
    return context.config_orchestrator.config.get_compaction_model().max_context_length


def _route_fields(
    route: LocalModelRoute, completion_type: str | None
) -> dict[str, JsonValue]:
    """``route``'s model, thinking level and sampling in ``completion_type``'s
    keys, where the local runtime sends them and the target's config takes
    them: only its Mistral config takes ``top_p``.

    The level goes out as written, "off" included, as the local runtime sends
    it; the target fits it to the model.
    """
    fields: dict[str, JsonValue] = {"model": route.model}
    if completion_type is None:
        return fields
    if completion_type == "anthropic":
        fields["thinking"] = route.thinking
        return fields
    fields["reasoning_effort"] = route.thinking
    if _sampled(completion_type, route):
        fields["temperature"] = route.temperature
    if completion_type == "mistral" and route.top_p is not None:
        fields["top_p"] = route.top_p
    return fields


def _sampled(completion_type: str, route: LocalModelRoute) -> bool:
    """Whether the model takes sampling settings: on the Responses API, only
    the models before reasoning do.
    """
    return completion_type != "openai_responses" or route.model.startswith(
        _RESPONSES_SAMPLED_MODELS
    )


def _commands(
    session: TargetRuntimeSession, transport: TargetSessionApiTransport
) -> SessionApiCommands:
    """The Session's commands; its fit check writes models through them."""
    commands = SessionApiCommands.for_target(
        session,
        transport,
        approval_transport(transport),
        partial(_written_model, session, transport),
    )
    session.check_by_writing = commands.write_target_model
    return commands


def _written_model(
    session: TargetRuntimeSession,
    transport: TargetSessionApiTransport,
    derived: SessionConfig,
) -> TargetModelWrite | None:
    """The model fields a configuration ``derived`` writes to ``session``,
    under the keys of the completion type it runs; None when it writes none.

    The Session keeps its provider. One saved without its provider record
    keeps the provider and models it runs, and takes only their settings:
    which model names that provider serves is unknown. A configuration that changes the model settings of one it
    cannot take is refused, so the pick is not answered as applied; one
    that changes none of them writes nothing, so a write of other settings
    goes through.
    """
    if not transport.started:
        # ``start`` writes what changed while it ran.
        return None
    # The model settings only: the Session keeps its provider's settings, so a
    # provider setting changed since then, even one the target cannot run,
    # does not fail an apply. The context of the folder the Session runs in,
    # which a move changes.
    context = session.context
    window = _compaction_window(context, derived)

    def write(running: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        completion_type = cast(str | None, running.get("type"))
        fields = _model_fields(derived, completion_type, window).update()
        provider, kept = session.provider, session.derived
        if provider == derived.local.provider or (
            provider is None
            and running.get("model") == derived.local.active_model.model
            and _models_of(derived) == _models_of(kept)
        ):
            return fields
        if (
            fields
            != _model_fields(
                kept, completion_type, _compaction_window(context, kept)
            ).update()
        ):
            raise model_change_refusal(provider, derived.local.provider)
        return {}

    return write


def _models_of(config: SessionConfig) -> tuple[str, str, str]:
    """The provider and the models ``config`` names."""
    limits = config.local
    return (limits.provider, limits.active_model.model, limits.compaction_model.model)


async def _write_move(
    attachment: LocalManagerAttachment, session_id: str, agent: AgentConfig
) -> None:
    """Move a Session that just started to ``agent``'s folder: the
    ``config/write`` an open Session's move sends.
    """
    with session_refusals(session_id):
        await attachment.request(
            "app_server/session/config/write",
            target_procedures.ConfigWriteParams(session_id=session_id, config=agent),
            target_procedures.ConfigWriteResponse,
        )


async def _to_the_end(write: Awaitable[None]) -> None:
    """Await ``write``; a cancellation of the caller waits for it to end first."""
    task = asyncio.ensure_future(write)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("A write the caller left failed", exc_info=error)
        raise


async def _run_start_steps(
    session_id: str, steps: Mapping[str, Callable[[], Awaitable[None]]]
) -> None:
    """Run each step of a start, logging its failure, not raising it."""
    for step, run in steps.items():
        try:
            await run()
        except Exception:
            logger.warning(
                "Target Session %s started, but could not %s",
                session_id,
                step,
                exc_info=True,
            )


async def _write_picks_during_start(
    attachment: LocalManagerAttachment,
    session: TargetRuntimeSession,
    context: UnifiedSessionContext,
    agent: AgentConfig,
    derived: SessionConfig,
    provider: str,
) -> None:
    """Write a model picked while ``session`` started on ``derived`` with ``agent``,
    and pin it.

    The pick was only recorded (the Session counted as unstarted), so it is
    written before any command runs. A model of another provider, which a
    pick checked before the start bound the provider can bring, stays unwritten.
    """
    while (picked := session.derived) is not derived:
        derived = picked
        if picked.local.provider != provider:
            continue
        agent = _with_models(
            agent,
            _model_fields(
                picked,
                cast(str | None, agent.completion.get("type")),
                _compaction_window(context, picked),
            ).update(),
        )
        with session_refusals(session.session_id):
            await attachment.request(
                "app_server/session/config/write",
                target_procedures.ConfigWriteParams(
                    session_id=session.session_id, config=agent
                ),
                target_procedures.ConfigWriteResponse,
            )
        await session.pin_model(picked)


def _with_models(agent: AgentConfig, fields: Mapping[str, JsonValue]) -> AgentConfig:
    """``agent`` with the model ``fields`` of ``_model_fields`` written over."""
    update: dict[str, object] = {}
    for name, value in fields.items():
        if not isinstance(value, dict):
            update[name] = value
            continue
        running = getattr(agent, name) or {}
        update[name] = {
            **{key: kept for key, kept in running.items() if key not in _MODEL_KEYS},
            **value,
        }
    return agent.model_copy(update=update)


_MODEL_KEYS = frozenset({
    "model",
    "max_tokens",
    "context_window",
    "reasoning_effort",
    "thinking",
    "temperature",
    "top_p",
})
"""The ``completion`` keys ``_model_fields`` writes."""


def _limited(
    completion: dict[str, JsonValue], **limits: int | None
) -> dict[str, JsonValue]:
    return {
        **completion,
        **{key: value for key, value in limits.items() if value is not None},
    }


def _completion_type(provider: ProviderConfig) -> str | None:
    """The target's completion type for ``provider``; None when it has none."""
    if provider.backend == Backend.MISTRAL:
        return "mistral"
    return _COMPLETION_TYPES.get(provider.api_style)


def _completion(
    provider: ProviderConfig, route: LocalModelRoute
) -> dict[str, JsonValue]:
    """The target's completion settings for ``route`` on ``provider``: its
    endpoint and credential, and the model's settings (``_route_fields``).
    """
    if provider.extra_headers:
        target_unsupported(f"Extra headers (provider '{provider.name}')")
    completion_type = _completion_type(provider)
    if completion_type is None:
        target_unsupported(
            f"The '{provider.api_style}' API style of provider '{provider.name}'"
        )
    if completion_type == "mistral":
        completion: dict[str, JsonValue] = {"type": "mistral"}
        if provider.api_base:
            # The Mistral SDK adds the version itself.
            completion["base_url"] = provider.api_base.rstrip("/").removesuffix("/v1")
        if provider.api_key_env_var:
            completion["api_key_env_var"] = provider.api_key_env_var
    else:
        if not provider.api_key_env_var:
            target_unsupported(
                f"A provider without an API key (provider '{provider.name}')"
            )
        completion = {
            "type": completion_type,
            "base_url": provider.api_base,
            "api_key_env_var": provider.api_key_env_var,
        }
        if _sampled(completion_type, route) and route.top_p is not None:
            _warn_top_p_left_out(provider.name, route.model)
    return {**completion, **_route_fields(route, completion_type)}


@cache
def _warn_top_p_left_out(provider: str, model: str) -> None:
    logger.warning(
        "top_p of model '%s' (provider '%s') is not sent: target Sessions send "
        "it only to Mistral providers",
        model,
        provider,
    )


class _HostTools:
    """Run built-in file tools and ``bash`` in one folder, as on local Sessions."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace

    async def execute(self, request: SandboxToolRequest) -> ToolExecutionResult:
        payload = {**request.arguments, "workspace": str(self._workspace)}
        response = await asyncio.to_thread(
            sandbox_helpers.execute,
            request.operation,
            cast(sandbox_helpers.SandboxToolRequest, payload),
        )
        return ToolExecutionResultAdapter.validate_python(response)


class _TargetCredentials:
    """Vibe's provider credential in the target runtime's credential classes."""

    def __init__(self, owner: ProviderCredentialProvider) -> None:
        self._owner = owner

    async def resolve(self) -> target_credentials.ProviderCredentialResult:
        answer = await self._owner.resolve()
        if isinstance(answer, ProviderAuthRequired):
            return target_credentials.ProviderAuthRequired(
                reason=answer.reason, provider=answer.provider, message=answer.message
            )
        return target_credentials.ProviderCredentialSnapshot(
            token=answer.token, headers=answer.headers, revision=answer.revision
        )

    async def reject(
        self,
        *,
        observed_revision: str,
        reason: target_credentials.ProviderRejectionReason,
    ) -> None:
        await self._owner.reject(observed_revision=observed_revision, reason=reason)


class _TargetBudget:
    """The run's ``SharedCompletionBudget`` as the target runtime's ``CompletionBudget``.

    Each call is priced as the local runtime prices it: by the route of its
    model in the settings Vibe derived last, the agent's or the compaction
    model's. A model neither names has no price, which a price limit refuses.
    A spent limit interrupts the Turn; ``pricing_unavailable`` fails it.
    """

    def __init__(
        self,
        shared: SharedCompletionBudget,
        derived: Callable[[], LocalRuntimeAdapterConfig],
    ) -> None:
        self._shared = shared
        self._derived = derived

    async def admission(self, config: CompletionConfig) -> CompletionBudgetStop | None:
        reason = await self._shared.admission_reason(self._pricing(config))
        if reason is None:
            return None
        return CompletionBudgetStop(
            reason, ends_turn="fail" if reason == "pricing_unavailable" else "interrupt"
        )

    async def record(self, usage: CompletionUsage, config: CompletionConfig) -> None:
        input_tokens, output_tokens = usage.input_tokens, usage.output_tokens
        await self._shared.record(
            RustTokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                # As the local runtime counts it: a provider's own total may
                # add tokens, such as reasoning, that its output count leaves out.
                total_tokens=input_tokens + output_tokens,
                cached_input_tokens=min(usage.cache_read_tokens, input_tokens),
            ),
            self._pricing(config),
        )

    def _pricing(self, config: CompletionConfig) -> CompletionPricing | None:
        derived = self._derived()
        for route in (derived.active_model, derived.compaction_model):
            if route.model == config.model:
                return route.pricing
        return None


@dataclass(slots=True)
class _SessionLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiters: int = 0


@dataclass(frozen=True, slots=True)
class _OpenState:
    owner: object
    workspace: Path
    turn_limit: int | None
    config: ConfigOrchestrator[VibeConfigSchema]


@dataclass(frozen=True, slots=True)
class _RuntimeState:
    credentials: _TargetCredentials | None = None
    budget: _TargetBudget | None = None


@dataclass(slots=True)
class _OpenRecord:
    observations: TargetObservationQueue
    open: _OpenState
    runtime: _RuntimeState
    genai: _Destination | None


@dataclass(frozen=True, slots=True)
class _BoundConfig:
    turn_limit: int | None
    has_credentials: bool


class _SessionCredentials:
    def __init__(
        self, store: dict[str, _RuntimeState], session_id: str, provider: str
    ) -> None:
        self._store = store
        self._session_id = session_id
        self._provider = provider

    async def resolve(self) -> target_credentials.ProviderCredentialResult:
        state = self._store.get(self._session_id)
        current = None if state is None else state.credentials
        if current is None:
            return target_credentials.ProviderAuthRequired(
                reason="missing",
                provider=self._provider,
                message=f"No credentials are configured for target Session {self._session_id}",
            )
        return await current.resolve()

    async def reject(
        self,
        *,
        observed_revision: str,
        reason: target_credentials.ProviderRejectionReason,
    ) -> None:
        state = self._store.get(self._session_id)
        current = None if state is None else state.credentials
        if current is not None:
            await current.reject(observed_revision=observed_revision, reason=reason)


class _SessionBudget:
    def __init__(self, store: dict[str, _RuntimeState], session_id: str) -> None:
        self._store = store
        self._session_id = session_id

    async def admission(self, config: CompletionConfig) -> CompletionBudgetStop | None:
        state = self._store.get(self._session_id)
        current = None if state is None else state.budget
        if current is None:
            return None
        return await current.admission(config)

    async def record(self, usage: CompletionUsage, config: CompletionConfig) -> None:
        state = self._store.get(self._session_id)
        current = None if state is None else state.budget
        if current is not None:
            await current.record(usage, config)


__all__ = ["TargetSessionStore"]
