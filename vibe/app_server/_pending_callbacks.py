"""The open approvals and questions of an owner's root sessions, listed and
answered from one place (``session/pendingCallbacks/read``,
``session/pendingCallback/answer``). A client that lists them reads them again
when told its sessions' states changed (``_session_states``).

A session's own pane still shows and answers each one: this is a second place
to answer it, and the first answer wins. A session a host runs, a subagent's
callback and an archived session's are left out, as is any callback kind other
than an approval or a question.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
import logging

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._left_turns import Owner
from vibe.app_server._session_backend_port import SessionBackend, SessionBackendError
from vibe.app_server._session_hosts import SessionHosts
from vibe.app_server._settled_callbacks import SettledCallbacksStore
from vibe.app_server._time import now_ms
from vibe.app_server.models import (
    AnsweredCallbackState,
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    OpenCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicSession,
    PublicSessionState,
    UserInputCallbackDetail,
)
from vibe.app_server.protocol import (
    CallbackResult,
    CallbackResultParams,
    PendingCallbackAnswerParams,
    PendingCallbackAnswerResponse,
    PendingCallbackEntry,
    PendingCallbackRefusal,
    PendingCallbacksReadResponse,
    ProtocolErrorCode,
    SessionReadParams,
    UnansweredProcess,
)

logger = logging.getLogger(__name__)


def listed_session(session: PublicSession, hosts: SessionHosts) -> bool:
    """A root session the owner answers from the list: not one a host runs,
    and not archived.
    """
    return (
        session.parent_session_id is None
        and session.archived_at is None
        and hosts.of(session.started_by_session_id) is None
    )


def is_settled_callback(callback: PublicCallbackEntry, session_id: str) -> bool:
    return (
        callback.session_id == session_id
        and not isinstance(callback.state, OpenCallbackState)
        and isinstance(
            callback.detail, ApprovalCallbackDetail | UserInputCallbackDetail
        )
    )


def settled_entry(
    session: PublicSession,
    callback: PublicCallbackEntry,
    *,
    closed_at: int | None = None,
) -> PendingCallbackEntry:
    resolved_at = (
        closed_at
        if closed_at is not None
        else callback.updated_at or callback.created_at
    )
    return PendingCallbackEntry(
        session_id=session.id,
        title=session.title or session.preview or None,
        cwd=session.cwd,
        project=session.project,
        callback=callback,
        opened_at=callback.created_at,
        closed_at=resolved_at,
    )


def _listed_callback(callback: PublicCallbackEntry, session_id: str) -> bool:
    return (
        callback.session_id == session_id
        and isinstance(callback.state, OpenCallbackState)
        and isinstance(
            callback.detail, ApprovalCallbackDetail | UserInputCallbackDetail
        )
    )


def _entries(
    state: PublicSessionState, hosts: SessionHosts
) -> list[PendingCallbackEntry]:
    session = state.session
    if not listed_session(session, hosts):
        return []
    return [
        PendingCallbackEntry(
            session_id=session.id,
            title=session.title or session.preview or None,
            cwd=session.cwd,
            project=session.project,
            callback=callback,
            opened_at=callback.created_at,
        )
        for callback in state.active_callbacks
        if _listed_callback(callback, session.id)
    ]


async def _state(root: SessionBackend) -> PublicSessionState:
    read = await root.read(
        SessionReadParams(session_id=root.session_id, history=None, turns=None)
    )
    return read.state


def oldest_first(entries: Iterable[PendingCallbackEntry]) -> list[PendingCallbackEntry]:
    # A session runs in one process; one a process gave up meanwhile may show
    # in two answers.
    seen: set[tuple[str, str]] = set()
    once: list[PendingCallbackEntry] = []
    for entry in entries:
        key = (entry.session_id, entry.callback.callback_id)
        if key not in seen:
            seen.add(key)
            once.append(entry)
    return sorted(once, key=lambda entry: entry.opened_at)


async def read_pending_callbacks(
    roots: Mapping[str, SessionBackend], hosts: SessionHosts
) -> PendingCallbacksReadResponse:
    """The listed callbacks of ``roots``, the owner's sessions this process
    holds, by session id.
    """
    listed = await asyncio.gather(
        *(_state(root) for root in roots.values()), return_exceptions=True
    )
    entries: list[PendingCallbackEntry] = []
    for root, state in zip(roots.values(), listed, strict=True):
        if isinstance(state, BaseException):
            logger.warning("Could not read session %s", root.session_id, exc_info=state)
            continue
        entries += _entries(state, hosts)
    return PendingCallbacksReadResponse(entries=oldest_first(entries))


def _refused(reason: PendingCallbackRefusal) -> PendingCallbackAnswerResponse:
    return PendingCallbackAnswerResponse(answered=False, reason=reason)


def _fits(params: PendingCallbackAnswerParams, callback: PublicCallbackEntry) -> bool:
    output = params.output
    if output.type != params.kind:
        return False
    detail = callback.detail
    if isinstance(output, ApprovalCallbackOutput) and isinstance(
        detail, ApprovalCallbackDetail
    ):
        return output.decision.type in detail.choices
    return True


def _open_callback(
    state: PublicSessionState, callback_id: str
) -> PublicCallbackEntry | None:
    return next(
        (
            callback
            for callback in state.active_callbacks
            if callback.callback_id == callback_id
            and isinstance(callback.state, OpenCallbackState)
        ),
        None,
    )


def _refusal(
    state: PublicSessionState, hosts: SessionHosts, params: PendingCallbackAnswerParams
) -> PendingCallbackRefusal | None:
    """Why the list may not answer it now, as the list's own rule says."""
    callback = _open_callback(state, params.callback_id)
    if not listed_session(state.session, hosts) or (
        callback is not None and not _listed_callback(callback, state.session.id)
    ):
        return "not_listed"
    if callback is None:
        return "not_open"
    if callback.detail.kind != params.kind:
        return "kind_mismatch"
    if not _fits(params, callback):
        return "invalid_output"
    return None


async def answer_pending_callback(
    roots: Mapping[str, SessionBackend],
    hosts: SessionHosts,
    params: PendingCallbackAnswerParams,
    *,
    settled: SettledCallbacksStore | None = None,
    owner: Owner | None = None,
) -> PendingCallbackAnswerResponse:
    """Answers a listed callback of ``roots`` as ``callback/result`` does,
    after the same checks as the list; a refusal says why.
    """
    root = roots.get(params.session_id)
    if root is None:
        return _refused("session_not_here")
    state = await _state(root)
    refusal = _refusal(state, hosts, params)
    if refusal is not None:
        return _refused(refusal)
    callback = _open_callback(state, params.callback_id)
    try:
        result = await root.respond_to_callback(
            CallbackResultParams(
                session_id=state.session.id,
                result=CallbackResult(
                    callback_id=params.callback_id,
                    output=params.output.model_dump(mode="json", by_alias=True),
                ),
            )
        )
    except SessionBackendError:
        # Answered or ended meanwhile, else the Runtime refused this output.
        if _open_callback(await _state(root), params.callback_id) is None:
            return _refused("not_open")
        return _refused("invalid_output")
    if result.after_response is not None:
        result.after_response()
    if settled is not None and owner is not None and callback is not None:
        closed_at = now_ms()
        answered = callback.model_copy(
            update={
                "updated_at": closed_at,
                "generation_status": PublicEntryGenerationStatus.COMPLETED,
                "state": AnsweredCallbackState(output=params.output),
            }
        )
        try:
            await settled.record(
                owner, settled_entry(state.session, answered, closed_at=closed_at)
            )
        except Exception:
            logger.warning(
                "Could not record settled callback %s",
                params.callback_id,
                exc_info=True,
            )
    return PendingCallbackAnswerResponse(answered=True)


def merged_answer(
    here: PendingCallbackAnswerResponse,
    there: Iterable[PendingCallbackAnswerResponse],
    unanswered: Sequence[UnansweredProcess],
) -> PendingCallbackAnswerResponse:
    """The answer to a session ``here`` does not hold: a peer's answer first,
    then the first other refusal, else ``here``'s ``session_not_here``, which
    is only said when every peer answered: one that did not may hold it.
    """
    answers = list(there)
    held = next((answer for answer in answers if answer.answered), None) or next(
        (answer for answer in answers if answer.reason != "session_not_here"), None
    )
    if held is not None:
        return held
    if unanswered:
        raise RequestFailure(
            ProtocolErrorCode.INTERNAL_ERROR,
            "A process of this Vibe home that may hold the session did not answer",
            [process.model_dump(mode="json") for process in unanswered],
        )
    return here


__all__ = [
    "answer_pending_callback",
    "is_settled_callback",
    "listed_session",
    "merged_answer",
    "oldest_first",
    "read_pending_callbacks",
    "settled_entry",
]
