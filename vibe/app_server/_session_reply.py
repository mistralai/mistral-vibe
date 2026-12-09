"""A session another one started replies to it when a turn that session
started ends, so the model never reports back by hand.

The reply owed is saved with the session before the turn runs, its text added
as soon as the turn ends, and cleared once sent, so a restart in between still
sends it, once: the client resumes a session that `session/list` reports as
owing one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal
import uuid

from vibe.app_server._content_text import text_block_texts
from vibe.app_server._effect_models import (
    EffectDetail,
    GenericEffectDetail,
    ShellEffectDetail,
    ShellEffectInput,
)
from vibe.app_server._session_hosts import HostedSendParams, SessionHosts
from vibe.app_server._session_message import ReplyDropReason
from vibe.app_server._session_peers import (
    MAX_MESSAGE_CHARS,
    SessionPeerError,
    SessionPeers,
)
from vibe.app_server._session_spawn import MAX_SESSION_HOPS
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    PublicCallbackEntry,
    PublicTurn,
    PublicTurnStatus,
    PublicTurnStopReason,
    UserInputCallbackDetail,
)
from vibe.app_server.protocol import (
    SessionMessageSender,
    SessionPeerListParams,
    SessionPeerSendParams,
    SessionPeerWaitingParams,
    SessionWaitingForUser,
)
from vibe.core.types import OwedReply, ReplyOutcome
from vibe.observability.logging import logger

# Long enough for the title and queue drain that follow a turn; a turn the
# session runs meanwhile does not hold the reply back.
SETTLE_SECONDS: Final = 30.0
_SETTLE_POLL_SECONDS: Final = 0.05
# A reply the client could not take is sent again for as long as the session
# stays open, waiting longer each time up to the cap.
SEND_RETRY_SECONDS: Final = 2.0
SEND_RETRY_MAX_SECONDS: Final = 60.0
# The answer is what the starter is waiting for, so it goes back whole. The cap
# only keeps a runaway answer from flooding the starter's context, and keeps the
# reply under a session message's size even if every character is escaped in
# JSON (6 bytes for `\u0000`).
MAX_REPLY_CHARS: Final = 100_000
REPLY_CUT_MARK: Final = "\n\n[Cut short. Ask the session for the part you need.]"
_IDEMPOTENCY_NAMESPACE: Final = uuid.UUID("0c6f1e9a-3f0b-4d55-9b52-6e1a4f0d7c21")


def replies_to(
    peers: SessionPeers | None, to_session_id: str, *, hosts: SessionHosts
) -> bool:
    """A host's session takes its reply through the host's own link, which
    the client's session tools (`sessionPeers`) do not gate.
    """
    if peers is None:
        return False
    return (
        hosts.of(to_session_id) is not None or peers.client_capabilities().session_peers
    )


def owed_reply(sender: str, turn_id: str, hops: int) -> OwedReply:
    return OwedReply(to_session_id=sender, turn_id=turn_id, hops=hops)


def final_message(entries: Sequence[Mapping[str, object]], turn_id: str) -> str | None:
    """The turn's last assistant text, from raw Harness history entries."""
    for entry in reversed(entries):
        if (
            entry.get("type") != "message"
            or entry.get("role") != "assistant"
            or entry.get("turnId") != turn_id
        ):
            continue
        if text := "\n\n".join(text_block_texts(entry.get("content"))).strip():
            return text
    return None


@dataclass(frozen=True, slots=True)
class ReplyRoute:
    peers: SessionPeers
    hosts: SessionHosts
    session_id: str
    sender: Callable[[], Awaitable[SessionMessageSender]]
    # True while the session is still finishing the turn's work.
    busy: Callable[[], bool]
    final_message: Callable[[str], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class ReplyDropped:
    reason: ReplyDropReason
    # The target's title, when a listing gave one.
    title: str | None


type ReplySent = Literal["delivered", "kept"] | ReplyDropped


async def retrying[T](
    attempt: Callable[[], Awaitable[T]], failure: str, session_id: str
) -> T:
    """Tried again, waiting longer each time, until it succeeds or the session
    closes. Logged once: one that never succeeds would log every minute.
    """
    delay = SEND_RETRY_SECONDS
    logged = False
    while True:
        try:
            return await attempt()
        except Exception:
            if not logged:
                logger.warning(failure, extra={"session_id": session_id}, exc_info=True)
                logged = True
        await asyncio.sleep(delay)
        delay = min(delay * 2, SEND_RETRY_MAX_SECONDS)


async def read_reply_text(
    route: ReplyRoute, turn: PublicTurn, *, stopped_by_user: bool = False
) -> str:
    """What the ended turn tells its starter."""

    async def read() -> str:
        return turn_reply_text(
            turn, await route.final_message(turn.id), stopped_by_user=stopped_by_user
        )

    return await retrying(
        read, "Failed to read a reply's text; retrying", route.session_id
    )


async def settled(route: ReplyRoute) -> None:
    """The session finished the ended turn's work, or the wait ran out."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_SECONDS
    while route.busy() and loop.time() < deadline:
        await asyncio.sleep(_SETTLE_POLL_SECONDS)


def with_question(question: str | None, text: str) -> str:
    """The question first, so the session answering reads it before the rest."""
    if question is None or text.startswith(question.strip()):
        return text
    asked = f"{question.strip()}\n\n{text}" if text else question.strip()
    return _cut_reply(asked, MAX_REPLY_CHARS)


def reply_outcome(turn: PublicTurn) -> ReplyOutcome:
    match turn.status:
        case PublicTurnStatus.FAILED:
            return "failed"
        case PublicTurnStatus.INTERRUPTED:
            return "interrupted"
        case PublicTurnStatus.COMPLETED:
            return "completed"
        case _:
            logger.warning(
                "Replied for a turn with no known end; reported as completed",
                extra={"turn_id": turn.id, "status": str(turn.status)},
            )
            return "completed"


def turn_reply_text(
    turn: PublicTurn, final_message: str | None, *, stopped_by_user: bool = False
) -> str:
    message = (final_message or "").strip()
    match turn.status:
        case PublicTurnStatus.FAILED:
            reason = turn.error.message if turn.error is not None else "unknown error"
            outcome = f"Its turn failed: {reason}"
        case PublicTurnStatus.INTERRUPTED:
            # A host's stop reaches the session through the client too, so it
            # reads as the user's.
            by = (
                "The user stopped its turn"
                if stopped_by_user
                else "Its turn was stopped"
            )
            outcome = f"{by}." if message else f"{by} before it replied."
        case _ if turn.stop_reason is PublicTurnStopReason.LIMIT:
            outcome = "Stopped at its step limit."
        case _ if turn.stop_reason is PublicTurnStopReason.LENGTH:
            outcome = "Its last answer was cut off at the output limit."
        case _ if message:
            outcome = None
        case _:
            outcome = "Finished its turn without a reply."
    text = "\n\n".join(part for part in (outcome, message) if part)
    return _cut_reply(text, MAX_REPLY_CHARS)


def _cut_reply(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(REPLY_CUT_MARK)] + REPLY_CUT_MARK


async def send_reply(route: ReplyRoute, owed: OwedReply, text: str) -> ReplySent:
    """``delivered`` once the client took it, ``ReplyDropped`` when it can
    never land. Retried for as long as the session stays open and the client
    can carry replies; ``kept`` when it no longer can, or the host holds it
    until a later open, so it stays owed for the next open.
    """
    host = route.hosts.of(owed.to_session_id)
    if host is not None:
        text = _cut_reply(text, host.max_reply_chars)
    delay = SEND_RETRY_SECONDS
    attempt = 0
    while replies_to(route.peers, owed.to_session_id, hosts=route.hosts):
        if attempt:
            await asyncio.sleep(delay)
            delay = min(delay * 2, SEND_RETRY_MAX_SECONDS)
        attempt += 1
        try:
            send = SessionPeerSendParams(
                target_session_id=owed.to_session_id,
                text=text,
                sender=await route.sender(),
                delivery="start_turn",
                hops=min(owed.hops + 1, MAX_SESSION_HOPS),
                reply=True,
                awaiting_answer=owed.question is not None,
                idempotency_key=str(
                    uuid.uuid5(
                        _IDEMPOTENCY_NAMESPACE,
                        f"{route.session_id}/{owed.turn_id}/{owed.to_session_id}",
                    )
                ),
            )
            if host is not None:
                send = HostedSendParams.of(
                    send, reply_turn_id=owed.turn_id, reply_outcome=owed.outcome
                )
            await route.peers.send_to_peer_session(send)
        except Exception as exc:
            if isinstance(exc, SessionPeerError) and exc.hold:
                logger.info(
                    "Keeping a reply the client cannot take now",
                    extra={"session_id": route.session_id, "error": str(exc)},
                )
                return "kept"
            if isinstance(exc, SessionPeerError) and (
                dropped := await _drop_reason(route.peers, owed.to_session_id, exc)
            ):
                logger.warning(
                    "Dropped a reply that cannot land",
                    extra={
                        "session_id": route.session_id,
                        "reason": dropped.reason,
                        "error": str(exc),
                    },
                )
                return dropped
            # Once: a refusal that never clears would log every minute.
            if attempt == 1:
                logger.warning(
                    "Failed to send a reply to the session that started a turn; "
                    "retrying",
                    extra={"session_id": route.session_id, "error": str(exc)},
                )
            continue
        return "delivered"
    return "kept"


def waiting_for_user(callback: PublicCallbackEntry) -> SessionWaitingForUser | None:
    """What a newly opened approval or question asks the user, in one line."""
    match callback.detail:
        case ApprovalCallbackDetail(effect=effect, reason=reason):
            kind: Literal["question", "approval"] = "approval"
            tool = effect.tool_name
            command = _command(effect)
            summary = (
                f"{effect.tool_name}: {command}"
                if command
                else effect.display.message or effect.tool_name
            )
            if reason:
                summary = f"{summary} ({reason})"
        case UserInputCallbackDetail(request=request):
            kind = "question"
            tool = None
            summary = " / ".join(question.question for question in request.questions)
        case _:
            return None
    return SessionWaitingForUser(
        kind=kind, summary=_one_line(summary, MAX_MESSAGE_CHARS), tool=tool
    )


def _one_line(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _command(effect: EffectDetail) -> str | None:
    match effect:
        case ShellEffectDetail(input=ShellEffectInput(command=command)):
            return command
        case GenericEffectDetail(input={"command": str(command)}):
            return command
        case _:
            return None


async def send_waiting(
    route: ReplyRoute, owed: OwedReply, waiting: SessionWaitingForUser
) -> bool:
    """Tells the session a reply is owed to that the turn waits on the user.
    True once told. A session takes one wait of each kind per turn: they share
    a key.
    """
    if not replies_to(route.peers, owed.to_session_id, hosts=route.hosts):
        return False
    try:
        await route.peers.tell_peer_session_waiting(
            SessionPeerWaitingParams(
                target_session_id=owed.to_session_id,
                sender=await route.sender(),
                turn_id=owed.turn_id,
                waiting=waiting,
                hops=min(owed.hops + 1, MAX_SESSION_HOPS),
                idempotency_key=str(
                    uuid.uuid5(
                        _IDEMPOTENCY_NAMESPACE,
                        f"{route.session_id}/{owed.turn_id}/{owed.to_session_id}/waiting/{waiting.kind}",
                    )
                ),
            )
        )
    except Exception:
        # Not even a refusal is final: it may be lost on the way, and the next
        # open of the session, the turn still waiting, tries once more.
        logger.warning(
            "Failed to tell the session a reply is owed to that the turn waits",
            extra={"session_id": route.session_id},
            exc_info=True,
        )
        return False
    return True


async def _drop_reason(
    peers: SessionPeers, session_id: str, error: SessionPeerError
) -> ReplyDropped | None:
    """Why no later attempt could land, if none can: the host refused it for
    good, or the session left the project or was archived.
    """
    if error.final:
        return ReplyDropped("refused", None)
    try:
        listed = await peers.list_peer_sessions(
            SessionPeerListParams(
                session_ids=[session_id],
                statuses=["working", "idle", "waiting_for_user", "failed", "archived"],
                limit=1,
            )
        )
    except SessionPeerError:
        return None
    if not listed.sessions:
        return ReplyDropped("gone", None)
    if all(session.status == "archived" for session in listed.sessions):
        return ReplyDropped("archived", listed.sessions[0].title)
    return None
