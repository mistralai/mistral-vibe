"""One full garbage collection soon after sessions close, for a server that
tunes its collector (``_gc_tuning``).

A closed session's objects stay in reference cycles: its channel's server with
its backend adapter, and its runtime with its local action state, each hold
the other's bound methods and closures. Only a full collection frees them, and
with the tuned thresholds one runs rarely, so the process kept about 1 MiB per
closed session until then: 300 to 580 MiB over 300 sessions in the sessions
benchmark's churn.

So once channels close or parked sessions stop, a single full collection runs
for every session released meanwhile: ``QUIET_S`` after the last one, and no
later than ``MAX_WAIT_S`` after the first, unless a turn runs anywhere in the
process: then it waits for none to run, so its pause never stalls a turn's
stream. It runs at most once every ``MIN_INTERVAL_S``.

Two limits follow. A turn that is just starting (its request received but not
yet running) or that arrives during the collection waits for the pause before
it starts: up to ~250 ms in the benchmark. And on a busy server where some turn
always runs, the collection keeps waiting, so it may rarely run; breaking the
cycles themselves would remove the need for it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import gc
import logging
import time
from typing import TYPE_CHECKING

from vibe.app_server._shared_exit_report import runs_turn_work

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OpenSessions

logger = logging.getLogger(__name__)

# Long enough for the channels a client closes one after the other, or the
# sessions of CLIs that exit together, to share one collection; short enough
# that it runs before the next sessions open and reuses what it frees.
QUIET_S = 0.5
# Closes that keep coming do not put it off for longer.
MAX_WAIT_S = 5.0
# A full collection paused the sessions benchmark's server ~15 ms after 3
# sessions closed, ~150 ms after 30, ~250 ms after 30 with 60 more open; a
# multi-GB heap took 1-1.7 s (``_gc_tuning``). It runs only when no turn runs,
# and at most this often: even under constant churn the pauses take at most
# ~5 % of the time, and the garbage waiting is what the sessions closed in that
# long left.
MIN_INTERVAL_S = 5.0
# How soon it looks again while a turn runs.
RETRY_S = 0.5


def runs_a_turn(open_sessions: OpenSessions) -> bool:
    """Whether a session of the process runs a turn: a parked one, or one on
    a channel, such as the server's own channel for a left turn or a loop.
    """
    return any(
        parked.runs_turn() for parked in open_sessions.parked_sessions().values()
    ) or any(
        runs_turn_work(channel.held_root()) for channel in open_sessions.channels()
    )


class ReleasedSessionCollector:
    """Inactive until ``start``: only a process that tunes its collector
    needs it.
    """

    def __init__(
        self,
        *,
        collect: Callable[[], int] = gc.collect,
        clock: Callable[[], float] = time.monotonic,
        quiet_s: float = QUIET_S,
        max_wait_s: float = MAX_WAIT_S,
        min_interval_s: float = MIN_INTERVAL_S,
        retry_s: float = RETRY_S,
    ) -> None:
        self._collect = collect
        self._clock = clock
        self._quiet_s = quiet_s
        self._max_wait_s = max_wait_s
        self._min_interval_s = min_interval_s
        self._retry_s = retry_s
        self._runs_turn: Callable[[], bool] = lambda: False
        self._stop_listening: Callable[[], None] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._last_run: float | None = None
        self._pending_since: float | None = None
        self._closed = False

    def start(
        self,
        open_sessions: OpenSessions,
        *,
        runs_turn: Callable[[], bool] | None = None,
    ) -> None:
        """Collect after the sessions ``open_sessions`` lets go, until
        ``close``; ``runs_turn`` defaults to ``runs_a_turn``.
        """
        if self._closed or self._stop_listening is not None:
            return
        self._runs_turn = runs_turn or (lambda: runs_a_turn(open_sessions))
        self._stop_listening = open_sessions.on_released(self.released)

    def released(self) -> None:
        """A session was let go: collect once, soon, for it and any other."""
        if self._closed:
            return
        now = self._clock()
        if self._pending_since is None:
            self._pending_since = now
        self._schedule(min(self._quiet_s, self._pending_since + self._max_wait_s - now))

    def close(self) -> None:
        self._closed = True
        if self._stop_listening is not None:
            self._stop_listening()
            self._stop_listening = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _schedule(self, delay_s: float) -> None:
        if self._last_run is not None:
            delay_s = max(
                delay_s, self._last_run + self._min_interval_s - self._clock()
            )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = loop.call_later(max(delay_s, 0.0), self._run)

    def _run(self) -> None:
        self._timer = None
        if self._closed:
            return
        if self._runs_turn():
            self._schedule(self._retry_s)
            return
        started = time.perf_counter()
        collected = self._collect()
        self._pending_since = None
        logger.debug(
            "Full collection after sessions closed: %d objects in %.1f ms",
            collected,
            (time.perf_counter() - started) * 1000,
        )
        self._last_run = self._clock()


__all__ = ["ReleasedSessionCollector", "runs_a_turn"]
