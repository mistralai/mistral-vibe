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
later than ``MAX_WAIT_S`` after the first. While a turn runs anywhere in the
process, it waits for none to run, so its pause does not stall a turn's
stream. It runs at most once every ``MIN_INTERVAL_S``.

A turn that is just starting (its request received but not yet running) or
that arrives during the collection waits for the pause before it starts: up to
~250 ms in the benchmark.

A shared server with several terminals almost always runs some turn: waiting
for none, the collection never ran while two turns overlapped back to back and
320 sessions closed (VIBE-7853). Their garbage waited for the interpreter's own
full collection, 919k objects after 154 s, and the footprint rose by 342 MiB,
which the allocator kept. So the shared server starts it with a
``ForcedCollection``: once ``FORCED_MIN_RELEASES`` releases (channel closes or
parked-session stops) came and the first of them waited ``MAX_DEFER_S``, it
runs in a turn's stream anyway,
one pause in it, and the next sessions reuse what it frees: the same churn
rose by 213 MiB and then levelled off. The pause grows with the live heap, not
with what it frees, hence the minimum count. Releases only approximate
sessions: a CLI that exits mid-turn makes two (its channel closes, then its
parked session stops), and a session closed inside a channel makes none.
Breaking the cycles themselves
would remove the need for it (VIBE-7007).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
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
# multi-GB heap took 1-1.7 s (``_gc_tuning``). At most this often: even under
# constant churn the pauses take at most ~5 % of the time, and the garbage
# waiting is what the sessions closed in that long left.
MIN_INTERVAL_S = 5.0
# How soon it looks again while a turn runs.
RETRY_S = 0.5
# With a ``ForcedCollection``, how long the first release waits for no turn to
# run before the collection runs in a turn's stream anyway: a pause in that
# stream once a minute at most, against garbage that grows with every session
# closed meanwhile.
MAX_DEFER_S = 60.0
# And how many releases (channel closes or parked-session stops) must have come
# since the last collection: the pause grows with the live heap, not with what
# it frees. With 260 sessions open (2.3M objects, 1.3 GiB) and one channel
# closed every 20 s, forcing on time alone paused every stream for 1.4-2.9 s
# about once a minute, each time for the ~3 sessions (14k-42k objects, a few
# MiB) closed meanwhile.
FORCED_MIN_RELEASES = 20


@dataclass(frozen=True, slots=True)
class ForcedCollection:
    """Collect while a turn runs once ``min_releases`` releases (channel
    closes or parked-session stops) came and the first of them waited
    ``after_s``.
    """

    after_s: float = MAX_DEFER_S
    min_releases: int = FORCED_MIN_RELEASES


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
        self._forced: ForcedCollection | None = None
        self._runs_turn: Callable[[], bool] = lambda: False
        self._stop_listening: Callable[[], None] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._last_run: float | None = None
        self._pending_since: float | None = None
        self._releases = 0
        self._closed = False

    def start(
        self,
        open_sessions: OpenSessions,
        *,
        runs_turn: Callable[[], bool] | None = None,
        forced: ForcedCollection | None = None,
    ) -> None:
        """Collect after the sessions ``open_sessions`` lets go, until
        ``close``; ``runs_turn`` defaults to ``runs_a_turn``. Without
        ``forced``, it waits for no turn to run however long it takes.
        """
        if self._closed or self._stop_listening is not None:
            return
        self._forced = forced
        self._runs_turn = runs_turn or (lambda: runs_a_turn(open_sessions))
        self._stop_listening = open_sessions.on_released(self.released)

    def released(self) -> None:
        """A session was let go: collect once, soon, for it and any other."""
        if self._closed:
            return
        now = self._clock()
        self._releases += 1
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
        during_turn = self._runs_turn()
        if during_turn and not self._forced_now():
            self._schedule(self._retry_s)
            return
        releases = self._releases
        started = time.perf_counter()
        collected = self._collect()
        self._pending_since = None
        self._releases = 0
        logger.debug(
            "Full collection after sessions closed (%d releases)%s: %d objects in %.1f ms",
            releases,
            " while a turn ran" if during_turn else "",
            collected,
            (time.perf_counter() - started) * 1000,
        )
        self._last_run = self._clock()

    def _forced_now(self) -> bool:
        forced = self._forced
        return (
            forced is not None
            and self._pending_since is not None
            and self._releases >= forced.min_releases
            and self._clock() - self._pending_since >= forced.after_s
        )


__all__ = ["ForcedCollection", "ReleasedSessionCollector", "runs_a_turn"]
