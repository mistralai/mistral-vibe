"""The owner-wide notice that one of its sessions' state changed: its status,
or the callbacks open in it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vibe.app_server._session_follower import FollowedSessionState, SessionFollower
from vibe.app_server._session_states import SessionStatesWatch, followed_state
from vibe.app_server.models import (
    BlockedSessionStatus,
    OpenCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicSession,
    PublicSessionState,
    UserInputCallbackDetail,
)
from vibe.questions import QuestionChoice, UserQuestion, UserQuestionRequest

_ALICE = ("desktop", "org-1", "ws-1", "u-1")
_BOB = ("desktop", "org-1", "ws-1", "u-2")


def _state(status: str, *open_callback_ids: str) -> FollowedSessionState:
    return FollowedSessionState(
        status=status, open_callback_ids=frozenset(open_callback_ids)
    )


def _watched(
    at_follow: FollowedSessionState,
) -> tuple[SessionStatesWatch, SessionFollower, list[str], list[str]]:
    watch = SessionStatesWatch()
    follower = SessionFollower("s-1")
    heard: list[str] = []
    relayed: list[str] = []
    watch.listen(_ALICE, lambda _session_id: heard.append("alice"))
    watch.listen(_BOB, lambda _session_id: heard.append("bob"))
    watch.relay_to(lambda owner, _session_id, _settled: relayed.append(owner[3]))
    watch.follow(follower, at_follow, _ALICE)
    # Clear any initial live-session announcement so tests assert the subsequent action.
    heard.clear()
    relayed.clear()
    return watch, follower, heard, relayed


def test_a_state_like_the_last_tells_nothing() -> None:
    """*Prepare*: A followed session, idle.
    *Do*: Its follower reports it idle again, as each streamed message does.
    *Assert*: Nobody hears of it.
    """
    # Prepare
    _, follower, heard, relayed = _watched(_state("idle"))

    # Do
    follower.report_state(_state("idle"))

    # Assert
    assert heard == []
    assert relayed == []


def test_a_new_status_is_told_to_its_owner_and_relayed() -> None:
    """*Prepare*: A followed session of alice's, idle.
    *Do*: It starts running.
    *Assert*: Alice's listener hears it once, bob's does not, and the change
    is relayed once for alice.
    """
    # Prepare
    _, follower, heard, relayed = _watched(_state("idle"))

    # Do
    follower.report_state(_state("running"))
    follower.report_state(_state("running"))

    # Assert
    assert heard == ["alice"]
    assert relayed == ["u-1"]


def test_another_open_callback_under_the_same_status_is_told() -> None:
    """*Prepare*: A followed session blocked on one callback.
    *Do*: That callback closes as another opens, the session still blocked.
    *Assert*: Its owner hears the change.
    """
    # Prepare
    _, follower, heard, _ = _watched(_state("blocked", "cb-1"))

    # Do
    follower.report_state(_state("blocked", "cb-2"))

    # Assert
    assert heard == ["alice"]


def test_a_change_told_by_a_peer_is_not_relayed_again() -> None:
    """*Do*: A peer process tells this one that alice's states changed.
    *Assert*: Alice's listener here hears it; nothing is relayed back.
    """
    # Prepare
    watch, _, heard, relayed = _watched(_state("idle"))

    # Do
    watch.tell_here(_ALICE, "s-1")

    # Assert
    assert heard == ["alice"]
    assert relayed == []


def test_a_listener_that_stopped_hears_nothing() -> None:
    """*Prepare*: Alice's listener, stopped.
    *Do*: Her session starts running.
    *Assert*: The listener hears nothing.
    """
    # Prepare
    watch = SessionStatesWatch()
    follower = SessionFollower("s-1")
    heard: list[None] = []
    stop = watch.listen(_ALICE, lambda _session_id: heard.append(None))
    watch.follow(follower, _state("idle"), _ALICE)
    stop()

    # Do
    follower.report_state(_state("running"))

    # Assert
    assert heard == []


def _question(callback_id: str, session_id: str) -> PublicCallbackEntry:
    return PublicCallbackEntry(
        id=f"callback:{callback_id}",
        session_id=session_id,
        turn_id="t-1",
        callback_id=callback_id,
        title="Ship it?",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=UserInputCallbackDetail(
            request=UserQuestionRequest(
                questions=[
                    UserQuestion(
                        question="Ship it?",
                        options=[
                            QuestionChoice(label="Yes"),
                            QuestionChoice(label="No"),
                        ],
                    )
                ]
            )
        ),
        state=OpenCallbackState(),
    )


def test_a_read_holds_the_root_sessions_own_open_callbacks_only() -> None:
    """*Do*: Take the state of a session read while it waits on its own
    question and one of its subagents waits on another.
    *Assert*: It holds the root session's callback only.
    """
    # Prepare
    read = PublicSessionState(
        event_id=1,
        session=PublicSession(
            id="s-1",
            status=BlockedSessionStatus(
                active_turn_id="t-1", callback_id="root-cb", reason="user_input"
            ),
            created_at=1,
            updated_at=1,
        ),
        active_callbacks=[_question("root-cb", "s-1"), _question("child-cb", "c-1")],
    )

    # Do
    state = followed_state(read)

    # Assert
    assert state == _state("blocked", "root-cb")


def test_a_subagents_approval_opening_tells_nothing() -> None:
    """*Prepare*: A followed session waiting on its own approval.
    *Do*: One of its subagents opens an approval: the root session's state
    is the same.
    *Assert*: Nobody hears of it.
    """
    # Prepare
    _, follower, heard, relayed = _watched(_state("blocked", "root-cb"))

    # Do
    follower.report_state(_state("blocked", "root-cb"))

    # Assert
    assert heard == []
    assert relayed == []


def test_a_change_is_told_to_the_owner_that_holds_the_session() -> None:
    """*Prepare*: A session alice's channel holds, which bob's connection
    also followed last (one the server then refused it).
    *Do*: Its state changes.
    *Assert*: Alice hears it, as her list shows it; bob does not, and the
    change is relayed for alice.
    """
    # Prepare
    watch, follower, heard, relayed = _watched(_state("idle"))
    watch.owned_by(lambda session_id: {_ALICE} if session_id == "s-1" else set())
    watch.follow(follower, _state("idle"), _BOB)

    # Do
    follower.report_state(_state("running"))

    # Assert
    assert heard == ["alice"]
    assert relayed == ["u-1"]


def test_a_change_in_a_process_that_tracks_no_channels_is_told_to_its_follower() -> (
    None
):
    """*Prepare*: A session followed for alice in a process that tracks no
    channels (one that serves a single channel).
    *Do*: Its state changes.
    *Assert*: Alice hears it.
    """
    # Prepare
    watch, follower, heard, _ = _watched(_state("idle"))
    watch.owned_by(lambda _session_id: None)

    # Do
    follower.report_state(_state("running"))

    # Assert
    assert heard == ["alice"]


def test_a_change_of_a_tracked_session_nobody_holds_is_told_to_nobody() -> None:
    """*Prepare*: A session followed for alice in a process that tracks its
    channels, none of which holds it, and no owner left it running.
    *Do*: Its state changes.
    *Assert*: Nobody hears it, and nothing is relayed.
    """
    # Prepare
    watch, follower, heard, relayed = _watched(_state("idle"))
    watch.owned_by(lambda _session_id: set())

    # Do
    follower.report_state(_state("running"))

    # Assert
    assert heard == []
    assert relayed == []


def test_a_change_nobody_held_is_told_once_the_session_is_held_again() -> None:
    """*Prepare*: A session whose state changes while no channel holds it (a
    closing channel let it go and has not parked it yet).
    *Do*: It is held again (parked for alice), twice.
    *Assert*: Alice hears the change once, after it is held.
    """
    # Prepare
    holders: set[tuple[str, str, str, str]] = set()
    watch, follower, heard, relayed = _watched(_state("blocked", "cb-1"))
    watch.owned_by(lambda _session_id: holders)
    follower.report_state(_state("running"))
    unheld = list(heard)

    # Do
    holders.add(_ALICE)
    watch.held_again("s-1")
    watch.held_again("s-1")

    # Assert
    assert unheld == []
    assert heard == ["alice"]
    assert relayed == ["u-1"]


def test_a_session_held_again_with_no_change_tells_nothing() -> None:
    """*Prepare*: A followed session whose state did not change.
    *Do*: It is held again.
    *Assert*: Nobody hears of it.
    """
    # Prepare
    watch, _, heard, _ = _watched(_state("idle"))
    watch.owned_by(lambda _session_id: {_ALICE})

    # Do
    watch.held_again("s-1")

    # Assert
    assert heard == []


def test_a_change_nobody_held_is_told_to_its_follower_when_it_closes() -> None:
    """*Prepare*: A session of alice's whose state changes while no channel
    holds it (a closing channel let it go and has nothing to park).
    *Do*: The session closes, twice.
    *Assert*: Alice, whose channel followed it, hears the change once.
    """
    # Prepare
    watch, follower, heard, relayed = _watched(_state("blocked", "cb-1"))
    watch.owned_by(lambda _session_id: set())
    follower.report_state(_state("idle"))

    # Do
    watch.let_go("s-1")
    watch.let_go("s-1")

    # Assert
    assert heard == ["alice"]
    assert relayed == ["u-1"]


def test_a_change_nobody_held_is_told_to_the_channel_that_takes_it_over() -> None:
    """*Prepare*: A session whose state changes while no channel holds it.
    *Do*: Bob's channel opens it.
    *Assert*: Bob hears the change.
    """
    # Prepare
    holders: set[tuple[str, str, str, str]] = set()
    watch, follower, heard, _ = _watched(_state("blocked", "cb-1"))
    watch.owned_by(lambda _session_id: holders)
    follower.report_state(_state("idle"))

    # Do
    holders.add(_BOB)
    watch.follow(follower, _state("idle"), _BOB)

    # Assert
    assert heard == ["bob"]


def test_on_listening_changed_fires_on_empty_transitions() -> None:
    """*Prepare*: A ``SessionStatesWatch`` observing when listeners exist.
    *Do*: Register two listeners, remove one, then remove the last.
    *Assert*: The hook fires ``True`` on 0 -> 1 and ``False`` on 1 -> 0 only.
    """
    watch = SessionStatesWatch()
    transitions: list[bool] = []
    watch.on_listening_changed(transitions.append)

    stop_first = watch.listen(_ALICE, lambda _session_id: None)
    stop_second = watch.listen(_BOB, lambda _session_id: None)
    stop_first()
    stop_second()

    assert transitions == [True, False]


def test_a_change_carries_its_session_id_locally_and_across_peers() -> None:
    """*Prepare*: A followed session ``s-1`` of alice's, idle.
    *Do*: It starts running, then a peer reports ``s-2`` changed and an older
    peer reports a change without a session id.
    *Assert*: Alice's listener receives ``s-1``, ``s-2``, and ``None``; only
    ``s-1`` is relayed to peers with its session id.
    """
    watch = SessionStatesWatch()
    follower = SessionFollower("s-1")
    heard: list[str | None] = []
    relayed: list[tuple[str, str]] = []
    watch.listen(_ALICE, heard.append)
    watch.relay_to(
        lambda owner, session_id, _settled: relayed.append((owner[3], session_id))
    )
    watch.follow(follower, _state("idle"), _ALICE)

    follower.report_state(_state("running"))
    follower.report_state(_state("running"))
    watch.tell_here(_ALICE, "s-2")
    watch.tell_here(_ALICE, None)

    assert heard == ["s-1", "s-2", None]
    assert relayed == [("u-1", "s-1")]


def test_follow_announces_a_live_resumed_session_once_and_ignores_idle() -> None:
    """*Prepare*: Alice's listener watching ``SessionStatesWatch``.
    *Do*: Follow a newly-opened idle session, a newly-opened running session
    (as a left turn resumed before activation), and re-follow that running
    session (as a client attaching a parked session).
    *Assert*: Only the first follow of the running session notifies, once, with
    its session id.
    """
    watch = SessionStatesWatch()
    heard: list[str | None] = []
    watch.listen(_ALICE, heard.append)

    idle_follower = SessionFollower("s-idle")
    running_follower = SessionFollower("s-running")

    watch.follow(idle_follower, _state("idle"), _ALICE)
    watch.follow(running_follower, _state("running"), _ALICE)
    watch.follow(running_follower, _state("running"), _ALICE)

    assert heard == ["s-running"]


def test_viewed_release_treats_pending_callbacks_read_as_background_view_traffic() -> (
    None
):
    from vibe.app_server._idle_release import REQUESTS_A_VIEW_SENDS

    assert "session/pendingCallbacks/read" in REQUESTS_A_VIEW_SENDS
    assert "session/states/subscribe" in REQUESTS_A_VIEW_SENDS
    assert "session/pendingCallback/answer" not in REQUESTS_A_VIEW_SENDS


def test_follow_with_weak_backend_reader_releases_follower_on_gc() -> None:
    import gc
    import weakref

    class _FakeBackend:
        def __init__(self) -> None:
            self.session_follower = SessionFollower("s-gc")

    watch = SessionStatesWatch()
    backend: _FakeBackend | None = _FakeBackend()
    backend_ref = weakref.ref(backend)

    async def _read_session() -> None:
        _ = backend_ref()
        return None

    watch.follow(
        backend.session_follower, _state("idle"), _ALICE, read_session=_read_session
    )
    assert len(watch._followed) == 1

    backend = None
    gc.collect()
    assert len(watch._followed) == 0


@pytest.mark.asyncio
async def test_settled_callback_skips_read_session_when_title_is_already_known(
    tmp_path: Path,
) -> None:
    from vibe.app_server._effect_models import ShellEffectDetail, ShellEffectInput
    from vibe.app_server._session_hosts import SessionHosts
    from vibe.app_server._settled_callbacks import SettledCallbacksStore
    from vibe.app_server.models import (
        AnsweredCallbackState,
        ApprovalCallbackDetail,
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
        EffectCallDisplay,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
        PublicSession,
        RequiredPermission,
    )
    from vibe.permissions import PermissionScope

    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: 10_000)
    hosts = SessionHosts()
    watch = SessionStatesWatch()
    watch.record_settled_to(store, hosts)

    read_calls = 0

    async def _read_session() -> PublicSession | None:
        nonlocal read_calls
        read_calls += 1
        return None

    titled = PublicSession(
        id="s-titled",
        title="Already titled",
        status=BlockedSessionStatus(
            active_turn_id="t-1", callback_id="cb-1", reason="approval"
        ),
        created_at=1_000,
        updated_at=2_000,
        cwd="/tmp/repo",
    )
    follower = SessionFollower("s-titled")
    watch.follow(
        follower,
        _state("blocked", "cb-1"),
        _ALICE,
        session=titled,
        read_session=_read_session,
    )

    callback = PublicCallbackEntry(
        id="cb-1",
        session_id="s-titled",
        created_at=1_000,
        updated_at=2_000,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id="cb-1",
        title="Approve",
        detail=ApprovalCallbackDetail(
            effect=ShellEffectDetail(
                tool_name="bash",
                input=ShellEffectInput(command="ls"),
                display=EffectCallDisplay(summary="Run ls", status_text="Running ls"),
            ),
            required_permissions=[
                RequiredPermission(
                    scope=PermissionScope.COMMAND_PATTERN,
                    invocation_pattern="ls",
                    session_pattern="ls *",
                    label="Run ls",
                )
            ],
            choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
            reason="Needs approval",
        ),
        state=AnsweredCallbackState(
            output=ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
            )
        ),
    )

    follower.report_entries([callback])
    entries, _ = await store.read(_ALICE)
    assert [e.callback.callback_id for e in entries] == ["cb-1"]
    assert entries[0].title == "Already titled"
    assert read_calls == 0
    await store.close()


@pytest.mark.asyncio
async def test_settled_callback_reads_untitled_session_falls_back_on_error_skips_hosted_and_upgrades_cancelled(
    tmp_path: Path,
) -> None:
    from vibe.app_server._effect_models import ShellEffectDetail, ShellEffectInput
    from vibe.app_server._session_hosts import SessionHosts
    from vibe.app_server._settled_callbacks import SettledCallbacksStore
    from vibe.app_server.models import (
        AnsweredCallbackState,
        ApprovalCallbackDetail,
        ApprovalCallbackOutput,
        ApprovalDecision,
        ApprovalDecisionType,
        CancelledCallbackState,
        EffectCallDisplay,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
        PublicSession,
    )

    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: 10_000)
    hosts = SessionHosts()
    watch = SessionStatesWatch()
    watch.record_settled_to(store, hosts)

    def _callback(
        session_id: str,
        callback_id: str,
        state: AnsweredCallbackState | CancelledCallbackState,
    ) -> PublicCallbackEntry:
        return PublicCallbackEntry(
            id=callback_id,
            session_id=session_id,
            created_at=1_000,
            updated_at=2_000,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            callback_id=callback_id,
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
        )

    # 1. Untitled session calls read_session() and picks up its refreshed title;
    #    a duplicate cancelled callback is deduped, while answered upgrades cancelled.
    untitled = PublicSession(
        id="s-untitled",
        title=None,
        status=BlockedSessionStatus(
            active_turn_id="t-1", callback_id="cb-1", reason="approval"
        ),
        created_at=1_000,
        updated_at=2_000,
        cwd="/tmp/repo",
    )
    read_calls = 0

    async def _read_titled() -> PublicSession | None:
        nonlocal read_calls
        read_calls += 1
        return untitled.model_copy(update={"title": "Fresh title"})

    f1 = SessionFollower("s-untitled")
    watch.follow(
        f1,
        _state("blocked", "cb-1"),
        _ALICE,
        session=untitled,
        read_session=_read_titled,
    )
    f1.report_entries([
        _callback("s-untitled", "cb-1", CancelledCallbackState(reason="interrupted"))
    ])
    await store.flush()
    assert read_calls == 1

    # Duplicate cancelled is ignored by _record_once; answered upgrades it.
    f1.report_entries([
        _callback("s-untitled", "cb-1", CancelledCallbackState(reason="interrupted"))
    ])
    f1.report_entries([
        _callback(
            "s-untitled",
            "cb-1",
            AnsweredCallbackState(
                output=ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                )
            ),
        )
    ])
    entries, _ = await store.read(_ALICE)
    assert len(entries) == 1
    assert entries[0].title == "Fresh title"
    assert isinstance(entries[0].callback.state, AnsweredCallbackState)

    # 2. When read_session() raises, _persist_settled falls back to cached session.
    async def _failing_read() -> PublicSession | None:
        raise RuntimeError("transient read error")

    f2 = SessionFollower("s-fallback")
    watch.follow(
        f2,
        _state("blocked", "cb-2"),
        _ALICE,
        session=untitled.model_copy(update={"id": "s-fallback"}),
        read_session=_failing_read,
    )
    f2.report_entries([
        _callback("s-fallback", "cb-2", CancelledCallbackState(reason="stopped"))
    ])
    entries_after_fallback, _ = await store.read(_ALICE)
    assert {e.callback.callback_id for e in entries_after_fallback} == {"cb-1", "cb-2"}

    # 3. Archived session returned by read_session() is skipped.
    async def _archived_read() -> PublicSession | None:
        return untitled.model_copy(
            update={"id": "s-archived", "archived_at": 5_000, "title": "Archived"}
        )

    f3 = SessionFollower("s-archived")
    watch.follow(
        f3,
        _state("blocked", "cb-3"),
        _ALICE,
        session=untitled.model_copy(update={"id": "s-archived"}),
        read_session=_archived_read,
    )
    f3.report_entries([
        _callback("s-archived", "cb-3", CancelledCallbackState(reason="stopped"))
    ])
    entries_after_archived, _ = await store.read(_ALICE)
    assert {e.callback.callback_id for e in entries_after_archived} == {"cb-1", "cb-2"}
    await store.close()


def _settled_cancelled(session_id: str, callback_id: str) -> PublicCallbackEntry:
    from vibe.app_server._effect_models import ShellEffectDetail, ShellEffectInput
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalDecisionType,
        CancelledCallbackState,
        EffectCallDisplay,
    )

    return PublicCallbackEntry(
        id=callback_id,
        session_id=session_id,
        created_at=1_000,
        updated_at=2_000,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id=callback_id,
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
        state=CancelledCallbackState(reason="stopped"),
    )


def _untitled(session_id: str) -> PublicSession:
    return PublicSession(
        id=session_id,
        title=None,
        status=BlockedSessionStatus(
            active_turn_id="t-1", callback_id="cb-1", reason="approval"
        ),
        created_at=1_000,
        updated_at=2_000,
        cwd="/tmp/repo",
    )


@pytest.mark.asyncio
async def test_a_hydration_that_reads_another_session_is_ignored(
    tmp_path: Path,
) -> None:
    """*Prepare*: An untitled followed session ``s-old`` whose title read answers
    with a titled session ``s-new`` (the backend's id changed meanwhile).
    *Do*: One of its callbacks settles.
    *Assert*: Nothing is filed under ``s-new``; the entry stays ``s-old``'s.
    """
    from vibe.app_server._session_hosts import SessionHosts
    from vibe.app_server._settled_callbacks import SettledCallbacksStore

    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: 10_000)
    watch = SessionStatesWatch()
    watch.record_settled_to(store, SessionHosts())

    async def _read_another() -> PublicSession | None:
        return _untitled("s-new").model_copy(update={"title": "New title"})

    follower = SessionFollower("s-old")
    watch.follow(
        follower,
        _state("blocked", "cb-1"),
        _ALICE,
        session=_untitled("s-old"),
        read_session=_read_another,
    )

    follower.report_entries([_settled_cancelled("s-old", "cb-1")])
    await store.flush()

    entries, _ = await store.read(_ALICE)
    assert [(e.session_id, e.title) for e in entries] == [("s-old", None)]
    await store.close()


@pytest.mark.asyncio
async def test_discarding_a_session_ends_its_title_hydration(tmp_path: Path) -> None:
    """*Prepare*: An untitled followed session whose title read never answers,
    with a callback settled meanwhile.
    *Do*: The session is deleted: discarded, then forgotten everywhere.
    *Assert*: The forget returns instead of waiting on the read, and nothing
    is persisted for the session.
    """
    import asyncio

    from vibe.app_server._session_hosts import SessionHosts
    from vibe.app_server._settled_callbacks import SettledCallbacksStore

    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: 10_000)
    watch = SessionStatesWatch()
    watch.record_settled_to(store, SessionHosts())
    started = asyncio.Event()

    async def _read_forever() -> PublicSession | None:
        started.set()
        await asyncio.Event().wait()
        return None

    follower = SessionFollower("s-gone")
    watch.follow(
        follower,
        _state("blocked", "cb-1"),
        _ALICE,
        session=_untitled("s-gone"),
        read_session=_read_forever,
    )
    follower.report_entries([_settled_cancelled("s-gone", "cb-1")])
    await asyncio.wait_for(started.wait(), timeout=2)

    watch.discard("s-gone")
    await asyncio.wait_for(store.forget_everywhere(("s-gone",)), timeout=2)

    entries, _ = await store.read(_ALICE)
    assert entries == []
    await store.close()


@pytest.mark.asyncio
async def test_a_callback_settling_after_a_discard_files_nothing(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two followed sessions, one untitled whose title read never
    answers and one titled, both discarded.
    *Do*: A callback settles in each, then the sessions are forgotten.
    *Assert*: The forget returns and nothing is persisted.
    """
    import asyncio

    from vibe.app_server._session_hosts import SessionHosts
    from vibe.app_server._settled_callbacks import SettledCallbacksStore

    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: 10_000)
    watch = SessionStatesWatch()
    watch.record_settled_to(store, SessionHosts())

    async def _read_forever() -> PublicSession | None:
        await asyncio.Event().wait()
        return None

    untitled = SessionFollower("s-untitled")
    titled = SessionFollower("s-titled")
    watch.follow(
        untitled,
        _state("blocked", "cb-1"),
        _ALICE,
        session=_untitled("s-untitled"),
        read_session=_read_forever,
    )
    watch.follow(
        titled,
        _state("blocked", "cb-2"),
        _ALICE,
        session=_untitled("s-titled").model_copy(update={"title": "Titled"}),
    )

    watch.discard("s-untitled")
    watch.discard("s-titled")
    untitled.report_entries([_settled_cancelled("s-untitled", "cb-1")])
    titled.report_entries([_settled_cancelled("s-titled", "cb-2")])
    await asyncio.wait_for(
        store.forget_everywhere(("s-untitled", "s-titled")), timeout=2
    )
    await store.flush()

    entries, _ = await store.read(_ALICE)
    assert entries == []
    await store.close()


@pytest.mark.asyncio
async def test_cancelling_the_task_awaiting_a_hydration_propagates() -> None:
    """*Prepare*: A followed session whose title read never answers, awaited.
    *Do*: The awaiting task is cancelled.
    *Assert*: The cancellation propagates and no read is left behind.
    """
    import asyncio

    from vibe.app_server._session_states import _States

    started = asyncio.Event()

    async def _read_forever() -> PublicSession | None:
        started.set()
        await asyncio.Event().wait()
        return None

    states = _States(
        lambda _s: None,
        lambda _s, _c: None,
        "s-1",
        _ALICE,
        _state("blocked", "cb-1"),
        read_session=_read_forever,
    )
    task = asyncio.ensure_future(states.hydrate())
    await asyncio.wait_for(started.wait(), timeout=2)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert states._hydrations == set()
