from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from vibe.app_server._execution import log_failure, run_to_the_end
from vibe.app_server._model import validate_wire
from vibe.app_server._setup_oidc import (
    OidcAttemptParams,
    OidcPollResponse,
    OidcStartParams,
    OidcStartResponse,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.client_tools import ClientToolHandler
from vibe.app_server.models import (
    PublicSession,
    PublicSessionState,
    WorkspaceTrustDecision,
)
from vibe.app_server.protocol import (
    ClientCapabilities,
    ClientInfo,
    ConfigReadParams,
    ConfigReadResponse,
    ConfigSchemaReadParams,
    ConfigSchemaReadResponse,
    ConnectionEnvironment,
    EmptyResponse,
    PageRequest,
    SessionDeleteParams,
    SessionForkParams,
    SessionForkResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionKind,
    SessionListParams,
    SessionListResponse,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionTitleUpdateParams,
    SessionTitleUpdateResponse,
    WorkspaceTrustDecisionParams,
    WorkspaceTrustStatusParams,
    WorkspaceTrustStatusResponse,
)
from vibe.setup.auth._oidc_config import OidcFlowPreference

if TYPE_CHECKING:
    from vibe.app_server.session import AppServerSession


class AppServerHost:
    def __init__(
        self,
        client: AppServerClient,
        client_info: ClientInfo,
        capabilities: ClientCapabilities,
        session_options: SessionOptions,
        *,
        resume_session_id: str | None = None,
        continue_session: bool = False,
        interrupt_left_turn: bool = False,
        client_tool_handler: ClientToolHandler | None = None,
        client_factory: Callable[[], AppServerClient] | None = None,
        close_server: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if resume_session_id is not None and continue_session:
            raise ValueError("Cannot resume a specific session and continue the latest")
        self._client = client
        self._client_info = client_info
        self._capabilities = capabilities
        self._session_options = session_options
        self._resume_session_id = resume_session_id
        self._continue_session = continue_session
        self._interrupt_left_turn = interrupt_left_turn
        self._client_tool_handler = client_tool_handler
        self._client_factory = client_factory
        self._close_server = close_server
        self._transferred = False

    @classmethod
    async def connect(  # noqa: PLR0913 - keyword-only session options and lifecycle hooks
        cls,
        client: AppServerClient,
        *,
        client_info: ClientInfo,
        capabilities: ClientCapabilities,
        session_options: SessionOptions | None = None,
        resume_session_id: str | None = None,
        continue_session: bool = False,
        interrupt_left_turn: bool = False,
        client_tool_handler: ClientToolHandler | None = None,
        client_factory: Callable[[], AppServerClient] | None = None,
        close_server: Callable[[], Awaitable[None]] | None = None,
        environment: ConnectionEnvironment | None = None,
    ) -> AppServerHost:
        try:
            await client.start()
            await client.initialize(client_info, capabilities, environment=environment)
            await client.notify("initialized")
        except BaseException:

            async def _cleanup() -> None:
                try:
                    await client.close()
                finally:
                    if close_server is not None:
                        await close_server()

            await run_to_the_end(
                log_failure(_cleanup(), "close app-server client after connect failed"),
                reraise_cancelled=False,
            )
            raise
        return cls(
            client,
            client_info,
            capabilities,
            session_options or SessionOptions(),
            resume_session_id=resume_session_id,
            continue_session=continue_session,
            interrupt_left_turn=interrupt_left_turn,
            client_tool_handler=client_tool_handler,
            client_factory=client_factory,
            close_server=close_server,
        )

    @property
    def cwd(self) -> str | None:
        return self._session_options.cwd

    async def open_session(self) -> AppServerSession:
        return await self._open_session(
            self._resume_session_id,
            self._continue_session,
            interrupt_left_turn=self._interrupt_left_turn,
        )

    async def start_session(self) -> AppServerSession:
        # Backs the --resume picker; the throwaway session must not emit
        # new-session telemetry since it is discarded on resume.
        return await self._open_session(None, False, session_kind=SessionKind.EPHEMERAL)

    async def resume_session(
        self, session_id: str, *, interrupt_left_turn: bool = False
    ) -> AppServerSession:
        return await self._open_session(
            session_id, False, interrupt_left_turn=interrupt_left_turn
        )

    async def continue_session(self) -> AppServerSession:
        return await self._open_session(None, True)

    async def _open_session(
        self,
        resume_session_id: str | None,
        continue_session: bool,
        *,
        interrupt_left_turn: bool = False,
        session_kind: SessionKind = SessionKind.NORMAL,
    ) -> AppServerSession:
        from vibe.app_server.session import AppServerSession

        if self._transferred:
            raise RuntimeError("The app-server host connection already owns a session")
        session = await AppServerSession.open(
            self._client,
            client_info=self._client_info,
            capabilities=self._capabilities,
            session_options=self._session_options,
            resume_session_id=resume_session_id,
            continue_session=continue_session,
            interrupt_left_turn=interrupt_left_turn,
            session_kind=session_kind,
            client_tool_handler=self._client_tool_handler,
            client_factory=self._client_factory,
            close_server=self._close_server,
        )
        self._transferred = True
        return session

    async def list_sessions(self, cwd: str | None = None) -> list[PublicSession]:
        self._require_host()
        cursor: str | None = None
        sessions: list[PublicSession] = []
        while True:
            response = validate_wire(
                SessionListResponse,
                await self._client.request(
                    "session/list", SessionListParams(cwd=cwd, cursor=cursor)
                ),
            )
            sessions.extend(response.items)
            if response.next_cursor is None:
                break
            cursor = response.next_cursor
        return sessions

    async def read_session(
        self, session_id: str, *, history_limit: int = 200
    ) -> PublicSessionState:
        self._require_host()
        return validate_wire(
            SessionReadResponse,
            await self._client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=history_limit)
                ),
            ),
        ).state

    async def list_history(
        self,
        session_id: str,
        *,
        before: str | None = None,
        after: str | None = None,
        limit: int = 200,
    ) -> SessionHistoryListResponse:
        self._require_host()
        response = validate_wire(
            SessionHistoryListResponse,
            await self._client.request(
                "session/history/list",
                SessionHistoryListParams(
                    session_id=session_id,
                    page=PageRequest(
                        cursor=before or after,
                        limit=limit,
                        direction=(
                            "forward"
                            if after is not None and before is None
                            else "backward"
                        ),
                    ),
                ),
            ),
        )
        return response

    async def delete_session(self, session_id: str) -> None:
        self._require_host()
        validate_wire(
            EmptyResponse,
            await self._client.request(
                "session/delete", SessionDeleteParams(session_id=session_id)
            ),
        )

    async def rename_session(
        self, session_id: str, title: str
    ) -> SessionTitleUpdateResponse:
        self._require_host()
        return validate_wire(
            SessionTitleUpdateResponse,
            await self._client.request(
                "session/rename",
                SessionTitleUpdateParams(session_id=session_id, title=title),
            ),
        )

    async def fork_session(
        self, source_session_id: str, *, entry_id: str | None = None
    ) -> SessionForkResponse:
        self._require_host()
        return validate_wire(
            SessionForkResponse,
            await self._client.request(
                "session/fork",
                SessionForkParams(
                    source_session_id=source_session_id, entry_id=entry_id, attach=False
                ),
            ),
        )

    async def read_config_schema(self) -> ConfigSchemaReadResponse:
        self._require_host()
        return validate_wire(
            ConfigSchemaReadResponse,
            await self._client.request("config/schema", ConfigSchemaReadParams()),
        )

    async def read_config(self) -> ConfigReadResponse:
        self._require_host()
        return validate_wire(
            ConfigReadResponse,
            await self._client.request("config/read", ConfigReadParams()),
        )

    async def trust_status(
        self, cwd: str | None = None
    ) -> WorkspaceTrustStatusResponse:
        self._require_host()
        return validate_wire(
            WorkspaceTrustStatusResponse,
            await self._client.request(
                "workspace/trust/status", WorkspaceTrustStatusParams(cwd=cwd)
            ),
        )

    async def decide_trust(
        self, decision: WorkspaceTrustDecision, *, cwd: str | None = None
    ) -> WorkspaceTrustStatusResponse:
        self._require_host()
        return validate_wire(
            WorkspaceTrustStatusResponse,
            await self._client.request(
                "workspace/trust/decision",
                WorkspaceTrustDecisionParams(decision=decision, cwd=cwd),
            ),
        )

    async def oidc_start(
        self, *, flow: OidcFlowPreference | None = None, delegated: bool = False
    ) -> OidcStartResponse:
        self._require_host()
        return validate_wire(
            OidcStartResponse,
            await self._client.request(
                "setup/oidc-start", OidcStartParams(flow=flow, delegated=delegated)
            ),
        )

    async def oidc_poll(self, attempt_id: str) -> OidcPollResponse:
        self._require_host()
        return validate_wire(
            OidcPollResponse,
            await self._client.request(
                "setup/oidc-poll", OidcAttemptParams(attempt_id=attempt_id)
            ),
        )

    async def oidc_cancel(self, attempt_id: str) -> None:
        self._require_host()
        validate_wire(
            EmptyResponse,
            await self._client.request(
                "setup/oidc-cancel", OidcAttemptParams(attempt_id=attempt_id)
            ),
        )

    async def oidc_clear(self) -> None:
        self._require_host()
        validate_wire(EmptyResponse, await self._client.request("setup/oidc-clear", {}))

    async def close(self) -> None:
        if self._transferred:
            return
        try:
            await self._client.close()
        finally:
            if self._close_server is not None:
                await self._close_server()

    def _require_host(self) -> None:
        if self._transferred:
            raise RuntimeError("The app-server connection belongs to an open session")
