"""Low-overhead event loop and process memory observability for the app server.

A multiplexed app server runs every session's turns on one event loop: a
callback that blocks it (a synchronous subprocess fork, a large JSON encode,
GC) stalls every other session on the process, not just its own. Nothing
reported this before: diagnosing it took an ad hoc ``sitecustomize.py`` that
patched ``asyncio`` from the outside. This module folds the same two
measurements into the app server itself, at negligible cost:

- A heartbeat (every ``_TICK_S``) records the loop's own scheduling lag, and
  can dump the stalled thread's stack to a file once it misses a tick for
  ``_STALL_DUMP_S`` (behind the ``VIBE_DEBUG_LOOP_STALLS`` environment
  variable: a ``faulthandler`` dump is not free, so it stays off by default).
- Every callback the app server's own loop schedules is timed; one that
  crosses ``_SLOW_CALLBACK_S`` (a full heartbeat tick, so already visible to
  every session sharing the loop) is logged with the task or callback it
  belongs to. Instrumentation is installed on that one loop's ``call_soon``,
  ``call_soon_threadsafe``, ``call_at`` and the *private*
  ``_add_reader``/``_add_writer`` instance methods (``call_later`` delegates
  to ``call_at`` and so is covered for free, without double timing;
  ``_add_reader``/``_add_writer`` cover I/O readiness callbacks — a socket
  transport's own read/write handlers, which the stdlib selector loop feeds
  straight into its ready queue without ever going through
  ``call_soon``/``call_at``). The *public* ``add_reader``/``add_writer`` are
  deliberately left alone: every socket transport
  (``_SelectorTransport._add_reader``/``_add_writer``, which the app
  server's own IPC over a Unix socket uses like any other) calls
  ``self._loop._add_reader``/``_add_writer`` directly, bypassing the public
  methods entirely, so wrapping only those would miss exactly the
  transports this module cares most about; the public methods already
  delegate to the private ones, so an override of the private ones is
  picked up either way, and wrapping both would time the same callback
  twice. None of this is a process-global patch of
  ``asyncio.events.Handle._run``: another loop in the same process (a
  background worker's) is untouched, a test's loop carries no state past its
  own lifetime, and the timing does not depend on the stdlib loop
  implementation underneath, unlike patching ``Handle._run``. Installation
  is keyed by the loop itself (a ``weakref.WeakKeyDictionary``, and each
  installation holds only a ``weakref.ref`` back to its own loop, never a
  strong one, so an installed loop is still collected the moment nothing
  else references it), so two ``LoopHealth`` instances sharing a loop
  install exactly once between them and fan a slow callback out to both,
  instead of each wrapping the other's wrapper and clobbering it on
  uninstall. A loop that cannot be weakly referenced, or (like uvloop, a C
  implementation) does not allow setting these as plain instance attributes,
  leaves installation a no-op, logged once: this process then runs with no
  slow-callback logging at all, including for I/O readiness, which uvloop
  implements entirely in C and never through a Python-level ``Handle``
  regardless of whether these methods could be wrapped.

A lag summary (p50/p99/max), the slow-callback count and the peak resident
memory are useful today, without an exporter: a rate-limited log line
reports them periodically, and the shared app server's exit report
(``_shared_exit_report.py``) carries them home once. The same values are
also recorded as OpenTelemetry instruments, bound lazily to this process's
own ``ProcessOtel`` meter (never the OpenTelemetry global API, which
``ProcessOtel`` never installs: an instrument created from it would record
into nothing), so the exporter PR 2/3 of HAR-1745 picks them up for free
once it lands. Resident memory is sampled on one daemon thread shared by
every ``LoopHealth`` in the process (ref-counted the same way as the
per-loop callback installation above, rather than one sampler thread per
instance), at a fixed interval, never through ``asyncio``'s default
executor, which another caller can saturate; the sample itself reads
current RSS directly (``/proc/self/statm`` on Linux, libSystem's own
``proc_pidinfo`` on macOS through ``ctypes``) rather than forking a ``ps``,
a fork being exactly the kind of stall this module exists to catch. The
cached value's age is exposed too, so a stalled sampler shows up as
staleness rather than a plausible-looking but silently frozen number.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
import contextvars
import inspect
import os
import threading
import time
from typing import TYPE_CHECKING, Any, TextIO, cast
import weakref
from weakref import WeakKeyDictionary

from opentelemetry.metrics import CallbackOptions, Observation

from vibe.app_server._shared_exit_report import (
    LoopHealthSnapshot,
    live_session_count,
    resident_mib,
)
from vibe.core.paths import VIBE_HOME
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from opentelemetry.metrics import Meter

    from vibe.app_server._open_sessions import OpenSessions
    from vibe.app_server._otel import ProcessOtel

_TICK_S = 0.2
_SLOW_CALLBACK_S = 0.1
_STALL_DUMP_S = 2.0
_MIB = 1024 * 1024
_STALL_LOG_NAME = "event-loop-stalls.log"
_STALL_LOG_MAX_BYTES = 5 * _MIB
_LAG_SAMPLE_CAP = 512
_SUMMARY_LOG_EVERY_TICKS = round(300.0 / _TICK_S)
_LAG_HISTOGRAM_BOUNDARIES_MS: tuple[float, ...] = (10, 50, 100, 250, 500, 1000, 5000)
_LAG_HISTOGRAM_OVER_LABEL = "over_5000ms"


def _stall_dumps_enabled() -> bool:
    return os.environ.get("VIBE_DEBUG_LOOP_STALLS") == "1"


def _lag_bucket_label(lag_ms: float) -> str:
    for boundary in _LAG_HISTOGRAM_BOUNDARIES_MS:
        if lag_ms <= boundary:
            return f"le_{boundary:g}ms"
    return _LAG_HISTOGRAM_OVER_LABEL


def _lag_histogram_labels() -> tuple[str, ...]:
    return (
        *(f"le_{boundary:g}ms" for boundary in _LAG_HISTOGRAM_BOUNDARIES_MS),
        _LAG_HISTOGRAM_OVER_LABEL,
    )


class _LoopLagStats:
    """A cheap, bounded summary of recent event loop lag samples, plus
    lifetime counters a bounded window cannot lose: a process that went
    idle and lingered before it exited would otherwise read near-zero
    percentiles even after a bad stall earlier in its life.

    ``percentiles()`` keeps only the latest ``_LAG_SAMPLE_CAP`` lags: recent
    behavior matters more than a lifetime average, and a bounded buffer
    keeps memory and the summary's sort cost constant regardless of uptime.
    ``count``, ``max_s`` and ``histogram_ms()`` cover every lag ever
    recorded.
    """

    def __init__(self, *, capacity: int = _LAG_SAMPLE_CAP) -> None:
        self._samples: deque[float] = deque(maxlen=capacity)
        self.count = 0
        self.max_s = 0.0
        self._histogram_ms: dict[str, int] = dict.fromkeys(_lag_histogram_labels(), 0)

    def record(self, lag_s: float) -> None:
        self._samples.append(lag_s)
        self.count += 1
        self.max_s = max(self.max_s, lag_s)
        self._histogram_ms[_lag_bucket_label(lag_s * 1000)] += 1

    def percentiles(self) -> tuple[float, float]:
        ordered = sorted(self._samples)
        return _percentile(ordered, 0.50), _percentile(ordered, 0.99)

    def histogram_ms(self) -> dict[str, int]:
        return dict(self._histogram_ms)


def _percentile(ordered: list[float], fraction: float) -> float:
    if not ordered:
        return 0.0
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


_stall_dumper_lock = threading.Lock()


_STALL_LOG_OPEN_RETRY_COOLDOWN_S = 60.0


class _StallDumper:
    """The process's one ``faulthandler.dump_traceback_later`` slot and its
    rotated log file, shared by every heartbeat that enables
    ``VIBE_DEBUG_LOOP_STALLS``: a second arm would otherwise silently replace
    the first's, and closing either would cancel both's.

    Debug only: faulthandler's C thread reads the other threads' frames
    without the GIL, and ``rearm`` waits for it with the GIL held. As a process
    resumes from a pause longer than ``_STALL_DUMP_S``, that thread can spin
    on a frame another thread just left, and the process never runs again.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._owners: set[object] = set()
        self._log: TextIO | None = None
        self._clock = clock
        self._open_failed_at: float | None = None

    def enable(self, owner: object) -> None:
        with _stall_dumper_lock:
            self._owners.add(owner)

    def disable(self, owner: object) -> None:
        import faulthandler

        with _stall_dumper_lock:
            self._owners.discard(owner)
            if self._owners:
                return
            faulthandler.cancel_dump_traceback_later()
            self._close_log()
            self._open_failed_at = None

    def rearm(self, owner: object, interval_s: float) -> None:
        import faulthandler

        with _stall_dumper_lock:
            if owner not in self._owners:
                return
            if self._log is None and not self._open_log():
                return
            self._rotate_if_needed()
            log = self._log
            if log is None:
                return
            faulthandler.dump_traceback_later(
                interval_s, repeat=False, file=log, exit=False
            )

    def _open_log(self) -> bool:
        """Opens the stall log, giving up for ``_STALL_LOG_OPEN_RETRY_COOLDOWN_S``
        after a failure instead of retrying (and re-warning) on every
        heartbeat tick, but never for the life of the process: a transient
        cause (a full disk at startup, a momentarily read-only mount) can
        clear on its own, and stall dumps must resume once it does.
        """
        failed_at = self._open_failed_at
        if failed_at is not None and self._clock() - failed_at < (
            _STALL_LOG_OPEN_RETRY_COOLDOWN_S
        ):
            return False
        try:
            path = VIBE_HOME.path / _STALL_LOG_NAME
            path.parent.mkdir(parents=True, exist_ok=True)
            self._log = path.open("a", buffering=1)
        except OSError:
            logger.warning("Could not open the event loop stall log.", exc_info=True)
            self._open_failed_at = self._clock()
            return False
        if failed_at is not None:
            logger.info("The event loop stall log is writable again.")
        self._open_failed_at = None
        return True

    def _rotate_if_needed(self) -> None:
        log = self._log
        if log is None:
            return
        try:
            if os.fstat(log.fileno()).st_size < _STALL_LOG_MAX_BYTES:
                return
            path = VIBE_HOME.path / _STALL_LOG_NAME
            self._close_log()
            backup = path.with_name(path.name + ".1")
            backup.unlink(missing_ok=True)
            path.rename(backup)
            self._open_log()
        except OSError:
            logger.warning("Could not rotate the event loop stall log.", exc_info=True)

    def _close_log(self) -> None:
        if self._log is not None:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None


_stall_dumper = _StallDumper()


class EventLoopHeartbeat:
    """A self-rescheduling ``call_later`` tick measuring the loop's own lag.

    Each tick's delay past the requested ``_TICK_S`` is time the loop spent
    runnable but not running this callback: another callback, GC, or the OS
    scheduler. ``on_lag`` and ``on_tick`` run inside a try/except so that an
    exception from either (or from arming the stall dump) can never stop the
    reschedule in ``finally``: a heartbeat that dies silently defeats the
    point of it.
    """

    def __init__(
        self,
        *,
        tick_s: float = _TICK_S,
        clock: Callable[[], float] = time.monotonic,
        on_lag: Callable[[float], None] | None = None,
        on_tick: Callable[[], None] | None = None,
    ) -> None:
        self._tick_s = tick_s
        self._clock = clock
        self._on_lag = on_lag
        self._on_tick = on_tick
        self._last_tick: float | None = None
        self._handle: asyncio.TimerHandle | None = None
        self._closed = False
        self._stall_token = object()

    def start(self) -> None:
        """Arm the heartbeat on the running loop. Idempotent."""
        if self._handle is not None or self._closed:
            return
        loop = asyncio.get_running_loop()
        self._last_tick = self._clock()
        self._handle = loop.call_later(self._tick_s, self._tick, loop)

    def _tick(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._closed:
            return
        try:
            now = self._clock()
            last = self._last_tick
            self._last_tick = now
            if last is not None:
                lag = now - last - self._tick_s
                if lag > 0 and self._on_lag is not None:
                    self._on_lag(lag)
            if _stall_dumps_enabled():
                _stall_dumper.enable(self._stall_token)
                _stall_dumper.rearm(self._stall_token, _STALL_DUMP_S)
            if self._on_tick is not None:
                self._on_tick()
        except Exception:
            logger.warning("Event loop heartbeat tick failed.", exc_info=True)
        finally:
            if not self._closed:
                self._handle = loop.call_later(self._tick_s, self._tick, loop)

    def close(self) -> None:
        self._closed = True
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        _stall_dumper.disable(self._stall_token)


def _name_wrapper_like(
    wrapper: Callable[..., object], original: Callable[..., object]
) -> None:
    """Give a scheduled wrapper closure the wrapped callback's name, so
    asyncio's default exception logging for an uncaught error from inside it
    names the real callback instead of an anonymous ``<lambda>``. Must never
    itself raise: some callables (a bound method of a C extension type, say)
    refuse attribute assignment.
    """
    try:
        wrapper.__name__ = getattr(original, "__name__", wrapper.__name__)
        wrapper.__qualname__ = getattr(original, "__qualname__", wrapper.__qualname__)
    except Exception:
        pass


def _describe_callback(callback: Callable[..., object]) -> str:
    """Name the task or callback a scheduled call runs, for the slow-callback
    log. Must never itself raise and break the loop, so the whole lookup is
    deliberately permissive.
    """
    try:
        owner = getattr(callback, "__self__", None)
        if isinstance(owner, asyncio.Task):
            coro = owner.get_coro()
            return f"task {owner.get_name()} {getattr(coro, '__qualname__', coro)}"
        return str(getattr(callback, "__qualname__", repr(callback)))[:200]
    except Exception as error:
        return f"<unprintable {error!r}>"


_loop_installations_lock = threading.Lock()
_loop_installations: WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopInstallation] = (
    WeakKeyDictionary()
)


_FD_CONTEXT_UNSET = object()


def _fd_callback_accepts_context(original: Callable[..., object]) -> bool:
    """Whether the loop's real private ``_add_reader``/``_add_writer`` take a
    ``context`` keyword at all: added in Python 3.15 (``_SelectorTransport``
    there always passes its own ``context=self._context`` through), absent
    on every earlier supported version, where no caller ever passes one.
    Checked once per installation, not once per call; a callable this can't
    introspect (a test double standing in for a loop) is treated as not
    supporting it, the conservative choice.
    """
    try:
        return "context" in inspect.signature(original).parameters
    except (TypeError, ValueError):
        return False


def _get_or_create_installation(loop: asyncio.AbstractEventLoop) -> _LoopInstallation:
    with _loop_installations_lock:
        try:
            installation = _loop_installations.get(loop)
        except TypeError:
            logger.warning(
                "This event loop cannot be weakly referenced; slow-callback "
                "logging is disabled for this process."
            )
            return _LoopInstallation(loop, supported=False)
        if installation is None:
            installation = _LoopInstallation(loop)
            _loop_installations[loop] = installation
        return installation


class _LoopInstallation:
    """The one set of wrapped scheduling methods installed on a given loop,
    shared by every :class:`LoopScheduling` that attaches to it.

    Two ``LoopHealth`` instances sharing a loop (a test building a second one
    before the first closes, say) must not each wrap the other's already-
    wrapped methods: that would time a single slow callback once per layer
    (double-counting it across both instances) and, worse, whichever
    instance installed first would restore the loop's true original methods
    on its own ``uninstall``, silently discarding the other's instrumentation
    too. Installing exactly once per loop and fanning a slow callback out to
    every attached subscriber avoids both: timing happens once per callback
    regardless of how many instances are attached, and the real methods are
    only restored once the last attached instance detaches.

    Holds only a ``weakref.ref`` to its own loop, never the loop itself: a
    strong reference here would keep every loop this process ever installed
    on alive for good (this installation is itself kept alive indefinitely
    as a value in the module's ``WeakKeyDictionary``, so a strong back-
    reference to the loop is a real leak, not merely a cycle the garbage
    collector would eventually break). ``supported=False`` marks a loop that
    could not even be used as a weak-reference target in the first place
    (some loop implementations do not support it): ``attach`` then fails
    immediately without ever touching the loop, the same no-op as a loop
    that rejects the instance-attribute assignment itself.
    """

    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, supported: bool = True
    ) -> None:
        self._loop_ref = weakref.ref(loop) if supported else None
        self._supported = supported
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[float, str], None]] = []
        self._originals: dict[str, Callable[..., object]] = {}
        self._installed = False

    def attach(self, on_slow: Callable[[float, str], None]) -> bool:
        with self._lock:
            if not self._supported:
                return False
            if not self._installed and not self._install():
                return False
            self._subscribers.append(on_slow)
            return True

    def detach(self, on_slow: Callable[[float, str], None]) -> None:
        with self._lock:
            if on_slow in self._subscribers:
                self._subscribers.remove(on_slow)
            if not self._subscribers and self._installed:
                self._uninstall()

    def _install(self) -> bool:
        """Wrap each of ``_METHOD_NAMES`` independently: a loop that is
        missing one method (a Windows ``ProactorEventLoop`` has no private
        ``_add_reader``/``_add_writer``, since it has no selector to feed)
        must still get slow-callback timing for the methods it does have,
        instead of losing all of it because one attribute lookup failed.
        """
        loop_ref = self._loop_ref
        loop = loop_ref() if loop_ref is not None else None
        if loop is None:
            return False
        loop = cast(Any, loop)
        originals: dict[str, Callable[..., object]] = {}
        for name in _METHOD_NAMES:
            try:
                originals[name] = getattr(loop, name)
            except AttributeError:
                continue
        if not originals:
            logger.warning(
                "This event loop does not support per-callback timing; "
                "slow-callback logging is disabled for this process."
            )
            return False
        wrapped = self._wrapped_methods(originals)
        applied: dict[str, Callable[..., object]] = {}
        try:
            for name, wrapper in wrapped.items():
                setattr(loop, name, wrapper)
                applied[name] = originals[name]
        except (AttributeError, TypeError):
            # Roll back only what this attempt actually applied: a loop that
            # rejects one attribute (a real ``__setattr__`` override, not
            # just a missing attribute) must not keep the methods wrapped
            # before it, both because an unrecorded wrap can never be
            # restored by ``_uninstall`` and because a later ``attach()``
            # retrying ``_install`` would otherwise wrap an already-wrapped
            # method, double-timing every callback through it.
            for applied_name, original in applied.items():
                try:
                    setattr(loop, applied_name, original)
                except Exception:
                    logger.warning(
                        "Could not restore the loop's original %s while "
                        "rolling back a failed install.",
                        applied_name,
                        exc_info=True,
                    )
            logger.warning(
                "This event loop does not support per-callback timing; "
                "slow-callback logging is disabled for this process."
            )
            return False
        self._originals = applied
        self._installed = True
        return True

    def _wrapped_methods(
        self, originals: dict[str, Callable[..., object]]
    ) -> dict[str, Callable[..., object]]:
        wrapped: dict[str, Callable[..., object]] = {}
        if "call_soon" in originals:
            wrapped["call_soon"] = self._wrap_leading_callback(originals["call_soon"])
        if "call_soon_threadsafe" in originals:
            wrapped["call_soon_threadsafe"] = self._wrap_leading_callback(
                originals["call_soon_threadsafe"]
            )
        if "call_at" in originals:
            wrapped["call_at"] = self._wrap_trailing_callback(originals["call_at"])
        if "_add_reader" in originals:
            wrapped["_add_reader"] = self._wrap_fd_callback(originals["_add_reader"])
        if "_add_writer" in originals:
            wrapped["_add_writer"] = self._wrap_fd_callback(originals["_add_writer"])
        return wrapped

    def _uninstall(self) -> None:
        loop_ref = self._loop_ref
        loop = loop_ref() if loop_ref is not None else None
        if loop is not None:
            for name, original in self._originals.items():
                setattr(loop, name, original)
        self._originals.clear()
        self._installed = False

    def _dispatch_slow(self, took_s: float, description: str) -> None:
        for subscriber in list(self._subscribers):
            try:
                subscriber(took_s, description)
            except Exception:
                logger.warning(
                    "A LoopScheduling subscriber failed handling a slow "
                    "callback report.",
                    exc_info=True,
                )

    def _timed(
        self, callback: Callable[..., object], args: tuple[object, ...]
    ) -> object:
        start = time.perf_counter()
        try:
            return callback(*args)
        finally:
            took = time.perf_counter() - start
            if took >= _SLOW_CALLBACK_S:
                self._dispatch_slow(took, _describe_callback(callback))

    def _wrap_leading_callback(
        self, original: Callable[..., object]
    ) -> Callable[..., object]:
        def timed(
            callback: Callable[..., object], *args: object, context: object = None
        ) -> object:
            def run() -> object:
                return self._timed(callback, args)

            _name_wrapper_like(run, callback)
            return original(run, context=context)

        return timed

    def _wrap_trailing_callback(
        self, original: Callable[..., object]
    ) -> Callable[..., object]:
        def timed(
            when: float,
            callback: Callable[..., object],
            *args: object,
            context: object = None,
        ) -> object:
            def run() -> object:
                return self._timed(callback, args)

            _name_wrapper_like(run, callback)
            return original(when, run, context=context)

        return timed

    def _wrap_fd_callback(
        self, original: Callable[..., object]
    ) -> Callable[..., object]:
        """Wraps the private ``_add_reader``/``_add_writer``. Before Python
        3.15 these take no ``context`` keyword at all, and no caller ever
        passes one; from 3.15 on they do, and every socket transport
        (``_SelectorTransport._add_reader``/``_add_writer``) always passes
        its own ``context=self._context`` through. The sentinel default lets
        ``context`` be forwarded to ``original`` only when the caller
        actually passed one, and only when ``original`` itself accepts it,
        so a 3.12-3.14 loop's real method still only ever sees
        ``(fd, callback, *args)``. When a context is given but ``original``
        can't take it, the timed callback runs inside that context by hand
        instead, once it fires, so it still applies either way.
        """
        accepts_context = _fd_callback_accepts_context(original)

        def timed(
            fd: object,
            callback: Callable[..., object],
            *args: object,
            context: object = _FD_CONTEXT_UNSET,
        ) -> object:
            def run() -> object:
                return self._timed(callback, args)

            _name_wrapper_like(run, callback)
            if context is _FD_CONTEXT_UNSET:
                return original(fd, run)
            if accepts_context:
                return original(fd, run, context=context)

            def run_in_context() -> object:
                return cast(contextvars.Context, context).run(run)

            _name_wrapper_like(run_in_context, callback)
            return original(fd, run_in_context)

        return timed


_METHOD_NAMES = (
    "call_soon",
    "call_soon_threadsafe",
    "call_at",
    "_add_reader",
    "_add_writer",
)


class LoopScheduling:
    """One ``LoopHealth``'s attachment to its loop's shared
    :class:`_LoopInstallation`.

    The actual wrapping of ``call_soon``, ``call_soon_threadsafe``,
    ``call_at``, and the private ``_add_reader``/``_add_writer`` as instance
    attributes of the loop (never the class) lives on ``_LoopInstallation``,
    installed at most once per loop and looked up through a
    ``WeakKeyDictionary`` keyed by the loop itself, so it is scoped to that
    loop, invisible to any other loop in the process, and gone once every
    attached ``LoopScheduling`` has called :meth:`uninstall`. ``call_later``
    is not wrapped separately — the stdlib implementation schedules through
    ``self.call_at``, so wrapping ``call_at`` alone already covers it, and
    wrapping both would time (and log) the same callback twice.

    ``_add_reader``/``_add_writer`` cover I/O readiness callbacks (a socket
    transport's own read/write handlers): these never go through
    ``call_soon``/``call_at`` at all, since the stdlib selector loop
    constructs their ``Handle`` directly and feeds it straight into
    ``_ready`` once the fd is ready. These are the *private* methods, not
    the public ``add_reader``/``add_writer``: every socket transport
    (``_SelectorTransport._add_reader``/``_add_writer``, which the app
    server's own Unix-socket IPC uses like any other transport) calls
    ``self._loop._add_reader``/``_add_writer`` directly, bypassing the
    public methods entirely, so wrapping only the public ones would miss
    exactly the transports this module cares about most. The public methods
    already delegate to the private ones (``add_reader`` calls
    ``self._add_reader``), so an instance-attribute override of the private
    methods is picked up by callers of either form, and wrapping both would
    double-time a callback reached through the public API. From Python 3.15,
    ``_SelectorTransport`` passes its own ``context`` through to these
    private methods, which gained a ``context`` keyword that earlier
    versions don't have; ``_wrap_fd_callback`` accepts and honors one either
    way, so a reader or writer callback still runs inside its given context
    on every supported Python version.

    A loop whose implementation does not allow setting these as instance
    attributes (a C extension type without a ``__dict__``, such as uvloop,
    which also never constructs a Python-level ``Handle`` for its own I/O
    readiness callbacks in the first place and so could never be fully
    covered by wrapping these methods even if it did), or that cannot be
    weakly referenced at all, leaves ``install`` a no-op, logged once: this
    process then runs with no slow-callback logging at all, the same blind
    spot the previous ``Handle._run`` patch always had for such a loop.
    """

    _METHOD_NAMES = _METHOD_NAMES

    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, on_slow: Callable[[float, str], None]
    ) -> None:
        self._loop = loop
        self._on_slow = on_slow
        self._attached = False

    def install(self) -> bool:
        installation = _get_or_create_installation(self._loop)
        self._attached = installation.attach(self._on_slow)
        return self._attached

    def uninstall(self) -> None:
        if not self._attached:
            return
        installation = _loop_installations.get(self._loop)
        if installation is not None:
            installation.detach(self._on_slow)
        self._attached = False


_rss_sampler_lock = threading.Lock()
_shared_rss_sampler: _SharedRssSampler | None = None
_RSS_SAMPLER_JOIN_S = 2.0


class _SharedRssSampler:
    """Samples resident memory on one daemon thread at a fixed interval,
    never through ``asyncio``'s default executor, shared by every
    ``LoopHealth`` in the process rather than one thread each.

    The gauge used to sample via ``asyncio.to_thread``, which borrows a
    worker from the loop's default ``ThreadPoolExecutor`` — the same pool
    every other ``to_thread``/``run_in_executor`` call in the process shares.
    A caller that saturates it (a tool call doing blocking I/O through the
    default executor, say) starves the RSS sample behind it too, so the
    gauge goes stale exactly when the operator most wants to see memory
    climbing. A dedicated thread this sampler owns outright never waits on
    that pool.

    Ref-counted the same way as ``_LoopInstallation``: ``_attach_rss_sampler``
    builds the process's one instance on first use (that caller's
    ``interval_s``/``sample`` win; later callers only add their own
    ``on_sample``) and starts its thread; ``_detach_rss_sampler`` stops it
    only once the last subscriber leaves, and clears the module's reference
    so the next attacher gets a fresh instance with its own settings, rather
    than every ``LoopHealth`` in a process's life being stuck with whichever
    one happened to start first. Redundant sampler threads would each read
    the same process-wide number on their own schedule, for no benefit.
    """

    def __init__(
        self,
        *,
        interval_s: float,
        sample: Callable[[], int | None],
        join_timeout_s: float = _RSS_SAMPLER_JOIN_S,
    ) -> None:
        self._interval_s = interval_s
        self._sample = sample
        self._join_timeout_s = join_timeout_s
        self._subscribers: list[Callable[[int], None]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _start(self) -> None:
        self._stop.clear()
        thread = threading.Thread(
            target=self._run, name="vibe-loop-health-rss", daemon=True
        )
        self._thread = thread
        thread.start()

    def _run(self) -> None:
        while True:
            self._sample_once()
            if self._stop.wait(self._interval_s):
                return

    def _sample_once(self) -> None:
        try:
            mib = self._sample()
        except Exception:
            logger.warning("Could not sample resident memory.", exc_info=True)
            return
        if mib is None:
            return
        with _rss_sampler_lock:
            subscribers = list(self._subscribers)
        for on_sample in subscribers:
            try:
                on_sample(mib)
            except Exception:
                logger.warning(
                    "An RSS sampler subscriber failed handling a sample.", exc_info=True
                )


def _attach_rss_sampler(
    on_sample: Callable[[int], None],
    *,
    interval_s: float,
    sample: Callable[[], int | None],
    join_timeout_s: float = _RSS_SAMPLER_JOIN_S,
) -> _SharedRssSampler:
    global _shared_rss_sampler
    with _rss_sampler_lock:
        sampler = _shared_rss_sampler
        if sampler is None:
            sampler = _SharedRssSampler(
                interval_s=interval_s, sample=sample, join_timeout_s=join_timeout_s
            )
            _shared_rss_sampler = sampler
        sampler._subscribers.append(on_sample)
        if sampler._thread is None:
            sampler._start()
        return sampler


def _detach_rss_sampler(
    sampler: _SharedRssSampler, on_sample: Callable[[int], None]
) -> None:
    global _shared_rss_sampler
    with _rss_sampler_lock:
        if on_sample in sampler._subscribers:
            sampler._subscribers.remove(on_sample)
        if sampler._subscribers or sampler._thread is None:
            return
        thread = sampler._thread
        sampler._thread = None
        if _shared_rss_sampler is sampler:
            _shared_rss_sampler = None
    sampler._stop.set()
    thread.join(timeout=sampler._join_timeout_s)
    if thread.is_alive():
        logger.warning(
            "The RSS sampler thread did not stop within %.1fs.", sampler._join_timeout_s
        )


class _Instruments:
    """OpenTelemetry instruments bound to one ``ProcessOtel``'s own meter,
    created once ``LoopHealth`` notices it is configured. Each is created
    from this exact meter (never the global API), so it only ever records
    into this process's own pipeline.
    """

    def __init__(self, meter: Meter, health: LoopHealth) -> None:
        self.loop_lag_histogram = meter.create_histogram(
            "mistral_ai.vibe.app_server.event_loop.lag",
            unit="s",
            description=(
                "Delay between an app server event loop heartbeat tick and "
                "when it actually ran, past the requested interval."
            ),
        )

        def _rss(_options: CallbackOptions) -> Iterable[Observation]:
            mib = health.cached_rss_mib
            return () if mib is None else (Observation(mib * _MIB),)

        meter.create_observable_gauge(
            "mistral_ai.vibe.app_server.process.memory.rss",
            callbacks=[_rss],
            unit="By",
            description="The app server process's resident memory.",
        )

        def _sessions(_options: CallbackOptions) -> Iterable[Observation]:
            """Reads the loop-tick-cached count, never ``open_sessions``
            directly: the OpenTelemetry metric reader can call this from a
            thread other than the one the app server's loop runs on, and
            ``live_session_count`` touches state the loop itself mutates.
            """
            sessions = health.cached_live_sessions
            return () if sessions is None else (Observation(sessions),)

        meter.create_observable_gauge(
            "mistral_ai.vibe.app_server.sessions.live",
            callbacks=[_sessions],
            unit="{session}",
            description="Sessions this app server process currently holds open or parked.",
        )


class LoopHealth:
    """Process-owned event loop and memory observability.

    One per process; ``ProcessServices`` builds it with a default factory and
    points it at that process's sessions and ``ProcessOtel`` in
    ``__post_init__``. ``start`` is called once the loop serving sessions is
    running (as ``ProcessOtel`` is, alongside it); ``close`` stops the
    heartbeat and this loop's scheduling timing, but leaves any bound
    OpenTelemetry instruments in place for the process's life.
    """

    def __init__(
        self,
        open_sessions: OpenSessions | None = None,
        otel: ProcessOtel | None = None,
        *,
        rss_sample_interval_s: float = 5.0,
        rss_sample: Callable[[], int | None] | None = None,
    ) -> None:
        self.open_sessions = open_sessions
        self.otel = otel
        self.cached_rss_mib: int | None = None
        self.cached_live_sessions: int | None = None
        self._lag_stats = _LoopLagStats()
        self._slow_callback_count = 0
        self._peak_rss_mib: int | None = None
        self._rss_sampled_at: float | None = None
        self._rss_sample_interval_s = rss_sample_interval_s
        self._rss_sample = rss_sample if rss_sample is not None else resident_mib
        self._rss_sampler: _SharedRssSampler | None = None
        self._tick_count = 0
        self._instruments: _Instruments | None = None
        self._scheduling: LoopScheduling | None = None
        self._heartbeat = EventLoopHeartbeat(on_lag=self._on_lag, on_tick=self._on_tick)
        self._started = False
        self._closed = False

    @property
    def rss_sample_age_s(self) -> float | None:
        """How long ago the resident-memory gauge's cached value was taken,
        so a caller can tell a stale value (the sampler thread stalled or
        was never started) from a merely-small or unknown one.
        """
        sampled_at = self._rss_sampled_at
        return None if sampled_at is None else time.monotonic() - sampled_at

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        loop = asyncio.get_running_loop()
        scheduling = LoopScheduling(loop, on_slow=self._on_slow_callback)
        self._scheduling = scheduling if scheduling.install() else None
        self._rss_sampler = _attach_rss_sampler(
            self._on_rss_sample,
            interval_s=self._rss_sample_interval_s,
            sample=self._rss_sample,
        )
        self._heartbeat.start()

    def snapshot(self) -> LoopHealthSnapshot:
        """A point-in-time view for the shared app server's exit report."""
        p50, p99 = self._lag_stats.percentiles()
        return LoopHealthSnapshot(
            lag_p50_ms=round(p50 * 1000, 1),
            lag_p99_ms=round(p99 * 1000, 1),
            lag_max_ms=round(self._lag_stats.max_s * 1000, 1),
            slow_callback_count=self._slow_callback_count,
            peak_rss_mib=self._peak_rss_mib,
            lag_sample_count=self._lag_stats.count,
            lag_histogram_ms=self._lag_stats.histogram_ms(),
        )

    def close(self) -> None:
        self._closed = True
        self._heartbeat.close()
        self.cached_live_sessions = None
        self.cached_rss_mib = None
        if self._rss_sampler is not None:
            _detach_rss_sampler(self._rss_sampler, self._on_rss_sample)
            self._rss_sampler = None
        if self._scheduling is not None:
            self._scheduling.uninstall()
            self._scheduling = None

    def _on_lag(self, lag_s: float) -> None:
        self._lag_stats.record(lag_s)
        instruments = self._instruments
        if instruments is not None:
            instruments.loop_lag_histogram.record(lag_s)

    def _on_slow_callback(self, took_s: float, description: str) -> None:
        self._slow_callback_count += 1
        logger.warning("Slow event loop callback: %.3fs %s", took_s, description)

    def _on_tick(self) -> None:
        self._tick_count += 1
        self._maybe_bind_instruments()
        self._update_cached_live_sessions()
        self._maybe_log_summary()

    def _update_cached_live_sessions(self) -> None:
        """Refreshed on the loop's own heartbeat tick, the only place this
        value is safe to compute: ``open_sessions`` is mutated from the loop
        thread, and the OTel gauge callback that reads the cached result may
        run from an arbitrary metric-reader thread.
        """
        self.cached_live_sessions = (
            None
            if self.open_sessions is None
            else live_session_count(self.open_sessions)
        )

    def _maybe_bind_instruments(self) -> None:
        if self._instruments is not None or self.otel is None:
            return
        meter = self.otel.meter
        if meter is not None:
            self._instruments = _Instruments(meter, self)

    def _on_rss_sample(self, mib: int) -> None:
        """Record a sample from the shared sampler thread, unless this
        instance has already closed: a sample already in flight there can
        still land after ``close()`` returns, since the subscriber list it
        iterated was snapshotted before this instance detached.
        """
        if self._closed:
            return
        self.cached_rss_mib = mib
        self._peak_rss_mib = (
            mib if self._peak_rss_mib is None else max(self._peak_rss_mib, mib)
        )
        self._rss_sampled_at = time.monotonic()

    def _maybe_log_summary(self) -> None:
        if self._tick_count % _SUMMARY_LOG_EVERY_TICKS:
            return
        if self._lag_stats.count == 0 and self._slow_callback_count == 0:
            return
        snapshot = self.snapshot()
        sessions = self.cached_live_sessions
        logger.info(
            "Event loop health: lag_p50_ms=%.1f lag_p99_ms=%.1f lag_max_ms=%.1f "
            "slow_callbacks=%d peak_rss_mib=%s rss_sample_age_s=%s live_sessions=%s",
            snapshot.lag_p50_ms,
            snapshot.lag_p99_ms,
            snapshot.lag_max_ms,
            snapshot.slow_callback_count,
            snapshot.peak_rss_mib,
            self.rss_sample_age_s,
            sessions,
        )


__all__ = ["EventLoopHeartbeat", "LoopHealth", "LoopScheduling"]
