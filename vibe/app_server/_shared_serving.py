"""Serving the shared app server's connections, once it holds its listener
(``_shared_server``): a socket on macOS and Linux, a named pipe on Windows
(``_shared_pipe``).

Each accepted connection from the same user opens with hello v1
(``_shared_hello``), checked before and after the hello (``_shared_access``):
``status`` and ``stop`` are answered there, and a ``connect`` of this build
becomes one channel of the process's ``ChannelHost``, served as its own task.
A client that disconnects without ``session/stop`` has its session handled by
its connection's keep-running switch (``session/clientLoss/update``): by
default it is stopped as ``session/stop`` would; switched on, a session whose
turn runs is parked with no holder, a background session, until its turn ends
or starts waiting for the user.
An endpoint that is gone (the socket file, or the published pipe name) while
the lock is still its own is restored, once its directory passes its checks
again.

The server stops when it is idle: no client connected, none in its hello,
and no session running a turn. While it takes connections, it waits for a
linger first, which a new connection cancels; at that idle exit it hears the
hellos of the clients already queued on its socket (on a pipe: those
connecting meanwhile) rather than drop them, and only an accepted ``connect``
keeps it up. It stops taking connections, and stops once idle, when its lock
file is gone or replaced, or its endpoint is replaced or cannot be restored.
When an update replaced its install's files, it stops taking clients and
stops once idle, but keeps its endpoint until then: it still answers hello
``status`` and ``stop``, so that ``vibe status`` lists the sessions it still
runs. SIGTERM (not on Windows) and hello ``stop`` stop it at once.
While it serves, a watchdog thread ends the process when its event loop stays
blocked (``_shared_watchdog``), and the server sends the exit reports such
servers left.
Soon after it serves, a background thread imports the modules its sessions
would import later (``_eager_imports``): after an update, they would come from
the new version.

Whatever stops it, it winds down in this order: it stops taking connections,
removes its endpoint if it is still its own, ends the connected
channels (which stops their sessions), stops the process's other sessions,
reports why it stopped and how busy it was (``_shared_exit_report``), stops
its services, and releases its lock.

Its own module, like ``_serving``: imported whole before the app server
freezes its startup heap.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator, Sequence
import contextlib
import functools
import os
from pathlib import Path
import signal
import socket
import sys
import threading
import time
from typing import Protocol

from vibe._experimental_harness import (
    ExperimentalHarnessUnavailableError,
    require_experimental_harness,
)
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._cut_sessions import CutSessions
from vibe.app_server._eager_imports import importing_eagerly
from vibe.app_server._peer_process import move_to_own_cgroup
from vibe.app_server._process_services import ProcessServices, StartupTiming
from vibe.app_server._released_session_gc import ForcedCollection, runs_a_turn
from vibe.app_server._run_dir import RunDirRejected, boot_id, machine_id
from vibe.app_server._shared_access import (
    AccessChecks,
    CheckThreads,
    SharedPeerChecks,
    check_wait_s,
)
from vibe.app_server._shared_exit_report import (
    EXIT_REPORT_NEEDS_S,
    ExitReason,
    ReportSender,
    SessionLoad,
    SharedExitReport,
    SharedExitTelemetry,
    may_send_reports,
    report_sender,
)
from vibe.app_server._shared_hello import (
    HELLO_TIMEOUT_S,
    NO_PEER_CHECKS,
    HelloGreeter,
    HelloPeer,
    PeerChecks,
    SharedSession,
    hang_up,
)
from vibe.app_server._shared_server import (
    InstallWatch,
    Listening,
    SharedServerEndpoint,
    remove_private_variables,
)
from vibe.app_server._shared_sessions import read_open_sessions
from vibe.app_server._shared_watchdog import (
    LoopWatchdog,
    end_stuck_server,
    release_stuck_reports,
    stuck_reports_dir,
)
from vibe.app_server._socket_transport import MAX_LINE_BYTES, SocketJsonRpcTransport
from vibe.app_server._termination import (
    TERMINATED_EXIT_CODE,
    TERMINATION_DEADLINE_S,
    InputEndingTransport,
)
from vibe.app_server._turns_in_flight_peers import SharedRegistration
from vibe.app_server.protocol import SERVER_CLOSING, ServerClosingParams
from vibe.app_server.transport import JsonRpcTransport
from vibe.core.paths import VIBE_HOME
from vibe.observability.logging import logger
from vibe.utils.api_keys import process_keyring_reads

# How often a server with no client looks again whether a session runs a turn.
_IDLE_POLL_S = 0.5
# How long the idle exit waits for a connection the loop accepted but has not
# handed over yet.
_ACCEPTED_SETTLE_S = 0.05
# When a server without a telemetry sender at start tries again, besides
# each config or sign-in change: a sign-in refresh may outlast the first try.
_STUCK_REPORTS_RETRY_S = (10.0, 30.0, 120.0, 600.0)
# The least time between two tries, however often the config changes.
_STUCK_REPORTS_MIN_RETRY_S = 5.0


class ChannelServing(Protocol):
    async def serve(
        self, channel: JsonRpcTransport, *, channel_id: str, client_pid: int | None
    ) -> str | None: ...


class SharedListenerServer:
    """Serves each accepted ``connect`` as a channel of ``host`` until
    :meth:`stop`, or until it is idle as the module's docstring says.
    """

    def __init__(
        self,
        host: ChannelServing,
        setup: SharedServerEndpoint,
        *,
        self_check_interval_s: float,
        sessions: Callable[[], Awaitable[list[SharedSession]]],
        linger_s: float | None = None,
        runs_turn: Callable[[], bool] = lambda: False,
        install_changed: Callable[[], bool] = lambda: False,
        on_wind_down: Callable[[], None] = lambda: None,
        peer_checks: PeerChecks = NO_PEER_CHECKS,
        hello_timeout_s: float = HELLO_TIMEOUT_S,
    ) -> None:
        """``linger_s``: how long it stays up idle while it takes
        connections; None never stops it for that. ``runs_turn``: whether a
        session of the process runs a turn. ``install_changed``: whether an
        update replaced the install's files, asked at each self-check.
        ``on_wind_down``: called once serving starts to end, whatever ends it,
        before the connected channels are ended and awaited. ``sessions``:
        those open in the server, for hello ``status`` and ``stop``.
        """
        self._host = host
        self.cuts = CutSessions(setup.build)
        self._on_wind_down = on_wind_down
        self._setup = setup
        self._self_check_interval_s = self_check_interval_s
        self._linger_s = linger_s
        self._runs_turn = runs_turn
        self._install_changed = install_changed
        self._connections: dict[asyncio.Task[None], InputEndingTransport] = {}
        self._sockets: dict[asyncio.Task[None], SocketJsonRpcTransport] = {}
        # Wakes the idle watch: a connection came or went, or the server
        # stopped taking connections.
        self._connections_changed = asyncio.Event()
        self._queued: set[asyncio.Task[None]] = set()
        # The connections still in their hello: neither clients nor gone yet.
        self._greeting: set[asyncio.Task[None]] = set()
        if (
            isinstance(peer_checks, SharedPeerChecks)
            and peer_checks.wait_s >= hello_timeout_s
        ):
            # A peer that waited for a check thread past the hello timeout
            # would be refused with the check's reason, not ``overloaded``.
            raise ValueError(
                f"A check waits up to {peer_checks.wait_s:g}s for a thread, "
                f"not less than the {hello_timeout_s:g}s hello timeout"
            )
        # Held by the idle exit while it takes the endpoint down and maybe
        # binds it again, and by each self-check: neither sees the other's
        # half-done endpoint.
        self._endpoint_lock = asyncio.Lock()
        self._channels = 0
        self._peak_clients = 0
        self._accepting = True
        # Until its listener closes: after an update, it no longer takes
        # clients but still answers hellos.
        self._hears_hellos = True
        # Why it stopped taking connections, then why it stopped.
        self._drain_reason: ExitReason | None = None
        self._exit_reason: ExitReason | None = None
        self._stopped = asyncio.Event()
        self._server: Listening | None = None
        self._hello = HelloGreeter(
            build=setup.build,
            sessions=sessions,
            clients=lambda: len(self._connections),
            stop=self.stop,
            accepting=lambda: self._accepting,
            draining=self._draining,
            checks=peer_checks,
            timeout_s=hello_timeout_s,
        )

    @property
    def clients(self) -> int:
        """The connected clients."""
        return len(self._connections)

    @property
    def peak_clients(self) -> int:
        """The most clients connected at once."""
        return self._peak_clients

    @property
    def exit_reason(self) -> ExitReason:
        """Why it stopped; ``stop`` until it did."""
        return self._exit_reason or "stop"

    def _draining(self) -> ExitReason | None:
        """Why it drains until idle; None while it takes connections, and
        once it stops.
        """
        if self._accepting or self._exit_reason is not None:
            return None
        return self._drain_reason

    def stop(self, reason: ExitReason = "stop") -> None:
        """Stop taking connections now, and wind down."""
        if self._exit_reason is None:
            self._exit_reason = reason
            self.cuts.drain = reason
        self._accepting = False
        self._stopped.set()

    async def serve(self) -> None:
        self._server = await self._setup.listen(self._on_connection)
        watches = [
            asyncio.create_task(self._watch_endpoint()),
            asyncio.create_task(self._stop_when_idle()),
        ]
        try:
            await self._stopped.wait()
        finally:
            self._on_wind_down()
            self._stop_taking_connections()
            for watch in watches:
                watch.cancel()
            # Before the sessions stop, which takes a while: the next client
            # starts a new server meanwhile, which waits for this one's lock.
            self._remove_endpoint()
            await self._end_connections()

    async def _on_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = self._setup.peer(writer)
        pid = peer.pid
        if not peer.same_user:
            # Another user: no answer at all.
            logger.warning(
                "Shared app server refused a connection from user %s (pid %s)",
                peer.user,
                pid,
            )
            writer.close()
            return
        if not self._hears_hellos:
            writer.close()
            return
        task = asyncio.current_task()
        assert task is not None
        # In its hello, it holds the idle exit back without restarting the
        # linger, and the exit waits to hear it: only an accepted ``connect``
        # cancels it.
        self._greeting.add(task)
        self._connections_changed.set()
        try:
            connect = await self._hello.greet(
                reader, writer, HelloPeer(pid, peer.sock, connected=peer.connected)
            )
        except Exception:
            logger.exception("Shared app server could not answer pid %s", pid)
            writer.close()
            return
        finally:
            self._greeting.discard(task)
            self._connections_changed.set()
        if connect is None:
            return
        if not self._accepting:
            # Defensive: ``_connect`` checks ``accepting`` just before the
            # ``ok``, and the ``drain`` of so short a line does not yield on
            # CPython, so no stop lands between it and here today. Should one,
            # the client sees the end of the stream after the ``ok``.
            await hang_up(reader, writer)
            return
        # Only an accepted ``connect`` is a client, from here on: a status,
        # a stop, a bad or refused hello, or one still awaited is not.
        self._channels += 1
        channel_id = str(self._channels)
        connection = SocketJsonRpcTransport(reader, writer)
        transport = InputEndingTransport(connection)
        self._connections[task] = transport
        self._sockets[task] = connection
        self._peak_clients = max(self._peak_clients, len(self._connections))
        self._connections_changed.set()
        logger.info(
            "Shared connection %s from pid %s (client pid %s, %d connected)",
            channel_id,
            pid,
            connect.client_pid,
            len(self._connections),
        )
        try:
            await self._host.serve(transport, channel_id=channel_id, client_pid=pid)
        finally:
            del self._connections[task]
            del self._sockets[task]
            self._connections_changed.set()
            logger.info(
                "Shared connection %s ended (%d connected)",
                channel_id,
                len(self._connections),
            )

    async def _stop_when_idle(self) -> None:
        while True:
            await self._wait_idle()
            if self._accepting:
                if await self._served_queued_connections():
                    continue
                # Unless a self-check lost the endpoint meanwhile.
                if self._drain_reason is None:
                    logger.info("The shared app server stops: no client for its linger")
                    self.stop("idle")
                    return
            self.stop(self._drain_reason or "stop")
            return

    async def _wait_idle(self) -> None:
        """Until no client is connected and no session runs a turn, for the
        whole linger while the server takes connections, else at all, and no
        connection is in its hello.
        """
        loop = asyncio.get_running_loop()
        idle_since: float | None = None
        while True:
            self._connections_changed.clear()
            linger = self._linger_s if self._accepting else 0.0
            # A connection in its hello (one taken from the queue too) is no
            # client yet: it does not restart the linger, or a ``status``
            # asked every few seconds would keep an idle server up for good.
            if self._connections or self._runs_turn():
                idle_since = None
            elif idle_since is None:
                idle_since = loop.time()
            timeout: float | None = None if self._connections else _IDLE_POLL_S
            if idle_since is not None and linger is not None:
                left = idle_since + linger - loop.time()
                # But the exit waits for it: it may be a ``connect``.
                if left <= 0 and not self._greeting:
                    return
                timeout = min(_IDLE_POLL_S, left) if left > 0 else _IDLE_POLL_S
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._connections_changed.wait(), timeout)

    async def _served_queued_connections(self) -> bool:
        """At the end of the linger, the endpoint goes first, so that no
        client queues once the queue is taken; then the clients already
        queued are taken, and a connection the loop accepted just before gets
        a moment to arrive. The server then hears the hellos under way, those
        of the queued clients too, for at most the longest a hello may take. On a named
        pipe, no client is queued, but one that read the published name
        before it went may still connect until the listener closes: its
        hello is heard the same way. A client whose ``connect`` it accepted
        cancels the stop: the server serves it, restores its endpoint and
        goes on, since serving it and then exiting would leave new clients
        with no endpoint. A ``status``, a ``stop`` or
        a refused hello is answered and does not. Otherwise it stops taking
        connections. A session that started a turn meanwhile cancels the stop
        the same way. Returns whether the stop was cancelled.
        """
        async with self._endpoint_lock:
            # A self-check that held the lock may have lost the endpoint.
            if not self._accepting:
                return False
            return await self._take_queue_at_exit()

    async def _take_queue_at_exit(self) -> bool:
        self._remove_endpoint()
        for connection in self._setup.take_queued():
            # Its task owns the socket from here, and closes it if stopped.
            task = asyncio.create_task(self._serve_queued(connection))
            self._queued.add(task)
            self._greeting.add(task)
            task.add_done_callback(self._queued.discard)
        await asyncio.sleep(_ACCEPTED_SETTLE_S)
        await self._hellos_heard()
        # A turn that started meanwhile (a left turn, a loop on the server's
        # own channel) cancels the stop too: it would be torn down with it.
        if not self._connections and not self._runs_turn():
            self._stop_taking_connections()
            return False
        logger.info(
            "Shared app server: %d client(s) came at its exit, a turn runs: %s",
            len(self._connections),
            self._runs_turn(),
        )
        try:
            await self._restore_endpoint()
        except (OSError, RunDirRejected) as e:
            self._lose_endpoint(
                f"its endpoint could not be restored: {e}", "socket_lost"
            )
        return True

    async def _hellos_heard(self) -> None:
        """Until no connection is in its hello, for at most the longest a
        hello may take until its ``connect`` is answered (both access checks,
        their wait for a check thread, and the hello read, each with the grace
        it gives a late answer): the timeouts of each hello end it before that.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._hello.longest_s + _ACCEPTED_SETTLE_S
        while self._greeting:
            left = deadline - loop.time()
            if left <= 0:
                return
            self._connections_changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._connections_changed.wait(), left)

    async def _serve_queued(self, connection: socket.socket) -> None:
        task = asyncio.current_task()
        try:
            try:
                reader, writer = await asyncio.open_unix_connection(
                    sock=connection, limit=MAX_LINE_BYTES
                )
            except OSError:
                connection.close()
                return
            except BaseException:
                connection.close()
                raise
            await self._on_connection(reader, writer)
        finally:
            # Counted in its hello from its accept: gone, it no longer is.
            if task is not None:
                self._greeting.discard(task)
            self._connections_changed.set()

    async def _watch_endpoint(self) -> None:
        """A ``/tmp`` cleaner or a user may remove or replace the files. At
        each check, the server touches its endpoint, lock file and run
        directory, so that a cleaner keeps them. An endpoint that is gone (the
        socket file, or the published pipe name), while the lock is still
        this server's, is restored. Otherwise, the next client must start a
        new server: stop taking connections, and stop once idle. When an
        update replaced the install's files, stop taking clients only, and
        stop once idle; the checks go on until then, so that ``status`` and
        ``stop`` still reach it.
        """
        while self._hears_hellos:
            await asyncio.sleep(self._self_check_interval_s)
            async with self._endpoint_lock:
                if not await self._check_endpoint():
                    return

    async def _check_endpoint(self) -> bool:
        """One self-check. Returns whether the server still hears hellos."""
        if not self._hears_hellos or self._stopped.is_set():
            return False
        setup = self._setup
        reason: ExitReason
        if not setup.lock_is_ours():
            lost, reason = "its lock file is gone or replaced", "lock_lost"
        elif self._accepting and self._install_changed():
            # Clients of the updated build use another key: the endpoint
            # stays this server's until it stops, for ``status`` and ``stop``,
            # and the checks go on keeping it.
            self._stop_taking_clients()
            return True
        elif setup.endpoint_is_ours():
            self._refresh_timestamps()
            return True
        elif not setup.endpoint_is_gone():
            lost, reason = "its endpoint was replaced", "socket_replaced"
        else:
            try:
                await self._restore_endpoint()
            except (OSError, RunDirRejected) as e:
                lost = f"its endpoint could not be restored: {e}"
                reason = "socket_lost"
            else:
                logger.warning("The shared app server's endpoint was restored")
                self._refresh_timestamps()
                return True
        self._lose_endpoint(lost, reason)
        return False

    def _refresh_timestamps(self) -> None:
        try:
            self._setup.refresh_timestamps()
        except OSError as e:
            logger.warning("Could not refresh the shared endpoint's timestamps: %s", e)

    def _lose_endpoint(self, lost: str, reason: ExitReason) -> None:
        logger.warning("The shared app server stops taking connections: %s", lost)
        self._drain_reason = reason
        self._stop_taking_connections()

    def _stop_taking_clients(self) -> None:
        """After an update: close each ``connect`` unanswered from now on, but
        keep the listener, so ``status`` and ``stop`` still reach the server.
        """
        logger.warning(
            "The shared app server stops taking clients: "
            "an update replaced its install's files"
        )
        self._drain_reason = "install_changed"
        self._accepting = False
        self._connections_changed.set()

    def _stop_taking_connections(self) -> None:
        """Closing the listener resets the connections still queued on it:
        every stop but the idle exit's leaves them unserved.
        """
        self._accepting = False
        self._hears_hellos = False
        if self._server is not None:
            self._server.close()
        self._connections_changed.set()

    def _remove_endpoint(self) -> None:
        try:
            self._setup.remove_endpoint()
        except OSError as e:
            logger.warning("Could not remove the shared endpoint: %s", e)

    async def _restore_endpoint(self) -> None:
        listening = await self._setup.restore_endpoint(self._on_connection)
        if listening is None:
            return
        previous, self._server = self._server, listening
        if previous is not None:
            previous.close()

    async def _end_connections(self) -> None:
        for connection in self._sockets.values():
            connection.flush_briefly_on_close()
        # Before their input ends: once the channel closes, it sends nothing.
        closing = {
            "jsonrpc": "2.0",
            "method": SERVER_CLOSING,
            "params": ServerClosingParams(reason=self.exit_reason).model_dump(
                mode="json", by_alias=True
            ),
        }
        for transport in tuple(self._connections.values()):
            try:
                await transport.send(closing)
            except Exception:
                # Best effort: the end of the stream still tells it.
                logger.debug("Could not tell a client the server closes", exc_info=True)
        for transport in self._connections.values():
            transport.end_input()
        # A client taken from the queue at the idle exit whose channel has not
        # started yet finds the server no longer taking connections.
        pending = set(self._connections) | self._queued
        if pending:
            await asyncio.wait(pending)


def _registration(setup: SharedServerEndpoint) -> SharedRegistration:
    return SharedRegistration(
        build=setup.build,
        endpoint=setup.address,
        started_at=int(time.time() * 1000),
        host=socket.gethostname(),
        machine_id=machine_id(),
        boot_id=boot_id(),
    )


def _start_services(
    services: ProcessServices, setup: SharedServerEndpoint, *, tune_gc: bool
) -> _StuckReports:
    # The loopback registry is a way around the access checks.
    services.turns_in_flight_peers.refuse_writes()
    services.worktrees.schedule_startup_sweep()
    if tune_gc:
        # The tuned collector leaves closed sessions' cycles for a long while,
        # and with several terminals some turn almost always runs.
        services.released_session_gc.start(
            services.open_sessions, forced=ForcedCollection()
        )
    # How `vibe status` and `vibe stop` find it, from its registration.
    services.turns_in_flight_peers.register_as_shared(_registration(setup))
    # Only a session's holder connection writes to it.
    services.open_sessions.enforce_ownership()
    # No keyring read stalls every connection; stopped as it winds down.
    process_keyring_reads().keep_off_loop(on_read=services.config_changes.publish)
    services.otel.start_configure()
    services.loop_health.start()
    return _StuckReports(services, setup)


def _exit_past_deadline() -> threading.Timer:
    """Bound the wind-down from a thread: a stuck loop must not keep the
    process, its lock and its socket alive. Cancel it once wound down.
    """

    def exit_now() -> None:
        os._exit(TERMINATED_EXIT_CODE)

    timer = threading.Timer(TERMINATION_DEADLINE_S, exit_now)
    timer.daemon = True
    timer.start()
    return timer


class _StuckReports:
    """This server's part in the reports of stuck servers (``_shared_watchdog``):
    where it leaves its own should its loop block, known once it has a
    telemetry sender (its config allows telemetry and its account is known),
    and the sending of those that servers of its build and account left.
    Nothing either way unless every telemetry source allows it (D14).

    Without a sender at start (signed out, a slow sign-in refresh, telemetry
    off in the config), it tries again when the config or sign-in changes,
    and after each of ``retry_delays_s`` that passes with no change (a change
    restarts the current one); then only on changes.
    """

    def __init__(
        self,
        services: ProcessServices,
        setup: SharedServerEndpoint,
        *,
        retry_delays_s: Sequence[float] = _STUCK_REPORTS_RETRY_S,
        min_retry_s: float = _STUCK_REPORTS_MIN_RETRY_S,
    ) -> None:
        self.directory: Path | None = None
        self._retry_delays_s = retry_delays_s
        self._min_retry_s = min_retry_s
        self._task = asyncio.create_task(self._start(services, setup))

    def cancel(self) -> None:
        self._task.cancel()

    async def _start(
        self, services: ProcessServices, setup: SharedServerEndpoint
    ) -> None:
        if not may_send_reports(allowed_at_start=setup.telemetry_allowed):
            logger.info(
                "This shared app server leaves no report should its event loop "
                "block: telemetry was off when it started"
            )
            return
        # The sender first: a report is claimed only once it can be sent.
        sender = await self._sender(services)
        self.directory = stuck_reports_dir(VIBE_HOME.path, setup.build, sender.account)
        sent: list[SharedExitReport] = []

        def send(report: SharedExitReport) -> None:
            sender.send(report)
            sent.append(report)

        release_stuck_reports(self.directory, send)
        if sent:
            logger.warning(
                "%d shared app server(s) ended with their event loop blocked", len(sent)
            )
        await sender.close()

    async def _sender(self, services: ProcessServices) -> ReportSender:
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()

        def wake() -> None:
            # Told from any thread: a keyring read happens off the loop.
            loop.call_soon_threadsafe(changed.set)

        stop_following = services.config_changes.subscribe(wake)
        try:
            delays = iter(self._retry_delays_s)
            # Only a wait that timed out moves to the next delay: a change
            # that came first would use one up, and a credential that comes
            # without a change (an API key in ``$VIBE_HOME/.env``) needs them.
            delay = next(delays, None)
            attempts = 0
            while True:
                changed.clear()
                sender = await report_sender(services, allowed_at_start=True)
                if sender is not None:
                    if attempts:
                        logger.info(
                            "This shared app server now leaves a report should "
                            "its event loop block"
                        )
                    return sender
                attempts += 1
                if attempts == 1:
                    logger.info(
                        "This shared app server leaves no report should its "
                        "event loop block until its telemetry config and "
                        "account are known; it tries again on changes"
                    )
                await asyncio.sleep(self._min_retry_s)
                try:
                    async with asyncio.timeout(delay):
                        await changed.wait()
                except TimeoutError:
                    delay = next(delays, None)
        finally:
            stop_following()


@contextlib.contextmanager
def _watching_the_loop(
    stuck_after_s: float, report: Callable[[], SharedExitReport], reports: _StuckReports
) -> Iterator[None]:
    """End the process when the loop stays blocked for ``stuck_after_s``
    meanwhile, leaving its report where ``reports`` says; never with 0.
    """
    if stuck_after_s <= 0:
        yield
        return

    loop_thread_id = threading.get_ident()

    def end(stuck_s: float) -> None:
        end_stuck_server(
            stuck_s,
            report=report,
            report_dir=reports.directory,
            loop_thread_id=loop_thread_id,
        )

    watchdog = LoopWatchdog(stuck_after_s, end)
    heartbeat = asyncio.create_task(watchdog.heartbeat())
    watchdog.start()
    try:
        yield
    finally:
        watchdog.stop()
        heartbeat.cancel()


def _stuck_report(
    exit_telemetry: SharedExitTelemetry,
    listener: SharedListenerServer,
    services: ProcessServices,
) -> SharedExitReport:
    """The exit report of this server, from the watchdog's thread."""
    return exit_telemetry.report_blocking(
        "loop_stuck",
        peak_clients=listener.peak_clients,
        sessions_created=services.open_sessions.sessions_opened,
        # Takes no lock, and the blocked loop records no lag meanwhile.
        loop_health=services.loop_health.snapshot(),
    )


def _require_runtime(setup: SharedServerEndpoint) -> None:
    """As stdio's ``_serve``: a Runtime that cannot load aborts startup
    instead of serving on the legacy fallback. ``stdio.main`` prints the
    error to the stderr log and exits 1; the CLI falls back to a private
    server, which reports the same error. Only the lock holder pays for the
    probe; it gives up its endpoint (socket or published pipe name) and lock
    first.
    """
    try:
        require_experimental_harness()
    except ExperimentalHarnessUnavailableError:
        with contextlib.suppress(OSError):
            setup.remove_endpoint()
        setup.release_lock()
        raise


async def _report_exit(
    exit_telemetry: SharedExitTelemetry,
    listener: SharedListenerServer,
    services: ProcessServices,
    *,
    allowed_at_start: bool,
    deadline_armed_at: list[float],
) -> None:
    report = await exit_telemetry.report(
        listener.exit_reason,
        peak_clients=listener.peak_clients,
        sessions_created=services.open_sessions.sessions_opened,
        loop_health=services.loop_health.snapshot(),
    )
    logger.info("Shared app server exit: %s", report)
    if not _time_left_to_report(deadline_armed_at):
        logger.info("Too little time left to send the shared server's exit report")
        return
    await exit_telemetry.send(report, services, allowed_at_start=allowed_at_start)


def _time_left_to_report(deadline_armed_at: list[float]) -> bool:
    """Whether sending the exit report still fits before the wind-down's
    deadline: a report must not get the process killed with its lock held.
    """
    if not deadline_armed_at:
        return True
    elapsed = time.monotonic() - deadline_armed_at[0]
    return elapsed + EXIT_REPORT_NEEDS_S < TERMINATION_DEADLINE_S


def _peer_checks(
    setup: SharedServerEndpoint, *, hello_timeout_s: float
) -> SharedPeerChecks:
    """The checks of the server's peers, each given ``hello_timeout_s``. It
    moves to its own cgroup first (Linux, where it may make one), so call it
    before the process starts any other: every process it starts then stays
    in that cgroup.
    """
    own_cgroup = move_to_own_cgroup()
    if own_cgroup is not None:
        logger.info("The shared app server runs in its own cgroup %s", own_cgroup)
    return SharedPeerChecks(
        AccessChecks.for_this_server(
            build=setup.build,
            test_cli=setup.test_cli,
            cgroup=own_cgroup,
            job=setup.session_job,
        ),
        CheckThreads(wait_s=check_wait_s(hello_timeout_s)),
    )


async def _prepare_to_serve(
    setup: SharedServerEndpoint, *, startup_started_at: float | None, tune_gc: bool
) -> StartupTiming | None:
    """What runs before serving: the Runtime check, then the GC tuning."""
    _require_runtime(setup)
    if tune_gc:
        from vibe.app_server._gc_tuning import tune_gc_for_serving

        await tune_gc_for_serving(target_sessions_possible=True)
    if startup_started_at is None:
        return None
    return StartupTiming(startup_started_at, "shared")


@contextlib.contextmanager
def _handling_sigterm(
    loop: asyncio.AbstractEventLoop, on_sigterm: Callable[[], None]
) -> Iterator[None]:
    """``on_sigterm`` handles SIGTERM meanwhile. Windows has no SIGTERM to
    handle: hello ``stop`` stops the server there.
    """
    if sys.platform == "win32":
        yield
        return
    loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    try:
        yield
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


async def serve_shared(
    setup: SharedServerEndpoint,
    *,
    additional_builtin_plugin_roots: Sequence[Path] = (),
    startup_started_at: float | None = None,
    tune_gc: bool = False,
) -> None:
    """Serve until it stops as the module's docstring says, then wind down in
    that order.
    """
    startup_timing = await _prepare_to_serve(
        setup, startup_started_at=startup_started_at, tune_gc=tune_gc
    )
    loop = asyncio.get_running_loop()
    deadlines: list[threading.Timer] = []
    deadline_armed_at: list[float] = []
    load = SessionLoad()
    exit_telemetry = SharedExitTelemetry(load, started_at=time.monotonic())
    logger.info(
        "Shared app server %s serving key %s on %s",
        setup.build,
        setup.endpoint.key,
        setup.address,
    )
    try:
        # Before the process starts any other.
        hello_timeout_s = HELLO_TIMEOUT_S
        peer_checks = _peer_checks(setup, hello_timeout_s=hello_timeout_s)
        # The server read and removed its private variables before it served
        # (``_shared_server``), but the Vibe home's ``.env``, loaded since, may
        # have put some back: none may reach a process it starts.
        remove_private_variables()
        services = ProcessServices.create(startup_timing=startup_timing)
        sampling: asyncio.Task[None] | None = None
        stuck_reports: _StuckReports | None = None
        try:
            stuck_reports = _start_services(services, setup, tune_gc=tune_gc)
            async with ChannelHost(
                services,
                additional_builtin_plugin_roots=additional_builtin_plugin_roots,
                transport_kind="local_socket",
                # Each connection's keep-running switch starts off.
                park_on_client_loss=False,
            ) as host:
                sampling = asyncio.create_task(load.watch(services.open_sessions))

                def arm_deadline() -> None:
                    # Whatever ends serving: a client that stopped reading
                    # must not keep the lock held forever.
                    if not deadlines:
                        deadline_armed_at.append(time.monotonic())
                        deadlines.append(_exit_past_deadline())

                listener = SharedListenerServer(
                    host,
                    setup,
                    self_check_interval_s=setup.timings.self_check_interval_s,
                    linger_s=setup.timings.linger_s,
                    runs_turn=functools.partial(runs_a_turn, services.open_sessions),
                    install_changed=InstallWatch.of_running_install(
                        setup.build
                    ).changed,
                    on_wind_down=arm_deadline,
                    sessions=lambda: read_open_sessions(services.open_sessions),
                    peer_checks=peer_checks,
                    hello_timeout_s=hello_timeout_s,
                )

                services.open_sessions.cuts = listener.cuts

                def on_sigterm() -> None:
                    logger.info("Shared app server stopping on SIGTERM")
                    arm_deadline()
                    listener.stop("signal")

                try:
                    with (
                        _watching_the_loop(
                            setup.timings.loop_stuck_s,
                            functools.partial(
                                _stuck_report, exit_telemetry, listener, services
                            ),
                            stuck_reports,
                        ),
                        _handling_sigterm(loop, on_sigterm),
                        importing_eagerly(
                            InstallWatch.of_running_install(setup.build).changed
                        ),
                    ):
                        await listener.serve()
                finally:
                    # The listener removed it already, unless it never served.
                    try:
                        setup.remove_endpoint()
                    except OSError as e:
                        logger.warning("Could not remove the shared endpoint: %s", e)
            # Every session stopped: what memory it still holds is kept.
            await _report_exit(
                exit_telemetry,
                listener,
                services,
                allowed_at_start=setup.telemetry_allowed,
                deadline_armed_at=deadline_armed_at,
            )
        finally:
            process_keyring_reads().stop_keeping_off_loop(
                on_read=services.config_changes.publish
            )
            for task in filter(None, (sampling, stuck_reports)):
                task.cancel()
            await services.close()
    finally:
        setup.release_lock()
        for deadline in deadlines:
            deadline.cancel()
        logger.info("Shared app server stopped")
        await exit_telemetry.flush()


__all__ = ["SharedListenerServer", "serve_shared"]
