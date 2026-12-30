from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import pytest

from vibe.app_server import _served_session_peers
from vibe.app_server._dispatch import RequestFailure, SessionOpenFailure
from vibe.app_server._local_projects import LocalProject
from vibe.app_server._served_session_peers import PeerHeldElsewhere, ServedSessionPeers
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server._turns_in_flight_peers import HELD_METHODS
from vibe.app_server.models import (
    IdleSessionStatus,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicSession,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    LocalProjectCloudOwner,
    PeerSessionMessage,
    ProtocolErrorCode,
    SessionListParams,
    SessionListResponse,
    SessionMessageSender,
    SessionPeerArchiveParams,
    SessionPeerListParams,
    SessionPeerMarkSeenParams,
    SessionPeerReadParams,
    SessionPeerSendParams,
)

_TARGET = "target"


class _HeldElsewhereStore:
    """Another process holds the target's lease, and never answers for it."""

    caller_session_id = "caller"

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self.announced: list[str] = []

    def account(self) -> LocalProjectCloudOwner | None:
        return None

    def projects(self) -> Sequence[LocalProject]:
        return []

    async def changed(self, session_id: str) -> None:
        self.announced.append(session_id)

    async def successors_of(self, session_ids: Sequence[str]) -> dict[str, list[str]]:
        return {session_id: [session_id] for session_id in session_ids}

    async def list(self, params: SessionListParams) -> SessionListResponse:
        return SessionListResponse(
            items=[
                PublicSession(
                    id=_TARGET, status=IdleSessionStatus(), created_at=1, updated_at=1
                )
            ]
        )

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        return None

    async def stored(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.attempts.append(method)
        raise _busy()

    async def open_and_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        self.attempts.append(method)
        raise _busy()

    async def leave(self, session_id: str, enqueue: dict[str, Any]) -> bool:
        return False


def _busy() -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        "Session is already open",
        {"harnessCode": "session_busy", "details": {"process_id": 4545}},
    )


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_served_session_peers, "_ROUTE_RETRY_S", 0)


@pytest.mark.asyncio
async def test_a_request_about_a_session_another_process_holds_answers_busy_soon() -> (
    None
):
    routing = _HeldElsewhereStore()

    answer = await ServedSessionPeers(routing).archive(
        SessionPeerArchiveParams(session_ids=[_TARGET])
    )

    assert [failure.session_id for failure in answer.failed] == [_TARGET]
    assert "open in another app" in answer.failed[0].error
    assert routing.attempts == ["session/archive"] * 2


class _NotFoundStore(_HeldElsewhereStore):
    def __init__(self, data: dict[str, Any] | None) -> None:
        super().__init__()
        self._data = data

    async def open_and_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        raise RequestFailure(ProtocolErrorCode.NOT_FOUND, "Not found", self._data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "reason"),
    [({"harnessCode": "session_not_found"}, "session_not_found"), (None, None)],
)
async def test_only_a_refusal_about_the_session_itself_says_it_is_not_found(
    data: dict[str, Any] | None, reason: str | None
) -> None:
    with pytest.raises(SessionPeerError) as refused:
        await ServedSessionPeers(_NotFoundStore(data)).send(
            SessionPeerSendParams(
                target_session_id=_TARGET,
                text="Go",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="caller"),
            )
        )

    assert refused.value.reason == reason


class _FailingStore(_HeldElsewhereStore):
    def __init__(self, failure: RequestFailure) -> None:
        super().__init__()
        self._failure = failure
        self.kept: list[dict[str, Any]] = []

    async def open_and_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        raise self._failure

    async def leave(self, session_id: str, enqueue: dict[str, Any]) -> bool:
        self.kept.append(enqueue)
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "kept"),
    [
        (SessionOpenFailure(ProtocolErrorCode.INVALID_PARAMS, "No worktree"), True),
        (RequestFailure(ProtocolErrorCode.INVALID_PARAMS, "Refused text"), False),
        (SessionOpenFailure(ProtocolErrorCode.NOT_FOUND, "No such folder"), True),
        (
            SessionOpenFailure(
                ProtocolErrorCode.NOT_FOUND,
                "Session not found",
                {"harnessCode": "session_not_found"},
            ),
            False,
        ),
        (
            SessionOpenFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "Saved by a runtime this build cannot open",
                {"reason": "target_runtime_unsupported"},
            ),
            False,
        ),
    ],
)
@pytest.mark.parametrize(
    "flags",
    [{}, {"reply": True}, {"awaiting_answer": True}],
    ids=["message", "reply", "question"],
)
async def test_only_a_failure_to_open_the_session_keeps_the_message(
    failure: RequestFailure, kept: bool, flags: dict[str, bool]
) -> None:
    routing = _FailingStore(failure)
    kept = kept and not flags
    send = ServedSessionPeers(routing).send(
        SessionPeerSendParams(
            target_session_id=_TARGET,
            text="Go",
            idempotency_key="k-1",
            sender=SessionMessageSender(session_id="caller"),
            reply=flags.get("reply", False),
            awaiting_answer=flags.get("awaiting_answer", False),
        )
    )

    if kept:
        answer = await send
        assert answer.stored and answer.queued
        assert answer.open_error == str(failure)
        assert [m["idempotencyKey"] for m in routing.kept] == ["k-1"]
    else:
        with pytest.raises(SessionPeerError):
            await send
        assert routing.kept == []


class _RefusingLeave(_FailingStore):
    def __init__(self, refusal: SessionBackendError) -> None:
        super().__init__(
            SessionOpenFailure(ProtocolErrorCode.INVALID_PARAMS, "No worktree")
        )
        self._refusal = refusal

    async def leave(self, session_id: str, enqueue: dict[str, Any]) -> bool:
        raise self._refusal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "message", "reason"),
    [
        (
            SessionBackendError(ProtocolErrorCode.CONFLICT, "The inbox is full."),
            "inbox is full",
            None,
        ),
        (
            SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                "Another process has the session open.",
                {"refusal": "busy", "harnessCode": "session_busy"},
            ),
            "open in another app",
            "session_busy",
        ),
        (
            SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                "The session is archived.",
                {"refusal": "archived"},
            ),
            "archived",
            "session_archived",
        ),
    ],
)
async def test_a_refusal_to_keep_a_message_is_the_one_the_sender_reads(
    refusal: SessionBackendError, message: str, reason: str | None
) -> None:
    with pytest.raises(SessionPeerError, match=message) as refused:
        await ServedSessionPeers(_RefusingLeave(refusal)).send(
            SessionPeerSendParams(
                target_session_id=_TARGET,
                text="Go",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="caller"),
            )
        )

    assert refused.value.reason == reason


@pytest.mark.asyncio
async def test_a_message_keeps_trying_while_another_process_opens_its_target() -> None:
    routing = _HeldElsewhereStore()

    with pytest.raises(SessionPeerError) as refused:
        await ServedSessionPeers(routing).send(
            SessionPeerSendParams(
                target_session_id=_TARGET,
                text="Go",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="caller"),
            )
        )

    assert refused.value.reason == "session_busy"
    assert len(routing.attempts) == _served_session_peers._SEND_ROUTE_ATTEMPTS > 2


class _Caller(_HeldElsewhereStore):
    """The caller is held here; it runs a turn while ``running``."""

    def __init__(self, *, running: bool) -> None:
        super().__init__()
        self.running = running
        self.archives: list[dict[str, Any]] = []

    async def list(self, params: SessionListParams) -> SessionListResponse:
        return SessionListResponse(
            items=[
                PublicSession(
                    id=self.caller_session_id,
                    status=IdleSessionStatus(),
                    created_at=1,
                    updated_at=1,
                )
            ]
        )

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        if method == "session/archive":
            self.archives.append(params)
            return {"archivedAt": 2, "startedSessions": {"archived": ["child"]}}
        status = (
            {"type": "running", "activeTurnId": "turn-1"}
            if self.running
            else {"type": "idle"}
        )
        return {
            "state": {
                "eventId": 1,
                "session": {
                    "id": session_id,
                    "status": status,
                    "createdAt": 1,
                    "updatedAt": 1,
                },
            }
        }


@pytest.mark.asyncio
async def test_a_session_archives_itself_with_the_sessions_it_started() -> None:
    routing = _Caller(running=False)

    answer = await ServedSessionPeers(routing).archive(
        SessionPeerArchiveParams(session_ids=["caller"], include_started_sessions=True)
    )

    assert [archived.session_id for archived in answer.archived] == ["caller"]
    assert routing.archives == [
        {
            "sessionId": "caller",
            "archived": True,
            "requireIdle": True,
            "includeStartedSessions": True,
        }
    ]
    # Desktop re-reads both: the sessions it started left the store archived.
    assert routing.announced == ["caller", "child"]


@pytest.mark.asyncio
async def test_a_session_does_not_archive_itself_during_its_own_turn() -> None:
    routing = _Caller(running=True)

    answer = await ServedSessionPeers(routing).archive(
        SessionPeerArchiveParams(session_ids=["caller"])
    )

    assert [failure.session_id for failure in answer.failed] == ["caller"]
    assert "once its turn ends" in answer.failed[0].error
    assert routing.archives == []


class _NotHeld(_HeldElsewhereStore):
    """No process holds the target: a message to it opens it, however long
    ``opened`` makes that take.
    """

    def __init__(self) -> None:
        super().__init__()
        self.opened = asyncio.Event()
        self.opening_seen: bool | None = None

    async def open_and_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        await self.opened.wait()
        return {"queueItemId": "q-1", "waits": True}


@pytest.mark.asyncio
async def test_a_message_reports_that_its_target_is_being_opened() -> None:
    routing = _NotHeld()
    opening = asyncio.Event()
    sender = SessionMessageSender(session_id="caller")

    async def opening_seen() -> bool:
        await opening.wait()
        return opening.is_set() and not routing.opened.is_set()

    sending = asyncio.ensure_future(
        ServedSessionPeers(routing).send(
            SessionPeerSendParams(
                target_session_id=_TARGET,
                text="Go",
                idempotency_key="k-1",
                sender=sender,
            ),
            opening=opening,
        )
    )

    assert await asyncio.wait_for(opening_seen(), timeout=5)
    routing.opened.set()
    assert (await sending).queued is True


@pytest.mark.asyncio
async def test_a_message_to_an_archived_target_is_refused_without_opening_it() -> None:
    class Archived(_NotHeld):
        async def list(self, params: SessionListParams) -> SessionListResponse:
            page = await super().list(params)
            return page.model_copy(
                update={
                    "items": [
                        item.model_copy(update={"archived_at": 2})
                        for item in page.items
                    ]
                }
            )

    routing = Archived()
    routing.opened.set()

    with pytest.raises(SessionPeerError) as refused:
        await ServedSessionPeers(routing).send(
            SessionPeerSendParams(
                target_session_id=_TARGET,
                text="Go",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id="caller"),
            )
        )

    assert "archived" in str(refused.value)
    assert routing.attempts == []


@pytest.mark.asyncio
async def test_a_message_to_a_held_target_reports_no_opening() -> None:
    class Held(_HeldElsewhereStore):
        async def held(
            self, session_id: str, method: str, params: dict[str, Any]
        ) -> dict[str, Any]:
            return {"queueItemId": "q-1"}

    opening = asyncio.Event()

    sent = await ServedSessionPeers(Held()).send(
        SessionPeerSendParams(
            target_session_id=_TARGET,
            text="Go",
            idempotency_key="k-1",
            sender=SessionMessageSender(session_id="caller"),
        ),
        opening=opening,
    )

    assert sent.queued is False
    assert not opening.is_set()


@pytest.mark.asyncio
async def test_an_open_that_lost_its_target_to_another_app_clears_the_opening_before_the_retry() -> (
    None
):
    class OpenedElsewhere(_HeldElsewhereStore):
        """No process holds the target at first; its open loses it to another
        app, which then holds it.
        """

        def __init__(self, opening: asyncio.Event) -> None:
            super().__init__()
            self._opening = opening
            self.held_calls = 0
            self.opening_at_the_retry: bool | None = None

        async def held(
            self, session_id: str, method: str, params: dict[str, Any]
        ) -> dict[str, Any] | None:
            self.held_calls += 1
            if self.held_calls < 2:
                return None
            self.opening_at_the_retry = self._opening.is_set()
            return {"queueItemId": "q-1"}

        async def open_and_request(
            self, session_id: str, method: str, params: dict[str, Any]
        ) -> dict[str, Any] | None:
            await asyncio.sleep(0)
            raise _busy()

    opening = asyncio.Event()
    routing = OpenedElsewhere(opening)

    sent = await ServedSessionPeers(routing).send(
        SessionPeerSendParams(
            target_session_id=_TARGET,
            text="Go",
            idempotency_key="k-1",
            sender=SessionMessageSender(session_id="caller"),
        ),
        opening=opening,
    )

    assert sent.queued is False
    assert routing.opening_at_the_retry is False


class _Opening(_HeldElsewhereStore):
    """The target is held here, but its attach has not settled yet."""

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        await asyncio.Event().wait()
        return None


@pytest.mark.asyncio
async def test_a_listing_does_not_wait_for_a_session_still_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_served_session_peers, "_LIVE_STATUS_READ_S", 0.05)

    async with asyncio.timeout(2):
        answer = await ServedSessionPeers(_Opening()).list(
            SessionPeerListParams(limit=20)
        )

    assert [(s.session_id, s.status) for s in answer.sessions] == [(_TARGET, "working")]


@pytest.mark.asyncio
async def test_a_session_still_opening_keeps_its_unread_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_served_session_peers, "_LIVE_STATUS_READ_S", 0.05)

    async with asyncio.timeout(2):
        answer = await ServedSessionPeers(_Opening()).mark_seen(
            SessionPeerMarkSeenParams(session_ids=[_TARGET])
        )

    assert [failure.session_id for failure in answer.failed] == [_TARGET]
    assert "still working" in answer.failed[0].error


class _HeldByAnUnreachableProcess(_HeldElsewhereStore):
    """A process that registers no loopback, such as the CLI, holds the target."""

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        raise PeerHeldElsewhere(4646)

    async def stored(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "session/read"
        return {
            "state": {
                "eventId": 1,
                "session": {
                    "id": _TARGET,
                    "status": {"type": "idle"},
                    "createdAt": 1,
                    "updatedAt": 1,
                },
                "history": [],
            }
        }


@pytest.mark.asyncio
async def test_a_session_another_process_holds_reads_from_its_store_as_working() -> (
    None
):
    answer = await ServedSessionPeers(_HeldByAnUnreachableProcess()).read(
        SessionPeerReadParams(
            target_session_id=_TARGET, limit=10, max_message_chars=100
        )
    )

    assert (answer.status, answer.status_detail) == (
        "working",
        "Open in another process",
    )


class _LongSession(_HeldElsewhereStore):
    """The target keeps ``count`` messages. As every answerer does,
    ``session/read`` answers the latest page whatever its cursor, and
    ``session/history/list`` the page before its cursor.

    The store's cursors are entry IDs; a holder's are positions (``pos:<n>``),
    as an open Session API session's are, and the store refuses those as
    stale. ``holder_pages`` False is a holder whose build does not answer
    ``session/history/list`` from another process. ``overlap`` repeats that many
    newer entries at the end of an older page, as pages may.
    """

    def __init__(
        self, count: int, *, held: bool, holder_pages: bool = True, overlap: int = 0
    ) -> None:
        super().__init__()
        self.held_now = held
        self._holder_pages = holder_pages
        self._overlap = overlap
        self.history: list[PublicHistoryEntry] = [
            PublicMessageEntry(
                id=f"entry-{index}",
                session_id=_TARGET,
                created_at=index,
                updated_at=index,
                generation_status=PublicEntryGenerationStatus.COMPLETED,
                role="user",
                content=[TextContentBlock(text=f"message {index}")],
            )
            for index in range(count)
        ]

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        if not self.held_now:
            return None
        if method == "session/history/list" and not self._holder_pages:
            return None
        return self._answer(method, params, positions=True)

    async def stored(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._answer(method, params, positions=False)

    def _answer(
        self, method: str, params: dict[str, Any], *, positions: bool
    ) -> dict[str, Any]:
        if method == "session/history/list":
            end = self._end_of(params["page"]["cursor"], positions=positions)
            start = max(0, end - params["page"]["limit"])
            return {
                "items": [
                    _dumped(entry)
                    for entry in self.history[start : end + self._overlap]
                ],
                "nextCursor": self._cursor(start, positions=positions),
            }
        assert method == "session/read"
        start = max(0, len(self.history) - params["history"]["limit"])
        return {
            "state": {
                "eventId": 1,
                "session": {
                    "id": _TARGET,
                    "status": {"type": "idle"},
                    "createdAt": 1,
                    "updatedAt": 1,
                },
                "history": [_dumped(entry) for entry in self.history[start:]],
                "historyBeforeCursor": self._cursor(start, positions=positions),
            }
        }

    def _cursor(self, start: int, *, positions: bool) -> str | None:
        if start == 0:
            return None
        return f"pos:{start}" if positions else self.history[start].id

    def _end_of(self, cursor: str, *, positions: bool) -> int:
        if cursor.startswith("pos:") != positions:
            raise SessionBackendError(
                ProtocolErrorCode.STALE_CURSOR, "The history cursor is stale."
            )
        if positions:
            return int(cursor.removeprefix("pos:"))
        # The store reads an empty page for an entry it does not have.
        return next(
            (i for i, entry in enumerate(self.history) if entry.id == cursor), 0
        )


def _dumped(entry: PublicHistoryEntry) -> dict[str, Any]:
    return entry.model_dump(mode="json", by_alias=True)


async def _read_back(
    peers: ServedSessionPeers, between_reads: Callable[[], None] = lambda: None
) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor: str | None = None
    while len(pages) < 20:
        answer = await peers.read(
            SessionPeerReadParams(
                target_session_id=_TARGET,
                limit=50,
                cursor=cursor,
                max_message_chars=100,
            )
        )
        pages.append([message.text for message in answer.messages])
        cursor = answer.next_cursor
        if cursor is None:
            return pages
        between_reads()
    return pages


def _in_order(pages: list[list[str]]) -> list[str]:
    """Newest page first, oldest first within a page: read back to front."""
    return [text for page in reversed(pages) for text in page]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "routing",
    [
        _LongSession(450, held=False),
        _LongSession(450, held=True),
        # Its holder runs a build that answers only the latest page.
        _LongSession(450, held=True, holder_pages=False),
        _LongSession(450, held=False, overlap=3),
    ],
    ids=["stored", "held", "held_by_an_older_build", "overlapping_pages"],
)
async def test_a_read_pages_back_to_the_first_message_of_a_long_session(
    routing: _LongSession,
) -> None:
    pages = await _read_back(ServedSessionPeers(routing))

    assert len(pages) == 9
    assert _in_order(pages) == [f"message {index}" for index in range(450)]


@pytest.mark.asyncio
async def test_a_read_goes_on_from_the_store_once_its_holder_lets_the_session_go() -> (
    None
):
    routing = _LongSession(450, held=True)
    reads = 0

    def release_after_the_fifth_read() -> None:
        nonlocal reads
        reads += 1
        if reads == 5:
            routing.held_now = False

    pages = await _read_back(ServedSessionPeers(routing), release_after_the_fifth_read)

    assert len(pages) == 9
    assert _in_order(pages) == [f"message {index}" for index in range(450)]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True], ids=["stored", "held"])
async def test_a_read_from_a_place_a_rewind_removed_is_refused(held: bool) -> None:
    routing = _LongSession(450, held=held)
    peers = ServedSessionPeers(routing)
    first = await peers.read(
        SessionPeerReadParams(
            target_session_id=_TARGET, limit=50, max_message_chars=100
        )
    )
    del routing.history[300:]

    with pytest.raises(SessionPeerError, match="not in this session's history"):
        await peers.read(
            SessionPeerReadParams(
                target_session_id=_TARGET,
                limit=50,
                cursor=first.next_cursor,
                max_message_chars=100,
            )
        )


class _HolderThatLetsGoOfOnePage(_LongSession):
    """A holder with the store's cursors that refuses its first older page as
    stale, as one does for a cursor an earlier attach made.
    """

    def __init__(self, count: int) -> None:
        super().__init__(count, held=True)
        self.refused = False

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        if method == "session/history/list" and not self.refused:
            self.refused = True
            raise SessionBackendError(
                ProtocolErrorCode.STALE_CURSOR, "The history cursor is stale."
            )
        return self._answer(method, params, positions=False)


@pytest.mark.asyncio
async def test_a_read_goes_on_from_the_store_cursor_its_holder_refused() -> None:
    pages = await _read_back(ServedSessionPeers(_HolderThatLetsGoOfOnePage(450)))

    assert len(pages) == 9
    assert _in_order(pages) == [f"message {index}" for index in range(450)]


class _CyclingHolder(_LongSession):
    """A holder whose older pages ignore their cursor and point back and forth
    between two cursors.
    """

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        if method == "session/read":
            return await super().held(session_id, method, params)
        cursor = params["page"]["cursor"]
        return {
            "items": [_dumped(entry) for entry in self.history[100:250]],
            "nextCursor": "pos:2" if cursor == "pos:1" else "pos:1",
        }


@pytest.mark.asyncio
async def test_a_read_ends_when_older_pages_point_back_at_each_other() -> None:
    answer = await ServedSessionPeers(_CyclingHolder(450, held=True)).read(
        SessionPeerReadParams(
            target_session_id=_TARGET, limit=400, max_message_chars=100
        )
    )

    texts = [message.text for message in answer.messages]
    assert texts == [f"message {index}" for index in range(100, 450)]
    assert answer.next_cursor is None


# 463 characters of indented lines: the cuts at 100, 200 and 400 end on a line
# break or a space, which the parts must keep.
_LONG_TEXT = "".join(f"line {index:03d}\n    " for index in range(36)).strip()


def _with_a_long_message(routing: _LongSession, index: int = 0) -> _LongSession:
    """The message at ``index`` of ``routing`` holds ``_LONG_TEXT``: by default
    its oldest, on its oldest page.
    """
    routing.history[index] = routing.history[index].model_copy(
        update={"content": [TextContentBlock(text=_LONG_TEXT)]}
    )
    return routing


async def _first_message(peers: ServedSessionPeers) -> PeerSessionMessage:
    cursor: str | None = None
    while True:
        answer = await peers.read(
            SessionPeerReadParams(
                target_session_id=_TARGET,
                limit=50,
                cursor=cursor,
                max_message_chars=100,
            )
        )
        if answer.next_cursor is None:
            return answer.messages[0]
        cursor = answer.next_cursor


async def _last_message(peers: ServedSessionPeers) -> PeerSessionMessage:
    answer = await peers.read(
        SessionPeerReadParams(target_session_id=_TARGET, limit=1, max_message_chars=100)
    )
    return answer.messages[-1]


async def _rest_of(
    peers: ServedSessionPeers, message_id: str, offset: int
) -> PeerSessionMessage:
    answer = await peers.read(
        SessionPeerReadParams(
            target_session_id=_TARGET,
            limit=10,
            max_message_chars=100,
            message_id=message_id,
            offset=offset,
        )
    )
    assert answer.next_cursor is None
    [message] = answer.messages
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held", [False, True, "by_an_older_build"], ids=["stored", "held", "older"]
)
@pytest.mark.parametrize("page", ["oldest", "latest"])
async def test_a_cut_message_reads_whole_from_its_id(
    held: bool | str, page: str
) -> None:
    routing = _with_a_long_message(
        _LongSession(450, held=bool(held), holder_pages=held != "by_an_older_build"),
        0 if page == "oldest" else -1,
    )
    peers = ServedSessionPeers(routing)
    message = await (_first_message if page == "oldest" else _last_message)(peers)
    chunks = [message.text]

    while message.next_offset is not None:
        assert message.id is not None
        message = await _rest_of(peers, message.id, message.next_offset)
        chunks.append(message.text)

    assert chunks[0] == f"{_LONG_TEXT[:100]}… [363 more characters]"
    assert "".join(chunk.split("…")[0] for chunk in chunks) == _LONG_TEXT
    assert len(chunks) == 5
    assert message.id is None


@pytest.mark.asyncio
async def test_a_cut_message_id_still_reads_after_the_session_grows() -> None:
    routing = _with_a_long_message(_LongSession(450, held=False), -1)
    peers = ServedSessionPeers(routing)
    message = await _last_message(peers)
    assert message.id is not None and message.next_offset is not None
    routing.history.extend(
        entry.model_copy(update={"id": f"later-{index}"})
        for index, entry in enumerate(routing.history[:250])
    )

    rest = await _rest_of(peers, message.id, message.next_offset)

    assert rest.text.startswith(_LONG_TEXT[100:200])


@pytest.mark.asyncio
async def test_a_whole_message_carries_no_id() -> None:
    peers = ServedSessionPeers(_LongSession(3, held=False))

    answer = await peers.read(
        SessionPeerReadParams(
            target_session_id=_TARGET, limit=10, max_message_chars=100
        )
    )

    assert [message.model_dump() for message in answer.messages] == [
        {"role": "user", "text": f"message {index}"} for index in range(3)
    ]


@pytest.mark.asyncio
async def test_an_offset_past_the_end_of_a_message_is_refused() -> None:
    peers = ServedSessionPeers(_with_a_long_message(_LongSession(450, held=False)))
    message = await _first_message(peers)
    assert message.id is not None

    with pytest.raises(SessionPeerError, match="has 463 characters"):
        await _rest_of(peers, message.id, 463)


@pytest.mark.asyncio
@pytest.mark.parametrize("message_id", ["not-an-id", "rewound"])
async def test_a_message_id_not_in_the_history_is_refused(message_id: str) -> None:
    routing = _with_a_long_message(_LongSession(450, held=False))
    peers = ServedSessionPeers(routing)
    if message_id == "rewound":
        message = await _first_message(peers)
        assert message.id is not None
        message_id = message.id
        del routing.history[0]

    with pytest.raises(SessionPeerError, match="not in this session's history now"):
        await _rest_of(peers, message_id, 100)


def test_a_holder_in_another_process_answers_older_history_pages() -> None:
    assert "session/history/list" in HELD_METHODS


class _ClearedWhileOpen(_HeldElsewhereStore):
    """``target`` was ``earlier`` until a ``/clear`` while open here."""

    def __init__(self) -> None:
        super().__init__()
        self.archived: list[str] = []

    async def successors_of(self, session_ids: Sequence[str]) -> dict[str, list[str]]:
        return {
            session_id: ["earlier", _TARGET]
            if session_id == "earlier"
            else [session_id]
            for session_id in session_ids
        }

    async def held(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        assert session_id == _TARGET
        if method != "session/archive":
            return None
        self.archived.append(params["sessionId"])
        return {"archivedAt": 2}


@pytest.mark.asyncio
async def test_a_session_cleared_while_open_answers_to_its_earlier_id() -> None:
    routing = _ClearedWhileOpen()
    peers = ServedSessionPeers(routing)

    listed = await peers.list(SessionPeerListParams(session_ids=["earlier"], limit=5))
    archived = await peers.archive(SessionPeerArchiveParams(session_ids=["earlier"]))

    # Answered with the session reached, so every id handed back is live.
    assert [s.session_id for s in listed.sessions] == [_TARGET]
    assert listed.not_found == []
    assert [s.session_id for s in archived.archived] == [_TARGET]
    assert routing.archived == [_TARGET]


class _CallerClearedWhileOpen(_ClearedWhileOpen):
    """The caller itself was ``earlier`` until a ``/clear``."""

    caller_session_id = _TARGET


@pytest.mark.asyncio
async def test_a_session_named_by_its_own_earlier_id_is_still_itself() -> None:
    peers = ServedSessionPeers(_CallerClearedWhileOpen())

    listed = await peers.list(SessionPeerListParams(session_ids=["earlier"], limit=5))
    with pytest.raises(SessionPeerError) as refused:
        await peers.send(
            SessionPeerSendParams(
                target_session_id="earlier",
                text="Go",
                idempotency_key="k-1",
                sender=SessionMessageSender(session_id=_TARGET),
            )
        )

    assert listed.sessions == []
    # The caller, not a peer and not missing: the tools take it for themselves.
    assert listed.not_found == []
    assert listed.caller_ids == ["earlier"]
    assert "current session" in str(refused.value)


@pytest.mark.asyncio
async def test_a_session_named_by_both_its_ids_is_acted_on_once() -> None:
    routing = _ClearedWhileOpen()
    peers = ServedSessionPeers(routing)

    listed = await peers.list(
        SessionPeerListParams(session_ids=["earlier", _TARGET], limit=5)
    )
    archived = await peers.archive(
        SessionPeerArchiveParams(session_ids=["earlier", _TARGET])
    )

    assert [s.session_id for s in listed.sessions] == [_TARGET]
    assert [s.session_id for s in archived.archived] == [_TARGET]
    assert archived.failed == []
    assert routing.archived == [_TARGET]


class _Project(_HeldElsewhereStore):
    """The caller's project holds ``in_project``; ``a`` was cleared into ``b``."""

    def __init__(self, in_project: Sequence[str]) -> None:
        super().__init__()
        self.in_project = list(in_project)

    async def list(self, params: SessionListParams) -> SessionListResponse:
        ids = [
            session_id
            for session_id in self.in_project
            if (params.session_ids is None or session_id in params.session_ids)
            and session_id not in (params.exclude_session_ids or [])
        ]
        return SessionListResponse(
            items=[
                PublicSession(
                    id=session_id,
                    status=IdleSessionStatus(),
                    created_at=1,
                    updated_at=1,
                )
                for session_id in ids
            ]
        )

    async def successors_of(self, session_ids: Sequence[str]) -> dict[str, list[str]]:
        return {
            session_id: ["a", "b"] if session_id == "a" else [session_id]
            for session_id in session_ids
        }


@pytest.mark.asyncio
async def test_a_cleared_conversation_gives_way_to_the_next_in_the_project() -> None:
    peers = ServedSessionPeers(_Project(["a", "b"]))

    listed = await peers.list(SessionPeerListParams(limit=10))
    asked = await peers.list(SessionPeerListParams(session_ids=["a"], limit=10))

    assert [s.session_id for s in listed.sessions] == ["b"]
    assert [s.session_id for s in asked.sessions] == ["b"]


@pytest.mark.asyncio
async def test_a_cleared_conversation_stays_when_the_next_left_the_project() -> None:
    routing = _Project(["a"])
    peers = ServedSessionPeers(routing)

    listed = await peers.list(SessionPeerListParams(limit=10))

    assert [s.session_id for s in listed.sessions] == ["a"]
