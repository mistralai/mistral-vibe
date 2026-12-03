"""The owner-wide notice that one of its sessions' state changed: its status,
or the callbacks open in it.
"""

from __future__ import annotations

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
    watch.relay_to(lambda owner, _session_id: relayed.append(owner[3]))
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
    watch.relay_to(lambda owner, session_id: relayed.append((owner[3], session_id)))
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
