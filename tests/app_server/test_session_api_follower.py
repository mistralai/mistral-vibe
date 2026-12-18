"""The Session follower's feed on the Session API path, over a real transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
import threading
from typing import Any, cast

from mistralai.vibe.harness.app_server.session.local_record import (
    LocalSessionEventCursorError,
)
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    TextContentBlock,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadParams,
    SubagentSession,
    TurnStartParams,
    TurnStartResponse,
)
from mistralai_vibe_local_harness.session_protocol import SessionStartParams
from mistralai_vibe_local_harness.vibe import (
    UnifiedHarnessSessionBackendHost,
    _local_actions,
)
from mistralai_vibe_local_harness.vibe._host import _core_config
from mistralai_vibe_local_harness.vibe._runtime_config import (
    CompletionDelta,
    LocalRuntimeAdapterConfig,
)
from mistralai_vibe_local_harness.vibe._session_api_events import (
    SessionApiEventGapError,
)
from tests.app_server._session_api_harness import use_answering_model
from vibe.app_server import (
    _session_api_follower as feed_module,
    _session_api_path as path_module,
)
from vibe.app_server._session_api_commands import (
    SessionApiCommands,
    StreamGapTranslation,
    _runtime_errors,
    _runtime_stream_gaps,
)
from vibe.app_server._session_api_follower import SessionApiFeed
from vibe.app_server._session_api_path import SessionApiPath
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server._session_follower import (
    EndedTurn,
    FollowedSessionState,
    SessionAtOpen,
    SessionFollower,
    SessionFollowerConsumer,
)
from vibe.app_server._target_session_errors import target_stream_gaps
from vibe.app_server.models import PublicHistoryEntry, PublicTurn, PublicTurnStatus

_TIMEOUT_S = 5


class _Recorder(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.turn_ends: list[EndedTurn] = []
        self.resets = 0
        self.states: list[FollowedSessionState] = []
        self.changed = asyncio.Event()

    def turn_ended(self, ended: EndedTurn) -> None:
        self.turn_ends.append(ended)
        self.changed.set()

    def history_reset(self) -> None:
        self.resets += 1
        self.changed.set()

    def state_updated(self, state: FollowedSessionState) -> None:
        self.states.append(state)
        self.changed.set()


def _public_turn(turn: Any) -> PublicTurn:
    return PublicTurn(
        id=turn.id,
        session_id=turn.session_id,
        status=PublicTurnStatus(str(turn.status)),
        started_at=turn.started_at,
    )


class _Transport:
    """The stream of a Session API transport, as ``_Commands`` serves it."""

    def __init__(self, owner: _Commands) -> None:
        self._owner = owner

    def read_stream(self, params: Any) -> AsyncIterator[Any]:
        return self._owner.transport_stream(params)


class _Commands:
    """``SessionApiCommands`` whose reads can be held, and whose stream can fail.

    The stream goes through a real ``SessionApiCommands``, so a gap the
    transport raises is translated as in production: the local runtime's by
    default, another runtime's with ``stream_gaps``.
    """

    def __init__(
        self,
        commands: SessionApiCommands,
        *,
        stream_gaps: StreamGapTranslation | None = None,
    ) -> None:
        self._commands = commands
        self.transport = self
        self.approvals = None
        self.on_target = False
        self._api = SessionApiCommands(
            commands._session,
            None,
            transport=cast(Any, _Transport(self)),
            refusals=_runtime_errors,
            stream_gaps=stream_gaps or _runtime_stream_gaps,
            on_target=False,
        )
        self.translate_stream_gaps = self._api.translate_stream_gaps
        self.gap_error: Callable[[], Exception] = lambda: SessionApiEventGapError(
            "fell behind"
        )
        self.session_id = commands.transport.session_id
        self.hold_reads = False
        self.reading = asyncio.Event()
        self.release = asyncio.Event()
        self.stream_failures = 0
        self.stream_gaps = 0
        self.hold_after_read = False
        self.read_taken = asyncio.Event()
        self.answer = asyncio.Event()
        self.read_failures = 0
        self.read_bookmarks: list[str] = []
        self.mute_streams = False
        self.streams_after: list[str | None] = []

    async def ensure_open(self) -> None:
        await self._commands.ensure_open()

    async def read_with_extensions(self, params: Any) -> Any:
        if self.hold_reads:
            self.reading.set()
            await self.release.wait()
        if self.read_failures and params.history is not None:
            self.read_failures -= 1
            raise ConnectionError("read failed")
        read = await self._commands.transport.read_with_extensions(params)
        if params.history is not None:
            self.read_bookmarks.append(read[0].last_event_id)
            if self.hold_after_read:
                self.read_taken.set()
                await self.answer.wait()
        return read

    def read_stream(self, params: Any) -> AsyncIterator[Any]:
        return self.transport_stream(params)

    async def transport_stream(self, params: Any) -> AsyncIterator[Any]:
        self.streams_after.append(params.after_event_id)
        async for batch in self._commands.transport.read_stream(params):
            if self.mute_streams:
                continue
            if self.stream_gaps:
                self.stream_gaps -= 1
                raise self.gap_error()
            if self.stream_failures:
                self.stream_failures -= 1
                raise ConnectionError("stream lost")
            yield batch


class _StubAdapter:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._tool_bridge = None
        self._translated_state = None
        self._child_states: dict[str, Any] = {}
        self._event_id = 0
        self._events_subscribed = False
        self._metadata = None
        self._holding_announcements = 0
        self._held_announcements: list[Any] = []
        self.history_generation = 0

    def _session_display_roots(self) -> tuple[Path, ...]:
        return ()

    def _observe_listed_children(self, items: Sequence[SubagentSession]) -> None:
        pass

    def _holding_announcements_for_update(self) -> AbstractContextManager[None]:
        return nullcontext()

    def _announcements_delivered(self) -> None:
        pass

    def _hold_undelivered_announcements(self) -> None:
        pass

    def _seed_process_effects(
        self, session_id: str, processes: Sequence[object]
    ) -> None:
        pass

    def _rewrite_timed_out_callback(self, raw_callback: object) -> object:
        return raw_callback


class _PathFeed:
    def __init__(self, path: SessionApiPath, feed: SessionApiFeed) -> None:
        self._path = path
        self._feed = feed

    async def start(self, follower: SessionFollower) -> None:
        await self._feed.start(follower)

    async def history_rewound(self) -> None:
        await self._feed.history_rewound()

    async def close(self) -> None:
        await self._feed.close()
        await self._path.close()


async def _session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[UnifiedHarnessSessionBackendHost, SessionApiCommands]:
    use_answering_model(monkeypatch)
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)
    await commands.ensure_open()
    return host, commands


def _feed(commands: _Commands, *, approvals: Any = None) -> Any:
    path = SessionApiPath(
        cast(Any, _StubAdapter(commands.session_id)), cast(Any, commands)
    )
    if approvals is not None:
        path._approvals = approvals
        approvals.on_shown(path._show_approval)
    return _PathFeed(path, path.follower_feed(public_turn_fn=_public_turn))


async def _run_turn(commands: SessionApiCommands, text: str) -> None:
    await commands.transport.request(
        "app_server/session/turn/start",
        TurnStartParams(
            session_id=commands.transport.session_id,
            message=[TextContentBlock(text=text)],
        ),
        TurnStartResponse,
    )


async def _until(recorder: _Recorder, count: int) -> None:
    async with asyncio.timeout(_TIMEOUT_S):
        while len(recorder.turn_ends) < count:
            recorder.changed.clear()
            await recorder.changed.wait()


@pytest.mark.asyncio
async def test_a_feed_closed_while_it_reads_starts_no_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A feed whose start waits on the Session read.
    *Do*: Close the follower, then let the read answer.
    *Assert*: No stream is opened.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    commands.hold_reads = True
    follower = SessionFollower(commands.session_id)
    starting = follower.start(_feed(commands))
    await asyncio.wait_for(commands.reading.wait(), timeout=_TIMEOUT_S)

    # Do
    await follower.close()
    commands.release.set()
    await asyncio.wait_for(starting, timeout=_TIMEOUT_S)
    await asyncio.sleep(0)

    # Assert
    assert commands.streams_after == []
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_gate_start_retry_does_not_repeat_entries_or_drop_live_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate failure after attachment retries without reporting the baseline again.
    The attached stream still reports entries while the retry waits.
    """
    host, real = await _session(tmp_path, monkeypatch)
    completion = _local_actions.execute_completion

    async def streaming_completion(action: Any, *args: Any, **kwargs: Any) -> Any:
        await kwargs["delta_sink"](
            CompletionDelta(
                action_id=action.action_id,
                turn_id=action.turn_id,
                text="answer",
                restart=True,
            )
        )
        return await completion(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", streaming_completion)
    commands = _Commands(real)
    feed = _feed(commands)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    reported: list[tuple[str, str]] = []

    class _Entries(SessionFollowerConsumer):
        def entry_reported(self, entry: PublicHistoryEntry) -> None:
            reported.append((entry.id, str(entry.generation_status)))

    follower.add_consumer(recorder)
    follower.add_consumer(_Entries())
    retrying = asyncio.Event()
    release_retry = asyncio.Event()
    gate_attempts: list[bool] = []
    start_gate = feed._path._start_gate
    ensure_following = feed._path.ensure_following

    async def failing_gate(*, initial: bool = False) -> None:
        gate_attempts.append(initial)
        await start_gate(initial=initial)
        if len(gate_attempts) == 1:
            raise ConnectionError("initial gate reconciliation failed")

    async def held_retry(**kwargs: Any) -> ApiSessionState | None:
        if gate_attempts:
            retrying.set()
            await release_retry.wait()
        return await ensure_following(**kwargs)

    monkeypatch.setattr(feed._path, "_start_gate", failing_gate)
    monkeypatch.setattr(feed._path, "ensure_following", held_retry)
    try:
        await _run_turn(real, "before attachment")
        await follower.start(feed, at_open=SessionAtOpen(ended_turn_id=None))
        baseline = list(reported)
        assert baseline
        await asyncio.wait_for(retrying.wait(), timeout=_TIMEOUT_S)

        await _run_turn(real, "during retry")
        await _until(recorder, 2)
        during_retry = list(reported)
        assert len(during_retry) > len(baseline)
        assert during_retry[: len(baseline)] == baseline
        live_entries = during_retry[len(baseline) :]
        assert any(
            (entry_id, "in_progress") in live_entries
            and (entry_id, "completed") in live_entries
            for entry_id, _status in live_entries
        )
        assert recorder.resets == 0

        release_retry.set()
        async with asyncio.timeout(_TIMEOUT_S):
            while recorder.resets == 0:
                recorder.changed.clear()
                await recorder.changed.wait()
        after_retry = list(reported)
        await _run_turn(real, "after retry")
        await _until(recorder, 3)

        assert gate_attempts == [True, True]
        assert len(commands.read_bookmarks) == 1
        assert commands.streams_after == commands.read_bookmarks
        assert after_retry == during_retry
        assert len(reported) > len(after_retry)
        assert len(reported) == len(set(reported))
        assert len({ended.turn_id for ended in recorder.turn_ends}) == 3
        assert len(recorder.turn_ends) == 3
        assert recorder.resets == 1
    finally:
        release_retry.set()
        await follower.close()
        await real.close()
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_lost_stream_resumes_where_it_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose stream fails on its first batch.
    *Do*: Run two Turns.
    *Assert*: The stream is read again from where it stopped, and each Turn
    end is reported once.
    """
    # Prepare
    monkeypatch.setattr(path_module, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_module, "_RETRY_SECONDS", 0.01)
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    commands.stream_failures = 1
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))

    # Do
    await _run_turn(real, "first")
    await _until(recorder, 1)
    await _run_turn(real, "second")
    await _until(recorder, 2)

    # Assert
    assert len(commands.streams_after) >= 2
    assert commands.streams_after[0] == commands.streams_after[1]
    turn_ids = [ended.turn_id for ended in recorder.turn_ends]
    assert len(turn_ids) == 2
    assert len(set(turn_ids)) == 2
    assert all(ended.turn is not None for ended in recorder.turn_ends)
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_rewind_with_nothing_left_to_drain_resets_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session with no event since the follower read it.
    *Do*: Tell the follower that the Session was rewound.
    *Assert*: The reset is reported without waiting for the drain's time limit.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    loop = asyncio.get_running_loop()

    # Do
    started = loop.time()
    await follower.history_rewound()
    elapsed = loop.time() - started

    # Assert
    assert recorder.resets == 1
    assert elapsed < path_module._DRAIN_TIMEOUT_SECONDS / 2
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_feed_closed_during_a_rewind_starts_no_new_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session.
    *Do*: Start a rewind whose read waits, close the follower, let the read answer.
    *Assert*: No stream is opened after the first one, and no reset is reported.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    commands.hold_reads = True
    rewinding = asyncio.ensure_future(follower.history_rewound())
    await asyncio.wait_for(commands.reading.wait(), timeout=_TIMEOUT_S)

    # Do
    await follower.close()
    commands.release.set()
    await asyncio.wait_for(rewinding, timeout=_TIMEOUT_S)

    # Assert
    assert len(commands.streams_after) == 1
    assert recorder.resets == 0
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_failed_read_after_a_rewind_is_retried_and_following_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose reads fail after a rewind.
    *Do*: Tell the follower that the Session was rewound and run a Turn while
    the reads fail, then let them answer and run another Turn.
    *Assert*: The first Turn end comes from the old stream, resumed where it
    was; after a read answers, the follower follows a new stream and hears
    the second. The reset and each Turn end are reported once.
    """
    # Prepare
    monkeypatch.setattr(path_module, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_module, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_module, "_RETRY_MAX_SECONDS", 0.02)
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    commands.read_failures = 1_000_000

    # Do
    await follower.history_rewound()
    await _run_turn(real, "while reads fail")
    await _until(recorder, 1)
    streams_while_failing = list(commands.streams_after)
    commands.read_failures = 0
    async with asyncio.timeout(_TIMEOUT_S):
        while len(commands.streams_after) == len(streams_while_failing):
            await asyncio.sleep(0.01)
    await _run_turn(real, "after the retry")
    await _until(recorder, 2)

    # Assert
    # While the reads failed, the old stream went on from where it was;
    # afterwards, the new stream starts at the read that answered.
    first_read, new_read = commands.read_bookmarks
    assert streams_while_failing[0] == first_read
    assert new_read not in streams_while_failing
    assert commands.streams_after[-1] == new_read
    assert recorder.resets == 1
    turn_ids = [ended.turn_id for ended in recorder.turn_ends]
    assert len(turn_ids) == len(set(turn_ids)) == 2
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_between_the_old_stream_and_a_retried_read_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose read after a rewind fails, and whose
    stream then stops bringing events.
    *Do*: Run a Turn the stream does not bring, then let a read answer.
    *Assert*: The read reports the Turn's end and its answer, once.
    """
    # Prepare
    monkeypatch.setattr(path_module, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_module, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_module, "_RETRY_MAX_SECONDS", 0.02)
    monkeypatch.setattr(path_module, "_DRAIN_TIMEOUT_SECONDS", 0.05)
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    answers: list[str] = []

    class _Answers(SessionFollowerConsumer):
        def entry_reported(self, entry: Any) -> None:
            if (
                getattr(entry, "role", None) == "assistant"
                and entry.generation_status == "completed"
            ):
                answers.append(entry.id)

    follower.add_consumer(recorder)
    follower.add_consumer(_Answers())
    await follower.start(_feed(commands))
    commands.read_failures = 1_000_000
    await follower.history_rewound()
    commands.mute_streams = True

    # Do
    await _run_turn(real, "unheard")
    await real.transport.read_with_extensions(
        SessionReadParams(session_id=commands.session_id)
    )
    await asyncio.sleep(0.1)
    heard_before_read = len(recorder.turn_ends)
    commands.read_failures = 0
    await _until(recorder, 1)

    # Assert
    assert heard_before_read == 0
    assert len(recorder.turn_ends) == 1
    assert len(answers) == 1
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_every_turn_that_ends_while_a_rewind_reads_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose read after a rewind is held.
    *Do*: Run two Turns while the read is held, then let it answer.
    *Assert*: Both Turn ends are reported once, the older one too, though the
    read only holds the latest.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    commands.hold_reads = True
    rewinding = asyncio.ensure_future(follower.history_rewound())
    async with asyncio.timeout(_TIMEOUT_S):
        await commands.reading.wait()

    # Do
    await _run_turn(real, "first while the read waits")
    await _until(recorder, 1)
    await _run_turn(real, "second while the read waits")
    await _until(recorder, 2)
    commands.release.set()
    async with asyncio.timeout(_TIMEOUT_S):
        await rewinding

    # Assert
    turn_ids = [ended.turn_id for ended in recorder.turn_ends]
    assert len(turn_ids) == len(set(turn_ids)) == 2
    assert recorder.resets == 1
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_stream_that_fell_behind_is_picked_up_from_a_new_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose stream reports, once, that the
    follower fell behind the events it retains.
    *Do*: Run a Turn, then another.
    *Assert*: The follower reads the Session again and follows the stream
    from that read, and signals one history reset; both Turn ends are
    reported once.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    commands.stream_gaps = 1

    # Do
    await _run_turn(real, "while the stream falls behind")
    await _until(recorder, 1)
    await _run_turn(real, "after the new read")
    await _until(recorder, 2)

    # Assert
    assert len(commands.read_bookmarks) == 2
    assert commands.read_bookmarks[-1] in commands.streams_after
    assert recorder.resets == 1
    turn_ids = [ended.turn_id for ended in recorder.turn_ends]
    assert len(turn_ids) == len(set(turn_ids)) == 2
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_rewind_before_the_first_read_answers_is_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Session with an ended Turn, whose follower's first read
    waits until released.
    *Do*: Tell the follower of a rewind before the read answers, then let it
    answer.
    *Assert*: The follower reads the Session again for the rewind and signals
    one history reset.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    await _run_turn(real, "before the open")
    commands = _Commands(real)
    commands.hold_reads = True
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    first_attempt = follower.start(_feed(commands))
    await asyncio.wait_for(commands.reading.wait(), timeout=_TIMEOUT_S)

    # Do
    await follower.history_rewound()
    commands.release.set()
    await asyncio.wait_for(first_attempt, timeout=_TIMEOUT_S)

    # Assert
    assert len(commands.read_bookmarks) == 2
    assert recorder.resets == 1
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_target_runtime_stream_gap_is_picked_up_from_a_new_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose transport refuses the stream's
    cursor once with the target runtime's own cursor error, translated by
    the target's ``stream_gaps``.
    *Do*: Run a Turn, then another.
    *Assert*: The follower reads the Session again instead of resuming the
    refused cursor, signals one history reset, and reports both Turn ends.
    """
    # Prepare
    monkeypatch.setattr(path_module, "_RETRY_SECONDS", 30.0)
    monkeypatch.setattr(feed_module, "_RETRY_SECONDS", 30.0)
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real, stream_gaps=target_stream_gaps)
    commands.gap_error = lambda: LocalSessionEventCursorError(
        "local:expired:1", commands.session_id
    )
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    commands.stream_gaps = 1

    # Do
    await _run_turn(real, "while the cursor expires")
    await _until(recorder, 1)
    await _run_turn(real, "after the new read")
    await _until(recorder, 2)

    # Assert
    assert len(commands.read_bookmarks) == 2
    assert commands.read_bookmarks[-1] in commands.streams_after
    assert recorder.resets == 1
    turn_ids = [ended.turn_id for ended in recorder.turn_ends]
    assert len(turn_ids) == len(set(turn_ids)) == 2
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_rewind_whose_caller_is_cancelled_during_the_read_is_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose read after a rewind is held.
    *Do*: Cancel the caller of the rewind (the client request) while the read
    waits, let the read answer, then run a Turn.
    *Assert*: The follower still switches to a stream from the new read,
    reports the reset, and hears the Turn's end.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    await follower.start(_feed(commands))
    commands.hold_reads = True
    caller = asyncio.ensure_future(follower.history_rewound())
    await asyncio.wait_for(commands.reading.wait(), timeout=_TIMEOUT_S)

    # Do
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    commands.release.set()
    async with asyncio.timeout(_TIMEOUT_S):
        while recorder.resets == 0:
            await asyncio.sleep(0.01)
    await _run_turn(real, "after the cancelled rewind")
    await _until(recorder, 1)

    # Assert
    assert commands.streams_after[-1] == commands.read_bookmarks[-1]
    assert recorder.resets == 1
    assert len(recorder.turn_ends) == 1
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_entries_the_old_stream_brought_after_the_read_are_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A followed Session whose read after a rewind is taken, but
    answers late.
    *Do*: Run a Turn after the read was taken and before it answers, so the
    old stream brings its entries past the read's bookmark.
    *Assert*: Each entry is reported once, though the new stream follows from
    the read's bookmark and brings them again.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    reported: list[tuple[str, str]] = []

    class _Entries(SessionFollowerConsumer):
        def entry_reported(self, entry: Any) -> None:
            reported.append((entry.id, str(entry.generation_status)))

    follower.add_consumer(recorder)
    follower.add_consumer(_Entries())
    await follower.start(_feed(commands))
    commands.hold_after_read = True
    rewinding = asyncio.ensure_future(follower.history_rewound())
    await asyncio.wait_for(commands.read_taken.wait(), timeout=_TIMEOUT_S)

    # Do
    await _run_turn(real, "after the read was taken")
    await _until(recorder, 1)
    reported_by_old_stream = len(reported)
    commands.answer.set()
    await asyncio.wait_for(rewinding, timeout=_TIMEOUT_S)
    await _run_turn(real, "on the new stream")
    await _until(recorder, 2)

    # Assert
    assert reported_by_old_stream > 0
    assert commands.streams_after[-1] == commands.read_bookmarks[-1]
    assert len(reported) == len(set(reported))
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_the_state_read_at_start_and_on_a_reread_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An idle Session, its follower's consumer registered first.
    *Do*: Start the follower, then tell it the Session was rewound, which
    reads it again.
    *Assert*: The idle state with no open callback is reported after each read.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    commands = _Commands(real)
    follower = SessionFollower(commands.session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)
    idle = FollowedSessionState(status="idle", open_callback_ids=frozenset())

    # Do
    await follower.start(_feed(commands))
    at_start = list(recorder.states)
    await follower.history_rewound()

    # Assert
    assert at_start == [idle]
    assert recorder.states == [idle, idle]
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_the_feed_projects_its_read_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Session with one answered Turn, and a state reset that
        records its thread.
    *Do*: Start a follower on it.
    *Assert*: The feed's read reset its state, never on the event loop's thread.
    """
    # Prepare
    host, real = await _session(tmp_path, monkeypatch)
    await _run_turn(real, "first")
    threads: list[threading.Thread] = []
    reset = ApiSessionState.reset

    def recording(state: ApiSessionState, *args: Any) -> None:
        threads.append(threading.current_thread())
        reset(state, *args)

    monkeypatch.setattr(ApiSessionState, "reset", recording)
    follower = SessionFollower(real.transport.session_id)

    # Do
    await follower.start(_feed(_Commands(real)))

    # Assert
    assert threads
    assert threading.main_thread() not in threads
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_hidden_approval_callbacks_do_not_change_followed_state_while_shown_ones_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Session API follower wired with ``ApprovalPrompts`` and a
    ``SessionStatesWatch`` listening for ``session/states/changed``.
    *Do*: Start a turn, open and resolve an auto-approved (hidden) approval
    callback, then open an approval callback and show it through
    ``ApprovalPrompts.ask``, then resolve it.
    *Assert*: The hidden callback never changes ``FollowedSessionState`` and
    never fires ``session/states/changed``; the shown prompt flips the state
    to ``blocked`` and fires once on open and once on resolve.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AnsweredCallbackOutcome,
        ApprovalCallback as ApiApprovalCallback,
        CallbackOpenedEvent,
        CallbackResolvedEvent,
        TurnStartedEvent,
        TurnState,
    )
    from tests.app_server._session_api_harness import StreamBatches
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server._session_states import SessionStatesWatch
    from vibe.app_server.approvals import OpenApproval, RuleAnswer
    from vibe.app_server.approvals._tools import GatedTool, ToolGate

    host, real = await _session(tmp_path, monkeypatch)
    session_id = real.transport.session_id
    batches = StreamBatches(session_id)
    queue: asyncio.Queue[Any] = asyncio.Queue()

    class _InjectedCommands(_Commands):
        async def transport_stream(self, params: Any) -> AsyncIterator[Any]:
            self.streams_after.append(params.after_event_id)
            while True:
                batch = await queue.get()
                if batch is None:
                    return
                yield batch

    commands = _InjectedCommands(real)
    prompts = ApprovalPrompts(lambda _sid, _cid: None)
    follower = SessionFollower(session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)

    watch = SessionStatesWatch()
    owner = ("u-1", "", "", "c-1")
    idle = FollowedSessionState(status="idle", open_callback_ids=frozenset())
    watch.follow(follower, idle, owner)
    notices = 0

    def on_change(_session_id: str | None) -> None:
        nonlocal notices
        notices += 1

    watch.listen(owner, on_change)
    feed = _feed(commands, approvals=prompts)
    await follower.start(feed)

    # 1. Turn starts -> running (1 notice).
    await queue.put(
        batches.batch(TurnStartedEvent(turn=TurnState(id="turn-1", status="running")))
    )
    async with asyncio.timeout(_TIMEOUT_S):
        while notices < 1:
            await asyncio.sleep(0.01)

    # 2. Hidden (auto-approved) approval opens and resolves -> 0 extra notices.
    await queue.put(
        batches.batch(
            CallbackOpenedEvent(
                callback=ApiApprovalCallback(
                    id="auto-cb",
                    turn_id="turn-1",
                    tool_call_id="call-1",
                    name="file_system.read_file",
                    title="Approve read_file",
                    input={"path": "a.txt"},
                )
            )
        )
    )
    await queue.put(
        batches.batch(
            CallbackResolvedEvent(
                callback_id="auto-cb",
                outcome=AnsweredCallbackOutcome(
                    output={"type": "approval", "decision": {"type": "approve"}}
                ),
            )
        )
    )
    # Wait for the pump to apply both batches.
    async with asyncio.timeout(_TIMEOUT_S):
        while len(recorder.states) < 4:
            await asyncio.sleep(0.01)

    after_hidden_notices = notices
    after_hidden_states = list(recorder.states)

    # 3. Visible approval opens and is shown by the gate -> blocked (2nd notice).
    await queue.put(
        batches.batch(
            CallbackOpenedEvent(
                callback=ApiApprovalCallback(
                    id="prompt-cb",
                    turn_id="turn-1",
                    tool_call_id="call-2",
                    name="file_system.bash",
                    title="Approve bash",
                    input={"command": "echo hi"},
                )
            )
        )
    )
    async with asyncio.timeout(_TIMEOUT_S):
        while len(recorder.states) < 5:
            await asyncio.sleep(0.01)
    assert notices == 1

    asking = asyncio.create_task(
        prompts.ask(
            OpenApproval(
                callback_id="prompt-cb",
                session_id=session_id,
                turn_id="turn-1",
                tool_call_id="call-2",
                tool_id="file_system.bash",
                arguments={"command": "echo hi"},
                builtin=True,
            ),
            GatedTool(gate=ToolGate.BUILTIN, route="file_system.bash"),
            RuleAnswer(decision="ask", required_permissions=(), reason="check"),
            "check",
        )
    )
    async with asyncio.timeout(_TIMEOUT_S):
        while notices < 2:
            await asyncio.sleep(0.01)
    blocked_state = recorder.states[-1]

    # 4. Visible approval resolves -> running again (3rd notice).
    prompts.forget("prompt-cb")
    await queue.put(
        batches.batch(
            CallbackResolvedEvent(
                callback_id="prompt-cb",
                outcome=AnsweredCallbackOutcome(
                    output={"type": "approval", "decision": {"type": "approve"}}
                ),
            )
        )
    )
    async with asyncio.timeout(_TIMEOUT_S):
        while notices < 3:
            await asyncio.sleep(0.01)
    resumed_state = recorder.states[-1]

    # Assert
    running = FollowedSessionState(status="running", open_callback_ids=frozenset())
    assert after_hidden_notices == 1
    assert after_hidden_states == [idle, running, running, running]
    assert blocked_state == FollowedSessionState(
        status="blocked", open_callback_ids=frozenset({"prompt-cb"})
    )
    assert resumed_state == running
    assert notices == 3

    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    await queue.put(None)
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_approval_shown_before_callback_opened_still_updates_followed_state_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Session API follower wired with ``ApprovalPrompts`` and a
    ``SessionStatesWatch`` on a running turn.
    *Do*: ``ApprovalPrompts.ask`` runs before ``CallbackOpenedEvent`` arrives
    on the follower's stream, then ``CallbackOpenedEvent`` arrives.
    *Assert*: Before ``CallbackOpenedEvent``, no spurious change fires; once
    ``CallbackOpenedEvent`` arrives, ``FollowedSessionState`` flips to
    ``blocked`` with the callback ID and ``session/states/changed`` fires once.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        ApprovalCallback as ApiApprovalCallback,
        CallbackOpenedEvent,
        TurnStartedEvent,
        TurnState,
    )
    from tests.app_server._session_api_harness import StreamBatches
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server._session_states import SessionStatesWatch
    from vibe.app_server.approvals import OpenApproval, RuleAnswer
    from vibe.app_server.approvals._tools import GatedTool, ToolGate

    host, real = await _session(tmp_path, monkeypatch)
    session_id = real.transport.session_id
    batches = StreamBatches(session_id)
    queue: asyncio.Queue[Any] = asyncio.Queue()

    class _InjectedCommands(_Commands):
        async def transport_stream(self, params: Any) -> AsyncIterator[Any]:
            self.streams_after.append(params.after_event_id)
            while True:
                batch = await queue.get()
                if batch is None:
                    return
                yield batch

    commands = _InjectedCommands(real)
    prompts = ApprovalPrompts(lambda _sid, _cid: None)
    follower = SessionFollower(session_id)
    recorder = _Recorder()
    follower.add_consumer(recorder)

    watch = SessionStatesWatch()
    owner = ("u-1", "", "", "c-1")
    idle = FollowedSessionState(status="idle", open_callback_ids=frozenset())
    watch.follow(follower, idle, owner)
    notices = 0

    def on_change(_session_id: str | None) -> None:
        nonlocal notices
        notices += 1

    watch.listen(owner, on_change)
    feed = _feed(commands, approvals=prompts)
    await follower.start(feed)

    # 1. Turn starts -> running (1 notice).
    await queue.put(
        batches.batch(TurnStartedEvent(turn=TurnState(id="turn-1", status="running")))
    )
    async with asyncio.timeout(_TIMEOUT_S):
        while notices < 1:
            await asyncio.sleep(0.01)

    # 2. Gate shows the prompt BEFORE CallbackOpenedEvent reaches the follower.
    asking = asyncio.create_task(
        prompts.ask(
            OpenApproval(
                callback_id="prompt-cb",
                session_id=session_id,
                turn_id="turn-1",
                tool_call_id="call-1",
                tool_id="file_system.bash",
                arguments={"command": "echo hi"},
                builtin=True,
            ),
            GatedTool(gate=ToolGate.BUILTIN, route="file_system.bash"),
            RuleAnswer(decision="ask", required_permissions=(), reason="check"),
            "check",
        )
    )
    await asyncio.sleep(0)
    assert notices == 1

    # 3. CallbackOpenedEvent arrives -> blocked (2nd notice, once).
    await queue.put(
        batches.batch(
            CallbackOpenedEvent(
                callback=ApiApprovalCallback(
                    id="prompt-cb",
                    turn_id="turn-1",
                    tool_call_id="call-1",
                    name="file_system.bash",
                    title="Approve bash",
                    input={"command": "echo hi"},
                )
            )
        )
    )
    async with asyncio.timeout(_TIMEOUT_S):
        while notices < 2:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    assert notices == 2
    assert recorder.states[-1] == FollowedSessionState(
        status="blocked", open_callback_ids=frozenset({"prompt-cb"})
    )

    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    await queue.put(None)
    await follower.close()
    await real.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_notice_only_batch_does_not_poison_follower_resume_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extension-only notice batches must not advance the follower's resume cursor."""
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        TurnStartedEvent,
        TurnState,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import (
        StreamBatch,
        VibeExtensionEvent,
    )
    from tests.app_server._session_api_harness import StreamBatches

    monkeypatch.setattr(feed_module, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(feed_module, "_RETRY_MAX_SECONDS", 0.02)

    host, real = await _session(tmp_path, monkeypatch)
    sid = real.transport.session_id
    queue: asyncio.Queue[Any] = asyncio.Queue()

    class _DroppingCommands(_Commands):
        async def transport_stream(self, params: Any) -> AsyncIterator[Any]:
            self.streams_after.append(params.after_event_id)
            while (item := await queue.get()) is not None:
                if isinstance(item, Exception):
                    raise item
                yield item

    commands = _DroppingCommands(real)
    follower = SessionFollower(sid)
    follower.add_consumer(_Recorder())
    await follower.start(_feed(commands))

    target_batch = StreamBatches(sid).batch(
        TurnStartedEvent(turn=TurnState(id="turn-1", status="running"))
    )
    notice_batch = StreamBatch(
        events=(
            VibeExtensionEvent(
                event_id="notice:fabricated-1",
                emitted_at=1,
                session_id=sid,
                type="vibe.notice",
                data={"message": "hook notice"},
            ),
        )
    )
    for item in (target_batch, notice_batch, RuntimeError("transient stream drop")):
        await queue.put(item)

    async with asyncio.timeout(_TIMEOUT_S):
        while len(commands.streams_after) < 2:
            await asyncio.sleep(0.01)

    assert commands.streams_after[-1] == target_batch.events[-1].event_id
    await queue.put(None)
    await follower.close()
    await real.close()
    await host.shutdown()
