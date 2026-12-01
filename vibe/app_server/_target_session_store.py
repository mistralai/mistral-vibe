"""The target runtime's Sessions of one store (``mistralai.vibe.harness``).

Each Session uses the usual ``unified/<id>/`` folder and keeps the runtime's
files in ``target/``. Sessions are core-only: file tools, host ``bash`` and
background processes, no MCP, connectors, skills, hooks or subagents. Each
Session's model and tool facts reach the app server in process
(``_target_observations``). Importing this module loads the target runtime, so
``TargetRuntimeHost`` imports it lazily.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
import shutil
from typing import TYPE_CHECKING, cast

from mistralai.vibe.harness import sandbox_helpers
from mistralai.vibe.harness.app_server.session import (
    AgentConfig,
    PermissionPolicy,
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
from mistralai.vibe.harness.app_server.session.local_saved import SavedSessionsPolicy
from mistralai.vibe.harness.app_server.session.local_store import load_saved_snapshot
from mistralai.vibe.harness.app_server.session.models import PageRequest
from mistralai.vibe.harness.app_server.session.models.history import MessageHistoryEntry
from mistralai.vibe.harness.app_server.session.transport import SessionTurnConflictError
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime.completion import credentials as target_credentials
from mistralai.vibe.harness.runtime.completion.budget import CompletionBudgetStop
from mistralai.vibe.harness.runtime.hosts.local import (
    LOCAL_PROCESS_WAIT_SLICE_MS,
    LocalBackgroundProcessTransport,
)
from mistralai.vibe.harness.runtime.hosts.local.journal import JsonFileSessionJournal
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
from mistralai_vibe_local_harness.vibe import ProviderAuthRequired
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    OpenedSession,
    OpenRequest,
    RuntimeHost,
    target_unsupported,
)
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._target_observations import (
    TargetObservationQueue,
    TargetObservations,
)
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_errors import approval_transport, session_refusals
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server.approvals import TARGET_PERMISSION_POLICY
from vibe.core.types import Backend
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from mistralai.vibe.harness.runtime.completion.config import CompletionConfig
    from mistralai.vibe.harness.runtime.completion.models import CompletionUsage

    from mistralai_vibe_local_harness.vibe import (
        CompletionPricing,
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
        ProviderCredentialProvider,
        SharedCompletionBudget,
    )
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )
    from vibe.core.config.models import ProviderConfig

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


class TargetSessionStore:
    """The target runtime's Sessions in one store's ``unified/`` folder."""

    def __init__(self, host: RuntimeHost, sessions: Path) -> None:
        self._host = host
        self._sessions = sessions
        self._observations = TargetObservations()
        self._manager = LocalSessionManager(
            binding_factory=self._bind,
            journal_factory=lambda session_id: JsonFileSessionJournal(
                sessions / session_id / TARGET_JOURNAL
            ),
            saved_sessions=SavedSessionsPolicy(
                session_ids=lambda: _saved_session_ids(sessions)
            ),
            callback_timeout=_APPROVAL_DEADLINE,
            sink=self._observations,
            completion_observation_contexts=self._observations.context,
        )
        # Set before a Session opens, read when the manager binds it.
        self._workspaces: dict[str, Path] = {}
        self._turn_limits: dict[str, int | None] = {}
        # The limit each Session was last bound with in this process.
        self._bound_limits: dict[str, int | None] = {}
        self._credentials: dict[str, _TargetCredentials] = {}
        self._budgets: dict[str, _TargetBudget] = {}

    async def open(
        self, session_id: str, request: OpenRequest, *, create: bool
    ) -> OpenedSession:
        context, derivation = request.context, request.derivation
        cwd = request.cwd or str(Path.cwd())
        # The open's turn limit, read at each bind. 0 sets none, like no limit
        # (Core refuses 0). Locally both fall back to a 1,000 default; target
        # Sessions have no default limit, before and after this one was added.
        turn_limit = request.options.max_turns or None
        self._refuse_turn_limit_change(session_id, turn_limit)
        # Set below; the attribution and the budget read them at each model call.
        opened: TargetRuntimeSession | None = None
        transport: TargetSessionApiTransport | None = None
        saved_message_id: str | None = None
        # A view of the Session still open here keeps its own until this one
        # opens: its running Turn may call the model meanwhile.
        earlier = self._observations.host_context_source(session_id)

        def attribution() -> dict[str, str]:
            if opened is None and earlier is not None:
                return dict(earlier())
            derived = derivation.adapter_config if opened is None else opened.derived
            return _attribution(
                derived,
                sent_message_id=None if transport is None else transport.message_id,
                saved_message_id=saved_message_id,
            )

        observations = TargetObservationQueue()
        # First: the shutdown of this Session's earlier open, if it is still
        # open, then leaves the folder, turn limit, budget and credential set
        # below alone (``_forget``). Before the reopen, which carries on a Turn
        # the stopped process left running: its model calls send this open's
        # attribution, and its records carry the same message. A failed open
        # gives both back to the open below.
        unfollow = self._observations.follow(session_id, observations, attribution)
        try:
            await self._set_open_state(
                session_id,
                request,
                create=create,
                cwd=Path(cwd),
                turn_limit=turn_limit,
                derived=lambda: (
                    derivation.adapter_config if opened is None else opened.derived
                ),
            )
        except BaseException:
            unfollow()
            raise
        attachment = LocalSessionTransport.attach(
            self._manager, session_id_factory=lambda: session_id
        )

        async def start() -> str:
            # Model and credential come from one config read, at start.
            agent_config, provider = _agent_config(context, derivation, session.derived)
            self._set_credentials(session_id, context, provider)
            with session_refusals():
                started = await attachment.request(
                    "app_server/session/start",
                    target_procedures.SessionStartParams(agent_config=agent_config),
                    target_procedures.SessionStartResponse,
                )
            await asyncio.to_thread(self._save_provider, session_id, provider)
            return started.last_event_id

        ended_left_turn = False
        if not create:
            try:
                saved_message_id = await self._saved_message_id(session_id)
                with session_refusals():
                    # Takes the lock, so a Session another process holds fails here.
                    async with self._manager.following(session_id):
                        pass
                    left_turn = await self._learn_left_turn(attachment, session_id)
                if left_turn is not None and request.interrupt_left_turn:
                    ended_left_turn = await _interrupt_left_turn(
                        attachment, session_id, left_turn
                    )
            except BaseException:
                unfollow()
                await attachment.close()
                raise
        transport = TargetSessionApiTransport(
            attachment, session_id, start=start if create else None
        )
        session = TargetRuntimeSession(
            transport,
            cwd=cwd,
            ephemeral=create,
            started_by_session_id=request.started_by_session_id,
            ended_left_turn=ended_left_turn,
            on_shutdown=lambda: self._forget(session_id, observations),
            derived=derivation.adapter_config,
            observations=observations,
        )
        opened = session
        return OpenedSession(
            host=self._host,
            session=session,
            context=context,
            commands=SessionApiCommands.for_target(
                session, transport, approval_transport(transport)
            ),
        )

    async def delete(self, session_id: str) -> list[str]:
        """Delete the Session and its subagents, then its folder.

        A Session the target never started has only the app server's files.
        """
        if (self._sessions / session_id / TARGET_JOURNAL).is_file():
            attachment = LocalSessionTransport.attach(self._manager)
            try:
                with session_refusals():
                    deleted = await attachment.request(
                        "app_server/catalog/delete",
                        target_procedures.CatalogDeleteParams(session_id=session_id),
                        target_procedures.CatalogDeleteResponse,
                    )
            finally:
                await attachment.close()
            tree = deleted.tree_session_ids
        else:
            tree = [session_id]
        for deleted_id in tree:
            self._forget(deleted_id)
            await asyncio.to_thread(
                shutil.rmtree, self._sessions / deleted_id, onexc=_log_removal_failure
            )
        return tree

    async def write_title(self, session_id: str, title: str) -> None:
        attachment = LocalSessionTransport.attach(self._manager)
        try:
            with session_refusals():
                await attachment.request(
                    "app_server/catalog/rename",
                    target_procedures.CatalogRenameParams(
                        session_id=session_id, title=title.strip()
                    ),
                    target_procedures.CatalogRenameResponse,
                )
        finally:
            await attachment.close()

    async def close(self) -> None:
        """Saved Sessions stay as their files hold them."""
        await self._manager.close()

    def _set_credentials(
        self, session_id: str, context: UnifiedSessionContext, provider: str
    ) -> None:
        if context.provider_credentials is not None:
            self._credentials[session_id] = _TargetCredentials(
                context.provider_credentials(provider)
            )

    def _save_provider(self, session_id: str, provider: str) -> None:
        path = self._sessions / session_id / _PROVIDER
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(provider, encoding="utf-8")

    def _started_provider(self, session_id: str) -> str | None:
        try:
            return (self._sessions / session_id / _PROVIDER).read_text(encoding="utf-8")
        except OSError:
            return None

    def _refuse_turn_limit_change(
        self, session_id: str, turn_limit: int | None
    ) -> None:
        """Refuse a resume that changes the turn limit of a Session this process holds.

        A Session in the manager's memory may still be bound (a resume here does
        not rebind it), and a bound Session keeps the limit it was bound with:
        only its next bind, in another process or after it leaves memory, takes
        a new one. A closed view of the Session does not unbind it, so the limit
        is kept until the Session leaves memory, and dropped then. An open one
        keeps it too: a start binds before the manager lists the Session.
        """
        held = {*self._manager.listed_session_ids(), *self._turn_limits}
        for released in self._bound_limits.keys() - held:
            del self._bound_limits[released]
        if self._bound_limits.get(session_id, turn_limit) != turn_limit:
            target_unsupported(
                "Changing the turn limit (--max-turns) of a Session this app "
                "server still holds"
            )

    def _forget(
        self, session_id: str, observations: TargetObservationQueue | None = None
    ) -> None:
        """Drop what the Session's open set.

        With ``observations``, only that open ends, and the rest goes only when
        no other open of the Session is left: the same Session reopened
        meanwhile, or a reopen that failed, keeps what its open set and sends
        its own attribution.
        """
        if not self._observations.forget(session_id, observations):
            return
        self._workspaces.pop(session_id, None)
        self._turn_limits.pop(session_id, None)
        self._credentials.pop(session_id, None)
        self._budgets.pop(session_id, None)

    async def _set_open_state(
        self,
        session_id: str,
        request: OpenRequest,
        *,
        create: bool,
        cwd: Path,
        turn_limit: int | None,
        derived: Callable[[], LocalRuntimeAdapterConfig],
    ) -> None:
        """Set what binding the Session reads: its folder, turn limit, budget
        and, on a reopen, the credential of the provider it started with.
        """
        self._workspaces[session_id] = cwd
        self._turn_limits[session_id] = turn_limit
        run_budget = request.derivation.adapter_config.completion_budget
        # A refused open never forgets the Session: drop what it set.
        self._budgets.pop(session_id, None)
        if run_budget is not None:
            # Priced by the routes Vibe derives last; the root binds it, so its
            # subagents share it. A reopened Session may resend a model call
            # its stopped process left before it is open: the open's own
            # settings price it.
            self._budgets[session_id] = _TargetBudget(run_budget, derived)
        if not create:
            # The provider it started with: the active one may route elsewhere.
            provider = await asyncio.to_thread(self._started_provider, session_id)
            config = request.context.config_orchestrator.config
            if provider in {configured.name for configured in config.providers}:
                self._set_credentials(session_id, request.context, provider)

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

    def _completion_metadata(self, session_id: str) -> dict[str, str]:
        """The attribution of the Session's latest open still live."""
        return self._observations.host_context_of(session_id)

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
        session_id = definition.session_id
        root_id = root.definition.session_id if root is not None else None
        if session_id is not None and root_id is not None:
            self._observations.adopt(session_id, root_id)
        workspace = self._workspaces.get(session_id) if session_id else None
        if session_id is None or workspace is None:
            raise RuntimeError(f"No folder was set for target Session {session_id!r}")
        # The Session runs under the definition its binding returns, so each bind
        # applies the last open's limit: one without lifts the limit a start saved.
        turn_limit = self._turn_limits.get(session_id)
        definition = definition.with_agent_config(
            definition.agent_config.model_copy(update={"max_iterations": turn_limit})
        )
        self._bound_limits[session_id] = turn_limit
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
        return LocalSessionBinding(
            definition=definition,
            runtime_builtin_tools={
                **build_sandbox_tool_handlers(executor),
                **build_background_process_tool_handlers(processes),
            },
            command_environment=core_protocol.UnixCommandEnvironment(),
            filesystem=SandboxFilesystemHandler(executor),
            background_process_handler=processes,
            provider_credentials=self._credentials.get(session_id),
            completion_metadata=lambda: self._completion_metadata(session_id),
            completion_budget=self._budgets.get(session_id),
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
    with session_refusals():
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
    context: UnifiedSessionContext,
    derivation: UnifiedRuntimeDerivation,
    limits: LocalRuntimeAdapterConfig,
) -> tuple[AgentConfig, str]:
    """A new Session's Agent from Vibe's settings, and its provider's name.

    Skills and subagents are off: nothing binds them. Programmatic tool calling
    is on, as on local Sessions: background processes need it, and Vibe's
    setting turns them off. The approval gate decides every permission-checked
    call. ``limits`` holds the output caps and the bounds of the models the
    config names now.
    """
    config = context.config_orchestrator.config
    model = config.get_active_model()
    provider = config.get_provider_for_model(model)
    agent_cap = _held_cap(limits.agent_max_tokens, limits.active_model, limits)
    compaction_cap = _held_cap(
        limits.compaction_max_tokens, limits.compaction_model, limits
    )
    agent = AgentConfig(
        completion=_capped(_completion(provider, model.name), agent_cap),
        # Vibe's compaction model, the agent's own unless the config names
        # another: without it, compaction would run on ``completion`` and
        # inherit the agent's cap.
        compaction_completion=_capped(
            _completion(provider, limits.compaction_model.model), compaction_cap
        ),
        name="vibe",
        instructions=derivation.core_config.system_instructions,
        sandbox_access="full",
        # 0 means "as long as the whole request may take".
        stream_idle_timeout_seconds=config.api_stream_idle_timeout
        or config.api_timeout
        or None,
        builtins={
            "skills": False,
            "subagents": False,
            "background_processes": config.enable_background_processes,
        },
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


def _capped(
    completion: dict[str, JsonValue], max_tokens: int | None
) -> dict[str, JsonValue]:
    if max_tokens is None:
        return completion
    return {**completion, "max_tokens": max_tokens}


def _completion(provider: ProviderConfig, model: str) -> dict[str, JsonValue]:
    """The target's completion settings for ``model`` on ``provider``."""
    if provider.extra_headers:
        target_unsupported(f"Extra headers (provider '{provider.name}')")
    if provider.backend == Backend.MISTRAL:
        completion: dict[str, JsonValue] = {"type": "mistral", "model": model}
        if provider.api_base:
            # The Mistral SDK adds the version itself.
            completion["base_url"] = provider.api_base.rstrip("/").removesuffix("/v1")
        if provider.api_key_env_var:
            completion["api_key_env_var"] = provider.api_key_env_var
        return completion
    completion_type = _COMPLETION_TYPES.get(provider.api_style)
    if completion_type is None:
        target_unsupported(
            f"The '{provider.api_style}' API style of provider '{provider.name}'"
        )
    if not provider.api_key_env_var:
        target_unsupported(
            f"A provider without an API key (provider '{provider.name}')"
        )
    return {
        "type": completion_type,
        "model": model,
        "base_url": provider.api_base,
        "api_key_env_var": provider.api_key_env_var,
    }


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


__all__ = ["TargetSessionStore"]
