"""``vibe.shared_app_server.done``: why a shared app server stopped, and how
busy it was over its life. Counts only: never a session id, path or name.

It tells whether one shared process is enough for opt-in users (VIBE-6439,
VIBE-6440): how many clients and sessions it served at once, how many sessions
were working at once, how many it opened in all, and the memory it still held
once they had stopped, which shows whether closed sessions give memory back.

Sessions are counted as each opens and every second, so a working peak
shorter than that can be missed; clients are counted as they connect.
``sessions_created`` counts each time a channel opened a session (a start, a
resume, a fork, an attach), not distinct sessions.

Sent once, after the sessions stopped. Telemetry fails closed (D14): nothing
is sent when ``enable_telemetry`` is off in any source: the environment the
server started with, ``$VIBE_HOME/.env`` (both read at start), the user's
config or the organization's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Literal

from vibe.app_server._session_backend_port import SessionBackendTurnWork
from vibe.app_server._shared_server import telemetry_value_allows
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OpenSessions
    from vibe.app_server._process_services import ProcessServices
    from vibe.core.config.layer import ConfigLayer, RawConfig
    from vibe.core.telemetry.send import TelemetryClient

SHARED_SERVER_DONE = "vibe.shared_app_server.done"

# ``stop``: asked to stop (``vibe stop``, a test). ``signal``: SIGTERM, as at
# logout. The others: its endpoint is no longer its own, or its install
# changed; it then drained once idle.
type ExitReason = Literal[
    "idle",
    "stop",
    "signal",
    "install_changed",
    "socket_replaced",
    "socket_lost",
    "lock_lost",
]

_SAMPLE_S = 1.0
# How long the exit waits to build and send the event, after it released its
# lock: the next server need not wait for it.
_SEND_S = 3.0
# What :meth:`SharedExitTelemetry.send` may take before the lock is released,
# with a margin: the exit skips it when the wind-down's deadline is nearer.
EXIT_REPORT_NEEDS_S = _SEND_S + 1.0
_MIB = 1024 * 1024


def runs_turn_work(root: object) -> bool:
    """Whether a session runs, waits on, queues or settles a turn."""
    return isinstance(root, SessionBackendTurnWork) and root.has_turn_work


@dataclass(slots=True)
class SessionLoad:
    """The process's open and working sessions, at their peak so far."""

    peak_sessions: int = 0
    peak_working_sessions: int = 0

    def sample(self, open_sessions: OpenSessions) -> None:
        roots = {
            id(root): root
            for root in (
                *(channel.held_root() for channel in open_sessions.channels()),
                *(parked.root() for parked in open_sessions.parked_sessions().values()),
            )
            if root is not None
        }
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

    def properties(self) -> dict[str, object]:
        return {
            "reason": self.reason,
            "uptime_s": self.uptime_s,
            "peak_clients": self.peak_clients,
            "peak_sessions": self.peak_sessions,
            "peak_working_sessions": self.peak_working_sessions,
            "sessions_created": self.sessions_created,
            "rss_mib_at_exit": self.rss_mib_at_exit,
        }


def resident_mib() -> int | None:
    """This process's resident memory now, in MiB; None when unknown."""
    try:
        if sys.platform == "linux":
            with open("/proc/self/statm", encoding="ascii") as statm:
                pages = int(statm.read().split()[1])
            return pages * os.sysconf("SC_PAGE_SIZE") // _MIB
        # macOS has no /proc: ``ps`` reports the resident size in KiB.
        output = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            capture_output=True,
            check=True,
            text=True,
            timeout=2,
        ).stdout
        return int(output.strip()) * 1024 // _MIB
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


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
        self, reason: ExitReason, *, peak_clients: int, sessions_created: int
    ) -> SharedExitReport:
        return SharedExitReport(
            reason=reason,
            uptime_s=round(self._clock() - self._started_at),
            peak_clients=peak_clients,
            peak_sessions=self._load.peak_sessions,
            peak_working_sessions=self._load.peak_working_sessions,
            sessions_created=sessions_created,
            rss_mib_at_exit=await asyncio.to_thread(resident_mib),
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


async def _telemetry_client(services: ProcessServices) -> TelemetryClient | None:
    """With the user's own config and the organization's held one, as a host
    read applies them: a server serves no project. None when external
    monitoring is disabled by the host or any layer turns telemetry off, even
    one a higher layer turns on again.
    """
    if is_external_monitoring_disabled():
        return None
    from vibe.app_server._cached_layers import apply_cached_layers
    from vibe.core.config.default_orchestrator import build_default_orchestrator
    from vibe.core.config.harness_files import HarnessFilesManager
    from vibe.core.telemetry.send import TelemetryClient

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
    return TelemetryClient(config_getter=lambda: config)


def _layer_value(layer: ConfigLayer[RawConfig], key: str) -> object:
    data = layer.cached_data
    return None if data is None else data.model_dump().get(key)


__all__ = [
    "EXIT_REPORT_NEEDS_S",
    "SHARED_SERVER_DONE",
    "ExitReason",
    "SessionLoad",
    "SharedExitReport",
    "SharedExitTelemetry",
    "resident_mib",
    "runs_turn_work",
]
