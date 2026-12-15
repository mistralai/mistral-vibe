from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from mistralai_vibe_local_harness.session_protocol import (
    JsonObject,
    PublicSessionState,
    SessionReadParams,
    SessionReadResult,
    SessionSnapshot,
)
from mistralai_vibe_local_harness.vibe._history import (
    HistoryEntries,
    StoredHistoryChunk,
    entry_skeleton,
)
from vibe.app_server import _session_follower as follower_module
from vibe.app_server._session_follower import (
    EndedTurn,
    EntryLedger,
    FollowedSessionState,
    RuntimeSessionFeed,
    SessionAtOpen,
    SessionFollower,
    SessionFollowerConsumer,
)
from vibe.app_server.models import (
    PublicCallbackEntry,
    PublicHistoryEntry,
    PublicTurn,
    PublicTurnStatus,
)

_SESSION = "session-1"


class _Recorder(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.entries: list[PublicHistoryEntry] = []
        self.turn_ends: list[EndedTurn] = []
        self.resets = 0
        self.states: list[FollowedSessionState] = []

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        self.entries.append(entry)

    def turn_ended(self, ended: EndedTurn) -> None:
        self.turn_ends.append(ended)

    def history_reset(self) -> None:
        self.resets += 1

    def state_updated(self, state: FollowedSessionState) -> None:
        self.states.append(state)


class _FakeRuntimeSession:
    """The part of a Runtime session the direct feed reads, with no Runtime."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self.observer: Callable[[JsonObject], None] | None = None
        self.places_notices: bool | None = None

    @property
    def session_id(self) -> str:
        return _SESSION

    async def read(self, params: SessionReadParams) -> SessionReadResult:
        return SessionReadResult(
            snapshot=SessionSnapshot(
                state=PublicSessionState.model_validate(self._state),
                history_limit=params.history_limit,
                watermark=0,
            )
        )

    def observe_events(
        self,
        observer_id: str,
        observer: Callable[[JsonObject], None],
        *,
        places_notices: bool = True,
    ) -> object:
        self.observer = observer
        self.places_notices = places_notices
        return None

    def stop_observing_events(self, observer_id: str) -> None:
        self.observer = None

    def publish(
        self, state: dict[str, Any], stored: dict[str, Any] | None = None
    ) -> None:
        assert self.observer is not None
        self.observer({
            "type": "session_state_updated",
            "sessionId": _SESSION,
            "state": state,
            **({"storedHistory": stored} if stored is not None else {}),
        })


def _message(entry_id: str, text: str, *, completed: bool = True) -> JsonObject:
    return {
        "type": "message",
        "id": entry_id,
        "sessionId": _SESSION,
        "turnId": "turn-1",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "completed" if completed else "in_progress",
    }


def _turn(turn_id: str, status: str) -> JsonObject:
    turn: JsonObject = {
        "id": turn_id,
        "sessionId": _SESSION,
        "status": status,
        "startedAt": 1,
    }
    if status != "in_progress":
        turn["completedAt"] = 2
    return turn


def _state(entries: list[JsonObject], turn: JsonObject | None) -> dict[str, Any]:
    return {
        "session": {
            "id": _SESSION,
            "status": {"type": "idle"},
            "createdAt": 1,
            "updatedAt": 1,
        },
        "history": {"range": "latest", "entries": entries},
        "latestTurn": turn,
        "turnQueue": {"items": [], "paused": False, "maxItems": 10},
    }


def _public_turn(turn: Any) -> PublicTurn:
    return PublicTurn(
        id=turn.id,
        session_id=turn.session_id,
        status=PublicTurnStatus(str(turn.status)),
        started_at=turn.started_at,
    )


async def _followed(
    state: dict[str, Any],
) -> tuple[_FakeRuntimeSession, SessionFollower, _Recorder]:
    session = _FakeRuntimeSession(state)
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )
    return session, follower, recorder


@pytest.mark.asyncio
async def test_a_turn_a_newer_turn_replaces_in_the_same_update_is_reported_ended() -> (
    None
):
    """*Prepare*: A followed session whose Turn runs.
    *Do*: Publish one update where a queued Turn already replaced it.
    *Assert*: The replaced Turn is reported ended, without its final state; the
    new Turn is not.
    """
    # Prepare
    session, _follower, recorder = await _followed(
        _state([], _turn("turn-1", "in_progress"))
    )

    # Do
    session.publish(_state([], _turn("turn-2", "in_progress")))

    # Assert
    assert recorder.turn_ends == [EndedTurn(turn_id="turn-1", turn=None)]


@pytest.mark.asyncio
async def test_a_turn_end_is_reported_once_however_many_updates_show_it() -> None:
    """*Prepare*: A followed session whose Turn runs.
    *Do*: Publish its completed state three times.
    *Assert*: Its end is reported once, with its final state.
    """
    # Prepare
    session, _follower, recorder = await _followed(
        _state([], _turn("turn-1", "in_progress"))
    )

    # Do
    for _ in range(3):
        session.publish(_state([], _turn("turn-1", "completed")))

    # Assert
    assert [ended.turn_id for ended in recorder.turn_ends] == ["turn-1"]
    assert recorder.turn_ends[0].turn is not None
    assert recorder.turn_ends[0].turn.status is PublicTurnStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_turn_that_ended_before_the_follower_started_is_not_reported() -> None:
    """*Prepare*: A session whose latest Turn completed before it was followed.
    *Do*: Publish that state again.
    *Assert*: Nothing is reported.
    """
    # Prepare
    state = _state([_message("a-1", "done")], _turn("turn-1", "completed"))
    session, _follower, recorder = await _followed(state)

    # Do
    session.publish(_state([_message("a-1", "done")], _turn("turn-1", "completed")))

    # Assert
    assert recorder.turn_ends == []
    assert recorder.entries == []


class _LazyRuntimeSession(_FakeRuntimeSession):
    """A Runtime session resumed lazily: its older history stays in a chunk."""

    def __init__(self, history: HistoryEntries, turn: JsonObject | None) -> None:
        super().__init__(_state([], turn))
        self._history = history

    async def read(self, params: SessionReadParams) -> SessionReadResult:
        result = await super().read(params)
        state = result.snapshot.state
        history = state.history.model_copy(update={"entries": self._history})
        return SessionReadResult(
            snapshot=result.snapshot.model_copy(
                update={"state": state.model_copy(update={"history": history})}
            )
        )


def _stored(entries: list[JsonObject], reads: list[str]) -> StoredHistoryChunk:
    def reader(digest: str) -> list[JsonObject]:
        reads.append(digest)
        return entries

    return StoredHistoryChunk(
        sha256="older",
        skeleton=tuple(entry_skeleton(entry) for entry in entries),
        reader=reader,
    )


def _publish_page(
    session: _FakeRuntimeSession, chunk: StoredHistoryChunk, page: list[JsonObject]
) -> None:
    """Publish ``page`` as a lazily resumed session does: the entries in memory,
    and the digest of the stored chunk before them.
    """
    session.publish(
        _state(page, _turn("turn-2", "in_progress")),
        {"chunks": [chunk.sha256], "before": None},
    )


@pytest.mark.asyncio
async def test_a_lazily_resumed_session_is_followed_without_reading_older_history() -> (
    None
):
    """*Prepare*: A followed session resumed lazily: one completed answer in a
    stored chunk, one in memory.
    *Do*: Publish a new streamed answer, then its completion, each update
    carrying the entries in memory and the stored chunk's digest.
    *Assert*: The new answer is reported twice, the older ones never, and the
    stored chunk is never read.
    """
    # Prepare
    reads: list[str] = []
    chunk = _stored([_message("old-1", "older")], reads)
    session = _LazyRuntimeSession(
        HistoryEntries((chunk,), [_message("a-1", "kept")]),
        _turn("turn-1", "completed"),
    )
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )

    # Do
    kept = _message("a-1", "kept")
    _publish_page(session, chunk, [kept, _message("a-2", "Hi", completed=False)])
    _publish_page(session, chunk, [kept, _message("a-2", "Hi there")])

    # Assert
    assert [(entry.id, entry.generation_status) for entry in recorder.entries] == [
        ("a-2", "in_progress"),
        ("a-2", "completed"),
    ]
    assert recorder.resets == 0
    assert reads == []


async def _followed_lazily(
    reads: list[str],
) -> tuple[_LazyRuntimeSession, StoredHistoryChunk, _Recorder]:
    chunk = _stored([_message("old-1", "older")], reads)
    session = _LazyRuntimeSession(
        HistoryEntries((chunk,), [_message("a-1", "kept")]),
        _turn("turn-1", "completed"),
    )
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )
    return session, chunk, recorder


@pytest.mark.asyncio
async def test_an_update_naming_a_chunk_the_follower_never_saw_resets_nothing() -> None:
    """*Prepare*: A followed session resumed lazily, one answer stored.
    *Do*: Publish an update whose stored chunks are new to the follower, as a
    reload that seals entries into new chunks does, with a new answer.
    *Assert*: The new answer is reported, nothing is reset, and no stored
    chunk is read.
    """
    # Prepare
    reads: list[str] = []
    session, _chunk, recorder = await _followed_lazily(reads)

    # Do
    session.publish(
        _state([_message("a-2", "new")], _turn("turn-2", "in_progress")),
        {"chunks": ["resealed"], "before": None},
    )

    # Assert
    assert [entry.id for entry in recorder.entries] == ["a-2"]
    assert recorder.resets == 0
    assert reads == []


@pytest.mark.asyncio
async def test_an_update_naming_fewer_chunks_resets_nothing() -> None:
    """*Prepare*: A followed session resumed lazily, one answer stored.
    *Do*: Publish an update that names no stored chunk, its page holding the
    stored answer too, as an edit that moves the chunk into memory does.
    *Assert*: Nothing is reset, and no stored chunk is read.
    """
    # Prepare
    reads: list[str] = []
    session, _chunk, recorder = await _followed_lazily(reads)

    # Do
    session.publish(
        _state(
            [_message("old-1", "older"), _message("a-1", "kept")],
            _turn("turn-2", "in_progress"),
        )
    )

    # Assert
    assert recorder.resets == 0
    assert reads == []


@pytest.mark.asyncio
async def test_a_rewind_into_a_lazily_resumed_history_resets_it() -> None:
    """*Prepare*: A followed session resumed lazily, its older answer in a
    stored chunk.
    *Do*: Publish a history without that chunk, as a rewind past it does.
    *Assert*: The history is reset, and the stored chunk is never read.
    """
    # Prepare
    reads: list[str] = []
    chunk = _stored([_message("old-1", "older")], reads)
    session = _LazyRuntimeSession(
        HistoryEntries((chunk,), [_message("a-1", "kept")]),
        _turn("turn-1", "completed"),
    )
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )

    # Do
    session.publish(_state([_message("a-1", "kept")], None))

    # Assert
    assert recorder.resets == 1
    assert reads == []


@pytest.mark.asyncio
async def test_an_entry_is_reported_when_it_appears_and_when_it_completes() -> None:
    """*Prepare*: A followed session with no history.
    *Do*: Publish a streamed answer, a longer stream of it, then its completion.
    *Assert*: It is reported twice: in progress, then completed.
    """
    # Prepare
    session, _follower, recorder = await _followed(_state([], None))

    # Do
    session.publish(_state([_message("a-1", "Hi th", completed=False)], None))
    session.publish(_state([_message("a-1", "Hello", completed=False)], None))
    session.publish(_state([_message("a-1", "Hello")], None))

    # Assert
    assert [(entry.id, entry.generation_status) for entry in recorder.entries] == [
        ("a-1", "in_progress"),
        ("a-1", "completed"),
    ]


@pytest.mark.asyncio
async def test_removed_entries_reset_the_history_but_a_dropped_stream_does_not() -> (
    None
):
    """*Prepare*: A followed session with a completed answer.
    *Do*: Publish a streamed answer, drop it as a retry does, then remove the
    completed answer as a rewind does.
    *Assert*: Only the removal resets the history.
    """
    # Prepare
    session, _follower, recorder = await _followed(
        _state([_message("a-1", "kept")], None)
    )

    # Do
    session.publish(
        _state([_message("a-1", "kept"), _message("a-2", "dr", completed=False)], None)
    )
    session.publish(_state([_message("a-1", "kept")], None))
    resets_after_drop = recorder.resets
    session.publish(_state([], None))

    # Assert
    assert resets_after_drop == 0
    assert recorder.resets == 1


@pytest.mark.asyncio
async def test_the_follower_leaves_held_notices_and_stops_at_close() -> None:
    """*Prepare*: A followed session.
    *Do*: Close the follower, then publish an update.
    *Assert*: The feed asked to leave held notices alone, and reports nothing
    after the close.
    """
    # Prepare
    session, follower, recorder = await _followed(
        _state([], _turn("turn-1", "in_progress"))
    )
    observer = session.observer
    assert observer is not None

    # Do
    await follower.close()
    observer({
        "type": "session_state_updated",
        "sessionId": _SESSION,
        "state": _state([], _turn("turn-1", "completed")),
    })

    # Assert
    assert session.places_notices is False
    assert session.observer is None
    assert recorder.turn_ends == []


@pytest.mark.asyncio
async def test_a_rewind_back_to_an_ended_turn_reports_no_turn_end() -> None:
    """*Prepare*: A followed session with two ended Turns' answers.
    *Do*: Publish the update of a rewind that removes the second answer and
    leaves the first Turn, long ended, as the latest.
    *Assert*: The history is reset, and no Turn end is reported.
    """
    # Prepare
    session, _follower, recorder = await _followed(
        _state(
            [_message("a-1", "one"), _message("a-2", "two")],
            _turn("turn-2", "completed"),
        )
    )

    # Do
    session.publish(_state([_message("a-1", "one")], _turn("turn-1", "completed")))

    # Assert
    assert recorder.resets == 1
    assert recorder.turn_ends == []


class _BlockingReadSession(_FakeRuntimeSession):
    def __init__(self, state: dict[str, Any]) -> None:
        super().__init__(state)
        self.reading = asyncio.Event()
        self.release = asyncio.Event()
        self.failures = 0

    async def read(self, params: SessionReadParams) -> SessionReadResult:
        self.reading.set()
        await self.release.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("read failed")
        return await super().read(params)


@pytest.mark.asyncio
async def test_a_follower_closed_while_it_starts_attaches_nothing() -> None:
    """*Prepare*: A follower whose start waits on the Session's read.
    *Do*: Close it, then let the read answer.
    *Assert*: No observer is left on the Session.
    """
    # Prepare
    session = _BlockingReadSession(_state([], None))
    follower = SessionFollower(_SESSION)
    starting = follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )
    await session.reading.wait()

    # Do
    await follower.close()
    session.release.set()
    await starting

    # Assert
    assert session.observer is None


@pytest.mark.asyncio
async def test_a_turn_that_ends_while_the_start_is_retried_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session whose Turn runs, and whose first read fails.
    *Do*: Start the follower; the Turn ends before the retry reads the Session.
    *Assert*: The start returns at once, and the retry reports the Turn's end.
    """
    # Prepare
    monkeypatch.setattr(follower_module, "_START_RETRY_SECONDS", 0.01)
    session = _BlockingReadSession(_state([], _turn("turn-1", "in_progress")))
    session.failures = 1
    session.release.set()
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)

    # Do
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )
    attached_at_once = session.observer is not None
    session._state = _state([], _turn("turn-1", "completed"))
    async with asyncio.timeout(5):
        while session.observer is None:
            await asyncio.sleep(0.01)
    session.publish(_state([], _turn("turn-1", "completed")))
    await follower.close()

    # Assert
    assert not attached_at_once
    assert [ended.turn_id for ended in recorder.turn_ends] == ["turn-1"]
    assert recorder.turn_ends[0].turn is not None


@pytest.mark.asyncio
async def test_a_rewind_while_the_start_is_retried_resets_the_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session whose first read fails.
    *Do*: Start the follower, rewind the Session before the retry reads it.
    *Assert*: Once the retry succeeds, consumers get one history reset.
    """
    # Prepare
    monkeypatch.setattr(follower_module, "_START_RETRY_SECONDS", 0.01)
    session = _BlockingReadSession(_state([_message("m1", "Hi there")], None))
    session.failures = 1
    session.release.set()
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)

    # Do
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )
    resets_before_retry = recorder.resets
    await follower.history_rewound()
    session._state = _state([], None)
    async with asyncio.timeout(5):
        while session.observer is None or recorder.resets == 0:
            await asyncio.sleep(0.01)
    await follower.close()

    # Assert
    assert resets_before_retry == 0
    assert recorder.resets == 1


def test_a_replayed_in_progress_update_does_not_make_a_completion_new() -> None:
    """*Prepare*: A ledger that took over a completed entry from another one.
    *Do*: Replay the entry's in-progress update, then its completion.
    *Assert*: Neither counts as a change.
    """
    # Prepare
    reported = EntryLedger()
    reported.changed("m1", completed=True)
    ledger = EntryLedger()
    ledger.absorb(reported)

    # Do
    replayed_add = ledger.changed("m1", completed=False)
    replayed_completion = ledger.changed("m1", completed=True)

    # Assert
    assert not replayed_add
    assert not replayed_completion


@pytest.mark.asyncio
async def test_a_turn_that_ran_between_the_open_and_the_first_read_is_reported() -> (
    None
):
    """*Prepare*: A Session that had ended ``turn-1`` when it opened, and whose
    first read finds ``turn-2`` ended, with its answer.
    *Do*: Start the follower with what the open saw.
    *Assert*: ``turn-2``'s entries and its end are reported, once.
    """
    # Prepare
    session = _FakeRuntimeSession(
        _state(
            [
                _message("a-1", "before the open"),
                {**_message("a-2", "after the open"), "turnId": "turn-2"},
            ],
            _turn("turn-2", "completed"),
        )
    )
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)

    # Do
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn),
        at_open=SessionAtOpen(ended_turn_id="turn-1"),
    )
    session.publish(
        _state(
            [
                _message("a-1", "before the open"),
                {**_message("a-2", "after the open"), "turnId": "turn-2"},
            ],
            _turn("turn-2", "completed"),
        )
    )

    # Assert
    assert [entry.id for entry in recorder.entries] == ["a-2"]
    assert [ended.turn_id for ended in recorder.turn_ends] == ["turn-2"]


@pytest.mark.asyncio
async def test_the_turn_that_had_ended_at_open_is_not_reported() -> None:
    """*Prepare*: A Session whose latest Turn had ended when it opened.
    *Do*: Start the follower with what the open saw.
    *Assert*: Neither the Turn's entries nor its end are reported.
    """
    # Prepare
    session = _FakeRuntimeSession(
        _state([_message("a-1", "one")], _turn("turn-1", "completed"))
    )
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)

    # Do
    await follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn),
        at_open=SessionAtOpen(ended_turn_id="turn-1"),
    )

    # Assert
    assert recorder.entries == []
    assert recorder.turn_ends == []


@pytest.mark.asyncio
async def test_the_start_does_not_wait_for_the_first_read() -> None:
    """*Prepare*: A Session whose read waits until released.
    *Do*: Start the follower.
    *Assert*: The start returns before the read answers; the follower
    attaches once it does.
    """
    # Prepare
    session = _BlockingReadSession(_state([], None))
    follower = SessionFollower(_SESSION)

    # Do
    first_attempt = follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn)
    )
    await session.reading.wait()
    attached_before_the_read = session.observer is not None
    session.release.set()
    await first_attempt

    # Assert
    assert not attached_before_the_read
    assert session.observer is not None
    await follower.close()


@pytest.mark.asyncio
async def test_a_rewind_before_the_first_read_answers_resets_and_reports_no_turn() -> (
    None
):
    """*Prepare*: A Session that had ended ``turn-1`` at open, whose first read
    waits until released.
    *Do*: Rewind back to ``turn-0`` before the read answers, then let it answer.
    *Assert*: Consumers get one history reset; ``turn-0``, which the rewind
    left as the latest, is not reported as a new Turn.
    """
    # Prepare
    session = _BlockingReadSession(_state([], _turn("turn-1", "completed")))
    follower = SessionFollower(_SESSION)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    first_attempt = follower.start(
        RuntimeSessionFeed(session, display_roots=lambda: (), public_turn=_public_turn),
        at_open=SessionAtOpen(ended_turn_id="turn-1"),
    )
    await session.reading.wait()

    # Do
    session._state = _state(
        [{**_message("a-0", "kept"), "turnId": "turn-0"}], _turn("turn-0", "completed")
    )
    await follower.history_rewound()
    session.release.set()
    await first_attempt

    # Assert
    assert recorder.resets == 1
    assert recorder.entries == []
    assert recorder.turn_ends == []
    await follower.close()


class _CallbackRecorder(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.opened: list[str] = []
        self.resolved: list[str] = []

    def callback_opened(self, callback: PublicCallbackEntry) -> None:
        self.opened.append(callback.callback_id)

    def callback_resolved(self, callback_id: str) -> None:
        self.resolved.append(callback_id)


def _raw_approval(callback_id: str, session_id: str = _SESSION) -> dict[str, Any]:
    return {
        "id": callback_id,
        "sessionId": session_id,
        "turnId": "turn-1",
        "type": "callback",
        "callbackId": callback_id,
        "title": "Approve bash",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": "bash",
                "input": {"command": "ls"},
                "display": {"summary": "runtime", "statusText": "runtime"},
            },
        },
        "state": {"status": "open"},
    }


def _approval_entry(
    callback_id: str, session_id: str = _SESSION
) -> PublicCallbackEntry:
    entry = follower_module.project_history_entry(
        _raw_approval(callback_id, session_id), ()
    )
    assert isinstance(entry, PublicCallbackEntry)
    return entry


@pytest.mark.asyncio
async def test_a_callback_catch_up_reports_the_opens_and_closes_the_feed_missed() -> (
    None
):
    """Cursor on #87376: after a history reset, or as the session opens, the
    open callbacks are read again. One open and never reported opened is,
    once; one reported opened and no longer open is reported closed. One that
    opens or closes while the read is in flight is left as the feed reported it.
    """
    # Prepare: cb-known was reported opened, its close missed; cb-open's
    # open was missed.
    follower = SessionFollower(_SESSION)
    recorder = _CallbackRecorder()
    follower.add_consumer(recorder)
    follower.report_callback_opened(_raw_approval("cb-known"), ())
    follower.report_callback_opened(_raw_approval("cb-closing"), ())

    async def read_open_with_races() -> list[PublicCallbackEntry]:
        # The feed reports cb-new opened and cb-closing closed while the read
        # is in flight; the read predates both.
        follower.report_callback_opened(_raw_approval("cb-new"), ())
        follower.report_callback_resolved(_raw_approval("cb-closing"))
        return [
            _approval_entry("cb-open"),
            _approval_entry("cb-closing"),
            _approval_entry("cb-child", "child-1"),
        ]

    async def read_open() -> list[PublicCallbackEntry]:
        return [_approval_entry("cb-open"), _approval_entry("cb-new")]

    # Do: then again, with nothing new.
    first = await follower.catch_up_callbacks(read_open_with_races)
    second = await follower.catch_up_callbacks(read_open)

    # Assert
    assert recorder.opened == ["cb-known", "cb-closing", "cb-new", "cb-open"]
    assert recorder.resolved == ["cb-closing", "cb-known"]
    assert [callback.callback_id for callback in first] == ["cb-open"]
    assert [callback.callback_id for callback in second] == ["cb-open", "cb-new"]


@pytest.mark.asyncio
async def test_a_closed_callback_is_never_reported_opened_again() -> None:
    """Cursor on #87376: a callback stays closed once its close is seen,
    whether the feed or a catch-up saw it: a feed replaying its open (a
    re-read past its bookmark), or a catch-up whose read still shows it,
    reports nothing.
    """
    # Prepare: the feed closes cb-fed; a catch-up closes cb-caught.
    follower = SessionFollower(_SESSION)
    recorder = _CallbackRecorder()
    follower.add_consumer(recorder)
    follower.report_callback_opened(_raw_approval("cb-fed"), ())
    follower.report_callback_resolved(_raw_approval("cb-fed"))
    follower.report_callback_opened(_raw_approval("cb-caught"), ())

    async def read_none() -> list[PublicCallbackEntry]:
        return []

    async def read_stale() -> list[PublicCallbackEntry]:
        return [_approval_entry("cb-fed"), _approval_entry("cb-caught")]

    await follower.catch_up_callbacks(read_none)

    # Do
    follower.report_callback_opened(_raw_approval("cb-fed"), ())
    follower.report_callback_opened(_raw_approval("cb-caught"), ())
    open_now = await follower.catch_up_callbacks(read_stale)

    # Assert
    assert recorder.opened == ["cb-fed", "cb-caught"]
    assert recorder.resolved == ["cb-fed", "cb-caught"]
    assert open_now == []


def test_a_root_callback_is_reported_opened_once_then_closed_once() -> None:
    """*Prepare*: A follower with a consumer.
    *Do*: Feeds report a root callback opened twice, closed twice, a
        subagent's callback, and the close of one never reported opened.
    *Assert*: The root callback is reported opened once and closed once;
        nothing else is.
    """
    # Prepare
    follower = SessionFollower(_SESSION)
    recorder = _CallbackRecorder()
    follower.add_consumer(recorder)

    # Do
    for _ in range(2):
        follower.report_callback_opened(_raw_approval("cb-1"), ())
    follower.report_callback_opened(_raw_approval("cb-child", "child-1"), ())
    follower.report_callback_resolved(_raw_approval("cb-never"))
    for _ in range(2):
        follower.report_callback_resolved(_raw_approval("cb-1"))

    # Assert
    assert (recorder.opened, recorder.resolved) == (["cb-1"], ["cb-1"])


@pytest.mark.asyncio
async def test_a_state_holds_the_root_sessions_own_open_callbacks_only() -> None:
    """*Prepare*: A followed session.
    *Do*: Publish an update where it waits on its own approval while one of
    its subagents waits on another.
    *Assert*: The state reported holds the root session's callback only.
    """
    # Prepare
    session, _, recorder = await _followed(_state([], None))
    state = _state([], None)
    state["session"]["status"] = {
        "type": "blocked",
        "activeTurnId": "turn-1",
        "callbackId": "root-cb",
        "callbackKind": "approval",
    }
    state["activeCallbacks"] = [
        {"type": "callback", "callbackId": "root-cb", "sessionId": _SESSION},
        {"type": "callback", "callbackId": "child-cb", "sessionId": "child-1"},
    ]

    # Do
    session.publish(state)

    # Assert
    assert recorder.states[-1] == FollowedSessionState(
        status="blocked", open_callback_ids=frozenset({"root-cb"})
    )


@pytest.mark.asyncio
async def test_the_state_read_at_start_is_reported() -> None:
    """*Prepare*: A session waiting on its own approval when its follower
    starts, its consumer registered first.
    *Do*: Start the follower.
    *Assert*: The state it read is reported, with that approval open.
    """
    # Prepare
    state = _state([], None)
    state["session"]["status"] = {
        "type": "blocked",
        "activeTurnId": "turn-1",
        "callbackId": "root-cb",
        "callbackKind": "approval",
    }
    state["activeCallbacks"] = [
        {"type": "callback", "callbackId": "root-cb", "sessionId": _SESSION}
    ]

    # Do
    _, _, recorder = await _followed(state)

    # Assert
    assert recorder.states == [
        FollowedSessionState(status="blocked", open_callback_ids=frozenset({"root-cb"}))
    ]


@pytest.mark.asyncio
async def test_a_callback_that_names_no_session_is_the_root_sessions_own() -> None:
    """*Prepare*: A followed session.
    *Do*: Publish an update where it waits on approvals that name no session,
    or a null one, as the Session API path's callbacks may.
    *Assert*: The state reported holds both as the root session's own.
    """
    # Prepare
    session, _, recorder = await _followed(_state([], None))
    state = _state([], None)
    state["session"]["status"] = {
        "type": "blocked",
        "activeTurnId": "turn-1",
        "callbackId": "absent-cb",
        "callbackKind": "approval",
    }
    state["activeCallbacks"] = [
        {"type": "callback", "callbackId": "absent-cb"},
        {"type": "callback", "callbackId": "null-cb", "sessionId": None},
    ]

    # Do
    session.publish(state)

    # Assert
    assert recorder.states[-1] == FollowedSessionState(
        status="blocked", open_callback_ids=frozenset({"absent-cb", "null-cb"})
    )


def test_report_callback_resolved_delivers_terminal_entries_and_isolates_consumer_errors() -> (
    None
):
    from vibe.app_server._effect_models import ShellEffectDetail, ShellEffectInput
    from vibe.app_server.models import (
        AnsweredCallbackState,
        ApprovalCallbackDetail,
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
        EffectCallDisplay,
        OpenCallbackState,
        PublicEntryGenerationStatus,
    )

    follower = SessionFollower(_SESSION)
    settled_seen: list[PublicCallbackEntry] = []

    class _ExplodingConsumer(SessionFollowerConsumer):
        def callback_settled(self, callback: PublicCallbackEntry) -> None:
            raise RuntimeError("boom")

    class _RecordingConsumer(SessionFollowerConsumer):
        def callback_settled(self, callback: PublicCallbackEntry) -> None:
            settled_seen.append(callback)

    follower.add_consumer(_ExplodingConsumer())
    follower.add_consumer(_RecordingConsumer())

    def _raw_callback(
        state: OpenCallbackState | AnsweredCallbackState,
    ) -> dict[str, Any]:
        return PublicCallbackEntry(
            id="cb-1",
            session_id=_SESSION,
            created_at=1_000,
            updated_at=2_000,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            callback_id="cb-1",
            title="Approve",
            detail=ApprovalCallbackDetail(
                effect=ShellEffectDetail(
                    tool_name="bash",
                    input=ShellEffectInput(command="ls"),
                    display=EffectCallDisplay(summary="Run ls", status_text="Running"),
                ),
                required_permissions=[],
                choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
            ),
            state=state,
        ).model_dump(mode="json", by_alias=True)

    # Open callbacks and malformed payloads are ignored.
    follower.report_callback_resolved(_raw_callback(OpenCallbackState()))
    follower.report_callback_resolved({"not": "a callback"})
    assert settled_seen == []

    # Terminal callbacks reach sibling consumers even when an earlier consumer raises.
    follower.report_callback_resolved(
        _raw_callback(
            AnsweredCallbackState(
                output=ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                )
            )
        )
    )
    assert [entry.callback_id for entry in settled_seen] == ["cb-1"]


@pytest.mark.asyncio
async def test_runtime_session_feed_rewrites_timed_out_approval_before_projecting() -> (
    None
):
    from vibe.app_server._effect_models import ShellEffectDetail, ShellEffectInput
    from vibe.app_server._unified_harness_backend_adapter import _matches_timeout_denial
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalDecisionType,
        EffectCallDisplay,
        ExpiredCallbackState,
        OpenCallbackState,
        PublicEntryGenerationStatus,
    )

    session = _FakeRuntimeSession(_state([], None))
    reason = "Approval timed out after 5 minutes"

    def _rewrite(raw: object) -> object:
        if isinstance(raw, dict) and _matches_timeout_denial(raw, reason):
            return {**raw, "state": {"status": "expired", "reason": reason}}
        return raw

    feed = RuntimeSessionFeed(
        session,
        display_roots=lambda: (),
        public_turn=_public_turn,
        rewrite_resolved_callback=_rewrite,
    )
    follower = SessionFollower(_SESSION)
    settled_seen: list[PublicCallbackEntry] = []

    class _Recorder(SessionFollowerConsumer):
        def callback_settled(self, callback: PublicCallbackEntry) -> None:
            settled_seen.append(callback)

    follower.add_consumer(_Recorder())
    await feed.start(follower)

    raw_timed_out = PublicCallbackEntry(
        id="cb-timeout",
        session_id=_SESSION,
        created_at=1_000,
        updated_at=2_000,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id="cb-timeout",
        title="Approve",
        detail=ApprovalCallbackDetail(
            effect=ShellEffectDetail(
                tool_name="bash",
                input=ShellEffectInput(command="rm -rf tmp"),
                display=EffectCallDisplay(summary="Run rm", status_text="Running"),
            ),
            required_permissions=[],
            choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
        ),
        state=OpenCallbackState(),
    ).model_dump(mode="json", by_alias=True)
    # _expire_open_approval answers with {"decision": "deny", "reason": ...} (no "type").
    raw_timed_out["state"] = {
        "status": "answered",
        "output": {"decision": "deny", "reason": reason},
    }

    assert session.observer is not None
    session.observer({"type": "callback_resolved", "callback": raw_timed_out})

    assert len(settled_seen) == 1
    assert settled_seen[0].callback_id == "cb-timeout"
    assert settled_seen[0].state == ExpiredCallbackState(reason=reason)
    await feed.close()


def test_unsubscribed_timeout_observer_preserves_rewrite_for_session_follower() -> None:
    from typing import cast

    from vibe.app_server._effect_models import ShellEffectDetail, ShellEffectInput
    from vibe.app_server._unified_harness_backend_adapter import (
        ApprovalTimeoutScheduler,
        ApprovalTimeoutState,
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalDecisionType,
        EffectCallDisplay,
        ExpiredCallbackState,
        OpenCallbackState,
        PublicEntryGenerationStatus,
    )

    async def _noop_expire(
        _sid: str, _cid: str, _reason: str, _fast_failed: bool
    ) -> bool:
        return False

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._session = cast(Any, _FakeRuntimeSession(_state([], None)))
    adapter._events_subscribed = False
    adapter._open_callbacks = {}
    adapter._notified_callbacks = set()
    adapter._shown_callbacks = set()
    adapter._hidden_fast_fail_callbacks = set()
    adapter._reported_approval_answers = set()
    adapter._timed_out_callbacks = {(_SESSION, "cb-bg-timeout"): "Timed out in bg"}
    adapter._recent_timed_out_callbacks = {}
    adapter._approval_timeouts = ApprovalTimeoutScheduler(
        ApprovalTimeoutState(lambda: 60.0), _noop_expire
    )

    raw_timed_out = PublicCallbackEntry(
        id="cb-bg-timeout",
        session_id=_SESSION,
        created_at=1_000,
        updated_at=2_000,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id="cb-bg-timeout",
        title="Approve",
        detail=ApprovalCallbackDetail(
            effect=ShellEffectDetail(
                tool_name="bash",
                input=ShellEffectInput(command="echo hi"),
                display=EffectCallDisplay(summary="Run echo", status_text="Running"),
            ),
            required_permissions=[],
            choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
        ),
        state=OpenCallbackState(),
    ).model_dump(mode="json", by_alias=True)
    raw_timed_out["state"] = {
        "status": "answered",
        "output": {"decision": "deny", "reason": "Timed out in bg"},
    }

    adapter._observe_raw_approval_resolved(raw_timed_out, default_session_id=_SESSION)
    rewritten = adapter._rewrite_timed_out_callback(raw_timed_out)

    follower = SessionFollower(_SESSION)
    settled_seen: list[PublicCallbackEntry] = []

    class _Recorder(SessionFollowerConsumer):
        def callback_settled(self, callback: PublicCallbackEntry) -> None:
            settled_seen.append(callback)

    follower.add_consumer(_Recorder())
    follower.report_callback_resolved(rewritten)

    assert len(settled_seen) == 1
    assert settled_seen[0].callback_id == "cb-bg-timeout"
    assert settled_seen[0].state == ExpiredCallbackState(reason="Timed out in bg")
