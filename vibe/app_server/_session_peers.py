"""The ``list_sessions``, ``read_session``, ``send_to_session``,
``archive_sessions``, ``restore_sessions``, ``rename_session``,
``mark_sessions_seen`` and ``pin_sessions`` tools:
a session reaches the other sessions of its project. The app server answers
them itself (``_served_session_peers``), for a session no client holds too.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
import difflib
import logging
import re
import time
from typing import Any, Final, Literal, Protocol
from urllib.parse import unquote
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import to_json

from vibe.app_server._session_hosts import HostedSendParams, SessionHosts
from vibe.app_server._session_spawn import (
    HOP_PACE_SECONDS,
    MAX_SESSION_HOPS,
    MAX_TURN_STARTED_SESSIONS,
)
from vibe.app_server.protocol import (
    PEER_SEND_NOT_DELIVERED_IN_TIME,
    PEER_SESSION_NOT_FOUND,
    SESSION_LIMIT_REPLY_PENDING,
    SESSION_LIMIT_STARTED_SESSIONS,
    ClientCapabilities,
    PeerDelivery,
    PeerSessionNotArchived,
    PeerSessionNotMarkedSeen,
    PeerSessionNotPinned,
    PeerSessionNotRestored,
    PeerSessionRelation,
    PeerSessionStatus,
    PeerSessionSummary,
    PeerSessionTitle,
    PeerToolRefusal,
    SessionBotApprovalParams,
    SessionLimitRefusal,
    SessionMessageSender,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerMarkSeenParams,
    SessionPeerMarkSeenResponse,
    SessionPeerPinParams,
    SessionPeerPinResponse,
    SessionPeerReadParams,
    SessionPeerReadResponse,
    SessionPeerRenameParams,
    SessionPeerRenameResponse,
    SessionPeerRestoreParams,
    SessionPeerRestoreResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
)

logger = logging.getLogger(__name__)


LIST_SESSIONS_TOOL_NAME = "list_sessions"
READ_SESSION_TOOL_NAME = "read_session"
SEND_TO_SESSION_TOOL_NAME = "send_to_session"
REQUEST_ANSWER_TOOL_NAME = "request_answer"
ARCHIVE_SESSIONS_TOOL_NAME = "archive_sessions"
RESTORE_SESSIONS_TOOL_NAME = "restore_sessions"
RENAME_SESSION_TOOL_NAME = "rename_session"
MARK_SESSIONS_SEEN_TOOL_NAME = "mark_sessions_seen"
PIN_SESSIONS_TOOL_NAME = "pin_sessions"

LIST_SESSIONS_TOOL_DESCRIPTION = """\
To answer a question about many sessions, such as which have a pull request \
or failing checks, page through them from a `run_typescript` program as \
`tools.vibe.list_sessions` and return only what you need: do not read the \
pages here. Call it directly to look over the latest sessions or to check on \
given ones with `session_ids`, such as one `start_session` returned. Find \
the sessions you started with `started_by_me`. Lists \
the other sessions in this project, most recently active first, a page at a \
time, archived ones left out unless `statuses` asks for them. `relation` \
marks a session you started (`started_by_you`) and the one that started you \
(`started_you`). Each has its \
status (`working`, `idle`, `waiting_for_user` when an approval or a question \
blocks it, `failed` or `archived`), its queued messages, where it works, \
the pull requests it opened with their state, checks and review, \
`pinned_at` when the user's session list keeps it at the top, and \
`is_unseen` when the user has not seen its latest activity."""

SESSION_REFERENCE = """\
Name a session by its id, a unique prefix of its id (at least 8 characters), \
or its title (case ignored), as `list_sessions` shows them, or by its link \
(`lechat://code/<id>`)."""

READ_SESSION_TOOL_DESCRIPTION = f"""\
Read another session of this project: its status and its user and assistant \
messages, newest page first and oldest first within a page; pass \
`next_cursor` back to read further back. A message too long to show whole is \
cut and carries an `id` and a `next_offset`: pass them back as `message_id` \
and `offset` to read the rest of that message. It returns at once and never \
waits: \
a session that is still `working` has not answered yet, so tell the user and \
read it again when they ask, rather than reading it over and over. Set \
`include_tool_calls` to also see one line per tool call it made. Only the \
user can answer a session that waits for them; tell them when one does. \
`is_unseen` means the user has not seen its latest activity. \
{SESSION_REFERENCE}"""

SEND_TO_SESSION_TOOL_DESCRIPTION = f"""\
Send a message to another session in this project. It reaches that session's \
current turn when it is working. When it is idle, `delivery` decides: \
'start_turn' starts a turn on it, for a task or a question it must act on or \
answer; 'queue' leaves the message for its next turn without starting one, \
for an update it does not need to act on. The other session knows the message \
comes from this one, so write only the message itself, self-contained, without \
saying who sends it. It returns once the message is delivered, not when it is \
answered: tell the user it was sent. With `stored: true` the session could \
not be opened now (`open_error` says why: tell the user if it will not clear): \
the message is kept and queued when it opens next, and started no turn. Leave `session_id` out to message the \
session that started this one, once the turn it started has ended. When a \
turn this session started there ends, its final reply comes back here on its \
own, so do not read it over and over to wait for it. Likewise, a turn another \
session started here replies to it on its own when it ends: while it runs, \
this tool refuses to message that session, so put your report in the turn's \
final message, and ask it a question with `request_answer`. A message whose \
block says `awaiting_answer="true"` is such a question: its session waits for \
your answer, so answer it with this tool, as a new message. A message whose \
block says `report="true"` comes from a session this one started: your final \
message does not go back to it, so answer it with this tool if it needs one. \
Find the sessions you started with `list_sessions` and `started_by_me`. \
An answer with `target_opening: true` means the message was taken and its \
session is still being opened: it is delivered once that ends, its turn starts \
then if you asked for one, and nothing more is needed from you. Do not send it \
again or start a new session because of that answer. \
Never send a message to this session itself. \
After {MAX_SESSION_HOPS} messages and starts between sessions in a row \
without the user writing, a send blocks until {HOP_PACE_SECONDS:g} seconds \
after the message that started this turn arrived (time spent working counts), \
then goes through: just wait for it, do not cancel or repeat it. One turn \
sends at most {MAX_TURN_STARTED_SESSIONS} 'start_turn' \
messages and new sessions together. {SESSION_REFERENCE}"""

REQUEST_ANSWER_TOOL_DESCRIPTION = """\
Ask the session this turn replies to (the one whose task or message started \
it) a question you need answered before you can go on, then end your turn. \
When the turn ends, its final reply goes to that session marked as waiting \
for an answer, with the question first; the answer starts your next turn. \
Use it instead of `send_to_session`, which refuses to message that session \
while this turn runs. A turn no session started has no one to ask this way: \
use `send_to_session`."""

ARCHIVE_SESSIONS_TOOL_DESCRIPTION = f"""\
Archive sessions of this project, all in one call: find their ids with \
`list_sessions` first (from a program to filter many), then pass them all \
here. An archived session leaves the user's session list, and its scheduled \
loops stop; `restore_sessions` brings it back. A session that is working, has \
queued messages or waits for the user is not archived: tell the user, who can \
archive it once it is done. Leave `session_ids` out to archive this session \
itself once its work is done and nothing is left for the user, such as a loop \
whose pull request merged: it is archived when this turn ends, unless a \
message is queued or something waits for the user by then. {SESSION_REFERENCE}"""

RESTORE_SESSIONS_TOOL_DESCRIPTION = f"""\
Restore archived sessions of this project, all in one call, so they return to \
the user's session list and can take messages again: find their ids with \
`list_sessions` and `statuses: ["archived"]` first, then pass them all here. \
A session that is not archived is left as it is. {SESSION_REFERENCE}"""

MARK_SESSIONS_SEEN_TOOL_DESCRIPTION = f"""\
Mark other sessions of this project as seen, all in one call, once you have \
relayed to the user what matters in them, so they need not open them. Leave a \
session unread when the user should see it for themselves. A session that is \
working or waits for the user is not marked; a marked session turns unread \
again when it next finishes a turn. {SESSION_REFERENCE}"""

RENAME_SESSION_TOOL_DESCRIPTION = f"""\
Rename a session in this project, including busy or archived sessions. Call \
this only when the user, a skill, or the task asks to rename a session: \
sessions are named automatically or may already have a title chosen on \
purpose. Leave `session_id` out to rename this session itself. Sets a manual \
title that automatic naming will not overwrite; use a short, descriptive \
title unless one was given. Returns the authoritative session id and title. \
{SESSION_REFERENCE}"""

PIN_SESSIONS_TOOL_DESCRIPTION = f"""\
Pin or unpin sessions of this project, all in one call, this one included: a \
pinned session stays at the top of the user's session list. Leave \
`session_ids` out to pin or unpin this session itself. Busy and archived \
sessions can be pinned too. Returns each session's `pinned_at`, null once \
unpinned. {SESSION_REFERENCE}"""

DEFAULT_LIST_LIMIT: Final = 20
MAX_LIST_LIMIT: Final = 50
MAX_MESSAGE_CHARS: Final = 4000
# The Agents Session API's default `SessionIntakeLimits.pending_bytes`: the
# UTF-8 JSON bytes a session's waiting commands may hold together, so one
# command over it is refused for good, and a smaller one while the target is
# busy may be refused for retry. The reserve is a margin for the command
# wrapper and the session_message header, not a measured size.
_SESSION_API_COMMAND_BYTES: Final = 1024 * 1024
_COMMAND_WRAPPER_RESERVE_BYTES: Final = 16 * 1024
MAX_SEND_MESSAGE_BYTES: Final = (
    _SESSION_API_COMMAND_BYTES - _COMMAND_WRAPPER_RESERVE_BYTES
)
DEFAULT_MESSAGE_LIMIT: Final = 10
MAX_MESSAGE_LIMIT: Final = 50
MAX_SESSIONS_PER_CALL: Final = 50
PEER_REQUEST_TIMEOUT_SECONDS: Final = 30.0
# A request to given sessions waits for them to open, which takes a minute or
# more for a large one.
PEER_TARGET_TIMEOUT_SECONDS: Final = 180.0
# How long a send waits for its message, counted from the send, while the
# target no process holds is being opened: a target that is already open
# answers in a few seconds, and an open takes a minute or more in a busy
# process, so the sender is told the message was taken and goes on while the
# delivery waits it out.
OPENING_SEND_WAIT_SECONDS: Final = 10.0
_OPENING_RECHECK_S: Final = 0.1
SENDER_READ_SECONDS: Final = 5.0
SHORT_ID_CHARS: Final = 8
# Bounds a lookup in a project with very many sessions.
MAX_RESOLVE_PAGES: Final = 20
_SUGGESTED_SESSIONS: Final = 5
# Desktop's "Copy link": `lechat://code/<id>`, or `lechat<build>://...` from a
# dev build.
_SESSION_LINK: Final = re.compile(r"lechat[a-z0-9-]*://code/([^/?#\s]+)/?", re.I)
_ALL_STATUSES: Final[list[PeerSessionStatus]] = [
    "working",
    "idle",
    "waiting_for_user",
    "failed",
    "archived",
]

_IDEMPOTENCY_NAMESPACE: Final = uuid.UUID("9d6c0a3e-1f2b-4c7d-8e5a-6b4f3c2d1e0f")
# How long a message that timed out keeps being delivered, and a resend of it
# by the same session counts as the same message.
UNCONFIRMED_SEND_SECONDS: Final = 600.0


@dataclass(slots=True)
class _UnconfirmedSend:
    key: str
    delivery: asyncio.Future[SessionPeerSendResponse]
    expires: float
    retry_promised: bool = False


# By sender, target, delivery and text: the model's resend after a timeout is a
# new tool call, so only its content tells it is the same message. One map for
# the process, as the sender may be on another channel when it resends.
type _Sending = tuple[str, str, str, str]
_unconfirmed_sends: dict[_Sending, _UnconfirmedSend] = {}


def _unconfirmed(sending: _Sending) -> _UnconfirmedSend | None:
    now = time.monotonic()
    for key in [k for k, sent in _unconfirmed_sends.items() if sent.expires <= now]:
        delivery = _unconfirmed_sends.pop(key).delivery
        if delivery.done() and not delivery.cancelled():
            delivery.exception()
        delivery.cancel()
    return _unconfirmed_sends.get(sending)


def _remember_unconfirmed(sending: _Sending, unconfirmed: _UnconfirmedSend) -> None:
    """Until the next send of the same message, which is taken as the model's
    retry: it gets this delivery's answer, or reuses its idempotency key once it
    failed, so the target drops it if it did arrive.
    """
    _unconfirmed_sends[sending] = unconfirmed


class ListSessionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_LIST_LIMIT,
        description=(
            "Only these sessions, each named as other session tools take them. "
            "Left out, every other session."
        ),
    )
    statuses: list[PeerSessionStatus] | None = Field(
        default=None, min_length=1, description="Only sessions with these statuses."
    )
    started_by_me: bool = Field(
        default=False,
        description="Only the sessions this session started, attached or detached.",
    )
    limit: int = Field(
        default=DEFAULT_LIST_LIMIT,
        ge=1,
        le=MAX_LIST_LIMIT,
        description="How many sessions per page.",
    )
    cursor: str | None = Field(
        default=None, description="The `next_cursor` of the previous page."
    )


class ReadSessionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, description="The session to read.")
    limit: int = Field(
        default=DEFAULT_MESSAGE_LIMIT,
        ge=1,
        le=MAX_MESSAGE_LIMIT,
        description="How many messages per page.",
    )
    cursor: str | None = Field(
        default=None, description="The `next_cursor` of the previous read."
    )
    include_tool_calls: bool = Field(
        default=False, description="Also return one line per tool call it made."
    )
    message_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The `id` of a cut message: read only that message, from `offset`, "
            "instead of a page."
        ),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="With `message_id`: the `next_offset` that cut message carries.",
    )

    @model_validator(mode="after")
    def _one_message_or_a_page(self) -> ReadSessionArgs:
        if self.message_id is not None and self.cursor is not None:
            raise ValueError(
                "Give `message_id` to read one message or `cursor` to read a "
                "page, not both."
            )
        if self.message_id is None and self.offset:
            raise ValueError("`offset` reads a cut message: give its `message_id`.")
        return self


class SendToSessionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The session to message. Left out, the session that started this one."
        ),
    )
    message: str = Field(
        min_length=1, description="The message to send, at most about 1 MB."
    )
    delivery: PeerDelivery = Field(
        description=(
            "'start_turn' when the session must act on or answer it, 'queue' "
            "when it is only for its next turn to read."
        )
    )

    @field_validator("message")
    @classmethod
    def _fits_a_session_command(cls, message: str) -> str:
        size = len(to_json(message))
        if size > MAX_SEND_MESSAGE_BYTES:
            raise ValueError(
                f"The message is {size} bytes as UTF-8 JSON; the limit is "
                f"{MAX_SEND_MESSAGE_BYTES}. Send a shorter message."
            )
        return message


class RequestAnswerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(
        min_length=1,
        max_length=MAX_MESSAGE_CHARS,
        description="The question, self-contained, with the options you see.",
    )
    session_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The session to ask. Left out, the one this turn replies to, when "
            "there is only one."
        ),
    )


class RequestAnswerResult(BaseModel):
    session_id: str
    message: str


class ArchiveSessionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SESSIONS_PER_CALL,
        description=(
            "The sessions to archive. Left out, this session itself, once this "
            "turn ends."
        ),
    )


class ArchiveSessionsResult(SessionPeerArchiveResponse):
    message: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RestoreSessionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] = Field(
        min_length=1,
        max_length=MAX_SESSIONS_PER_CALL,
        description="The archived sessions to restore.",
    )


class RenameSessionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str | None = Field(
        default=None,
        min_length=1,
        description="The session to rename. Left out, this session itself.",
    )
    title: PeerSessionTitle = Field(description="The session's new title.")


class PinSessionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SESSIONS_PER_CALL,
        description="The sessions to pin or unpin. Left out, this session itself.",
    )
    pinned: bool = Field(description="True to pin them, false to unpin them.")


class MarkSessionsSeenArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] = Field(
        min_length=1,
        max_length=MAX_SESSIONS_PER_CALL,
        description="The sessions to mark as seen.",
    )


type PeerTimeoutStep = Literal["read_caller", "client_confirmation", "client_answer"]


@dataclass(frozen=True)
class PeerRequestTimeout:
    step: PeerTimeoutStep
    request: str | None
    targets: tuple[str, ...]
    limit_seconds: float
    waited_seconds: float


class SessionPeerError(Exception):
    def __init__(
        self,
        message: str,
        *,
        reason: SessionLimitRefusal | PeerToolRefusal | None = None,
        final: bool = False,
        hold: bool = False,
        timeout: PeerRequestTimeout | None = None,
        process_id: int | None = None,
        outcome_unknown: bool = False,
        open_failed: bool = False,
    ) -> None:
        super().__init__(message)
        # The session could not be opened to take the message, for a reason
        # that is not the message's: it may still be kept for its next open.
        self.open_failed = open_failed
        self.reason = reason
        # Taken by the session's holder, which then never answered: it may
        # have acted on it.
        self.outcome_unknown = outcome_unknown
        # The process holding a session that could not be reached.
        self.process_id = process_id
        # The host carrying the message refused it for good: sending it again
        # cannot land.
        self.final = final
        # The host cannot take it from this client now, and will not until a
        # later open: it stays owed and is not sent again meanwhile.
        self.hold = hold
        self.timeout = timeout


def log_timeout(error: SessionPeerError, *, tool: str, session_id: str) -> None:
    timeout = error.timeout
    if timeout is None:
        return
    logger.warning(
        "Session peer request timed out: tool=%s step=%s request=%s caller=%s "
        "targets=%s limit=%gs waited=%.2fs",
        tool,
        timeout.step,
        timeout.request or "-",
        session_id,
        ",".join(timeout.targets) or "-",
        timeout.limit_seconds,
        timeout.waited_seconds,
    )


def _timed_out(
    step: PeerTimeoutStep,
    *,
    request: str | None,
    targets: Sequence[str],
    limit: float,
    started: float,
) -> PeerRequestTimeout:
    return PeerRequestTimeout(
        step=step,
        request=request,
        targets=tuple(targets),
        limit_seconds=limit,
        waited_seconds=time.monotonic() - started,
    )


class SessionPeers(Protocol):
    def client_capabilities(self) -> ClientCapabilities: ...

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse: ...

    async def read_peer_session(
        self, params: SessionPeerReadParams
    ) -> SessionPeerReadResponse: ...

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        """``opening`` is set once the target is found closed and about to be
        opened for the message.
        """
        ...

    async def report_bot_approval(self, params: SessionBotApprovalParams) -> None:
        """An approval of a session a Vibebot thread started opened or
        closed. Best effort: it never fails the session.
        """
        ...

    async def tell_peer_session_waiting(
        self, params: SessionPeerWaitingParams
    ) -> None: ...

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse: ...

    async def restore_peer_sessions(
        self, params: SessionPeerRestoreParams
    ) -> SessionPeerRestoreResponse: ...

    async def rename_peer_session(
        self, params: SessionPeerRenameParams
    ) -> SessionPeerRenameResponse: ...

    async def mark_peer_sessions_seen(
        self, params: SessionPeerMarkSeenParams
    ) -> SessionPeerMarkSeenResponse: ...

    async def pin_peer_sessions(
        self, params: SessionPeerPinParams
    ) -> SessionPeerPinResponse: ...


type HopsOf = Callable[[str], int]
# By session: waits out the hop pacing of its running turn's chain.
type PaceHops = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TurnStarts:
    """The sessions and turns a session's running turn started, which
    `MAX_TURN_STARTED_SESSIONS` caps.
    """

    of: Callable[[str], int]
    count: Callable[[str, int], None]
    # The turn a slot was taken in: a slot given back later goes only to it.
    turn_of: Callable[[str], str | None] = lambda _session_id: None


_NO_TURN_STARTS = TurnStarts(of=lambda _session_id: 0, count=lambda _id, _delta: None)
type SenderOf = Callable[[str], Awaitable[SessionMessageSender]]
type StarterOf = Callable[[str], str | None]
# By session, and the sessions to look among (None for all).
type StartedSessions = Callable[[str, Sequence[str] | None], Awaitable[Sequence[str]]]
type OwesReplyTo = Callable[[str], frozenset[str]]
type TurnOwesReplyTo = Callable[[str, str], frozenset[str]]
# By session, the session asked (or None for the only one), and the question;
# returns the session asked.
type RequestAnswer = Callable[[str, str | None, str], Awaitable[str]]
type TurnRequestAnswer = Callable[[str, str, str | None, str], Awaitable[str]]
type ArchiveWhenTurnEnds = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class PeerContext:
    hops_of: HopsOf
    hosts: SessionHosts
    sender_of: SenderOf | None = None
    starter_of: StarterOf | None = None
    started_sessions: StartedSessions | None = None
    turn_starts: TurnStarts = _NO_TURN_STARTS
    owes_reply_to: OwesReplyTo | None = None
    request_answer: RequestAnswer | None = None
    archive_when_turn_ends: ArchiveWhenTurnEnds | None = None
    pace_hops: PaceHops | None = None


async def run_list_sessions(
    args: ListSessionsArgs,
    *,
    session_id: str,
    peers: SessionPeers,
    peer: PeerContext | None = None,
) -> SessionPeerListResponse:
    """A name that matches no single session is listed in ``not_found``, as
    an unknown id is. With ``started_by_me``, the listing is asked for the
    sessions this one started, by id, so its filters and pages apply to them.
    """
    session_ids = args.session_ids
    statuses = args.statuses
    not_found: list[str] = []
    if session_ids is not None:
        # Peers are every session but the caller, so naming it is no error.
        others = [name for name in session_ids if _session_name(name) != session_id]
        session_ids, unresolved = await resolve_sessions(others, session_id, peers)
        not_found = [r for r, error in unresolved.items() if error != _THIS_SESSION]
        if not session_ids:
            return SessionPeerListResponse(sessions=[], not_found=not_found)
    started_sessions = None if peer is None else peer.started_sessions
    started: list[str] = []
    not_started: list[str] = []
    if args.started_by_me:
        if started_sessions is not None:
            started = list(await started_sessions(session_id, session_ids))
        if session_ids is not None:
            # A named session it did not start is listed apart, not dropped.
            not_started = [name for name in session_ids if name not in started]
            session_ids = [name for name in session_ids if name in started]
        else:
            session_ids = started
        if not session_ids:
            return SessionPeerListResponse(
                sessions=[], not_found=not_found, not_started_by_you=not_started
            )
        # Asked by id, the listing would hold archived ones too.
        statuses = statuses or [s for s in _ALL_STATUSES if s != "archived"]
    listed = await _within(
        peers.list_peer_sessions(
            SessionPeerListParams(
                session_ids=session_ids,
                statuses=statuses,
                limit=args.limit,
                cursor=args.cursor,
            )
        ),
        PEER_REQUEST_TIMEOUT_SECONDS,
        request_name="list_peer_sessions",
        targets=session_ids or (),
    )
    if not args.started_by_me and started_sessions is not None and listed.sessions:
        # Only the listed page is looked up, never the whole store. A session
        # a /clear continued keeps naming its starter.
        started = list(
            await started_sessions(
                session_id, [summary.session_id for summary in listed.sessions]
            )
        )
    starter = (
        None if peer is None or peer.starter_of is None else peer.starter_of(session_id)
    )
    if starter is not None:
        # Recorded as it was then: the listing names it as a /clear left it.
        starter = next(iter(await _reached_ids([starter], peers)), starter)
    return listed.model_copy(
        update={
            "sessions": [
                summary.model_copy(
                    update={
                        "relation": _relation(summary, session_id, started, starter)
                    }
                )
                for summary in listed.sessions
            ],
            # Sessions it started that the listing does not hold, such as ones
            # moved to another project, were not asked for by the model.
            "not_found": [
                *([] if args.started_by_me else listed.not_found),
                *not_found,
            ],
            "not_started_by_you": not_started,
        }
    )


async def _reached_ids(session_ids: Sequence[str], peers: SessionPeers) -> list[str]:
    """The sessions ``session_ids`` reach now, the first ``MAX_LIST_LIMIT``."""
    asked = list(dict.fromkeys(session_ids))[:MAX_LIST_LIMIT]
    if not asked:
        return []
    page = await _within(
        peers.list_peer_sessions(
            SessionPeerListParams(
                session_ids=asked, statuses=_ALL_STATUSES, limit=len(asked)
            )
        ),
        PEER_REQUEST_TIMEOUT_SECONDS,
        request_name="list_peer_sessions",
        targets=asked,
    )
    return [summary.session_id for summary in page.sessions]


def _relation(
    summary: PeerSessionSummary,
    session_id: str,
    started: Sequence[str],
    starter: str | None,
) -> PeerSessionRelation | None:
    if summary.session_id in started or summary.started_by_session_id == session_id:
        return "started_by_you"
    if summary.session_id == starter:
        return "started_you"
    return None


async def run_read_session(
    args: ReadSessionArgs, *, session_id: str, peers: SessionPeers
) -> SessionPeerReadResponse:
    target = await _resolve_one(args.session_id, session_id, peers)
    return await _within(
        peers.read_peer_session(
            SessionPeerReadParams(
                target_session_id=target,
                limit=args.limit,
                cursor=args.cursor,
                include_tool_calls=args.include_tool_calls,
                max_message_chars=MAX_MESSAGE_CHARS,
                message_id=args.message_id,
                offset=args.offset,
            )
        ),
        PEER_TARGET_TIMEOUT_SECONDS,
        request_name="read_peer_session",
        targets=(target,),
    )


async def run_send_to_session(
    args: SendToSessionArgs,
    *,
    session_id: str,
    invocation_id: str,
    peers: SessionPeers,
    peer: PeerContext,
) -> SessionPeerSendResponse:
    """The idempotency key only absorbs a repeated delivery of this one call,
    as for ``start_session``. Each message carries one hop more than the turn
    sending it, up to ``MAX_SESSION_HOPS``. A new dispatch from a turn at the
    cap waits out ``HOP_PACE_SECONDS`` since the turn's message arrived, so two
    sessions keep each other going only at that pace; it waits once it holds
    its turn slot, after the target, the owed reply and any pending delivery of
    the same message are settled, so none of them waits.
    """
    starter = None if peer.starter_of is None else peer.starter_of(session_id)
    hosted = peer.hosts.of(starter) is not None
    target = (
        await _resolve_one(args.session_id, session_id, peers)
        if args.session_id is not None and not hosted
        else _starter(session_id, peer)
    )
    if (
        not hosted
        and peer.owes_reply_to is not None
        and target in peer.owes_reply_to(session_id)
    ):
        raise SessionPeerError(
            "This session's running turn replies to that session on its own "
            "when it ends, so a message now would reach it twice. Put what it "
            "needs to know in the turn's final message. To ask it something you "
            "need answered before you can go on, call `request_answer`, then "
            "end the turn.",
            reason=SESSION_LIMIT_REPLY_PENDING,
        )
    sending = (session_id, target, args.delivery, args.message)
    unconfirmed = _unconfirmed(sending)
    if unconfirmed is not None and not (
        unconfirmed.delivery.done()
        and (
            unconfirmed.delivery.cancelled()
            or unconfirmed.delivery.exception() is not None
        )
    ):
        return await _confirmed(sending, unconfirmed, target, time.monotonic())
    starts_turn = args.delivery == "start_turn"
    if starts_turn and peer.turn_starts.of(session_id) >= MAX_TURN_STARTED_SESSIONS:
        raise SessionPeerError(
            f"This turn already started {MAX_TURN_STARTED_SESSIONS} turns on "
            "other sessions, the most one turn may. Send updates with "
            '`delivery: "queue"`, do the rest here, or tell the user.',
            reason=SESSION_LIMIT_STARTED_SESSIONS,
        )
    sender_of = peer.sender_of
    if starts_turn:
        # Counted before any await, so sends made at once see each other.
        peer.turn_starts.count(session_id, 1)

    counted_in = peer.turn_starts.turn_of(session_id) if starts_turn else None

    def uncount() -> None:
        if starts_turn and peer.turn_starts.turn_of(session_id) == counted_in:
            peer.turn_starts.count(session_id, -1)

    try:
        hops = peer.hops_of(session_id)
        if hops >= MAX_SESSION_HOPS and peer.pace_hops is not None:
            await peer.pace_hops(session_id)
            hops = peer.hops_of(session_id)
        sender = await _sender(session_id, sender_of, target_for_log=target)
    except BaseException:
        uncount()
        raise
    opening = asyncio.Event()
    started = time.monotonic()
    try:
        send = SessionPeerSendParams(
            target_session_id=target,
            text=args.message,
            sender=sender,
            delivery=args.delivery,
            hops=min(hops + 1, MAX_SESSION_HOPS),
            idempotency_key=unconfirmed.key
            if unconfirmed is not None
            else str(
                uuid.uuid5(_IDEMPOTENCY_NAMESPACE, f"{session_id}/{invocation_id}")
            ),
            report=not hosted and target == starter,
        )
        if hosted:
            send = HostedSendParams.of(
                send, to=args.session_id if args.session_id != starter else None
            )
        delivery = asyncio.ensure_future(
            peers.send_to_peer_session(send, opening=opening)
        )
    except BaseException:
        uncount()
        raise
    unconfirmed = _UnconfirmedSend(
        key=send.idempotency_key or "",
        delivery=delivery,
        expires=time.monotonic() + UNCONFIRMED_SEND_SECONDS,
    )
    try:
        return await _confirmed(
            sending, unconfirmed, target, started, opening=opening, uncount=uncount
        )
    except SessionPeerError as exc:
        if exc.timeout is None:
            uncount()
        else:
            # The message may still go out: its slot stays taken until the
            # delivery fails, if it does.
            delivery.add_done_callback(lambda done: _turn_start_released(done, uncount))
        raise
    except BaseException:
        uncount()
        raise


async def _confirmed(
    sending: _Sending,
    unconfirmed: _UnconfirmedSend,
    target: str,
    started: float,
    *,
    opening: asyncio.Event | None = None,
    uncount: Callable[[], None] | None = None,
) -> SessionPeerSendResponse:
    """The delivery's answer. Past ``PEER_TARGET_TIMEOUT_SECONDS`` it goes on,
    and a resend of the same message waits for it rather than sending again.
    A target still opening once ``OPENING_SEND_WAIT_SECONDS`` is spent answers
    that the message was taken, and the delivery goes on.
    """
    try:
        async with asyncio.timeout(PEER_TARGET_TIMEOUT_SECONDS):
            answer = await _delivered(unconfirmed.delivery, opening, started)
    except _TargetStillOpening:
        _remember_unconfirmed(sending, unconfirmed)
        unconfirmed.delivery.add_done_callback(
            lambda done: _taken_delivery_ended(done, sending, uncount, unconfirmed)
        )
        return SessionPeerSendResponse(
            session_id=target, queued=True, target_opening=True
        )
    except TimeoutError as exc:
        unconfirmed.retry_promised = True
        _remember_unconfirmed(sending, unconfirmed)
        raise SessionPeerError(
            "The message was not confirmed in time. It is still being "
            "delivered: sending the same text to that session again in the "
            f"next {UNCONFIRMED_SEND_SECONDS / 60:.0f} minutes waits for it and "
            "does not send it twice.",
            timeout=_timed_out(
                "client_confirmation",
                request="send_to_peer_session",
                targets=(target,),
                limit=PEER_TARGET_TIMEOUT_SECONDS,
                started=started,
            ),
        ) from exc
    except SessionPeerError as exc:
        if not exc.outcome_unknown:
            raise
        # It may have landed: a resend reuses its key, which the target drops.
        unconfirmed.retry_promised = True
        _remember_unconfirmed(sending, unconfirmed)
        raise SessionPeerError(
            "The app holding that session took the message but did not confirm "
            "it, so it may or may not have been delivered. Sending the same "
            f"text to that session again in the next "
            f"{UNCONFIRMED_SEND_SECONDS / 60:.0f} minutes does not send it twice.",
            process_id=exc.process_id,
            outcome_unknown=True,
        ) from exc
    except asyncio.CancelledError:
        if _unconfirmed_sends.get(sending) is not unconfirmed:
            unconfirmed.delivery.cancel()
        raise
    retried = _unconfirmed_sends.get(sending)
    if retried is not None and retried.delivery.done():
        del _unconfirmed_sends[sending]
    return answer


class _TargetStillOpening(Exception):
    pass


async def _delivered(
    delivery: asyncio.Future[SessionPeerSendResponse],
    opening: asyncio.Event | None,
    started: float,
) -> SessionPeerSendResponse:
    if opening is None:
        return await asyncio.shield(delivery)
    opening_wait = asyncio.ensure_future(opening.wait())
    delivery_wait = asyncio.ensure_future(asyncio.shield(delivery))
    try:
        await asyncio.wait(
            {opening_wait, delivery_wait}, return_when=asyncio.FIRST_COMPLETED
        )
        if delivery_wait.done():
            return delivery_wait.result()
        if not opening.is_set():
            return await asyncio.shield(delivery)
        remaining = OPENING_SEND_WAIT_SECONDS - (time.monotonic() - started)
        # The open may end here while the send waits, once another process
        # holds the target: the send then waits for its answer in full.
        while opening.is_set():
            if remaining <= 0:
                raise _TargetStillOpening
            await asyncio.wait(
                {delivery_wait}, timeout=min(remaining, _OPENING_RECHECK_S)
            )
            if delivery_wait.done():
                return delivery_wait.result()
            remaining = OPENING_SEND_WAIT_SECONDS - (time.monotonic() - started)
        return await asyncio.shield(delivery)
    finally:
        opening_wait.cancel()
        delivery_wait.cancel()


def _turn_start_released(
    delivery: asyncio.Future[SessionPeerSendResponse], uncount: Callable[[], None]
) -> None:
    if delivery.cancelled() or delivery.exception() is not None:
        uncount()


def _taken_delivery_ended(
    delivery: asyncio.Future[SessionPeerSendResponse],
    sending: _Sending,
    uncount: Callable[[], None] | None,
    unconfirmed: _UnconfirmedSend,
) -> None:
    landed = not delivery.cancelled() and delivery.exception() is None
    if landed and not delivery.result().stored:
        # The message is in: the same text again is a new message, unless a
        # sender was told that its resend would wait for this delivery.
        if (
            not unconfirmed.retry_promised
            and _unconfirmed_sends.get(sending) is unconfirmed
        ):
            del _unconfirmed_sends[sending]
        return
    if not landed and uncount is not None:
        uncount()
    logger.warning(
        "A message from session %s, which its sender was told was taken, may "
        "not have been delivered to session %s: %s",
        sending[0],
        sending[1],
        _not_delivered(delivery),
    )


def _not_delivered(delivery: asyncio.Future[SessionPeerSendResponse]) -> str:
    if delivery.cancelled():
        return "its delivery was cancelled"
    error = delivery.exception()
    if error is not None:
        return str(error)
    return f"kept for its next open, {delivery.result().open_error}"


async def _sender(
    session_id: str, sender_of: SenderOf | None, *, target_for_log: str
) -> SessionMessageSender:
    """Read before the send's wait starts, so its deadline keeps its margin."""
    if sender_of is None:
        return SessionMessageSender(session_id=session_id)
    started = time.monotonic()
    try:
        async with asyncio.timeout(SENDER_READ_SECONDS):
            return await sender_of(session_id)
    except TimeoutError as exc:
        raise SessionPeerError(
            "This session could not be read in time, so the message was not "
            "sent. Try again shortly.",
            reason=PEER_SEND_NOT_DELIVERED_IN_TIME,
            timeout=_timed_out(
                "read_caller",
                request=None,
                targets=(target_for_log,),
                limit=SENDER_READ_SECONDS,
                started=started,
            ),
        ) from exc


async def run_request_answer(
    args: RequestAnswerArgs, *, session_id: str, peers: SessionPeers, peer: PeerContext
) -> RequestAnswerResult:
    if peer.request_answer is None:
        raise SessionPeerError("This session cannot ask other sessions questions.")
    target = (
        await _resolve_one(args.session_id, session_id, peers)
        if args.session_id is not None
        else None
    )
    asked = await peer.request_answer(session_id, target, args.question)
    return RequestAnswerResult(
        session_id=asked,
        message=(
            "Asked: the question goes to that session when this turn ends. End "
            "your turn now; anything you do first still goes out with the "
            "question, and its answer starts your next turn."
        ),
    )


def _starter(session_id: str, peer: PeerContext) -> str:
    """From the starter the session saved, so the model never retypes an id."""
    starter = None if peer.starter_of is None else peer.starter_of(session_id)
    if starter is None:
        raise SessionPeerError(
            "No session started this one, so name the session to message with "
            "`session_id`."
        )
    return starter


async def run_archive_sessions(
    args: ArchiveSessionsArgs,
    *,
    session_id: str,
    peers: SessionPeers,
    peer: PeerContext,
) -> ArchiveSessionsResult:
    references, listed = await _caller_named(
        args.session_ids or [session_id], session_id, peers
    )
    itself = [r for r in references if _session_name(r) == session_id]
    others = [r for r in references if _session_name(r) != session_id]
    resolved, unresolved = (
        await resolve_sessions(others, session_id, peers, listed=listed)
        if others
        else ([], {})
    )
    if session_id in resolved:
        resolved = [r for r in resolved if r != session_id]
        itself.append(session_id)
    message = None
    if itself:
        try:
            if peer.archive_when_turn_ends is None:
                raise SessionPeerError("This session cannot archive itself.")
            peer.archive_when_turn_ends(session_id)
            message = (
                "This session is archived when this turn ends, unless the turn "
                "is stopped or fails, or a message is queued or something waits "
                "for the user by then. End your turn now."
            )
        except SessionPeerError as error:
            unresolved |= dict.fromkeys(itself, str(error))
    failed = [
        PeerSessionNotArchived(session_id=reference, error=error)
        for reference, error in unresolved.items()
    ]
    if not resolved:
        return ArchiveSessionsResult(archived=[], failed=failed, message=message)
    answer = await archive_sessions(resolved, peers)
    return ArchiveSessionsResult(
        archived=answer.archived, failed=[*answer.failed, *failed], message=message
    )


async def archive_sessions(
    session_ids: list[str],
    peers: SessionPeers,
    *,
    include_started_sessions: bool = False,
) -> SessionPeerArchiveResponse:
    return await _run_on_sessions(
        session_ids,
        lambda session_ids: peers.archive_peer_sessions(
            SessionPeerArchiveParams(
                session_ids=session_ids,
                include_started_sessions=include_started_sessions,
            )
        ),
        request_name="archive_peer_sessions",
        done="archived",
        doing="archiving",
    )


async def run_restore_sessions(
    args: RestoreSessionsArgs, *, session_id: str, peers: SessionPeers
) -> SessionPeerRestoreResponse:
    resolved, unresolved = await resolve_sessions(args.session_ids, session_id, peers)
    failed = [
        PeerSessionNotRestored(session_id=reference, error=error)
        for reference, error in unresolved.items()
    ]
    if not resolved:
        return SessionPeerRestoreResponse(restored=[], failed=failed)
    answer = await _run_on_sessions(
        resolved,
        lambda session_ids: peers.restore_peer_sessions(
            SessionPeerRestoreParams(session_ids=session_ids)
        ),
        request_name="restore_peer_sessions",
        done="restored",
        doing="restoring",
    )
    return answer.model_copy(update={"failed": [*answer.failed, *failed]})


async def _runs_under_another_session(
    session_id: str, sender_of: SenderOf | None, *, done: str
) -> bool:
    """A subagent's messages come from the session it runs under; its peers
    know only that session, not the subagent.
    """
    if sender_of is None:
        return False
    started = time.monotonic()
    try:
        async with asyncio.timeout(SENDER_READ_SECONDS):
            sender = await sender_of(session_id)
    except TimeoutError as exc:
        raise SessionPeerError(
            f"This session could not be read in time, so it was not {done}. "
            "Try again shortly.",
            timeout=_timed_out(
                "read_caller",
                request=None,
                targets=(session_id,),
                limit=SENDER_READ_SECONDS,
                started=started,
            ),
        ) from exc
    return sender.session_id != session_id


async def run_rename_session(
    args: RenameSessionArgs,
    *,
    session_id: str,
    peers: SessionPeers,
    sender_of: SenderOf | None,
) -> SessionPeerRenameResponse:
    named = (
        None
        if args.session_id is None
        else (await _caller_named([args.session_id], session_id, peers))[0][0]
    )
    if named is None or _session_name(named) == session_id:
        if await _runs_under_another_session(session_id, sender_of, done="renamed"):
            raise SessionPeerError(
                "A subagent cannot rename itself; leave the title to the "
                "session it runs under."
            )
        target = session_id
    else:
        target = await _resolve_one(named, session_id, peers)
    answer = await _within(
        peers.rename_peer_session(
            SessionPeerRenameParams(session_id=target, title=args.title)
        ),
        PEER_TARGET_TIMEOUT_SECONDS,
        request_name="rename_peer_session",
        targets=(target,),
        unknown_outcome="The rename was not confirmed in time; it may have been applied.",
    )
    # Answered with the id of the session reached, which differs from
    # session_id when the caller was cleared; handing that back would give
    # the model a "self" id this tool then refuses.
    if target == session_id:
        return answer.model_copy(update={"session_id": session_id})
    return answer


async def run_mark_sessions_seen(
    args: MarkSessionsSeenArgs, *, session_id: str, peers: SessionPeers
) -> SessionPeerMarkSeenResponse:
    resolved, unresolved = await resolve_sessions(args.session_ids, session_id, peers)
    failed = [
        PeerSessionNotMarkedSeen(session_id=reference, error=error)
        for reference, error in unresolved.items()
    ]
    if not resolved:
        return SessionPeerMarkSeenResponse(marked=[], failed=failed)
    answer = await _run_on_sessions(
        resolved,
        lambda session_ids: peers.mark_peer_sessions_seen(
            SessionPeerMarkSeenParams(session_ids=session_ids)
        ),
        request_name="mark_peer_sessions_seen",
        done="marked seen",
        doing="marking them",
    )
    return answer.model_copy(update={"failed": [*answer.failed, *failed]})


async def run_pin_sessions(
    args: PinSessionsArgs,
    *,
    session_id: str,
    peers: SessionPeers,
    sender_of: SenderOf | None,
) -> SessionPeerPinResponse:
    references, listed = await _caller_named(
        args.session_ids or [session_id], session_id, peers
    )
    itself = [r for r in references if _session_name(r) == session_id]
    others = [r for r in references if _session_name(r) != session_id]
    resolved, unresolved = (
        await resolve_sessions(others, session_id, peers, listed=listed)
        if others
        else ([], {})
    )
    if itself and await _runs_under_another_session(
        session_id, sender_of, done="pinned"
    ):
        unresolved |= dict.fromkeys(
            itself,
            "A subagent cannot pin itself; leave that to the session it runs under.",
        )
        itself = []
    failed = [
        PeerSessionNotPinned(session_id=reference, error=error)
        for reference, error in unresolved.items()
    ]
    targets = [session_id, *resolved] if itself else resolved
    if not targets:
        return SessionPeerPinResponse(sessions=[], failed=failed)
    answer = await _run_on_sessions(
        targets,
        lambda session_ids: peers.pin_peer_sessions(
            SessionPeerPinParams(session_ids=session_ids, pinned=args.pinned)
        ),
        request_name="pin_peer_sessions",
        done="pinned" if args.pinned else "unpinned",
        doing="pinning them" if args.pinned else "unpinning them",
    )
    return answer.model_copy(update={"failed": [*answer.failed, *failed]})


async def _run_on_sessions[T](
    requested_ids: list[str],
    request: Callable[[list[str]], Coroutine[Any, Any, T]],
    *,
    request_name: str,
    done: str,
    doing: str,
) -> T:
    session_ids = list(dict.fromkeys(requested_ids))
    return await _within(
        request(session_ids),
        PEER_TARGET_TIMEOUT_SECONDS,
        request_name=request_name,
        targets=session_ids,
        unknown_outcome=(
            f"This was not confirmed in time, so some sessions may have been "
            f"{done}. List them before {doing} again."
        ),
    )


_THIS_SESSION: Final = "That is this session itself."


type _Listed = tuple[set[str], set[str]]


async def resolve_sessions(
    references: Sequence[str],
    session_id: str,
    peers: SessionPeers,
    *,
    listed: _Listed | None = None,
    missing: set[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """The id of each reference that names one session, and why each
    other one does not; ``missing`` collects the references that name none,
    rather than several. The model names a session by its id, a unique prefix
    of at least ``SHORT_ID_CHARS`` of it, its title, case ignored, or its link,
    so a character it gets wrong in a long id is answered with the closest
    sessions to pick from, not taken for a session that does not exist.
    """
    names = {r: _session_name(r) for r in references}
    wanted = [n for n in dict.fromkeys(names.values()) if n != session_id]
    known, caller = (
        listed if listed is not None else await _sessions_by_id(wanted, peers)
    )
    names = {r: session_id if n in caller else n for r, n in names.items()}
    sessions = (
        await _project_sessions(peers)
        if any(n not in known and n not in caller for n in wanted)
        else []
    )
    resolved: list[str] = []
    unresolved: dict[str, str] = {}
    for reference, name in names.items():
        if name == session_id:
            unresolved[reference] = _THIS_SESSION
            continue
        if name in known:
            resolved.append(name)
            continue
        matches = _matching(name, sessions)
        if len(matches) == 1:
            resolved.append(matches[0].session_id)
        elif matches:
            unresolved[reference] = _ambiguous(reference, matches)
        elif name != reference.strip():
            unresolved[reference] = (
                f"No session of this project has the id `{name}` that link "
                "names: it may belong to another project or another computer."
            )
            if missing is not None:
                missing.add(reference)
        else:
            unresolved[reference] = _unknown(reference, sessions)
            if missing is not None:
                missing.add(reference)
    return list(dict.fromkeys(resolved)), unresolved


async def _resolve_one(reference: str, session_id: str, peers: SessionPeers) -> str:
    missing: set[str] = set()
    resolved, unresolved = await resolve_sessions(
        [reference], session_id, peers, missing=missing
    )
    if resolved:
        return resolved[0]
    error = unresolved[reference]
    if error == _THIS_SESSION:
        raise SessionPeerError(f"{error} Do the work here instead.")
    reason = PEER_SESSION_NOT_FOUND if reference in missing else None
    name = _session_name(reference)
    if name != reference.strip():
        # A link names one session: there are no others to pick from.
        raise SessionPeerError(error, reason=reason)
    raise SessionPeerError(
        f"{error} Call again with one of those ids, a unique prefix of one "
        f"(at least {SHORT_ID_CHARS} characters), or its title.",
        reason=reason,
    )


def _session_name(reference: str) -> str:
    """The reference without its spaces, and a session link as its id."""
    name = reference.strip()
    link = _SESSION_LINK.fullmatch(name)
    return unquote(link.group(1)) if link else name


async def _sessions_by_id(
    ids: Sequence[str], peers: SessionPeers
) -> tuple[set[str], set[str]]:
    """The ids that name a session, asked for directly: a project's full
    listing is paged, and an id must not depend on where it falls in it. The
    listing answers with the session each id reaches, which a /clear may have
    continued under another id, lists every id it could not resolve in
    ``not_found``, and those that reach the caller itself in ``caller_ids``.
    """
    known: set[str] = set()
    caller: set[str] = set()
    for start in range(0, len(ids), MAX_LIST_LIMIT):
        chunk = list(dict.fromkeys(ids[start : start + MAX_LIST_LIMIT]))
        page = await _within(
            peers.list_peer_sessions(
                SessionPeerListParams(
                    session_ids=chunk, statuses=_ALL_STATUSES, limit=len(chunk)
                )
            ),
            PEER_REQUEST_TIMEOUT_SECONDS,
            request_name="list_peer_sessions",
            targets=chunk,
        )
        # The server may answer an id with the session a /clear continued it
        # in: it resolves that id again on each call.
        caller.update(page.caller_ids)
        known.update(
            i for i in chunk if i not in page.not_found and i not in page.caller_ids
        )
    return known, caller


async def _caller_named(
    references: Sequence[str], session_id: str, peers: SessionPeers
) -> tuple[list[str], _Listed]:
    """``references``, each that reaches the caller, as its id from before a
    /clear does, named by the caller's current id, which the checks after
    compare to; and the listing that told, for ``resolve_sessions`` to reuse.
    """
    asked = [
        n for n in dict.fromkeys(map(_session_name, references)) if n != session_id
    ]
    listed: _Listed = await _sessions_by_id(asked, peers) if asked else (set(), set())
    caller = listed[1]
    named = [session_id if _session_name(r) in caller else r for r in references]
    return named, listed


async def _project_sessions(peers: SessionPeers) -> list[PeerSessionSummary]:
    sessions: list[PeerSessionSummary] = []
    cursor: str | None = None
    for _ in range(MAX_RESOLVE_PAGES):
        page = await _within(
            peers.list_peer_sessions(
                SessionPeerListParams(
                    statuses=_ALL_STATUSES, limit=MAX_LIST_LIMIT, cursor=cursor
                )
            ),
            PEER_REQUEST_TIMEOUT_SECONDS,
            request_name="list_peer_sessions",
            targets=(),
        )
        sessions.extend(page.sessions)
        cursor = page.next_cursor
        if cursor is None:
            break
    return sessions


def _matching(
    reference: str, sessions: Sequence[PeerSessionSummary]
) -> list[PeerSessionSummary]:
    exact = [s for s in sessions if s.session_id == reference]
    if exact:
        return exact
    folded = reference.casefold()
    titled = [s for s in sessions if s.title and s.title.strip().casefold() == folded]
    if titled:
        return titled
    if len(reference) < SHORT_ID_CHARS:
        return []
    return [s for s in sessions if s.session_id.startswith(reference)]


def _unknown(reference: str, sessions: Sequence[PeerSessionSummary]) -> str:
    """Suggests sessions whose id starts as the reference does, then those
    whose id or title reads closest to it.
    """
    head = reference.strip()[:SHORT_ID_CHARS]
    sharing = (
        [s for s in sessions if s.session_id.startswith(head)]
        if len(head) == SHORT_ID_CHARS
        else []
    )
    keys = {s.session_id: s for s in sessions}
    keys.update({s.title: s for s in sessions if s.title})
    close = difflib.get_close_matches(
        reference, list(keys), n=_SUGGESTED_SESSIONS, cutoff=0.6
    )
    suggested = list(
        {s.session_id: s for s in [*sharing, *(keys[key] for key in close)]}.values()
    )[:_SUGGESTED_SESSIONS]
    if not suggested:
        return (
            f"No session of this project is named `{reference}`. Call "
            "`list_sessions` to find it."
        )
    return (
        f"No session of this project is named `{reference}`. The closest: "
        f"{_described(suggested)}."
    )


def _ambiguous(reference: str, matches: Sequence[PeerSessionSummary]) -> str:
    return (
        f"`{reference}` names {len(matches)} sessions: "
        f"{_described(matches[:_SUGGESTED_SESSIONS])}."
    )


def _described(sessions: Sequence[PeerSessionSummary]) -> str:
    return "; ".join(
        f"`{s.session_id}`" + (f' "{s.title}"' if s.title else "") + f" ({s.status})"
        for s in sessions
    )


async def _within[T](
    request: Coroutine[Any, Any, T],
    seconds: float,
    *,
    request_name: str,
    targets: Sequence[str],
    unknown_outcome: str = "No answer came in time. Try again.",
) -> T:
    started = time.monotonic()
    try:
        async with asyncio.timeout(seconds):
            return await request
    except TimeoutError as exc:
        raise SessionPeerError(
            unknown_outcome,
            timeout=_timed_out(
                "client_answer",
                request=request_name,
                targets=targets,
                limit=seconds,
                started=started,
            ),
        ) from exc
