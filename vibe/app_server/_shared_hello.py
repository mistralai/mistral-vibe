"""Hello v1: the one line each way that opens every connection to the shared
app server, before any JSON-RPC (ADR 0023, "Hello v1" in the protocol
reference).

It is the only part of the shared server that every build must understand:
a client of any build may ask for ``status`` or ``stop``, and only a client of
this build may ``connect``. Fields are only ever added and unknown ones are
ignored, so a new field is always optional, and its absence is handled.

```
→ {"vibeHello":1,"build":"3.1.6+r.3fa9c1d2e4b5","intent":"connect","clientPid":4242}
← {"vibeHello":1,"ok":true,"build":"3.1.6+r.3fa9c1d2e4b5","pid":5151}
```

After ``connect`` is accepted, JSON-RPC follows on the same connection. Every
other answer is the connection's last line: the server then closes it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
import json
import os
import socket
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast, get_args

from pydantic import ConfigDict, Field, StrictBool, StrictInt, ValidationError

from vibe.app_server._model import ProtocolModel, validate_wire
from vibe.app_server._time import now_ms
from vibe.app_server.protocol import PeerSessionStatus
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.app_server._peer_process import ConnectedPeer

HELLO_VERSION: Final = 1
# A connection that sends no hello line within this is closed unanswered.
HELLO_TIMEOUT_S: Final = 5.0
# How long an answered connection that is not served may take to hang up.
_HANG_UP_S: Final = 1.0
# The steps of a hello before its ``connect`` is answered, each bounded by the
# hello timeout: the access check before the hello, a check thread's wait
# included; the hello read; the check of its intent.
_TIMED_HELLO_STEPS: Final = 3
# How long a timed step (a check, the hello read) may still take to hand over
# its answer once the server notices its timeout: the event loop, held up by a
# blocking call such as a fork, may run the timeout before the step's wakeup.
_LATE_ANSWER_S: Final = 0.1

type HelloIntent = Literal["connect", "status", "stop"]
# ``bad_hello``: a first line that is not a hello v1 of a known intent.
# ``overloaded``: more peers wait for their access checks than the server
# checks in time; says nothing about who the peer is.
# ``check_failed``: an access check raised, a bug in the server; says
# nothing about who the peer is either.
# ``check_timed_out``: an access check itself did not end within the hello
# timeout, as when an OS read hangs; says nothing about who the peer is either.
type HelloError = Literal[
    "build_mismatch",
    "not_allowed",
    "busy",
    "bad_hello",
    "overloaded",
    "check_failed",
    "check_timed_out",
]
# A peer of another user gets no answer at all: the listener closes the
# connection before any hello.
type NotAllowedReason = Literal["started_by_a_session", "not_vibe_cli"]

_INTENTS: Final[frozenset[str]] = frozenset(get_args(HelloIntent.__value__))
# A session in a turn: ``stop`` without ``force`` leaves the server running.
BUSY_STATES: Final[frozenset[PeerSessionStatus]] = frozenset({
    "working",
    "waiting_for_user",
})


class HelloRequest(ProtocolModel):
    # A newer client's fields are ignored.
    model_config = ConfigDict(extra="ignore")

    vibe_hello: StrictInt = Field(ge=1)
    build: str
    intent: HelloIntent
    # For logs only: the peer's pid comes from the socket.
    client_pid: StrictInt | None = None
    # ``stop`` only: stop even while a session is in a turn.
    force: StrictBool = False


class SharedSession(ProtocolModel):
    """A session open in the shared server, as ``status`` lists it."""

    id: str
    title: str | None
    cwd: str | None
    # Values are only ever added: a client shows one it does not know as is.
    state: PeerSessionStatus
    # A client connection holds it; false when it runs with none, such as
    # parked.
    held: bool


@dataclass(frozen=True, slots=True)
class HelloPeer:
    """The process at the other end, as the kernel told it when it connected."""

    # For logs: a pid may be reused once its process exits.
    pid: int | None
    # The accepted connection, for checks that ask the kernel about the peer
    # (its credentials, an audit token); None on a transport without a socket.
    sock: socket.socket | None = None
    # On a named pipe: the process that connected, held since the server
    # accepted it; None on a socket.
    connected: Callable[[], AbstractContextManager[ConnectedPeer | None]] | None = None


class PeerChecks(Protocol):
    """The access checks that depend on the peer process. The same-user check
    comes first, in the listener: another user gets no answer at all.

    Each check may read the OS (process tree, executable): it is awaited, so
    a slow one runs off the event loop and never holds up the sessions the
    server runs. A check that does not end within the hello timeout refuses
    the peer as ``check_timed_out``; an answer the server gets within
    ``_LATE_ANSWER_S`` of noticing that timeout is kept. One that raises
    :class:`ChecksOverloaded`, because too many peers wait to be checked,
    refuses it as ``overloaded``; one that raises anything else refuses it as
    ``check_failed``. A check that cannot tell, such as when it cannot read
    the process tree, returns its own reason rather than raise.

    A check logs each reason it returns, with its cause, as what it found:
    one that ends after the server gave up on it decides nothing. The server
    itself logs only ``overloaded``, ``check_failed`` and ``check_timed_out``.
    """

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        """Refuse the peer before its hello is read: ``started_by_a_session``
        for a descendant of the server, as a command a session runs is.
        """
        ...

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        """Refuse the peer once its intent is known: ``not_vibe_cli`` when it
        is not this build's ``vibe-rs`` for ``connect``, or not any
        ``vibe-rs`` for ``status`` and ``stop``.
        """
        ...


class NoPeerChecks:
    """Every peer of the server's own user passes, until the peer-process
    checks exist (VIBE-6428).
    """

    async def before_hello(self, peer: HelloPeer) -> NotAllowedReason | None:
        return None

    async def for_intent(
        self, peer: HelloPeer, intent: HelloIntent
    ) -> NotAllowedReason | None:
        return None


# Stateless: every server may share it.
NO_PEER_CHECKS: Final = NoPeerChecks()


class ChecksOverloaded(Exception):
    """A check could not start in time: more peers wait to be checked than
    the server checks at once. The peer is refused as ``overloaded``, not with
    a reason about who it is.
    """


class BadHello(Exception):
    """A first line that is not a hello v1 of a known intent."""


def parse_hello(line: bytes) -> HelloRequest:
    """The client's first line. Raises :class:`BadHello` with the reason."""
    try:
        raw: object = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise BadHello("The first line is not JSON") from e
    if not isinstance(raw, dict):
        raise BadHello("The first line is not a hello")
    hello = cast("dict[str, object]", raw)
    if "vibeHello" not in hello:
        raise BadHello("The first line is not a hello")
    intent = hello.get("intent")
    if isinstance(intent, str) and intent not in _INTENTS:
        raise BadHello(f"Unknown intent {intent!r}")
    try:
        return validate_wire(HelloRequest, hello)
    except ValidationError as e:
        fields = sorted({".".join(map(str, error["loc"])) for error in e.errors()})
        raise BadHello(f"Invalid hello fields: {', '.join(fields)}") from e


def _answer(**fields: Any) -> dict[str, Any]:
    return {"vibeHello": HELLO_VERSION, **fields}


def _refusal(error: HelloError, **fields: Any) -> dict[str, Any]:
    return _answer(ok=False, error=error, **fields)


# Why a check refused its peer: a reason about who it is, or a hello error
# that says nothing about it.
type _Refused = (
    NotAllowedReason | Literal["overloaded", "check_failed", "check_timed_out"]
)


def _refused_peer(refused: _Refused) -> dict[str, Any]:
    match refused:
        case "overloaded" | "check_failed" | "check_timed_out":
            return _refusal(refused)
        case _:
            return _refusal("not_allowed", reason=refused)


class HelloGreeter:
    """Answers the hello of each connection the listener accepted from the
    server's user.
    """

    def __init__(
        self,
        *,
        build: str,
        sessions: Callable[[], Awaitable[list[SharedSession]]],
        clients: Callable[[], int],
        stop: Callable[[], None],
        accepting: Callable[[], bool] = lambda: True,
        draining: Callable[[], str | None] = lambda: None,
        checks: PeerChecks = NO_PEER_CHECKS,
        timeout_s: float = HELLO_TIMEOUT_S,
    ) -> None:
        """``sessions``: those open in the server; ``clients``: its open
        ``connect`` connections; ``stop``: stop taking connections at once
        and drain the server, as SIGTERM does; ``accepting``: whether the
        server still takes connections; ``draining``: why it drains until
        idle while it still answers ``status``, as after an update, else None.
        """
        self._build = build
        self._sessions = sessions
        self._clients = clients
        self._stop = stop
        self._accepting = accepting
        self._draining = draining
        self._checks = checks
        self._timeout_s = timeout_s
        self._pid = os.getpid()
        self._started_at_ms = now_ms()

    @property
    def longest_s(self) -> float:
        """The longest a hello may take until its ``connect`` is answered:
        each timed step, with its late answer.
        """
        return _TIMED_HELLO_STEPS * (self._timeout_s + _LATE_ANSWER_S)

    async def greet(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer: HelloPeer,
    ) -> HelloRequest | None:
        """The accepted ``connect``, whose JSON-RPC follows on the same
        streams; None once the connection is answered and closed.
        """
        # A refusal is logged where its cause is known: by the check that
        # refused, or by ``_check`` when the check could not answer.
        refused = await self._check(peer, lambda: self._checks.before_hello(peer))
        if refused is not None:
            await _answer_last(reader, writer, _refused_peer(refused))
            return None
        request = await self._read_hello(reader, writer, peer)
        if request is None:
            return None
        intent = request.intent
        logger.info(
            "Shared hello %s from pid %s (client pid %s, build %s)",
            intent,
            peer.pid,
            request.client_pid,
            request.build,
        )
        if intent == "connect" and not self._accepting():
            # Closed unanswered, before the build and intent checks, so that
            # it takes no second check thread: a CLI of a draining server's
            # build retries until its deadline. ``_connect`` checks again
            # for a stop that lands during the intent check.
            await _close(writer)
            return None
        refused = await self._check(peer, lambda: self._checks.for_intent(peer, intent))
        if refused is not None:
            await _answer_last(reader, writer, _refused_peer(refused))
            return None
        match intent:
            case "connect":
                return await self._connect(reader, writer, request)
            case "status":
                await _answer_last(reader, writer, await self._status())
            case "stop":
                await self._stop_server(reader, writer, request, peer)
        return None

    async def _check(
        self, peer: HelloPeer, check: Callable[[], Awaitable[NotAllowedReason | None]]
    ) -> _Refused | None:
        """``check``'s answer; ``overloaded`` when it could not start in time;
        ``check_failed`` when it raises otherwise; ``check_timed_out`` when it
        does not end within the hello timeout (``_until_timeout``).
        """
        ended = await _until_timeout(check(), self._timeout_s)
        if ended is None:
            logger.warning(
                "Shared app server did not check pid %s within %gs: refused as "
                "check_timed_out, whatever the check finds later",
                peer.pid,
                self._timeout_s,
            )
            return "check_timed_out"
        if ended.late:
            logger.warning(
                "Shared app server got the check of pid %s after its %gs timeout "
                "ran, and keeps its outcome",
                peer.pid,
                self._timeout_s,
            )
        try:
            return ended.task.result()
        except ChecksOverloaded as e:
            logger.warning(
                "Shared app server could not check pid %s in time: %s", peer.pid, e
            )
            return "overloaded"
        except Exception:
            logger.exception(
                "Shared app server failed to check pid %s, a bug: refused as "
                "check_failed",
                peer.pid,
            )
            return "check_failed"

    async def _read_hello(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer: HelloPeer,
    ) -> HelloRequest | None:
        ended = await _until_timeout(reader.readline(), self._timeout_s)
        if ended is None:
            logger.warning("Shared app server got no hello from pid %s", peer.pid)
            await _close(writer)
            return None
        try:
            line = ended.task.result()
        except OSError:
            await _close(writer)
            return None
        except ValueError:
            # Longer than the reader's limit: no hello is.
            return await self._bad_hello(
                reader, writer, peer, BadHello("The first line is too long")
            )
        if not line:
            await _close(writer)
            return None
        try:
            return parse_hello(line)
        except BadHello as e:
            return await self._bad_hello(reader, writer, peer, e)

    async def _bad_hello(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer: HelloPeer,
        error: BadHello,
    ) -> None:
        logger.warning(
            "Shared app server got a bad hello from pid %s: %s", peer.pid, error
        )
        await _answer_last(reader, writer, _refusal("bad_hello", message=str(error)))

    async def _connect(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request: HelloRequest,
    ) -> HelloRequest | None:
        if request.build != self._build:
            await _answer_last(
                reader, writer, _refusal("build_mismatch", build=self._build)
            )
            return None
        if not self._accepting():
            # Stopping: the client sees the end of the stream and starts a
            # new server.
            await _close(writer)
            return None
        try:
            await _send(writer, _answer(ok=True, build=self._build, pid=self._pid))
        except OSError:
            await _close(writer)
            return None
        return request

    async def _status(self) -> dict[str, Any]:
        sessions = await self._sessions()
        draining = self._draining()
        return _answer(
            ok=True,
            build=self._build,
            pid=self._pid,
            startedAt=self._started_at_ms,
            clients=self._clients(),
            sessions=[session.model_dump(mode="json") for session in sessions],
            **({} if draining is None else {"draining": draining}),
        )

    async def _stop_server(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request: HelloRequest,
        peer: HelloPeer,
    ) -> None:
        busy = [
            session.model_dump(mode="json")
            for session in await self._sessions()
            if session.state in BUSY_STATES
        ]
        if busy and not request.force:
            await _answer_last(reader, writer, _refusal("busy", sessions=busy))
            return
        logger.info(
            "Shared app server stopping on a hello stop from pid %s (force %s)",
            peer.pid,
            request.force,
        )
        # The sessions it stops, so the client can say how to resume them.
        # The server stops taking connections as soon as the answer is out,
        # not once the client hangs up.
        await _send_last(writer, _answer(ok=True, stopping=True, sessions=busy))
        self._stop()
        await hang_up(reader, writer)


@dataclass(frozen=True, slots=True)
class _Ended[T]:
    """A timed step that ended: its task, done, holds its result or error."""

    task: asyncio.Future[T]
    # It ended only once the server had noticed its timeout.
    late: bool


async def _until_timeout[T](work: Awaitable[T], timeout_s: float) -> _Ended[T] | None:
    """``work`` once it ends, within ``timeout_s`` or within ``_LATE_ANSWER_S``
    of the server noticing that timeout; None, with ``work`` cancelled, when
    it has not ended by then.

    The grace keeps an answer a blocking call (a fork, say) held up: once the
    event loop is free, it may run the timeout before the step's own wakeup,
    though the answer was in.
    """
    task = asyncio.ensure_future(work)
    try:
        try:
            async with asyncio.timeout(timeout_s):
                # Waits without taking ``work``'s result or error.
                await asyncio.wait({task})
            return _Ended(task, late=False)
        except TimeoutError:
            pass
        done, _ = await asyncio.wait({task}, timeout=_LATE_ANSWER_S)
        return _Ended(task, late=True) if done else None
    finally:
        # A step given up on stops; a check's read keeps its thread until it
        # ends (``CheckThreads``).
        if not task.done():
            task.cancel()


async def _send(writer: asyncio.StreamWriter, answer: dict[str, Any]) -> None:
    writer.write(json.dumps(answer, separators=(",", ":")).encode() + b"\n")
    await writer.drain()


async def _send_last(writer: asyncio.StreamWriter, answer: dict[str, Any]) -> None:
    """Send ``answer`` as the connection's last line, if the client is still
    there to read it.
    """
    try:
        await _send(writer, answer)
    except OSError:
        pass


async def _answer_last(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, answer: dict[str, Any]
) -> None:
    """Send ``answer`` as the connection's last line, and close the
    connection once the client hangs up: closing with unread input would
    reset the connection before the client reads the answer.
    """
    await _send_last(writer, answer)
    await hang_up(reader, writer)


async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """End the stream and close the connection once the client hangs up, or
    after ``_HANG_UP_S``: closing with unread input would reset the
    connection, and the client could lose the lines it has not read yet.
    """
    try:
        if writer.can_write_eof():
            writer.write_eof()
        async with asyncio.timeout(_HANG_UP_S):
            while await reader.read(65536):
                pass
    except OSError:  # A ``TimeoutError`` too.
        pass
    await _close(writer)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


__all__ = [
    "BUSY_STATES",
    "HELLO_TIMEOUT_S",
    "HELLO_VERSION",
    "NO_PEER_CHECKS",
    "BadHello",
    "ChecksOverloaded",
    "HelloError",
    "HelloGreeter",
    "HelloIntent",
    "HelloPeer",
    "HelloRequest",
    "NoPeerChecks",
    "NotAllowedReason",
    "PeerChecks",
    "SharedSession",
    "hang_up",
    "parse_hello",
]
