"""``vibe.shared_app_server.done``: why a shared app server stopped, and how
busy it was over its life. Counts only: never a session id, path or name.

It tells whether one shared process is enough for opt-in users (VIBE-6439,
VIBE-6440): how many clients and sessions it served at once, how many sessions
were working at once, how many it opened in all, and the memory it still held
once they had stopped, which shows whether closed sessions give memory back:
its resident size and, since the resident size misses what the OS compressed
or swapped out, its footprint.

Sessions are counted as each opens and every second, so a working peak
shorter than that can be missed; clients are counted as they connect.
``sessions_created`` counts each time a channel opened a session (a start, a
resume, a fork, an attach), not distinct sessions.

Sent once, after the sessions stopped. A server whose event loop stayed
blocked cannot send it: its watchdog leaves it, reason ``loop_stuck``, for the
next shared server of its build and account to send (``_shared_watchdog``,
:class:`ReportSender`). Telemetry fails closed (D14): nothing
is sent when ``enable_telemetry`` is off in any source: the environment the
server started with, ``$VIBE_HOME/.env`` (both read at start), the user's
config or the organization's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import ctypes
from dataclasses import dataclass, field
import os
import sys
import time
from typing import TYPE_CHECKING, Literal

from vibe.app_server._session_backend_port import SessionBackendTurnWork
from vibe.app_server._shared_server import telemetry_value_allows
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.observability.logging import logger
from vibe.utils._posix_spawn import (
    executor_peak_queue_depths,
    executor_rejected_counts,
    posix_spawn_refused,
)

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OpenSessions
    from vibe.app_server._process_services import ProcessServices
    from vibe.core.config.layer import ConfigLayer, RawConfig
    from vibe.core.config.vibe_schema import VibeConfigSchema
    from vibe.core.telemetry.send import TelemetryClient

SHARED_SERVER_DONE = "vibe.shared_app_server.done"

# ``stop``: asked to stop (``vibe stop``, a test). ``signal``: SIGTERM, as at
# logout. ``loop_stuck``: its event loop stayed blocked, and its watchdog ended
# it. The others: its endpoint is no longer its own, or its install changed;
# it then drained once idle.
type ExitReason = Literal[
    "idle",
    "stop",
    "signal",
    "install_changed",
    "socket_replaced",
    "socket_lost",
    "lock_lost",
    "loop_stuck",
]

_SAMPLE_S = 1.0
# How long the exit waits to build and send the event, after it released its
# lock: the next server need not wait for it.
_SEND_S = 3.0
# What :meth:`SharedExitTelemetry.send` may take before the lock is released,
# with a margin: the exit skips it when the wind-down's deadline is nearer.
EXIT_REPORT_NEEDS_S = _SEND_S + 1.0
# How long a starting server tries to build its sender for stuck servers'
# reports: no exit waits on it, and a sign-in refresh may take 5 s.
_SENDER_S = 10.0
_MIB = 1024 * 1024
# macOS <sys/resource.h>: ``struct rusage_info_v0``, a 16-byte uuid then ten
# uint64, the eighth of which is ``ri_phys_footprint``.
_RUSAGE_INFO_V0 = 0
_RUSAGE_INFO_V0_SIZE = 96
_RI_PHYS_FOOTPRINT_OFFSET = 72


def runs_turn_work(root: object) -> bool:
    """Whether a session runs, waits on, queues or settles a turn."""
    return isinstance(root, SessionBackendTurnWork) and root.has_turn_work


def _session_roots(open_sessions: OpenSessions) -> dict[int, object]:
    return {
        id(root): root
        for root in (
            *(channel.held_root() for channel in open_sessions.channels()),
            *(parked.root() for parked in open_sessions.parked_sessions().values()),
        )
        if root is not None
    }


def live_session_count(open_sessions: OpenSessions) -> int:
    """The sessions this process currently holds open or parked, each once."""
    return len(_session_roots(open_sessions))


@dataclass(frozen=True, slots=True)
class LoopHealthSnapshot:
    """A point-in-time view of ``LoopHealth``'s event loop lag, slow-callback
    count and peak resident memory, carried into the shared exit report
    without ``_shared_exit_report`` depending on ``_event_loop_health``
    (which depends on this module for ``live_session_count``/``resident_mib``).
    Defaults to an empty snapshot, for an entry point that never started one.
    """

    lag_p50_ms: float = 0.0
    lag_p99_ms: float = 0.0
    lag_max_ms: float = 0.0
    slow_callback_count: int = 0
    peak_rss_mib: int | None = None
    lag_sample_count: int = 0
    lag_histogram_ms: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class SessionLoad:
    """The process's open and working sessions, at their peak so far."""

    peak_sessions: int = 0
    peak_working_sessions: int = 0

    def sample(self, open_sessions: OpenSessions) -> None:
        roots = _session_roots(open_sessions)
        working = sum(1 for root in roots.values() if runs_turn_work(root))
        self.peak_sessions = max(self.peak_sessions, len(roots))
        self.peak_working_sessions = max(self.peak_working_sessions, working)

    async def watch(self, open_sessions: OpenSessions) -> None:
        """Sample as each session opens, and every second, until cancelled."""
        open_sessions.on_opened(lambda: self.sample(open_sessions))
        while True:
            self.sample(open_sessions)
            await asyncio.sleep(_SAMPLE_S)


@dataclass(frozen=True, slots=True)
class SharedExitReport:
    reason: ExitReason
    uptime_s: int
    peak_clients: int
    peak_sessions: int
    peak_working_sessions: int
    sessions_created: int
    rss_mib_at_exit: int | None
    footprint_mib_at_exit: int | None
    loop_lag_p50_ms: float
    loop_lag_p99_ms: float
    loop_lag_max_ms: float
    slow_callback_count: int
    peak_rss_mib: int | None
    loop_lag_sample_count: int
    loop_lag_histogram_ms: dict[str, int]
    posix_spawn_refused: bool = False
    spawn_executor_peak_queue: int = 0
    reap_executor_peak_queue: int = 0
    captured_executor_peak_queue: int = 0
    spawn_executor_rejected: int = 0
    reap_executor_rejected: int = 0
    captured_executor_rejected: int = 0

    def properties(self) -> dict[str, object]:
        return {
            "reason": self.reason,
            "uptime_s": self.uptime_s,
            "peak_clients": self.peak_clients,
            "peak_sessions": self.peak_sessions,
            "peak_working_sessions": self.peak_working_sessions,
            "sessions_created": self.sessions_created,
            "rss_mib_at_exit": self.rss_mib_at_exit,
            "footprint_mib_at_exit": self.footprint_mib_at_exit,
            "loop_lag_p50_ms": self.loop_lag_p50_ms,
            "loop_lag_p99_ms": self.loop_lag_p99_ms,
            "loop_lag_max_ms": self.loop_lag_max_ms,
            "slow_callback_count": self.slow_callback_count,
            "peak_rss_mib": self.peak_rss_mib,
            "loop_lag_sample_count": self.loop_lag_sample_count,
            "loop_lag_histogram_ms": self.loop_lag_histogram_ms,
            "posix_spawn_refused": self.posix_spawn_refused,
            "spawn_executor_peak_queue": self.spawn_executor_peak_queue,
            "reap_executor_peak_queue": self.reap_executor_peak_queue,
            "captured_executor_peak_queue": self.captured_executor_peak_queue,
            "spawn_executor_rejected": self.spawn_executor_rejected,
            "reap_executor_rejected": self.reap_executor_rejected,
            "captured_executor_rejected": self.captured_executor_rejected,
        }


class _ProcTaskInfo(ctypes.Structure):
    """Darwin's ``struct proc_taskinfo`` (``<sys/proc_info.h>``): only the
    layout matters here, so every field is kept even though only
    ``pti_resident_size`` is read.
    """

    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


_PROC_PIDTASKINFO = 4


def _macos_resident_bytes(pid: int) -> int | None:
    """This process's resident size via libSystem's own ``proc_pidinfo``
    (``PROC_PIDTASKINFO``), the same kernel accounting ``ps`` reads, without
    forking a ``ps`` subprocess to read it: a fork a sampler repeats every
    few seconds is itself the kind of stall this module exists to catch.
    ``ctypes.CDLL(None)`` opens the current process, which already has
    libSystem (and so ``proc_pidinfo``) loaded, same as every macOS process.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.proc_pidinfo.argtypes = (
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        )
        libc.proc_pidinfo.restype = ctypes.c_int
        info = _ProcTaskInfo()
        written = libc.proc_pidinfo(
            pid, _PROC_PIDTASKINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
        )
    except (OSError, AttributeError):
        return None
    if written != ctypes.sizeof(info):
        return None
    return info.pti_resident_size


def resident_mib() -> int | None:
    """This process's resident memory now, in MiB; None when unknown."""
    try:
        if sys.platform == "linux":
            with open("/proc/self/statm", encoding="ascii") as statm:
                pages = int(statm.read().split()[1])
            return pages * os.sysconf("SC_PAGE_SIZE") // _MIB
        if sys.platform == "darwin":
            resident_bytes = _macos_resident_bytes(os.getpid())
            return None if resident_bytes is None else resident_bytes // _MIB
        return None
    except (OSError, ValueError, IndexError):
        return None


def footprint_mib() -> int | None:
    """The memory the OS charges this process for now, in MiB; None where
    unknown, as on Windows.

    Unlike the resident size, it counts memory the OS compressed or swapped
    out: a shared server up for 4 days read 416 MiB resident for 2.3 GiB of
    footprint (VIBE-7853). macOS: the kernel's physical footprint. Linux: the
    anonymous resident memory plus what was swapped out. Not the same measure
    across OSes: compare it within one.
    """
    try:
        if sys.platform == "darwin":
            return _darwin_footprint_mib()
        if sys.platform == "linux":
            return _linux_footprint_mib()
    # Broad: a read the OS answers in an unexpected shape never fails the
    # exit report.
    except Exception:
        logger.debug("Could not read the process's footprint", exc_info=True)
        return None
    return None


def _darwin_footprint_mib() -> int | None:
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    library.proc_pid_rusage.restype = ctypes.c_int
    info = ctypes.create_string_buffer(_RUSAGE_INFO_V0_SIZE)
    if library.proc_pid_rusage(os.getpid(), _RUSAGE_INFO_V0, info) != 0:
        return None
    footprint = int.from_bytes(
        info.raw[_RI_PHYS_FOOTPRINT_OFFSET : _RI_PHYS_FOOTPRINT_OFFSET + 8],
        sys.byteorder,
    )
    return footprint // _MIB


def _linux_footprint_mib() -> int | None:
    kib: dict[str, int] = {}
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            name, _, value = line.partition(":")
            if name in {"RssAnon", "VmSwap"}:
                kib[name] = int(value.split()[0])
    if "RssAnon" not in kib:
        return None
    return (kib["RssAnon"] + kib.get("VmSwap", 0)) * 1024 // _MIB


class SharedExitTelemetry:
    """Builds the report once the sessions stopped, while the process's
    services still answer, and sends it.
    """

    def __init__(
        self,
        load: SessionLoad,
        *,
        started_at: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load = load
        self._started_at = started_at
        self._clock = clock
        self._client: TelemetryClient | None = None

    async def report(
        self,
        reason: ExitReason,
        *,
        peak_clients: int,
        sessions_created: int,
        loop_health: LoopHealthSnapshot | None = None,
    ) -> SharedExitReport:
        return self._report(
            reason,
            peak_clients=peak_clients,
            sessions_created=sessions_created,
            rss_mib=await asyncio.to_thread(resident_mib),
            footprint=await asyncio.to_thread(footprint_mib),
            loop_health=loop_health,
        )

    def report_blocking(
        self,
        reason: ExitReason,
        *,
        peak_clients: int,
        sessions_created: int,
        loop_health: LoopHealthSnapshot | None = None,
    ) -> SharedExitReport:
        """As :meth:`report`, off the loop: for a thread while it is blocked."""
        return self._report(
            reason,
            peak_clients=peak_clients,
            sessions_created=sessions_created,
            rss_mib=resident_mib(),
            footprint=footprint_mib(),
            loop_health=loop_health,
        )

    def _report(
        self,
        reason: ExitReason,
        *,
        peak_clients: int,
        sessions_created: int,
        rss_mib: int | None,
        footprint: int | None,
        loop_health: LoopHealthSnapshot | None,
    ) -> SharedExitReport:
        snapshot = loop_health if loop_health is not None else LoopHealthSnapshot()
        peak_queues = executor_peak_queue_depths()
        rejected = executor_rejected_counts()
        return SharedExitReport(
            reason=reason,
            uptime_s=round(self._clock() - self._started_at),
            peak_clients=peak_clients,
            peak_sessions=self._load.peak_sessions,
            peak_working_sessions=self._load.peak_working_sessions,
            sessions_created=sessions_created,
            rss_mib_at_exit=rss_mib,
            footprint_mib_at_exit=footprint,
            loop_lag_p50_ms=snapshot.lag_p50_ms,
            loop_lag_p99_ms=snapshot.lag_p99_ms,
            loop_lag_max_ms=snapshot.lag_max_ms,
            slow_callback_count=snapshot.slow_callback_count,
            peak_rss_mib=snapshot.peak_rss_mib,
            loop_lag_sample_count=snapshot.lag_sample_count,
            loop_lag_histogram_ms=snapshot.lag_histogram_ms,
            posix_spawn_refused=posix_spawn_refused(),
            spawn_executor_peak_queue=peak_queues["spawn"],
            reap_executor_peak_queue=peak_queues["reap"],
            captured_executor_peak_queue=peak_queues["captured"],
            spawn_executor_rejected=rejected["spawn"],
            reap_executor_rejected=rejected["reap"],
            captured_executor_rejected=rejected["captured"],
        )

    async def send(
        self,
        report: SharedExitReport,
        services: ProcessServices,
        *,
        allowed_at_start: bool,
    ) -> None:
        """Start sending ``report``, unless a source turns telemetry off;
        :meth:`flush` waits for it. Never raises.
        """
        if not allowed_at_start or is_external_monitoring_disabled():
            return
        try:
            async with asyncio.timeout(_SEND_S):
                client = await _telemetry_client(services)
            if client is None:
                return
            self._client = client
            client.send_telemetry_event(SHARED_SERVER_DONE, report.properties())
        # Broad: telemetry never holds up or fails the exit.
        except Exception:
            logger.debug("Could not report the shared app server's exit", exc_info=True)

    async def flush(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            async with asyncio.timeout(_SEND_S):
                await client.aclose()
        except Exception:
            logger.debug(
                "The shared app server's exit report was not sent", exc_info=True
            )


@dataclass(frozen=True, slots=True)
class ReportSender:
    """A telemetry client every source allows, and the account it sends for:
    a non-secret key (``resolve_credential_cache_key``).
    """

    client: TelemetryClient
    account: str

    def send(self, report: SharedExitReport) -> None:
        self.client.send_telemetry_event(SHARED_SERVER_DONE, report.properties())

    async def close(self) -> None:
        """Wait for what was sent. Never raises."""
        try:
            async with asyncio.timeout(_SEND_S):
                await self.client.aclose()
        except Exception:
            logger.debug(
                "A stuck shared app server's report was not sent", exc_info=True
            )


def may_send_reports(*, allowed_at_start: bool) -> bool:
    """Whether this server may ever send a report: what it started with
    allows it. Its config and account, which may change, decide the rest.
    """
    return allowed_at_start and not is_external_monitoring_disabled()


async def report_sender(
    services: ProcessServices, *, allowed_at_start: bool
) -> ReportSender | None:
    """How this server sends a report another left (``_shared_watchdog``), as
    it would send its own: None unless every source allows it and the account
    is known. Never raises.
    """
    if not may_send_reports(allowed_at_start=allowed_at_start):
        return None
    from vibe.core.telemetry.send import TelemetryClient, resolve_credential_cache_key

    try:
        async with asyncio.timeout(_SENDER_S):
            config = await _telemetry_config(services)
            if config is None:
                return None
            account = await resolve_credential_cache_key(config)
    # Broad: telemetry never fails the server.
    except Exception:
        logger.debug("No sender for stuck shared app servers' reports", exc_info=True)
        return None
    if account is None:
        return None
    return ReportSender(TelemetryClient(config_getter=lambda: config), account)


async def _telemetry_client(services: ProcessServices) -> TelemetryClient | None:
    """A client with :func:`_telemetry_config`; None without it."""
    from vibe.core.telemetry.send import TelemetryClient

    config = await _telemetry_config(services)
    if config is None:
        return None
    return TelemetryClient(config_getter=lambda: config)


async def _telemetry_config(services: ProcessServices) -> VibeConfigSchema | None:
    """The user's own config and the organization's held one, as a host read
    applies them: a server serves no project. None when external monitoring
    is disabled by the host or any layer turns telemetry off, even one a
    higher layer turns on again.
    """
    if is_external_monitoring_disabled():
        return None
    from vibe.app_server._cached_layers import apply_cached_layers
    from vibe.core.config.default_orchestrator import build_default_orchestrator
    from vibe.core.config.harness_files import HarnessFilesManager

    orchestrator = await build_default_orchestrator(
        harness_files=HarnessFilesManager(sources=("user",))
    )
    await apply_cached_layers(orchestrator, services.org_config, model_catalog=None)
    config = orchestrator.config
    if not config.enable_telemetry or any(
        not telemetry_value_allows(_layer_value(layer, "enable_telemetry"))
        for layer in orchestrator.layers
    ):
        return None
    return config


def _layer_value(layer: ConfigLayer[RawConfig], key: str) -> object:
    data = layer.cached_data
    return None if data is None else data.model_dump().get(key)


__all__ = [
    "EXIT_REPORT_NEEDS_S",
    "SHARED_SERVER_DONE",
    "ExitReason",
    "LoopHealthSnapshot",
    "ReportSender",
    "SessionLoad",
    "SharedExitReport",
    "SharedExitTelemetry",
    "footprint_mib",
    "live_session_count",
    "report_sender",
    "resident_mib",
    "runs_turn_work",
]
