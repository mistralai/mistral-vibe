"""Keyring reads an app server's event loop never makes itself.

Resolving an API key may read the keyring, and on macOS a read the cache
cannot answer runs ``/usr/bin/security``, which can wait up to
``SECURITY_TIMEOUT_SECONDS`` on a locked Keychain. On the shared app server
the caller is often the event loop, so one such read would stall every
connection. While an app server serves (``KeyringReads.off_loop``), a read on
its loop that the cache cannot answer answers what the cache holds (nothing
yet, or the failure that expired) and starts the read on a thread of its own;
when that read is done, ``on_read`` tells the connections that follow the
config, which may then show a key, or ask for one.

A cache key or a "has a credential" check may use that last known answer. A
path that needs the key to act wraps itself in ``after_keyring_reads``, which
awaits the reads it started and runs it again, so a cold cache never makes it
answer "missing". Anywhere else (a worker thread, ``vibe-acp``, the CLI) the
read stays synchronous.

API keys are read by environment variable name (``read``); another keyring
entry with a cache of its own, such as the CLI OIDC session or the probe
of a legacy key that decides the CLI's auth mechanism, goes through
``read_entry`` under a name no environment variable takes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import concurrent.futures
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import partial
import threading

from vibe.observability.logging import logger
from vibe.utils.keyring import (
    SECURITY_TIMEOUT_SECONDS,
    cached_keyring_answer,
    fill_api_key_cache,
    get_api_key_from_keyring,
    keyring_read_failure,
    remember_keyring_read_failure,
)

# Past the read's own timeout: a read waiting on the unlock dialog is not cut
# short, and none waits forever.
SETTLE_TIMEOUT_SECONDS = SECURITY_TIMEOUT_SECONDS + 5


@dataclass(slots=True)
class KeyringWait:
    """The keyring reads an action made under ``traced_after_keyring_reads``:
    the keys it read from the keyring, and the reads it started off the loop.
    """

    read_keys: set[str] = field(default_factory=set)
    started: dict[str, Future[None]] = field(default_factory=dict)

    def problem(self, env_key: str) -> str | None:
        """Why the action got no keyring answer for ``env_key`` that the
        keyring may yet give: its read still running after the wait, or a read
        that failed. ``None`` when the action did not read ``env_key`` from the
        keyring (a read another caller left running is not its own), or the
        keyring answered.
        """
        if env_key not in self.read_keys:
            return None
        if (read := self.started.get(env_key)) is not None and not read.done():
            return "it has not answered yet"
        return keyring_read_failure(env_key)


class ReadOutcome(Enum):
    """How a read a thread ran for ``KeyringReads.read_entry`` ended."""

    # The keyring answered: the connections are told, to look again.
    ANSWERED = auto()
    # It answered as it last did: nothing to tell.
    UNCHANGED = auto()
    # It never will (a host with no keyring backend, whose answer is never
    # cached): the loop never reads the entry again.
    UNANSWERED = auto()


# What the action under ``traced_after_keyring_reads`` reads; ``None`` outside it.
_keyring_wait: ContextVar[KeyringWait | None] = ContextVar(
    "_keyring_wait", default=None
)


class KeyringReads:
    """The keyring reads of one process, kept off its app server's loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        # One per server serving on the loop: each tells its own connections.
        self._on_read: list[Callable[[], None]] = []
        self._pending: dict[str, Future[None]] = {}
        # Keys whose last read the keyring never answered (a host with no
        # keyring backend): the loop never reads them again, or every
        # lookup would start a read, and every read tell the connections,
        # which look up again.
        self._unanswered: set[str] = set()

    def keep_off_loop(self, *, on_read: Callable[[], None]) -> None:
        """Keep reads off the running loop until ``stop_keeping_off_loop``;
        ``on_read`` runs on the loop each time a read started off it is done.

        One loop per process: a server on another loop while the first one
        serves (only tests run two) reads synchronously.
        """
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._loop is None:
                self._loop = loop
            if self._loop is loop:
                self._on_read.append(on_read)

    def stop_keeping_off_loop(self, *, on_read: Callable[[], None]) -> None:
        with self._lock:
            if on_read in self._on_read:
                self._on_read.remove(on_read)
            if not self._on_read:
                self._loop = None

    @contextmanager
    def off_loop(self, *, on_read: Callable[[], None]) -> Iterator[None]:
        """``keep_off_loop`` until the block ends."""
        self.keep_off_loop(on_read=on_read)
        try:
            yield
        finally:
            self.stop_keeping_off_loop(on_read=on_read)

    def read(self, env_key: str) -> str | None:
        """``env_key``'s keyring value; on the loop, as cached (see the module)."""
        return self.read_entry(
            env_key,
            cached=partial(cached_keyring_answer, env_key),
            read=partial(get_api_key_from_keyring, env_key),
            # ``get_api_key_from_keyring`` caches a ``KeyringError`` itself;
            # one outside it (a broken backend) is named, and read again
            # later, the same way: never taken for a missing key.
            remember_failure=partial(remember_keyring_read_failure, env_key),
            fill=partial(_fill_api_key, env_key),
        )

    def read_entry[T](
        self,
        name: str,
        *,
        cached: Callable[[], tuple[T, bool]],
        read: Callable[[], T],
        remember_failure: Callable[[Exception], None],
        fill: Callable[[], ReadOutcome] | None = None,
    ) -> T:
        """A keyring entry with a cache of its own, as ``read`` reads an API key.

        ``read`` reads the entry and caches the answer. ``cached`` answers from
        that cache alone, and whether ``read`` must run first: on the loop its
        answer stands, and ``read`` runs on a thread when due. A ``read`` there
        that raises is given to ``remember_failure``, which must make
        ``cached`` answer it until the entry is due again.

        ``fill``, when given, runs on that thread instead of ``read``, and
        tells how it ended (``ReadOutcome``): whether to tell the connections,
        and whether the loop may read the entry again. A ``read`` that returns
        or raises always answered.
        """
        wait = _keyring_wait.get()
        if wait is not None:
            wait.read_keys.add(name)
        loop = self._loop
        if loop is None or not _running_on(loop):
            return read()
        answer, due = cached()
        if due and not self._left_unanswered(name):
            started = self._start(
                name, loop, _EntryRead(fill or _answering(read), remember_failure)
            )
            if wait is not None:
                # The latest read decides whether this key still has an
                # unanswered read after an action runs again.
                wait.started[name] = started
        return answer

    def on_its_loop(self) -> bool:
        """Whether the caller runs on the loop reads are kept off."""
        loop = self._loop
        return loop is not None and _running_on(loop)

    def wait_for_reads(self, timeout: float) -> bool:
        """Wait up to ``timeout`` for the reads started off the loop; whether
        they are all done. For a test that must not leave one running past its
        own keyring.
        """
        with self._lock:
            started = list(self._pending.values())
        _done, not_done = concurrent.futures.wait(started, timeout=timeout)
        return not not_done

    def pending(self, env_key: str) -> bool:
        """Whether a read of ``env_key`` started off the loop is not done yet."""
        with self._lock:
            return env_key in self._pending

    def _left_unanswered(self, env_key: str) -> bool:
        with self._lock:
            return env_key in self._unanswered

    def _start(
        self, name: str, loop: asyncio.AbstractEventLoop, entry: _EntryRead
    ) -> Future[None]:
        with self._lock:
            if (started := self._pending.get(name)) is not None:
                return started
            started = Future()
            self._pending[name] = started
        # A daemon thread, not the default executor: a read waiting on the
        # unlock dialog would hold up the exit, and fill the pool meanwhile.
        threading.Thread(
            target=self._read_in_background,
            args=(name, entry, started, loop),
            name=f"vibe-keyring-read-{name}",
            daemon=True,
        ).start()
        return started

    def _read_in_background(
        self,
        name: str,
        entry: _EntryRead,
        done: Future[None],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        # Whether the keyring answered is this read's own outcome, never the
        # shared cache's after it: a save or a sign-out may empty that cache
        # meanwhile, and the entry must then be read again, not left alone.
        outcome = ReadOutcome.ANSWERED
        try:
            outcome = entry.fill()
        except Exception as error:
            logger.warning("Keyring read failed for %s", name, exc_info=True)
            entry.remember_failure(error)
        finally:
            with self._lock:
                self._pending.pop(name, None)
                if outcome is ReadOutcome.UNANSWERED:
                    self._unanswered.add(name)
                else:
                    self._unanswered.discard(name)
                listeners = (
                    tuple(self._on_read)
                    if self._loop is loop and outcome is not ReadOutcome.UNCHANGED
                    else ()
                )
            done.set_result(None)
        for on_read in listeners:
            # The loop may have closed since: then nobody follows the config.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(on_read)


@dataclass(frozen=True, slots=True)
class _EntryRead:
    """How a thread reads one keyring entry for ``KeyringReads.read_entry``."""

    fill: Callable[[], ReadOutcome]
    remember_failure: Callable[[Exception], None]


def _answering(read: Callable[[], object]) -> Callable[[], ReadOutcome]:
    """``read`` as a ``fill``: one that returns always answered."""

    def fill() -> ReadOutcome:
        read()
        return ReadOutcome.ANSWERED

    return fill


def _fill_api_key(env_key: str) -> ReadOutcome:
    return (
        ReadOutcome.ANSWERED if fill_api_key_cache(env_key) else ReadOutcome.UNANSWERED
    )


async def after_keyring_reads[T](
    action: Callable[[], T], *, timeout: float = SETTLE_TIMEOUT_SECONDS
) -> T:
    """``action()``, for a path that needs the key to act: reads it starts are
    awaited and it runs again until one run starts no read, up to one shared
    ``timeout`` beginning with the first read. The action must be a pure read:
    it may run more than twice. The final answer or exception then stands.
    """
    result, _wait = await traced_after_keyring_reads(action, timeout=timeout)
    return result


async def traced_after_keyring_reads[T](
    action: Callable[[], T], *, timeout: float = SETTLE_TIMEOUT_SECONDS
) -> tuple[T, KeyringWait]:
    """``after_keyring_reads``, and the keyring reads ``action`` made, for a
    caller that must tell a missing key from a keyring that gave no answer
    (``KeyringWait.problem``).
    """
    wait = KeyringWait()
    token = _keyring_wait.set(wait)
    loop = asyncio.get_running_loop()
    deadline: float | None = None

    def started_since(previous: dict[str, Future[None]]) -> list[Future[None]]:
        return [
            read
            for name, read in wait.started.items()
            if previous.get(name) is not read
        ]

    try:
        while True:
            previous = dict(wait.started)
            try:
                result = action()
            except Exception:
                if not started_since(previous):
                    raise
            else:
                if not started_since(previous):
                    return result, wait
            if deadline is None:
                deadline = loop.time() + timeout
            pending = [read for read in wait.started.values() if not read.done()]
            remaining = deadline - loop.time()
            if remaining <= 0:
                return action(), wait
            if pending:
                await asyncio.wait(
                    [asyncio.wrap_future(read) for read in pending], timeout=remaining
                )
            else:
                # A read that finished during the action still requires a fresh
                # answer; yield before running it again.
                await asyncio.sleep(0)
            if loop.time() >= deadline:
                return action(), wait
    finally:
        _keyring_wait.reset(token)


def _running_on(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


__all__ = [
    "SETTLE_TIMEOUT_SECONDS",
    "KeyringReads",
    "KeyringWait",
    "ReadOutcome",
    "after_keyring_reads",
    "traced_after_keyring_reads",
]
