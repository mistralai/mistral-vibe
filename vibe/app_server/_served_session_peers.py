"""The session tools' requests about other sessions, answered by the app server
for any calling session, one no client holds included.

A request reaches each session where it is held (``PeerRouting``): the channel
of this process that holds it, a parked one too, answers it as its client
would; one another multiplexed process holds is asked of that process; one no
process holds is read or changed in the store. A message to a session no
process holds opens it on a channel of the process's own, as a loop reopen
does: a turn the message starts runs on there, parked.

The peers are the other sessions of the caller's project, as ``session/list``
places them, or the sessions in no project for a caller in none.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import re
from typing import Any, Final, Literal, Protocol

from vibe.app_server._dispatch import RequestFailure, SessionOpenFailure
from vibe.app_server._local_projects import (
    LocalProject,
    LocalProjectStoreUnreadable,
    stamped_project,
)
from vibe.app_server._session_backend_port import SESSION_NOT_FOUND, SessionBackendError
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server.models import (
    ArchivedSessionStatus,
    BlockedSessionStatus,
    FailedSessionStatus,
    PublicHistoryEntry,
    PublicSession,
    PublicSessionProject,
    PublicSessionState,
    RunningSessionStatus,
    SessionContentBlock,
    SessionTextContentBlock,
    TurnInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    PEER_SESSION_ARCHIVED,
    PEER_SESSION_BUSY,
    PEER_SESSION_NOT_FOUND,
    LocalProjectCloudOwner,
    PeerPullRequest,
    PeerSessionArchived,
    PeerSessionMarkedSeen,
    PeerSessionMessage,
    PeerSessionNotArchived,
    PeerSessionNotMarkedSeen,
    PeerSessionNotPinned,
    PeerSessionNotRestored,
    PeerSessionPinned,
    PeerSessionRestored,
    PeerSessionStatus,
    PeerSessionSummary,
    ProtocolErrorCode,
    PublicSessionArtifact,
    SessionArchiveParams,
    SessionArchiveResponse,
    SessionHistoryListResponse,
    SessionListParams,
    SessionListResponse,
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
    TurnEnqueueParams,
    TurnEnqueueResponse,
)
from vibe.observability.logging import logger

# A session can change hands while a request looks for it: held, then closed.
# A message waits longer, for a process still opening its target, which
# answers once it has; other requests answer busy after one retry.
_ROUTE_ATTEMPTS: Final = 2
_SEND_ROUTE_ATTEMPTS: Final = 60
_ROUTE_RETRY_S: Final = 1.0
# A listing shows a session still opening as such rather than wait out its
# attach.
_LIVE_STATUS_READ_S: Final = 3.0
_OPENING: Final = "Opening"
_HISTORY_PAGE: Final = 200
_TOOL_CALL_LINE_CHARS: Final = 200
_LISTING_LIMIT: Final = 500
_HELD_ELSEWHERE: Final = "Open in another process"
_ARCHIVED: Final = (
    "That session is archived. Restore it with `restore_sessions` first if the "
    "user wants it back."
)
_WHITESPACE: Final = re.compile(r"\s+")


class PeerHeldElsewhere(Exception):
    """Another process holds the session and could not be asked about it."""

    def __init__(self, process_id: int | None) -> None:
        self.process_id = process_id
        super().__init__(f"Session held by process {process_id}")


class PeerAnswerLost(Exception):
    """The process holding the session took the request, then never answered:
    it may have acted on it.
    """

    def __init__(self, process_id: int) -> None:
        self.process_id = process_id
        super().__init__(f"Process {process_id} did not answer")


class PeerRouting(Protocol):
    """How the caller's channel reaches sessions, wherever they are held."""

    @property
    def caller_session_id(self) -> str: ...

    def account(self) -> LocalProjectCloudOwner | None: ...

    def projects(self) -> Sequence[LocalProject]: ...

    async def list(self, params: SessionListParams) -> SessionListResponse: ...

    async def changed(self, session_id: str) -> None:
        """Tell the process's clients that ``session_id`` changed."""
        ...

    async def successors_of(self, session_ids: Sequence[str]) -> dict[str, list[str]]:
        """Each of ``session_ids``, then each conversation a ``/clear`` started
        from it, as far as they exist.
        """
        ...

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Answered by whichever process holds the session open; None when
        none does. Raises ``PeerHeldElsewhere`` when the one holding it could
        not be asked.
        """
        ...

    async def stored(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Answered from the store, as a channel with no session answers it."""
        ...

    async def open_and_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Opened on a channel of the process's own, then asked; None where
        the process cannot open sessions itself.
        """
        ...

    async def leave(self, session_id: str, enqueue: dict[str, Any]) -> bool:
        """Kept with a session no process can open, as the enqueue request,
        queued at its next open; False where the host keeps no such message.
        """
        ...


@dataclass(frozen=True, slots=True)
class _Scope:
    projects: list[PublicSessionProject] | None
    account: LocalProjectCloudOwner | None

    def listing(self, **params: Any) -> SessionListParams:
        if self.projects is not None:
            return SessionListParams(projects=self.projects, **params)
        return SessionListParams(projectless=True, account=self.account, **params)


@dataclass(frozen=True, slots=True)
class _HistoryPage:
    """A page of a session's history, oldest first: the cursor that read it
    (None for the latest page) and the one that reads the page before it.
    """

    cursor: str | None
    entries: Sequence[PublicHistoryEntry]
    older: str | None

    def holds(self, entry_id: str) -> bool:
        return any(entry.id == entry_id for entry in self.entries)

    def index_of(self, entry_id: str) -> int:
        return next(i for i, entry in enumerate(self.entries) if entry.id == entry_id)


class _CursorRefused(Exception):
    """The session's answerer cannot read a history cursor."""


# `stale_cursor`: the cursor is from another session, an earlier open of this
# one, history a rewind removed, or an open session's holder while the store
# answers. `invalid_params`: a cursor the answerer cannot read at all.
_CURSOR_REFUSALS: Final = frozenset({
    ProtocolErrorCode.STALE_CURSOR,
    ProtocolErrorCode.INVALID_PARAMS,
})


@dataclass(frozen=True, slots=True)
class _Status:
    status: PeerSessionStatus
    detail: str | None = None
    queued: int = 0


@dataclass(frozen=True)
class _Resolved:
    found: dict[str, PublicSession]
    page: SessionListResponse


class ServedSessionPeers:
    def __init__(self, routing: PeerRouting) -> None:
        self._routing = routing

    async def list(self, params: SessionPeerListParams) -> SessionPeerListResponse:
        caller = self._routing.caller_session_id
        scope = await self._scope()
        asked = (
            None
            if params.session_ids is None
            else [
                session_id
                for session_id in dict.fromkeys(params.session_ids)
                if session_id != caller
            ]
        )
        if asked == []:
            return SessionPeerListResponse(sessions=[])

        def listed(status: PeerSessionStatus) -> bool:
            if params.statuses is not None:
                return status in params.statuses
            # A session the user archived is done with unless asked for.
            return asked is not None or status != "archived"

        if asked is not None:
            resolved = await self._resolved(scope, asked, include=["pullRequests"])
            page = resolved.page
            found = {
                session.id: session
                for session in resolved.found.values()
                if session.id != caller
            }
            statuses = await self._statuses(list(found.values()))
            kept = [
                session_id
                for session_id, item in found.items()
                if listed(statuses[item.id].status)
            ]
            ids, next_cursor = _paginate(kept, params.cursor, params.limit)
            return SessionPeerListResponse(
                sessions=[
                    _summary(
                        found[session_id], statuses[session_id], page.pull_requests
                    )
                    for session_id in ids
                ],
                next_cursor=next_cursor,
                not_found=[i for i in asked if i not in resolved.found],
                caller_ids=[
                    i
                    for i in asked
                    if i in resolved.found and resolved.found[i].id == caller
                ],
            )
        sessions: list[PeerSessionSummary] = []
        cursor = params.cursor
        next_cursor: str | None = None
        while True:
            try:
                page = await self._routing.list(
                    scope.listing(
                        cursor=cursor,
                        limit=min(params.limit - len(sessions), _LISTING_LIMIT),
                        include_archived=params.statuses is not None
                        and "archived" in params.statuses,
                        exclude_session_ids=[caller],
                        include=["pullRequests"],
                        order="bumped",
                    )
                )
            except (RequestFailure, SessionBackendError) as exc:
                if cursor is None or exc.code is not ProtocolErrorCode.INVALID_PARAMS:
                    raise
                raise SessionPeerError(
                    "That cursor is no longer valid. List again without a cursor."
                ) from exc
            cleared = await self._cleared(scope, page.items)
            items = [item for item in page.items if item.id not in cleared]
            statuses = await self._statuses(items)
            sessions.extend(
                _summary(item, statuses[item.id], page.pull_requests)
                for item in items
                if listed(statuses[item.id].status)
            )
            next_cursor = page.next_cursor
            cursor = next_cursor
            if next_cursor is None or len(sessions) >= params.limit:
                break
        return SessionPeerListResponse(sessions=sessions, next_cursor=next_cursor)

    async def read(self, params: SessionPeerReadParams) -> SessionPeerReadResponse:
        target = (await self._peer(params.target_session_id)).id
        start = _decode_cursor(params.cursor) if params.cursor else None
        if params.cursor and start is None:
            raise _stale_read_cursor()
        page_cursor, before = start if start is not None else (None, None)
        state, held = await self._read_state(target)
        latest = _HistoryPage(None, state.history or [], state.history_before_cursor)
        if params.message_id is not None:
            messages = [await self._rest_of(target, params, latest=latest)]
            next_cursor = None
        else:
            page = (
                latest
                if before is None
                else await self._page_holding(
                    target, before, cursor=page_cursor, latest=latest
                )
            )
            taken, has_older = await self._messages(target, page, before, params)
            messages = [message for _, _, message in taken]
            next_cursor = (
                _encode_cursor(taken[0][0], taken[0][1])
                if taken and has_older
                else None
            )
        status = held or _stored_status(state.session.archived_at)
        return SessionPeerReadResponse(
            session_id=target,
            title=_title(state.session),
            status=status.status,
            status_detail=status.detail,
            queued_messages=status.queued,
            is_unseen=state.session.is_unseen,
            messages=messages,
            next_cursor=next_cursor,
        )

    async def _rest_of(
        self, target: str, params: SessionPeerReadParams, *, latest: _HistoryPage
    ) -> PeerSessionMessage:
        """The message ``params.message_id`` names, from ``params.offset``.

        Its ID is a cursor to the page that held it, so its page is found as a
        read's is: again from the latest page back when that page moved.
        """
        assert params.message_id is not None
        found = _decode_cursor(params.message_id)
        if found is None:
            raise _unknown_message()
        page_cursor, entry_id = found
        page = await self._page_holding(
            target,
            entry_id,
            cursor=page_cursor,
            latest=latest,
            missing=_unknown_message,
        )
        entry = page.entries[page.index_of(entry_id)].model_dump(
            mode="json", by_alias=True
        )
        text = _message_text(entry)
        if text is None:
            raise _unknown_message()
        if params.offset >= len(text):
            raise SessionPeerError(
                f"That message has {len(text)} characters: give an offset below it."
            )
        return _chunk(
            entry["role"],
            text,
            offset=params.offset,
            max_chars=params.max_message_chars,
            message_id=params.message_id,
        )

    async def _messages(
        self,
        target: str,
        page: _HistoryPage,
        before: str | None,
        params: SessionPeerReadParams,
    ) -> tuple[list[tuple[str | None, str, PeerSessionMessage]], bool]:
        """The latest ``params.limit`` messages from ``page`` back, before the
        entry ``before`` when set; and whether older ones remain.
        """
        collected: list[tuple[str | None, str, PeerSessionMessage]] = []
        seen_ids: set[str] = set()
        visited: set[str | None] = {page.cursor}
        from_store = False
        while True:
            history = page.entries
            # Pages can overlap at their edge: a page ends before the entry the
            # newer one starts with.
            if before is not None and page.holds(before):
                history = history[: page.index_of(before)]
            entries = [
                entry.model_dump(mode="json", by_alias=True)
                for entry in history
                # One entry per ID: pages can repeat entries past the cut, as
                # a goal notice that spans their edge.
                if entry.id not in seen_ids
            ]
            seen_ids.update(entry["id"] for entry in entries)
            collected[:0] = [
                (page.cursor, entry_id, message)
                for entry_id, message in _peer_messages(
                    entries,
                    params.include_tool_calls,
                    params.max_message_chars,
                    page_cursor=page.cursor,
                )
            ]
            # A cursor already read ends the history, as one naming its own
            # page does: a backend whose cursors cycle cannot spin the read.
            if (
                page.older is None
                or page.older in visited
                or len(collected) > params.limit
            ):
                break
            visited.add(page.older)
            before = page.entries[0].id if page.entries else before
            try:
                page = await self._history_page(
                    target, page.older, from_store=from_store
                )
            except _CursorRefused:
                if from_store or before is None:
                    raise _stale_read_cursor() from None
                # The answerer's cursor does not read where the older page is:
                # page on from the store's own cursors.
                from_store = True
                page = await self._page_holding(target, before, from_store=True)
                # The store's cursors are its own: one may equal the refused one.
                visited = {page.cursor}
        taken = collected[-params.limit :]
        has_older = len(collected) > params.limit or (
            page.older is not None and page.older not in visited
        )
        return taken, has_older

    async def send(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        target = params.target_session_id
        session = await self._peer(target)
        if session.id == self._routing.caller_session_id:
            raise SessionPeerError("This is the current session. Do the work here.")
        if session.archived_at is not None:
            raise SessionPeerError(_ARCHIVED, reason=PEER_SESSION_ARCHIVED)
        current = session.id
        content: list[SessionContentBlock] = [SessionTextContentBlock(text=params.text)]
        entries: list[TurnInputEntry] = [
            TurnUserInputEntry(entry_id=params.idempotency_key, content=content)
        ]
        enqueue = TurnEnqueueParams(
            session_id=current,
            idempotency_key=params.idempotency_key,
            entries=entries,
            sender=params.sender,
            delivery=params.delivery,
            hops=params.hops,
            reply=params.reply,
            awaiting_answer=params.awaiting_answer,
            report=params.report,
        )
        try:
            answer = await self._at(
                current,
                "session/turn/enqueue",
                enqueue.model_dump(mode="json", by_alias=True),
                opens=True,
                opening=opening,
            )
        except SessionPeerError as exc:
            if not exc.open_failed:
                raise
            if not await self._kept_for_next_open(
                enqueue.model_dump(mode="json", by_alias=True), current, exc
            ):
                raise
            return SessionPeerSendResponse(
                session_id=current,
                title=_title(session),
                queued=True,
                stored=True,
                open_error=str(exc),
            )
        return SessionPeerSendResponse(
            session_id=current,
            title=_title(session),
            queued=TurnEnqueueResponse.model_validate(answer).waits,
        )

    async def _kept_for_next_open(
        self, enqueue: dict[str, Any], session_id: str, failure: SessionPeerError
    ) -> bool:
        """A message is refused only for a session that is archived or gone:
        one that cannot be opened now keeps it, queued at its next open. A
        reply, or an answer a session waits for, is not kept: its sender keeps
        it owed and sends it again until the session opens, and the turn it
        starts there is the point of it.
        """
        if enqueue.get("reply") or enqueue.get("awaitingAnswer"):
            return False
        try:
            kept = await self._routing.leave(session_id, enqueue)
        except (RequestFailure, SessionBackendError) as exc:
            if _is_held(exc):
                raise SessionPeerError(
                    "That session is open in another app, so it could not be "
                    "reached. Try again shortly, or tell the user.",
                    reason=PEER_SESSION_BUSY,
                ) from exc
            refusal = _refused(exc)
            if refusal.reason is None:
                raise SessionPeerError(
                    f"{refusal} It could not be opened either: {failure}"
                ) from exc
            raise refusal from exc
        except OSError as exc:
            logger.warning(
                "Could not keep a message for session %s", session_id, exc_info=exc
            )
            return False
        if not kept:
            return False
        logger.warning(
            "Kept a message for session %s, which could not be opened: %s",
            session_id,
            failure,
        )
        with suppress(Exception):
            await self._routing.changed(session_id)
        return True

    async def archive(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        caller = self._routing.caller_session_id

        async def archive(session: PublicSession) -> None:
            if session.id == caller and (
                (await self._statuses([session]))[caller].status
                in {"working", "waiting_for_user"}
            ):
                # Its own turn would wait for itself to end.
                raise SessionPeerError(
                    "This session archives itself only once its turn ends: "
                    "leave `session_ids` out to ask for that."
                )
            answer = await self._at(
                session.id,
                "session/archive",
                SessionArchiveParams(
                    session_id=session.id,
                    archived=True,
                    require_idle=True,
                    include_started_sessions=params.include_started_sessions,
                ).model_dump(mode="json", by_alias=True),
            )
            started = SessionArchiveResponse.model_validate(answer).started_sessions
            for started_id in started.archived if started is not None else ():
                await self._routing.changed(started_id)

        changed, failed = await self._on_each(
            params.session_ids, archive, caller_included=True
        )
        return SessionPeerArchiveResponse(
            archived=[
                PeerSessionArchived(session_id=s.id, title=_title(s)) for s in changed
            ],
            failed=[PeerSessionNotArchived(session_id=i, error=e) for i, e in failed],
        )

    async def restore(
        self, params: SessionPeerRestoreParams
    ) -> SessionPeerRestoreResponse:
        async def restore(session: PublicSession) -> None:
            await self._at(
                session.id,
                "session/archive",
                {"sessionId": session.id, "archived": False},
            )

        changed, failed = await self._on_each(params.session_ids, restore)
        return SessionPeerRestoreResponse(
            restored=[
                PeerSessionRestored(session_id=s.id, title=_title(s)) for s in changed
            ],
            failed=[PeerSessionNotRestored(session_id=i, error=e) for i, e in failed],
        )

    async def rename(
        self, params: SessionPeerRenameParams
    ) -> SessionPeerRenameResponse:
        session_id = params.session_id
        if session_id != self._routing.caller_session_id:
            session_id = (await self._peer(session_id)).id
        answer = await self._at(
            session_id,
            "session/rename",
            {"sessionId": session_id, "title": params.title},
        )
        return SessionPeerRenameResponse(session_id=session_id, title=answer["title"])

    async def mark_seen(
        self, params: SessionPeerMarkSeenParams
    ) -> SessionPeerMarkSeenResponse:
        caller = self._routing.caller_session_id

        async def mark(session: PublicSession) -> None:
            if session.id == caller:
                raise SessionPeerError(
                    "This is the current session; the user is already looking at it."
                )
            status = (await self._statuses([session]))[session.id].status
            if (refusal := _mark_seen_refusal(status)) is not None:
                raise SessionPeerError(refusal)
            await self._at(session.id, "session/markAsSeen", {"sessionId": session.id})

        changed, failed = await self._on_each(params.session_ids, mark)
        return SessionPeerMarkSeenResponse(
            marked=[
                PeerSessionMarkedSeen(session_id=s.id, title=_title(s)) for s in changed
            ],
            failed=[PeerSessionNotMarkedSeen(session_id=i, error=e) for i, e in failed],
        )

    async def pin(self, params: SessionPeerPinParams) -> SessionPeerPinResponse:
        pinned: dict[str, int | None] = {}

        async def pin(session: PublicSession) -> None:
            answer = await self._at(
                session.id,
                "session/pin",
                {"sessionId": session.id, "pinned": params.pinned},
            )
            pinned[session.id] = answer.get("pinnedAt")

        changed, failed = await self._on_each(
            params.session_ids, pin, caller_included=True
        )
        return SessionPeerPinResponse(
            sessions=[
                PeerSessionPinned(
                    session_id=s.id, title=_title(s), pinned_at=_iso(pinned.get(s.id))
                )
                for s in changed
            ],
            failed=[PeerSessionNotPinned(session_id=i, error=e) for i, e in failed],
        )

    async def _scope(self) -> _Scope:
        caller = self._routing.caller_session_id
        listed = await self._routing.list(
            SessionListParams(
                exclude_session_ids=[caller], include_archived=True, limit=1
            )
        )
        stamp = (listed.excluded_session_projects or {}).get(caller)
        project = None
        if stamp is not None and stamp.kind != "none" and stamp.id is not None:
            try:
                projects = self._routing.projects()
            except LocalProjectStoreUnreadable as exc:
                raise SessionPeerError(
                    "This session's project could not be read, so its sessions "
                    "cannot be reached. Tell the user."
                ) from exc
            project = stamped_project(projects, stamp.kind, stamp.id)
        if project is None:
            return _Scope(projects=None, account=self._routing.account())
        stamps = [PublicSessionProject(kind="local", id=project.id)]
        if project.cloud is not None and project.cloud.state == "backed":
            stamps.append(
                PublicSessionProject(kind="cloud", id=project.cloud.project_id)
            )
        return _Scope(projects=stamps, account=None)

    async def _peers(self, session_ids: Sequence[str]) -> dict[str, PublicSession]:
        """Those of ``session_ids`` in the caller's project."""
        if not session_ids:
            return {}
        return (await self._resolved(await self._scope(), session_ids)).found

    async def _peer(self, session_id: str) -> PublicSession:
        session = (await self._peers([session_id])).get(session_id)
        if session is None:
            raise _not_found(session_id)
        return session

    async def _on_each(
        self,
        session_ids: Sequence[str],
        act: Callable[[PublicSession], Awaitable[None]],
        *,
        caller_included: bool = False,
    ) -> tuple[list[PublicSession], list[tuple[str, str]]]:
        """Acts once on each session named, by whichever of its ids: one
        refused or failing is reported with its error, and the others still go
        through.
        """
        caller = self._routing.caller_session_id
        session_ids = list(dict.fromkeys(session_ids))
        peers = (await self._resolved(await self._scope(), session_ids)).found
        if caller_included and caller in session_ids and caller not in peers:
            peers |= await self._own_session()

        async def one(session_id: str) -> PublicSession | str:
            session = peers.get(session_id)
            if session is None:
                return str(_not_found(session_id))
            try:
                await act(session)
            except SessionPeerError as exc:
                return str(exc)
            return session

        first = {}
        for session_id in session_ids:
            session = peers.get(session_id)
            first.setdefault(session.id if session else session_id, session_id)
        session_ids = list(first.values())
        outcomes = await asyncio.gather(
            *(one(session_id) for session_id in session_ids)
        )
        changed = [o for o in outcomes if isinstance(o, PublicSession)]
        failed = [
            (session_id, outcome)
            for session_id, outcome in zip(session_ids, outcomes, strict=True)
            if isinstance(outcome, str)
        ]
        return changed, failed

    async def _resolved(
        self,
        scope: _Scope,
        session_ids: Sequence[str],
        include: list[str] | None = None,
    ) -> _Resolved:
        """By each of ``session_ids`` in the caller's project, the newest
        conversation a ``/clear`` started from it.
        """
        asked = list(dict.fromkeys(session_ids))
        successors = await self._routing.successors_of(asked)
        chains = [successors[session_id] for session_id in asked]
        candidates = list(dict.fromkeys(i for chain in chains for i in chain))
        page = await self._routing.list(
            scope.listing(
                session_ids=candidates,
                include_archived=True,
                limit=min(max(len(candidates), 1), _LISTING_LIMIT),
                **({"include": include} if include else {}),
            )
        )
        by_id = {item.id: item for item in page.items}
        found: dict[str, PublicSession] = {}
        for session_id, chain in zip(asked, chains, strict=True):
            session = next((by_id[i] for i in reversed(chain) if i in by_id), None)
            if session is not None:
                found[session_id] = session
        return _Resolved(found=found, page=page)

    async def _cleared(
        self, scope: _Scope, sessions: Sequence[PublicSession]
    ) -> set[str]:
        """Those of ``sessions`` a ``/clear`` continued in another of the
        caller's project: the newer conversation stands for them there, as
        ``_resolved`` reaches it by their ids.
        """
        if not sessions:
            return set()
        successors = await self._routing.successors_of([s.id for s in sessions])
        later = {
            session.id: successors[session.id][1:]
            for session in sessions
            if len(successors[session.id]) > 1
        }
        if not later:
            return set()
        candidates = list(dict.fromkeys(i for chain in later.values() for i in chain))
        page = await self._routing.list(
            scope.listing(
                session_ids=candidates,
                include_archived=True,
                limit=min(len(candidates), _LISTING_LIMIT),
            )
        )
        listed = {item.id for item in page.items}
        return {
            session_id
            for session_id, chain in later.items()
            if any(i in listed for i in chain)
        }

    async def _own_session(self) -> dict[str, PublicSession]:
        caller = self._routing.caller_session_id
        page = await self._routing.list(
            SessionListParams(session_ids=[caller], include_archived=True, limit=1)
        )
        return {item.id: item for item in page.items}

    async def _at(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        opens: bool = False,
        opening: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """``method`` answered where the session is held; with ``opens``, a
        session no process holds is opened for it, and ``opening`` is set
        first.
        """
        try:
            for attempt in range(_SEND_ROUTE_ATTEMPTS if opens else _ROUTE_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(_ROUTE_RETRY_S)
                answered = await self._routing.held(session_id, method, params)
                if answered is not None:
                    await self._routing.changed(session_id)
                    return answered
                try:
                    if not opens:
                        stored = await self._routing.stored(method, params)
                        await self._routing.changed(session_id)
                        return stored
                    if opening is not None:
                        opening.set()
                    opened = await self._routing.open_and_request(
                        session_id, method, params
                    )
                except (RequestFailure, SessionBackendError) as exc:
                    # Opened meanwhile elsewhere: ask its holder.
                    if not _is_held(exc):
                        raise
                    if opening is not None:
                        opening.clear()
                    continue
                if opened is None:
                    raise SessionPeerError(
                        "That session is not open, and this app cannot open it "
                        "for the message. Tell the user.",
                        open_failed=True,
                    )
                await self._routing.changed(session_id)
                return opened
            raise PeerHeldElsewhere(None)
        except PeerAnswerLost as exc:
            raise SessionPeerError(
                "The app holding that session took the request but did not "
                "confirm it, so it may or may not have been applied. Read the "
                "session before trying again.",
                process_id=exc.process_id,
                outcome_unknown=True,
            ) from exc
        except PeerHeldElsewhere as exc:
            raise SessionPeerError(
                "That session is open in another app, so it could not be reached. "
                "Try again shortly, or tell the user.",
                reason=PEER_SESSION_BUSY,
                process_id=exc.process_id,
            ) from exc
        except (RequestFailure, SessionBackendError) as exc:
            raise _refused(exc) from exc

    async def _read_state(
        self, session_id: str, *, from_store: bool = False
    ) -> tuple[PublicSessionState, _Status | None]:
        """The session as its holder has it, or as stored, with its latest
        history page; and its status when a process holds it.
        """
        params = {
            "sessionId": session_id,
            "history": {"limit": _HISTORY_PAGE},
            "turns": None,
        }
        try:
            answer, holder = await self._held_or_stored(
                session_id, "session/read", params, from_store=from_store
            )
        except (RequestFailure, SessionBackendError) as exc:
            raise _refused(exc) from exc
        state = PublicSessionState.model_validate(answer["state"])
        match holder:
            case "elsewhere":
                return state, _Status("working", _HELD_ELSEWHERE)
            case "here":
                return state, _live_status(state)
            case "none":
                return state, None

    async def _history_page(
        self, session_id: str, cursor: str, *, from_store: bool = False
    ) -> _HistoryPage:
        """The page of history ``cursor`` reads, older than what it was handed
        out with. ``session/read`` answers only the latest page: older pages come
        from ``session/history/list``. Raises ``_CursorRefused`` when the
        answerer cannot read ``cursor``.
        """
        params = {
            "sessionId": session_id,
            "page": {"cursor": cursor, "limit": _HISTORY_PAGE, "direction": "backward"},
        }
        try:
            answer, _ = await self._held_or_stored(
                session_id, "session/history/list", params, from_store=from_store
            )
        except (RequestFailure, SessionBackendError) as exc:
            if exc.code is ProtocolErrorCode.INVALID_PARAMS:
                # Not a stale cursor: a request shape the answerer refuses
                # would otherwise only show as slower reads from the store.
                logger.warning(
                    "session/history/list refused a read_session page: %s", exc
                )
            if exc.code in _CURSOR_REFUSALS:
                raise _CursorRefused from exc
            raise _refused(exc) from exc
        page = SessionHistoryListResponse.model_validate(answer)
        if not page.items:
            # A page a cursor reads holds at least one entry: the store answers
            # an empty one for a cursor it does not find.
            raise _CursorRefused
        return _HistoryPage(cursor, page.items, page.next_cursor)

    async def _page_holding(
        self,
        session_id: str,
        entry_id: str,
        *,
        cursor: str | None = None,
        latest: _HistoryPage | None = None,
        from_store: bool = False,
        missing: Callable[[], SessionPeerError] = lambda: _stale_read_cursor(),
    ) -> _HistoryPage:
        """The page of history that holds the entry ``entry_id``: the one
        ``cursor`` reads while it still does, else found again from the latest
        page back. ``missing`` is the error when no page holds it.

        A cursor goes stale when the session it came from is released, rewound
        or opened again; the cursors of an open session's holder also do not
        read in the store, where the session's older pages come from when its
        holder is an app that does not answer them. Once a holder's cursor is
        refused, the search starts again from the store's own latest page.
        """
        if cursor is not None:
            with suppress(_CursorRefused):
                page = await self._history_page(
                    session_id, cursor, from_store=from_store
                )
                if page.holds(entry_id):
                    return page
        if latest is None:
            state, _ = await self._read_state(session_id, from_store=from_store)
            latest = _HistoryPage(
                None, state.history or [], state.history_before_cursor
            )
        page = latest
        visited: set[str | None] = {page.cursor}
        while not page.holds(entry_id):
            if page.older is None or page.older in visited:
                raise missing()
            visited.add(page.older)
            try:
                page = await self._history_page(
                    session_id, page.older, from_store=from_store
                )
            except _CursorRefused:
                if from_store:
                    raise missing() from None
                return await self._page_holding(
                    session_id, entry_id, from_store=True, missing=missing
                )
        return page

    async def _held_or_stored(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        from_store: bool = False,
    ) -> tuple[dict[str, Any], Literal["here", "elsewhere", "none"]]:
        """``method`` answered by the session's holder, or by the store when no
        process holds it, its holder cannot be asked, or ``from_store``; and
        which of the two answered.
        """
        if from_store:
            return await self._routing.stored(method, params), "none"
        try:
            held = await self._routing.held(session_id, method, params)
        except PeerHeldElsewhere:
            # Its holder cannot be asked: the store has what it last saved.
            return await self._routing.stored(method, params), "elsewhere"
        except PeerAnswerLost as exc:
            raise SessionPeerError(
                "The app holding that session did not answer. Try again shortly."
            ) from exc
        if held is not None:
            return held, "here"
        return await self._routing.stored(method, params), "none"

    async def _statuses(self, sessions: Sequence[PublicSession]) -> dict[str, _Status]:
        async def status(session: PublicSession) -> _Status:
            if session.archived_at is not None:
                return _stored_status(session.archived_at)
            try:
                async with asyncio.timeout(_LIVE_STATUS_READ_S):
                    held = await self._routing.held(
                        session.id,
                        "session/read",
                        {"sessionId": session.id, "history": None, "turns": None},
                    )
            except (PeerHeldElsewhere, PeerAnswerLost):
                return _Status("working", _HELD_ELSEWHERE)
            except TimeoutError:
                return _Status("working", _OPENING)
            except (RequestFailure, SessionBackendError):
                return _stored_status(None)
            if held is None:
                return _stored_status(None)
            return _live_status(PublicSessionState.model_validate(held["state"]))

        found = await asyncio.gather(*(status(session) for session in sessions))
        return {
            session.id: result for session, result in zip(sessions, found, strict=True)
        }


def _is_held(exc: RequestFailure | SessionBackendError) -> bool:
    """Another process holds the session's lease."""
    return (
        exc.code is ProtocolErrorCode.CONFLICT
        and isinstance(exc.data, dict)
        and exc.data.get("harnessCode") == "session_busy"
    )


def _refused(exc: RequestFailure | SessionBackendError) -> SessionPeerError:
    """The tool error for a refusal the server decided; any other failure reads
    as it came.
    """
    # A refusal the session's runtime makes for good (`NOT_IMPLEMENTED`: saved
    # by a runtime this build cannot open) is not an open that may work later.
    opening = (
        isinstance(exc, SessionOpenFailure)
        and exc.code is not ProtocolErrorCode.NOT_IMPLEMENTED
    )
    if exc.code is ProtocolErrorCode.NOT_FOUND:
        missing = (
            isinstance(exc.data, dict)
            and exc.data.get("harnessCode") == SESSION_NOT_FOUND
        )
        return SessionPeerError(
            str(exc),
            reason=PEER_SESSION_NOT_FOUND if missing else None,
            open_failed=opening and not missing,
        )
    if exc.code is not ProtocolErrorCode.CONFLICT:
        return SessionPeerError(str(exc), open_failed=opening)
    refusal = exc.data.get("refusal") if isinstance(exc.data, dict) else None
    if refusal == "archived":
        return SessionPeerError(_ARCHIVED, reason=PEER_SESSION_ARCHIVED)
    if refusal == "busy":
        return SessionPeerError(
            "That session is working, has queued messages or waits for the user. "
            "Tell the user, who can archive it once it is done."
        )
    if refusal == "paused":
        return SessionPeerError(
            "That session's queue is paused, so the message would not run. Tell "
            "the user, who can resume it."
        )
    return SessionPeerError(
        f"That session cannot take it right now ({exc}). Try again shortly.",
        open_failed=opening,
    )


def _not_found(session_id: str) -> SessionPeerError:
    return SessionPeerError(
        f"There is no session {session_id} in this project. Call list_sessions "
        "to find it.",
        reason=PEER_SESSION_NOT_FOUND,
    )


def _stale_read_cursor() -> SessionPeerError:
    return SessionPeerError(
        "That cursor is not in this session's history. Read it again without one."
    )


def _unknown_message() -> SessionPeerError:
    # A session an older Vibe saved gives its messages new IDs on each read: an
    # ID from one read never names a message in the next.
    return SessionPeerError(
        "That message_id is not in this session's history now: the session was "
        "rewound, or an older Vibe saved it and its messages get new ids on each "
        "read. Read the session again without one: if this message's new id fails "
        "too, the rest of it cannot be read."
    )


def _mark_seen_refusal(status: PeerSessionStatus) -> str | None:
    """A session working or waiting for the user keeps its unread mark: the
    user has yet to see what it does or asks.
    """
    if status == "working":
        return "That session is still working; mark it once it is done."
    if status == "waiting_for_user":
        return "That session waits for the user, who must see it."
    return None


def _stored_status(archived_at: int | None) -> _Status:
    """A session no process holds runs nothing, whatever it last saved."""
    return _Status("archived" if archived_at is not None else "idle")


def live_peer_status(state: PublicSessionState) -> PeerSessionStatus:
    """The status of a session open in the process, as the session tools
    list it.
    """
    return _live_status(state).status


def _live_status(state: PublicSessionState) -> _Status:
    queued = len(state.turn_queue.items)
    if state.session.archived_at is not None:
        return _Status("archived", queued=queued)
    status = state.session.status
    if isinstance(status, FailedSessionStatus):
        return _Status("failed", status.message, queued)
    if isinstance(status, RunningSessionStatus):
        return _Status("working", queued=queued)
    if isinstance(status, BlockedSessionStatus):
        return _Status("waiting_for_user", status.reason, queued)
    if isinstance(status, ArchivedSessionStatus):
        return _Status("archived", queued=queued)
    return _Status("idle", queued=queued)


def _summary(
    session: PublicSession,
    status: _Status,
    pull_requests: Mapping[str, list[PublicSessionArtifact]] | None,
) -> PeerSessionSummary:
    return PeerSessionSummary(
        session_id=session.id,
        title=_title(session),
        status=status.status,
        status_detail=status.detail,
        updated_at=_iso(session.bumped_at),
        cwd=session.cwd,
        started_by_session_id=session.started_by_session_id,
        queued_messages=status.queued,
        is_unseen=session.is_unseen,
        pinned_at=_iso(session.pinned_at),
        pull_requests=[
            _pull_request(artifact)
            for artifact in (pull_requests or {}).get(session.id, [])
        ],
    )


def _pull_request(artifact: PublicSessionArtifact) -> PeerPullRequest:
    details = artifact.details
    number = None
    if details is not None:
        number = getattr(details, "pull_request_number", None) or getattr(
            details, "merge_request_iid", None
        )
    return PeerPullRequest(
        url=artifact.external_url,
        title=artifact.display_title,
        number=number,
        state=None if details is None else details.state,
        checks=None if details is None else details.checks_status,
        review=None if details is None else details.review_decision,
        merge=None if details is None else details.merge_status,
        source_branch=None if details is None else details.source_branch,
        target_branch=None if details is None else details.target_branch,
    )


def _title(session: PublicSession) -> str | None:
    return session.title or session.preview or None


def _iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    at = datetime.fromtimestamp(ms / 1000, UTC)
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"


def _paginate(
    session_ids: list[str], cursor: str | None, limit: int
) -> tuple[list[str], str | None]:
    start = 0
    if cursor is not None:
        after = _decode_text(cursor)
        index = next(
            (i for i, session_id in enumerate(session_ids) if session_id == after), None
        )
        if index is None:
            raise SessionPeerError(
                "That cursor is no longer valid. List again without a cursor."
            )
        start = index + 1
    page = session_ids[start : start + limit]
    more = start + limit < len(session_ids)
    return page, (_encode_text(page[-1]) if more and page else None)


def _peer_messages(
    entries: Sequence[Mapping[str, Any]],
    include_tool_calls: bool,
    max_chars: int,
    *,
    page_cursor: str | None,
) -> list[tuple[str, PeerSessionMessage]]:
    """Its user and assistant messages, oldest first, each with the history
    entry it comes from, and a line per tool call when asked. A message cut at
    ``max_chars`` carries the ID that reads its rest: a cursor to its entry
    on the page ``page_cursor`` reads.
    """
    messages: list[tuple[str, PeerSessionMessage]] = []
    for entry in entries:
        if entry.get("type") == "effect":
            if include_tool_calls:
                messages.append((
                    entry["id"],
                    PeerSessionMessage(role="tool", text=_tool_call_line(entry)),
                ))
            continue
        text = _message_text(entry)
        if text is not None:
            messages.append((
                entry["id"],
                _chunk(
                    entry["role"],
                    text,
                    offset=0,
                    max_chars=max_chars,
                    message_id=_encode_cursor(page_cursor, entry["id"]),
                ),
            ))
    return messages


def _message_text(entry: Mapping[str, Any]) -> str | None:
    """The text of a user or assistant message the session kept; None for any
    other entry, or one with no text.
    """
    if entry.get("type") != "message" or entry.get("role") not in {"user", "assistant"}:
        return None
    outcome = entry.get("outcome")
    if isinstance(outcome, dict) and outcome.get("type") == "discarded":
        return None
    text = "\n\n".join(
        block["text"]
        for block in entry.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()
    return text or None


def _chunk(
    role: Literal["user", "assistant"],
    text: str,
    *,
    offset: int,
    max_chars: int,
    message_id: str,
) -> PeerSessionMessage:
    """``text`` from ``offset``, cut at ``max_chars``; a cut one carries
    ``message_id`` and the offset its rest starts at. The cut keeps its trailing
    whitespace, so the parts join back into ``text``.
    """
    rest = text[offset:]
    if len(rest) <= max_chars:
        return PeerSessionMessage(role=role, text=rest)
    return PeerSessionMessage(
        role=role,
        text=f"{rest[:max_chars]}… [{len(rest) - max_chars} more characters]",
        id=message_id,
        next_offset=offset + max_chars,
    )


def _tool_call_line(entry: Mapping[str, Any]) -> str:
    """What it ran or touched, in a line: never its output."""
    detail = entry.get("detail") or {}
    name = str(detail.get("toolName") or entry.get("title") or "tool")
    arguments = detail.get("input")
    subject = None
    if isinstance(arguments, dict):
        subject = next(
            (
                arguments[key]
                for key in ("command", "path", "file_path", "pattern", "query", "url")
                if isinstance(arguments.get(key), str)
            ),
            None,
        )
    state = (entry.get("state") or {}).get("status")
    outcome = f" ({state})" if state in {"failed", "cancelled"} else ""
    line = f"{name}: {_WHITESPACE.sub(' ', subject)}" if subject else name
    return f"[{_capped(line, _TOOL_CALL_LINE_CHARS)}]{outcome}"


def _capped(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars].rstrip()}… [{len(text) - max_chars} more characters]"


def _encode_text(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _decode_text(cursor: str) -> str | None:
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def _encode_cursor(history_cursor: str | None, entry_id: str) -> str:
    return _encode_text(json.dumps([history_cursor, entry_id]))


def _decode_cursor(cursor: str) -> tuple[str | None, str] | None:
    text = _decode_text(cursor)
    if text is None:
        return None
    try:
        history_cursor, entry_id = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(entry_id, str) or not (
        history_cursor is None or isinstance(history_cursor, str)
    ):
        return None
    return history_cursor, entry_id


__all__ = [
    "PeerAnswerLost",
    "PeerHeldElsewhere",
    "PeerRouting",
    "ServedSessionPeers",
    "live_peer_status",
]
