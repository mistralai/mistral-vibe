from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from weakref import WeakSet

from vibe.app_server._execution import log_failure, run_to_the_end
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import (
    ClientDescriptor,
    ContinueSessionIntent,
    HarnessProcess,
    LocalHarnessOptions,
    LocalSessionIntent,
    NewSessionIntent,
    ResumeSessionIntent,
    create_harness_server,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.host import AppServerHost
from vibe.app_server.session import AppServerSession
from vibe.app_server.transport import memory_transport_pair
from vibe.core.platform_auth import PlatformCredentialFactory

if TYPE_CHECKING:
    from vibe.app_server.server import AppServer
    from vibe.setup.auth._auth_mechanism import ResolvedAuthMechanism

__all__ = [
    "ClientDescriptor",
    "ContinueSessionIntent",
    "LocalHarness",
    "LocalHarnessHost",
    "LocalHarnessOptions",
    "LocalSessionIntent",
    "NewSessionIntent",
    "ResumeSessionIntent",
]


class LocalHarness:
    def __init__(self, options: LocalHarnessOptions) -> None:
        self._options = options
        self._started = False
        self._host = LocalHarnessHost(shared=False)

    async def start(self) -> AppServerSession:
        if self._started:
            raise RuntimeError("The local app-server harness has already been started")
        self._started = True

        return await self._host.start(self._options)

    async def connect(self) -> AppServerHost:
        if self._started:
            raise RuntimeError("The local app-server harness has already been started")
        self._started = True
        return await self._host.connect(self._options)


class LocalHarnessHost:
    def __init__(self, *, shared: bool = True) -> None:
        self._shared = shared
        # The entry point of an in-process app server: it owns the services.
        self._services = ProcessServices.create()
        self._start_lock: asyncio.Lock = asyncio.Lock()
        self._closing: bool = False
        self._closed: bool = False
        self._process: HarnessProcess | None = None
        # The options the process was started with; later sessions must match.
        self._process_options: LocalHarnessOptions | None = None
        # Live in-process servers sharing this host; kept weakly so closed
        # connections are collected without explicit deregistration.
        self._servers: WeakSet[AppServer] = WeakSet()

    def rebind_credentials(self, resolved: ResolvedAuthMechanism | None = None) -> None:
        """Re-resolve CLI credential bindings across every live connection.

        When ``resolved`` is ``None``, each connection resolves against its own
        entrypoint and session environment so interactive and ``programmatic``
        connections never bleed into each other.
        """
        for server in list(self._servers):
            server.rebind_cli_credentials(resolved)
        self._services.oidc_tenants.invalidate()

    @property
    def services(self) -> ProcessServices:
        """The process services every session runs on. Exported for the
        entry point owning this host; sessions read them through the app
        server.
        """
        return self._services

    def process_credentials(self) -> PlatformCredentialFactory:
        """The shared process's credential selection, bound by the server.

        Session builds and host reads ask it; ACP auth resolves over the
        same selection so a status read matches what sessions run. The
        process must exist: connect or start once first.
        """
        if self._process is None:
            raise RuntimeError("The harness process is not created yet")
        return self._process.credentials

    async def start(self, options: LocalHarnessOptions) -> AppServerSession:
        host = await self.connect(options)
        try:
            return await host.open_session()
        except BaseException:
            await run_to_the_end(
                log_failure(host.close(), "close app-server host after open failed"),
                reraise_cancelled=False,
            )
            raise

    async def connect(self, options: LocalHarnessOptions) -> AppServerHost:
        async with self._start_lock:
            if self._closing or self._closed:
                raise RuntimeError("The local app-server host is closed")
            process = self._process_for(options)
            self._services.otel.start_configure(user_config=options.user_config)
            self._services.loop_health.start()
            client_transport, server_transport = memory_transport_pair()
            harness = await create_harness_server(
                server_transport, transport_kind="in_process", process=process
            )
            self._servers.add(harness._server)
        client = AppServerClient(client_transport, run_peer=harness.serve)
        resume_session_id: str | None = None
        continue_session = False
        interrupt_left_turn = False
        match options.session:
            case ResumeSessionIntent(
                session_id=session_id, interrupt_left_turn=interrupt_left
            ):
                resume_session_id = session_id
                interrupt_left_turn = interrupt_left
            case ContinueSessionIntent():
                continue_session = True
        session_options = options.session_options
        # A sandboxed session without a cwd starts in the sandbox's workspace,
        # never in this process's directory.
        if options.sandbox is not None and session_options.cwd is None:
            session_options = session_options.model_copy(
                update={"cwd": options.sandbox.workspace}
            )
        return await AppServerHost.connect(
            client,
            client_info=options.client.info,
            capabilities=options.client.capabilities,
            session_options=session_options,
            resume_session_id=resume_session_id,
            continue_session=continue_session,
            interrupt_left_turn=interrupt_left_turn,
            client_tool_handler=options.client_tool_handler,
            client_factory=harness.connect_client,
            close_server=harness.close,
        )

    async def close(self) -> None:
        async with self._start_lock:
            if self._closed:
                return
            self._closing = True
            process = self._process
            try:
                if process is not None:
                    await process.close()
            finally:
                await self._services.close()
            self._closed = True

    def _process_for(self, options: LocalHarnessOptions) -> HarnessProcess:
        if self._process is None or self._process_options is None:
            self._process = HarnessProcess(
                services=self._services,
                shared=self._shared,
                sandbox=options.sandbox,
                client_tools=options.client_tools,
                user_config=options.user_config,
                project_instructions=options.project_instructions,
            )
            self._process_options = options
            return self._process
        started = self._process_options
        if (
            options.sandbox is not started.sandbox
            or options.client_tools is not started.client_tools
            or options.project_instructions != started.project_instructions
        ):
            raise RuntimeError(
                "A LocalHarnessHost serves one sandbox, one set of client tools "
                "and one set of project instructions"
            )
        if options.user_config is not started.user_config:
            raise RuntimeError("A LocalHarnessHost serves one user config")
        return self._process
