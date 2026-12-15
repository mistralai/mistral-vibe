from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest

from vibe.app_server import _served_session_peers
from vibe.app_server._dispatch import RequestFailure, SessionOpenFailure
from vibe.app_server._local_projects import LocalProject
from vibe.app_server._served_session_peers import PeerHeldElsewhere, ServedSessionPeers
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server.models import IdleSessionStatus, PublicSession
from vibe.app_server.protocol import (
    LocalProjectCloudOwner,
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
