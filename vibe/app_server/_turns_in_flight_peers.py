"""How the app-server process asked ``session/turnsInFlight/*`` reaches the
other multiplexed processes of the same Vibe home, each of which answers for
the turns it runs; and how a session's request about another session reaches
the process holding that one (``answer_held``).

A multiplexed process registers once, before it serves any channel: it listens
on a loopback port and writes, in ``$VIBE_HOME/active/app-servers``,
``<id>.lock``, an OS file lock held until it closes, and ``<id>.json``, its
pid, port and a token a peer must send. A shared app server (ADR 0023) adds
``role: "cli-shared"``, its ``build``, ``endpoint``, ``startedAt``, ``host``,
``machineId`` and ``bootId``. Only a process removes its own files;
a registration whose lock is free belongs to a process that died, and is
skipped. A peer sends one request line, ``{"token", "method": "read" |
"interrupt" | "pending_callbacks" | "pending_callback_answer" |
"states_changed", "owner", "account", "answer"?}``, and reads one reply line:
the process's own ``TurnsInFlightReadResponse``,
``TurnsInFlightInterruptResponse``, ``PendingCallbacksReadResponse`` (the
owner's open callbacks, ``session/pendingCallbacks/read``),
``PendingCallbackAnswerResponse`` (its answer to one of them,
``session/pendingCallback/answer``) or, once it told its own listening
connections that the state of one of the owner's sessions changed elsewhere
(``session/states/changed``), ``SessionStatesChangeHeard``.
A ``"held"`` request, ``{"token", "method": "held", "sessionId", "request",
"params"}``, is answered by the channel of that process holding the session, as
``{"held", "result"?, "error"?}``.

Only the user may read a token: the directory is owner-only on POSIX (mode
0700, which each process checks once, before it registers or asks a peer, and
asks none when it fails), and each registration is created readable by the
user only (mode 0600 on POSIX, an owner-only DACL on Windows), never wider
while it holds the token. The listener is a TCP port any local user may
connect to, so the token is all that keeps other users out. On Windows the
directory is not checked (:func:`prepare_registry_dir`).

Any process of the user can read the token, so on the shared app server this
route is a way around the access checks (ADR 0023): there, a process answers
its peers' reads only (``refuse_writes``). A held request is left to
``answer_held``: session ownership refuses a write to a session another
connection holds, not a change routed through its holder (``_shared_access``,
VIBE-6440).

Loopback TCP rather than a Unix socket: asyncio on Windows serves none, and a
socket path under the Vibe home can pass macOS's 104-byte limit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import secrets
import sys
from typing import IO, Any, Literal, Protocol
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._left_turns import Owner
from vibe.app_server._left_turns_claim import is_locked, take_lock
from vibe.app_server._run_dir import RUN_DIR_MODE, RunDirRejected, check_private_dir
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._shared_parent_dir import ACTIVE_DIR, make_user_owned_dir
from vibe.app_server.protocol import (
    PendingCallbackAnswerParams,
    PendingCallbackAnswerResponse,
    PendingCallbacksReadResponse,
    ProtocolError,
    ProtocolErrorCode,
    ProtocolModel,
    TurnsInFlightInterruptResponse,
    TurnsInFlightReadResponse,
    UnansweredProcess,
)
from vibe.utils.io import atomic_write_bytes

logger = logging.getLogger(__name__)

type Method = Literal[
    "read",
    "interrupt",
    "pending_callbacks",
    "pending_callback_answer",
    "states_changed",
]


# What this process runs of an owner's turns; ``account`` says whether the
# owner signed in, so its left turns count. ``answer`` comes with
# ``pending_callback_answer`` only.
type AnswerHere = Callable[
    [Owner, bool, Method, PendingCallbackAnswerParams | None, str | None, bool],
    Awaitable[ProtocolModel],
]


# What each request asks a peer, as a warning names it.
_ASKED: dict[Method, str] = {
    "read": "the read of its turns in flight",
    "interrupt": "the interrupt of its turns in flight",
    "pending_callbacks": "the read of its open callbacks",
    "pending_callback_answer": "the answer to an open callback",
    "states_changed": "that the owner's session states changed",
}


class AnswerHeld(Protocol):
    async def __call__(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: Owner | None = None,
    ) -> dict[str, Any] | None: ...


# Under the Vibe home.
APP_SERVERS = ACTIVE_DIR / "app-servers"
# Every process's token is in one: only the user may read it.
REGISTRATION_MODE = 0o600
# As documented for ``session/turnsInFlight/*``.
READ_TIMEOUT_S = 3.0
INTERRUPT_TIMEOUT_S = 8.0
_REQUEST_TIMEOUT_S = 5.0
# The holder may first settle an attach of the session, which takes long for a
# large one; under the send tool's own limit.
HELD_TIMEOUT_S = 150.0
HELD_METHODS: frozenset[str] = frozenset({
    "session/read",
    "session/history/list",
    "session/turn/enqueue",
    "session/archive",
    "session/rename",
    "session/pin",
    "session/markAsSeen",
    "session/markAsUnseen",
    "session/move",
    "session/relocate",
})


# The requests a process that refuses writes from its peers still answers:
# any other, a method added later too, is closed unanswered, and its asker
# counts it as not answering.
PEER_READS: frozenset[Method] = frozenset({
    "read",
    "states_changed",
    "pending_callbacks",
})


class ProcessUnreachable(Exception):
    """No process ``process_id`` took the request: it was not sent."""

    def __init__(self, process_id: int) -> None:
        self.process_id = process_id
        super().__init__(f"Process {process_id} could not be reached")


class ProcessAnswerLost(Exception):
    """The process took the request but its answer never came: it may have
    acted on it.
    """

    def __init__(self, process_id: int) -> None:
        self.process_id = process_id
        super().__init__(f"Process {process_id} did not answer")


_LINE_LIMIT = 16 * 1024 * 1024


class SessionStatesChangeHeard(ProtocolModel):
    pass


@dataclass(frozen=True, slots=True)
class SharedRegistration:
    """What a shared app server adds to its registration (ADR 0023), so that
    ``vibe status`` and ``vibe stop`` find the servers of every build, and
    skip those of another machine or boot when a network file system shares
    the Vibe home.
    """

    build: str
    endpoint: str
    # Unix time, in milliseconds.
    started_at: int
    # For display only: the machine id tells hosts apart.
    host: str
    machine_id: str
    boot_id: str


SHARED_ROLE = "cli-shared"


class _Registration(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    process_id: int
    port: int
    token: str
    # A shared app server's (``SharedRegistration``), named as the protocol
    # reference names them; absent for the other processes. Any string: a
    # later build may add roles.
    role: str | None = None
    build: str | None = None
    endpoint: str | None = None
    started_at: int | None = Field(default=None, alias="startedAt")
    host: str | None = None
    machine_id: str | None = Field(default=None, alias="machineId")
    boot_id: str | None = Field(default=None, alias="bootId")

    @classmethod
    def of(
        cls,
        *,
        process_id: int,
        port: int,
        token: str,
        shared: SharedRegistration | None,
    ) -> _Registration:
        if shared is None:
            return cls(process_id=process_id, port=port, token=token)
        return cls(
            process_id=process_id,
            port=port,
            token=token,
            role=SHARED_ROLE,
            build=shared.build,
            endpoint=shared.endpoint,
            startedAt=shared.started_at,
            host=shared.host,
            machineId=shared.machine_id,
            bootId=shared.boot_id,
        )


class _Request(BaseModel):
    token: str
    method: Method
    owner: Owner
    # What the owner's turns count; a notice of changed states carries none.
    account: bool = False
    answer: PendingCallbackAnswerParams | None = None
    session_id: str | None = None
    settled_changed: bool = False


class _HeldRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    token: str
    method: Literal["held"] = "held"
    session_id: str
    request: str
    params: dict[str, Any]
    owner: Owner | None = None


class _HeldReply(BaseModel):
    held: bool
    result: dict[str, Any] | None = None
    error: ProtocolError | None = None


@dataclass(frozen=True, slots=True)
class _Peer:
    process_id: int
    port: int
    token: str


class TurnsInFlightPeers:
    def __init__(
        self,
        answer_here: AnswerHere,
        directory: Path,
        answer_held: AnswerHeld | None = None,
        *,
        process_id: int | None = None,
    ) -> None:
        self._answer_here = answer_here
        self._answer_held = answer_held
        self._process_id = os.getpid() if process_id is None else process_id
        self._directory = directory
        self._id = uuid.uuid4().hex
        self._token = secrets.token_hex(32)
        self._server: asyncio.Server | None = None
        self._lock_file: IO[bytes] | None = None
        self._listening = False
        self._answering: set[asyncio.Task[object]] = set()
        self._telling: set[asyncio.Task[object]] = set()
        self._shared: SharedRegistration | None = None
        self._refusing_writes = False
        # Checked once, before the first peer is asked or this one registers.
        self._registry: RegistryState = "unchecked"

    def register_as_shared(self, shared: SharedRegistration) -> None:
        """Register as a shared app server, with ``shared``. Call it before
        :meth:`start`, which writes the registration.
        """
        if self._server is not None:
            raise RuntimeError("Already registered")
        self._shared = shared

    def refuse_writes(self) -> None:
        """Answer only the peers' reads (``PEER_READS``) from now on: any other
        request, such as an interrupt or a callback answer, is closed
        unanswered. A peer reads no open callbacks: they are their holder's.
        Held requests are left to ``answer_held``: session ownership
        (``_session_ownership``) refuses a write to a session another
        connection holds, not a change routed through its holder.
        """
        self._refusing_writes = True

    def set_listening_states(self, listening: bool) -> None:
        """Advertise whether this process currently has any session-state listener."""
        self._listening = listening
        if self._server is not None and self._lock_file is not None:
            _set_states_marker(self._directory, self._id, listening)

    async def start(self) -> None:
        """Answer the other processes from now on, until ``close``."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", 0, limit=_LINE_LIMIT
        )
        port: int = self._server.sockets[0].getsockname()[1]
        initial_listening = self._listening
        try:
            lock = await asyncio.to_thread(
                _register,
                self._directory,
                self._id,
                port,
                self._token,
                self._process_id,
                listening=initial_listening,
                shared=self._shared,
            )
        except RunDirRejected:
            # Whoever made the registry could read the token or put
            # registrations there: no peer can reach this process, and it
            # asks none.
            self._registry = "refused"
            server, self._server = self._server, None
            if server is not None:
                server.close()
            raise
        self._registry = "trusted"
        if self._server is None:
            await asyncio.to_thread(_unregister, self._directory, self._id, lock)
            return
        self._lock_file = lock
        if self._listening != initial_listening:
            _set_states_marker(self._directory, self._id, self._listening)

    async def read(
        self, owner: Owner, account: bool
    ) -> tuple[list[TurnsInFlightReadResponse], list[UnansweredProcess]]:
        return await self._ask(
            owner, "read", TurnsInFlightReadResponse, READ_TIMEOUT_S, account=account
        )

    async def read_pending_callbacks(
        self, owner: Owner, account: bool
    ) -> tuple[list[PendingCallbacksReadResponse], list[UnansweredProcess]]:
        return await self._ask(
            owner,
            "pending_callbacks",
            PendingCallbacksReadResponse,
            READ_TIMEOUT_S,
            account=account,
        )

    async def answer_pending_callback(
        self, owner: Owner, account: bool, answer: PendingCallbackAnswerParams
    ) -> tuple[list[PendingCallbackAnswerResponse], list[UnansweredProcess]]:
        """Each peer's answer: the one that holds the session answers it."""
        return await self._ask(
            owner,
            "pending_callback_answer",
            PendingCallbackAnswerResponse,
            INTERRUPT_TIMEOUT_S,
            account=account,
            params=answer,
        )

    def tell_states_changed(
        self, owner: Owner, session_id: str, settled_changed: bool = False
    ) -> None:
        """Tell the listening peers, once this process answers them, that the
        state of one of ``owner``'s sessions here changed; nothing waits for them.
        """
        if self._server is None:
            return
        task: asyncio.Task[object] = asyncio.create_task(
            self._ask(
                owner,
                "states_changed",
                SessionStatesChangeHeard,
                READ_TIMEOUT_S,
                session_id=session_id,
                states_only=True,
                settled_changed=settled_changed,
            )
        )
        self._telling.add(task)
        task.add_done_callback(self._telling.discard)

    async def interrupt(
        self, owner: Owner, account: bool
    ) -> tuple[list[TurnsInFlightInterruptResponse], list[UnansweredProcess]]:
        return await self._ask(
            owner,
            "interrupt",
            TurnsInFlightInterruptResponse,
            INTERRUPT_TIMEOUT_S,
            account=account,
        )

    async def answer_held(
        self,
        process_id: int,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: Owner | None = None,
    ) -> dict[str, Any] | None:
        """``method`` answered by the process ``process_id`` that holds the
        session; None when it does not hold it. Raises ``ProcessUnreachable``
        when the request could not be sent, ``ProcessAnswerLost`` when its
        answer never came, and ``RequestFailure`` when the holder refused it.
        """
        if method not in HELD_METHODS:
            raise ValueError(f"Not a request about a held session: {method}")
        peers = await asyncio.to_thread(self._peers)
        peer = next((p for p in peers if p.process_id == process_id), None)
        if peer is None:
            raise ProcessUnreachable(process_id)
        request = _HeldRequest(
            token=peer.token,
            session_id=session_id,
            request=method,
            params=params,
            owner=owner,
        )
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", peer.port, limit=_LINE_LIMIT),
                _REQUEST_TIMEOUT_S,
            )
        except (TimeoutError, OSError) as exc:
            raise ProcessUnreachable(process_id) from exc
        try:
            async with asyncio.timeout(HELD_TIMEOUT_S):
                writer.write(request.model_dump_json(by_alias=True).encode() + b"\n")
                await writer.drain()
                line = await reader.readline()
            reply = _HeldReply.model_validate_json(line)
        except (TimeoutError, OSError, ValueError) as exc:
            logger.warning(
                "Process %s did not answer about session %s: %s",
                process_id,
                session_id,
                type(exc).__name__,
            )
            raise ProcessAnswerLost(process_id) from exc
        finally:
            writer.close()
        if reply.error is not None:
            raise RequestFailure(
                reply.error.code, reply.error.message, reply.error.data
            )
        return reply.result if reply.held else None

    async def _ask[T: ProtocolModel](
        self,
        owner: Owner,
        method: Method,
        answer: type[T],
        timeout: float,
        *,
        account: bool = False,
        params: PendingCallbackAnswerParams | None = None,
        session_id: str | None = None,
        states_only: bool = False,
        settled_changed: bool = False,
    ) -> tuple[list[T], list[UnansweredProcess]]:
        peers = await asyncio.to_thread(self._peers, states_only=states_only)
        if not peers:
            return [], []
        asked = await asyncio.gather(
            *(
                _ask_one(
                    peer,
                    owner,
                    account,
                    method,
                    answer,
                    timeout,
                    params,
                    session_id,
                    settled_changed,
                )
                for peer in peers
            )
        )
        answers = [
            result for result in asked if not isinstance(result, UnansweredProcess)
        ]
        unanswered = [
            result for result in asked if isinstance(result, UnansweredProcess)
        ]
        return answers, unanswered

    def _peers(self, *, states_only: bool = False) -> list[_Peer]:
        """The live peers of the registry, once it passed its check; none
        while it does not exist or after it failed it, so a registration
        someone else put there is never asked.
        """
        if self._registry == "unchecked":
            self._registry = check_registry(self._directory)
        if self._registry != "trusted":
            return []
        return _live_peers(self._directory, self._id, states_only=states_only)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._answering.add(task)
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_S):
                request = _request(await reader.readline(), self._token)
            if request is None:
                return
            reply = await self._reply(request)
            if reply is None:
                return
            writer.write(reply.model_dump_json(by_alias=True).encode() + b"\n")
            await writer.drain()
        except Exception:
            logger.warning("Could not answer a peer's request", exc_info=True)
        finally:
            self._answering.discard(task)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _reply(self, request: _Request | _HeldRequest) -> BaseModel | None:
        """The answer to a peer's request; None to close it unanswered."""
        if isinstance(request, _HeldRequest):
            return await self._held_reply(request)
        if self._refusing_writes:
            if request.method not in PEER_READS:
                logger.warning(
                    "Refused a peer's %s: this process answers its peers' reads only",
                    request.method,
                )
                return None
            if request.method == "pending_callbacks":
                # Only a session's holder sees its open callbacks, and a peer
                # holds none of this process's sessions.
                return PendingCallbacksReadResponse()
        return await self._answer_here(
            request.owner,
            request.account,
            request.method,
            request.answer,
            request.session_id,
            request.settled_changed,
        )

    async def _held_reply(self, request: _HeldRequest) -> _HeldReply:
        if self._answer_held is None or request.request not in HELD_METHODS:
            return _HeldReply(held=False)
        try:
            result = await self._answer_held(
                request.session_id, request.request, request.params, owner=request.owner
            )
        except (RequestFailure, SessionBackendError) as exc:
            return _HeldReply(
                held=True,
                error=ProtocolError(code=exc.code, message=str(exc), data=exc.data),
            )
        except Exception as exc:
            logger.warning("Could not answer about a held session", exc_info=True)
            return _HeldReply(
                held=True,
                error=ProtocolError(
                    code=ProtocolErrorCode.INTERNAL_ERROR, message=str(exc)
                ),
            )
        return _HeldReply(held=result is not None, result=result)

    async def close(self) -> None:
        """Takes no more requests and answers those it took before the
        services they read close; then removes its registration. A held
        request gets the same few seconds, not the time its asker waits:
        Desktop kills the process 4 s after asking it to stop, and an asker
        cut off reports the request as possibly applied.
        """
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for telling in tuple(self._telling):
            telling.cancel()
        if self._answering:
            _, late = await asyncio.wait(self._answering, timeout=INTERRUPT_TIMEOUT_S)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)
        lock, self._lock_file = self._lock_file, None
        if lock is not None:
            await asyncio.to_thread(_unregister, self._directory, self._id, lock)


def _request(line: bytes, token: str) -> _Request | _HeldRequest | None:
    request: _Request | _HeldRequest
    try:
        request = _Request.model_validate_json(line)
    except ValidationError:
        try:
            request = _HeldRequest.model_validate_json(line)
        except ValidationError:
            return None
    return request if secrets.compare_digest(request.token, token) else None


async def _ask_one[T: ProtocolModel](
    peer: _Peer,
    owner: Owner,
    account: bool,
    method: Method,
    answer: type[T],
    timeout: float,
    params: PendingCallbackAnswerParams | None = None,
    session_id: str | None = None,
    settled_changed: bool = False,
) -> T | UnansweredProcess:
    request = _Request(
        token=peer.token,
        method=method,
        owner=owner,
        account=account,
        answer=params,
        session_id=session_id,
        settled_changed=settled_changed,
    )
    reason: Literal["timed_out", "unreachable", "failed"]
    try:
        async with asyncio.timeout(timeout):
            try:
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", peer.port, limit=_LINE_LIMIT
                )
            except OSError:
                reason = "unreachable"
            else:
                try:
                    writer.write(request.model_dump_json().encode() + b"\n")
                    await writer.drain()
                    line = await reader.readline()
                finally:
                    writer.close()
                return answer.model_validate_json(line)
    except TimeoutError:
        reason = "timed_out"
    except (OSError, ValueError):
        # ValueError also covers an answer past the line limit and a
        # ValidationError.
        reason = "failed"
    logger.warning(
        "Process %s did not answer %s: %s", peer.process_id, _ASKED[method], reason
    )
    return UnansweredProcess(process_id=peer.process_id, reason=reason)


def _register(
    directory: Path,
    name: str,
    port: int,
    token: str,
    process_id: int,
    *,
    listening: bool = False,
    shared: SharedRegistration | None = None,
) -> IO[bytes]:
    # `active`, as every Vibe process makes it: a shared server on Windows
    # refuses one an elevated process gave to Administrators. Failing that,
    # the lock below makes it plainly: this process stays registered, and a
    # shared server still checks the owner.
    try:
        make_user_owned_dir(directory.parent)
    except OSError as e:
        logger.warning("Could not make %s the user's: %s", directory.parent, e)
    prepare_registry_dir(directory)
    # The lock comes first: a registration a peer can read is always held.
    lock = take_lock(directory / f"{name}.lock")
    if lock is None:
        raise RuntimeError(f"Another process holds {name}.lock")
    registration = _Registration.of(
        process_id=process_id, port=port, token=token, shared=shared
    )
    write_registration(
        directory / f"{name}.json",
        registration.model_dump_json(by_alias=True, exclude_none=True).encode(),
    )
    if listening:
        _set_states_marker(directory, name, True)
    return lock


REGISTRY_FIX = "Remove it; Vibe makes a new one when it restarts"
"""How a refused registry is fixed: the app server makes it again
(``registry::REGISTRY_FIX`` in the Rust CLI says the same)."""


def prepare_registry_dir(
    directory: Path, *, euid: int | None = None, windows: bool = sys.platform == "win32"
) -> None:
    """Make ``directory`` owner-only on POSIX: created with mode 0700 when
    missing; one of the user's ``euid`` (this process's by default) with
    another mode, as a build before this one may have left it, is set to
    0700. A symbolic link, a file, a directory of another user, or one others
    may write in is refused with :class:`RunDirRejected`, whose message ends
    with :data:`REGISTRY_FIX`: whoever made it, or wrote in it, could read
    the tokens or put registrations there that send peers' requests to their
    own port. ``vibe stop`` checks the same (``registry::check_registry_dir``)
    before it signals a registered pid.

    On Windows the directory is not checked: each registration gets an
    owner-only DACL (:func:`write_registration`), which keeps the tokens
    private, but in a Vibe home where other users may create files one could
    still put a registration there that peers then ask. ``vibe stop --force``
    skips a registration whose file another user owns, or without
    ``startedAt``.
    """
    if windows:
        return
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        os.mkdir(directory, RUN_DIR_MODE)
    except FileExistsError:
        pass
    except OSError as e:
        raise RunDirRejected(f"{directory} cannot be created: {e.strerror or e}") from e
    owner = os.geteuid() if euid is None else euid
    try:
        had = check_private_dir(directory, euid=owner, fix_mode=True)
    except RunDirRejected as e:
        raise RunDirRejected(f"{e}. {REGISTRY_FIX}") from e
    if had is not None and had & 0o077:
        logger.warning(
            "Made the app-server registry %s owner-only: its mode was %o",
            directory,
            had,
        )


type RegistryState = Literal["unchecked", "trusted", "refused"]


def check_registry(directory: Path) -> RegistryState:
    """Whether this process may ask the peers ``directory`` lists:
    ``unchecked`` while it does not exist (it lists none), ``refused`` when
    it fails :func:`prepare_registry_dir`, which sets one of the user's to
    mode 0700.
    """
    if not os.path.lexists(directory):
        return "unchecked"
    try:
        prepare_registry_dir(directory)
    except RunDirRejected as e:
        logger.warning("Asks no other app-server process: %s", e)
        return "refused"
    return "trusted"


type PrivateFileCreator = Callable[[Path], None]


def _windows_create_private_file(path: Path) -> None:
    from vibe.app_server._win_security import (
        create_file,
        current_user_sid,
        owner_only_file_sddl,
    )

    create_file(os.fspath(path), owner_only_file_sddl(current_user_sid()))


def write_registration(
    path: Path,
    data: bytes,
    *,
    windows: bool = sys.platform == "win32",
    create_private: PrivateFileCreator = _windows_create_private_file,
) -> None:
    """Replace ``path`` with ``data`` whole, in a file only the user may read
    from the moment it exists: mode 0600 on POSIX; on Windows, an empty file
    ``create_private`` makes with an owner-only DACL, written once it has it.
    A rename keeps that DACL: a protected one inherits nothing.
    """
    atomic_write_bytes(
        path, data, mode=REGISTRATION_MODE, create=create_private if windows else None
    )


def _set_states_marker(directory: Path, name: str, listening: bool) -> None:
    marker = directory / f"{name}.states"
    if listening:
        with contextlib.suppress(OSError):
            directory.mkdir(mode=RUN_DIR_MODE, parents=True, exist_ok=True)
            marker.write_bytes(b"")
    else:
        with contextlib.suppress(OSError):
            marker.unlink()


def _unregister(directory: Path, name: str, lock: IO[bytes]) -> None:
    with contextlib.suppress(OSError):
        (directory / f"{name}.states").unlink()
    with contextlib.suppress(OSError):
        (directory / f"{name}.json").unlink()
    lock.close()
    with contextlib.suppress(OSError):
        (directory / f"{name}.lock").unlink()


def _live_peers(directory: Path, own: str, *, states_only: bool = False) -> list[_Peer]:
    suffix = ".states" if states_only else ".json"
    try:
        entries = sorted(directory.glob(f"*{suffix}"))
    except OSError:
        return []
    peers: list[_Peer] = []
    for entry in entries:
        name = entry.name.removesuffix(suffix)
        if name == own or not is_locked(directory / f"{name}.lock"):
            continue
        path = directory / f"{name}.json"
        peer = _peer(path)
        if peer is None:
            logger.warning("Unreadable app-server registration %s", path)
            continue
        peers.append(peer)
    return peers


def _peer(path: Path) -> _Peer | None:
    try:
        registration = _Registration.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None
    return _Peer(
        process_id=registration.process_id,
        port=registration.port,
        token=registration.token,
    )


__all__ = [
    "APP_SERVERS",
    "HELD_METHODS",
    "PEER_READS",
    "REGISTRATION_MODE",
    "SHARED_ROLE",
    "AnswerHeld",
    "AnswerHere",
    "Method",
    "PrivateFileCreator",
    "ProcessAnswerLost",
    "ProcessUnreachable",
    "RegistryState",
    "SessionStatesChangeHeard",
    "SharedRegistration",
    "TurnsInFlightPeers",
    "check_registry",
    "prepare_registry_dir",
    "write_registration",
]
