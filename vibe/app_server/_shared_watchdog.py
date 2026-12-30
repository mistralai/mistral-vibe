"""A shared app server whose event loop stays blocked ends itself (ADR 0023).

A blocked loop answers no hello and no request, and runs no self-check or
idle exit. The process would hold its lifetime lock, its endpoint and the
lease of every session it opened until someone kills it: every new CLI waits
out its connect and falls back to a private server, and a ``vibe --resume``
of those sessions fails with ``session_busy``.

So, while it serves, the loop beats every second (:meth:`LoopWatchdog.heartbeat`)
and a thread of its own, which needs nothing from the loop, counts how long no
beat came (:class:`LoopWatchdog`). Past :data:`~vibe.app_server._shared_server.LOOP_STUCK_S`
it ends the process (:func:`end_stuck_server`):

1. it writes the stack of every thread to the stderr log, through its file
   descriptor and ``faulthandler``, which take no lock the blocked thread may
   hold;
2. when this server may send telemetry, it leaves an exit report, reason
   ``loop_stuck``, for the next shared server of its build and account to send
   (:func:`leave_stuck_report`, :func:`release_stuck_reports`): the stuck
   process cannot send it;
3. it exits with :data:`EXIT_LOOP_STUCK`, whatever the steps above did. The OS
   then releases its lock and its session leases, and closes its connections;
   the next CLI starts a new server, which removes the stale socket and can
   open those sessions again.

What counts is only the time the watchdog itself ran: each of its checks
credits at most two intervals, so a suspended process, a machine that slept,
or a starved one never looks blocked. A call that blocks the loop while it
holds the GIL (a collection, a fork, a C extension or a regular expression
that runs long) stops the watchdog too, so it never counts: what the watchdog
sees is a loop blocked in a call that releases the GIL (a read, a write, a
process or a lock it waits for).

A block that holds the GIL gets no dump: ``faulthandler.dump_traceback_later``
would be the only way, and it can freeze a process that resumes from a pause
(``_event_loop_health._StallDumper`` says how). The end's own dump holds the
GIL.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import faulthandler
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Final, NoReturn

from vibe.app_server._shared_exit_report import SharedExitReport
from vibe.app_server._shared_server import stderr_log_dir
from vibe.observability import held_reports
from vibe.observability.logging import logger

# EX_SOFTWARE: neither a refusal (78) nor a lost election (75).
EXIT_LOOP_STUCK: Final = 70
BEAT_S: Final = 1.0
# How much one check may count: past it, the watchdog itself did not run.
_MAX_CREDIT_BEATS = 2
# How long the end waits for the file log, whose lock the blocked thread may
# hold.
_LOG_WAIT_S = 1.0
_REPORT_FIELDS = frozenset(SharedExitReport.__dataclass_fields__)
# The loop lag histogram's buckets (``_event_loop_health``): ``le_10ms`` and
# such, then ``over_5000ms``.
_LAG_BUCKET = re.compile(r"(?:le|over)_[0-9]+ms")


class LoopWatchdog:
    """Calls ``on_stuck`` once, from its own thread, when no beat came for
    ``stuck_after_s`` of the time it ran.
    """

    def __init__(
        self,
        stuck_after_s: float,
        on_stuck: Callable[[float], None],
        *,
        beat_s: float = BEAT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stuck_after_s = stuck_after_s
        self._on_stuck = on_stuck
        self._beat_s = beat_s
        self._clock = clock
        self._beats = 0
        self._seen_beats = 0
        self._last_check: float | None = None
        self._stalled_s = 0.0
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    def beat(self) -> None:
        """The loop still runs."""
        self._beats += 1

    async def heartbeat(self) -> None:
        """Beat from the loop until cancelled."""
        while True:
            self.beat()
            await asyncio.sleep(self._beat_s)

    def check(self) -> bool:
        """One check; whether the loop has been blocked for too long."""
        now = self._clock()
        last, self._last_check = self._last_check, now
        if self._beats != self._seen_beats or last is None:
            self._seen_beats = self._beats
            self._stalled_s = 0.0
            return False
        self._stalled_s += min(now - last, _MAX_CREDIT_BEATS * self._beat_s)
        return self._stalled_s >= self._stuck_after_s

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._watch, name="shared-loop-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()

    def _watch(self) -> None:
        self.check()
        while not self._stopped.wait(self._beat_s):
            if self.check():
                if not self._stopped.is_set():
                    self._on_stuck(self._stalled_s)
                return


def _dump_loop_thread(loop_thread_id: int) -> None:
    frame = sys._current_frames().get(loop_thread_id)
    if frame is None:
        return
    output = [f"Event loop thread 0x{loop_thread_id:x} (most recent call first):\n"]
    while frame is not None:
        code = frame.f_code
        output.append(
            f'  File "{code.co_filename}", line {frame.f_lineno}, in {code.co_name}\n'
        )
        frame = frame.f_back
    os.write(sys.stderr.fileno(), "".join(output).encode())


def end_stuck_server(
    stuck_s: float,
    *,
    report: Callable[[], SharedExitReport],
    report_dir: Path | None,
    exit_process: Callable[[int], NoReturn] = os._exit,
    loop_thread_id: int | None = None,
) -> NoReturn:
    """Say why on the stderr log, leave the exit report in ``report_dir`` for
    the next server (None: no report), and exit. Each step may fail; the exit
    always comes.
    """
    if loop_thread_id is None:
        loop_thread_id = threading.get_ident()
    message = (
        f"The shared app server's event loop has been blocked for {stuck_s:.0f}s: "
        "it exits so that its lock and sessions are released"
    )
    try:
        with contextlib.suppress(Exception):
            os.write(sys.stderr.fileno(), f"{message}. Threads:\n".encode())
            _dump_loop_thread(loop_thread_id)
            faulthandler.dump_traceback(file=sys.stderr.fileno(), all_threads=True)
        if report_dir is not None:
            with contextlib.suppress(Exception):
                leave_stuck_report(report_dir, report())
        with contextlib.suppress(Exception):
            _log_briefly(message)
    finally:
        exit_process(EXIT_LOOP_STUCK)


def _log_briefly(message: str) -> None:
    """Into the file log too, unless the blocked thread holds its lock."""
    writer = threading.Thread(
        target=logger.error, args=(message,), name="shared-loop-watchdog-log"
    )
    writer.daemon = True
    writer.start()
    writer.join(_LOG_WAIT_S)


def stuck_reports_dir(vibe_home: Path, build: str, account: str) -> Path:
    """Where servers of ``build`` signed in to ``account`` (a non-secret key)
    leave their reports: only a server of both sends them, so a report is
    never counted against another release or sent under another account's
    telemetry consent. Another build's or account's are deleted unsent once
    a month old (``held_reports``).
    """
    key = hashlib.sha256(f"{build}\0{account}".encode()).hexdigest()[:16]
    return stderr_log_dir(vibe_home) / "stuck-reports" / key


def leave_stuck_report(directory: Path, report: SharedExitReport) -> None:
    held_reports.hold(directory, json.dumps(report.properties()).encode())


def release_stuck_reports(
    directory: Path, send: Callable[[SharedExitReport], None]
) -> None:
    """Pass each report left in ``directory`` to ``send``, once: claimed by
    rename, then removed. One that is not a report, or older than a month, is
    removed unsent.
    """
    held_reports.release(directory, lambda data: send(parse_stuck_report(data)))


def parse_stuck_report(data: bytes) -> SharedExitReport:
    """Counts only, as :func:`leave_stuck_report` writes them. Raises
    ``ValueError`` otherwise.
    """
    fields = json.loads(data)
    if not isinstance(fields, dict) or set(fields) != _REPORT_FIELDS:
        raise ValueError("Not a stuck server's report")
    report = SharedExitReport(**fields)
    counts = (
        report.uptime_s,
        report.peak_clients,
        report.peak_sessions,
        report.peak_working_sessions,
        report.sessions_created,
        report.slow_callback_count,
        report.loop_lag_sample_count,
    )
    lags = (report.loop_lag_p50_ms, report.loop_lag_p99_ms, report.loop_lag_max_ms)
    mibs = (report.rss_mib_at_exit, report.footprint_mib_at_exit, report.peak_rss_mib)
    if (
        report.reason != "loop_stuck"
        or not all(_is_count(n) for n in counts)
        or not all(n is None or _is_count(n) for n in mibs)
        or not all(_is_duration(lag) for lag in lags)
        or not _is_lag_histogram(report.loop_lag_histogram_ms)
    ):
        raise ValueError("Not a stuck server's report")
    return report


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_lag_histogram(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(bucket, str) and _LAG_BUCKET.fullmatch(bucket) and _is_count(count)
        for bucket, count in value.items()
    )


def _is_duration(value: object) -> bool:
    if type(value) is not int and type(value) is not float:
        return False
    return math.isfinite(value) and value >= 0


__all__ = [
    "BEAT_S",
    "EXIT_LOOP_STUCK",
    "LoopWatchdog",
    "end_stuck_server",
    "leave_stuck_report",
    "parse_stuck_report",
    "release_stuck_reports",
    "stuck_reports_dir",
]
