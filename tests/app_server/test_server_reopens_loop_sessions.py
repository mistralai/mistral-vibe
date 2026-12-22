"""A client that opts in at ``initialize`` also has the app server reopen the
idle sessions its owner left with scheduled loops, so the loops go on firing.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import time
from typing import Any

import pytest

from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    OTHER_USER,
    _answer_at_once,
    _answer_then_hold,
    _left_mid_turn_by,
    _Multiplexed,
    _pausable_stores,
    _persist_sessions,
    _read_once_idle,
)
from tests.app_server.test_parked_sessions import _browser_tools
from tests.app_server.test_server_resumes_left_turns import (
    _open_resuming,
    _Resuming,
    _until_completed,
)
from vibe.app_server._parked_sessions import ParkedChannel
from vibe.app_server._process_services import ProcessServices

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")

_LOOP_PROMPT = "check the PR"


def _prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every model call answers at once and records its request."""
    seen: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(json.dumps(action.model_dump(mode="json")))
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    return seen


def _loops_file(tmp_path: Path, session_id: str, folder: str = "dead") -> Path:
    return tmp_path / folder / "unified" / session_id / "scheduled-loops.json"


async def _left_with_loop(
    owner: dict[str, Any],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    *,
    archived: bool = False,
    with_loop: bool = True,
    interval: str = "1h",
    workspace_roots: list[str] | None = None,
) -> str:
    """An idle session ``owner`` ran a turn in, opened with
    ``workspace_roots`` beside its cwd, with a loop overdue by the time the
    next app server reads its store.
    """
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **owner)
    if workspace_roots is None:
        session_id = await first.start("1", tmp_path)
    else:
        started = await first.rpc(
            "1",
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(tmp_path),
                    "workspaceRoots": [str(tmp_path), *workspace_roots],
                }
            },
        )
        session_id = started["state"]["session"]["id"]
    await first.turn("1", session_id, "say hi")
    await _read_once_idle(first, session_id)
    if with_loop:
        await first.rpc(
            "1",
            "loops/create",
            {"sessionId": session_id, "interval": interval, "prompt": _LOOP_PROMPT},
        )
    if archived:
        await first.rpc(
            "1", "session/archive", {"sessionId": session_id, "archived": True}
        )
    # Idle, the session leaves the same store whether its process is killed
    # or closes.
    await first.close()
    shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    _persist_sessions(config_dir, tmp_path, "dead")
    if with_loop:
        path = _loops_file(tmp_path, session_id)
        stored = json.loads(path.read_text())
        for loop in stored["loops"]:
            loop["next_fire_at"] = time.time() - 600
        path.write_text(json.dumps(stored))
    return session_id


async def _left_mid_turn_with_loop(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    failed_recoveries: int,
) -> str:
    """A session with an overdue loop whose turn waits on its model call when
    its app server dies, after ``failed_recoveries`` recoveries of that turn.
    """
    from mistralai_vibe_local_harness.vibe._recovery_attempts import (
        interrupted_turn_id,
        record_recovery_attempt,
    )
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    calls = _answer_then_hold(monkeypatch)
    calls[0].set()
    stores = _pausable_stores(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    session_id = await first.start("1", tmp_path)
    await first.rpc(
        "1",
        "loops/create",
        {"sessionId": session_id, "interval": "1h", "prompt": _LOOP_PROMPT},
    )
    await first.turn("1", session_id, "work on it")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    with stores:
        shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    path = _loops_file(tmp_path, session_id)
    stored = json.loads(path.read_text())
    for loop in stored["loops"]:
        loop["next_fire_at"] = time.time() - 600
    path.write_text(json.dumps(stored))
    store = UnifiedSessionStore(tmp_path / "dead", session_id)
    turn_id = interrupted_turn_id(store.load())
    assert turn_id is not None
    for _ in range(failed_recoveries):
        record_recovery_attempt(store.session_root, turn_id)
    return session_id


def _carried_on(prompts: list[str]) -> list[str]:
    """The model calls of the stopped turn: none carries the loop's prompt."""
    return [prompt for prompt in prompts if _LOOP_PROMPT not in prompt]


async def _until_fired(server: _Multiplexed, prompts: list[str]) -> None:
    """Until a turn ran and settled."""
    for _ in range(500):
        in_flight = await server.rpc("1", "session/turnsInFlight/read", {})
        if prompts and not in_flight["sessions"]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the loop never fired")


_REPORT_KEYS = {
    "status",
    "is_takeover",
    "session_count",
    "outcome_counts",
    "overdue_count",
    "overdue_fired_count",
    "is_timed_out",
    "duration_ms",
}


async def _reopen_reported(events: list[dict[str, Any]]) -> dict[str, Any]:
    for _ in range(500):
        done = [
            event["properties"]
            for event in events
            if event["event_name"] == "vibe.loop_session_reopen.done"
        ]
        if done:
            (properties,) = done
            return properties
        await asyncio.sleep(0.02)
    raise AssertionError("the reopen was never reported")


async def _until_parked(process_services: ProcessServices, session_id: str) -> None:
    for _ in range(500):
        if process_services.open_sessions.parked(session_id) is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the session was never kept open")


@pytest.mark.asyncio
async def test_an_overdue_loop_fires_once_after_a_restart_then_goes_on(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    # Prepare: alice's idle session, its hourly loop overdue since the restart.
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    prompts.clear()

    # Do: her Desktop connects again and opts in; it opens nothing itself.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_fired(second, prompts)
    for _ in range(100):
        if process_services.open_sessions.parked(session_id) is None:
            break
        await asyncio.sleep(0.05)
    left = await second.rpc("1", "session/leftTurns/read", {})
    stored = json.loads(_loops_file(tmp_path, session_id).read_text())
    parked = process_services.open_sessions.parked(session_id)
    reported = await _reopen_reported(telemetry_events)
    await second.close()

    # Assert: it fired once, is due again in an hour, unloaded back to the
    # lightweight registry, and is no left turn.
    assert len(prompts) == 1
    assert _LOOP_PROMPT in prompts[0]
    (loop,) = stored["loops"]
    assert loop["next_fire_at"] > time.time() + 3000
    assert parked is None
    assert left["turns"] == []
    # One report for the restart: the session reopened and its overdue loop
    # fired. Counts only, no session id; the outcomes in one object.
    assert {key: reported[key] for key in _REPORT_KEYS - {"duration_ms"}} == {
        "status": "success",
        "is_takeover": False,
        "session_count": 1,
        "outcome_counts": {
            "reopened": 1,
            "carried_on_turn": 0,
            "ended_turn": 0,
            "already_open": 0,
            "deleted": 0,
            "running_elsewhere": 0,
            "stopped": 0,
            "failed": 0,
            "unsettled": 0,
        },
        "overdue_count": 1,
        "overdue_fired_count": 1,
        "is_timed_out": False,
    }
    assert not {key for key in reported if key.endswith("_count")} - _REPORT_KEYS
    assert session_id not in json.dumps(reported)


@pytest.mark.asyncio
async def test_a_loop_reopen_leaves_out_the_folders_its_client_withdrew(
    config_dir: Path,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: An older Desktop opened an idle session with its shared
        attachments folder, which holds every session's attachments, beside
        the session's own folder inside it; the session's loop is overdue.
    *Do*: Desktop connects again, withdrawing the shared folder, and the
        server reopens the session to fire the loop.
    *Assert*: The loop's turn runs with the session's own folder but not the
        shared one.
    """
    configs: list[Any] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        if _LOOP_PROMPT in json.dumps(action.model_dump(mode="json")):
            configs.append(args[2])
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    shared = tmp_path_factory.mktemp("code-attachments").resolve()
    own = shared / "session-a"
    own.mkdir()
    await _left_with_loop(
        DESKTOP,
        config_dir,
        tmp_path,
        process_services,
        workspace_roots=[str(shared), str(own)],
    )

    second = _Resuming(process_services)
    await _open_resuming(
        second, "1", DESKTOP, client_tools={"withdrawnRoots": [str(shared)]}
    )
    await _until_fired(second, configs)
    await second.close()

    roots = configs[0].workspace.roots
    assert own in roots
    assert shared not in roots


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "archived", "lister"),
    [(DESKTOP, True, DESKTOP), (DESKTOP, False, OTHER_USER)],
    ids=["archived", "other-owner"],
)
async def test_the_server_leaves_archived_and_other_owners_loop_sessions_alone(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    owner: dict[str, Any],
    archived: bool,
    lister: dict[str, Any],
) -> None:
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(
        owner, config_dir, tmp_path, process_services, archived=archived
    )
    prompts.clear()

    second = _Resuming(process_services)
    await _open_resuming(second, "1", lister)
    await asyncio.sleep(0.5)
    parked = process_services.open_sessions.parked(session_id)
    await second.close()

    assert prompts == []
    assert parked is None


@pytest.mark.asyncio
async def test_only_the_owner_s_unheld_loop_sessions_are_listed(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a session with a loop and one without, both alice's.
    _prompts(monkeypatch)
    with_loop = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)
    await server.open("2", **OTHER_USER)
    without = await server.start("1", tmp_path)
    await server.turn("1", without, "say hi")
    await _read_once_idle(server, without)

    # Do
    as_owner = await server.rpc("1", "session/list", {"scheduledLoops": True})
    as_other = await server.rpc("2", "session/list", {"scheduledLoops": True})
    narrowed = await server.rpc(
        "1", "session/list", {"scheduledLoops": True, "sessionIds": [without]}
    )
    await server.open("3", **DESKTOP)
    await server.rpc("3", "session/resume", {"sessionId": with_loop})
    while_held = await server.rpc("1", "session/list", {"scheduledLoops": True})
    await server.close()

    # Assert
    assert [item["id"] for item in as_owner["items"]] == [with_loop]
    assert as_other["items"] == []
    assert narrowed["items"] == []
    assert while_held["items"] == []


@pytest.mark.asyncio
async def test_a_client_opening_a_reopened_loop_session_attaches_to_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server reopened alice's fast loop session (<= 120s keep-warm).
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(
        DESKTOP, config_dir, tmp_path, process_services, interval="60s"
    )
    prompts.clear()
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_parked(process_services, session_id)
    await _until_fired(second, prompts)

    # Do: she opens the chat on the same process.
    await _open_resuming(second, "2", DESKTOP)
    resumed = await second.rpc("2", "session/resume", {"sessionId": session_id})
    loops = await second.rpc("2", "loops/list", {"sessionId": session_id})

    # Assert: the same live session, now with a client, its loop still set.
    parked = process_services.open_sessions.parked(session_id)
    await second.close()
    assert resumed["state"]["session"]["id"] == session_id
    assert parked is None
    assert [loop["prompt"] for loop in loops["loops"]] == [_LOOP_PROMPT]


@pytest.mark.asyncio
async def test_a_client_declaring_other_client_tools_opens_a_reopened_loop_session(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server reopened alice's fast loop session (<= 120s keep-warm),
    # with the client tools her Desktop declared then.
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(
        DESKTOP, config_dir, tmp_path, process_services, interval="60s"
    )
    prompts.clear()
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_parked(process_services, session_id)
    await _until_fired(second, prompts)
    parked = process_services.open_sessions.parked(session_id)
    assert parked is not None
    kept_open = parked.root()

    # Do: her Desktop now declares more client tools, and she opens the chat
    # and sends a message.
    await _open_resuming(second, "2", DESKTOP, client_tools=_browser_tools(tmp_path))
    resumed = await second.request("2", "session/resume", {"sessionId": session_id})
    assert "error" not in resumed, resumed
    (opened,) = [
        root
        for server in second.servers
        if (root := server._server._root) is not None and root.session_id == session_id
    ]
    prompts.clear()
    await second.turn("2", session_id, "hello")
    await _until_fired(second, prompts)
    loops = await second.rpc("2", "loops/list", {"sessionId": session_id})

    # Assert: the idle session reopens from its store on her channel, its loop
    # still set.
    parked = process_services.open_sessions.parked(session_id)
    await second.close()
    assert resumed["result"]["state"]["session"]["id"] == session_id
    assert parked is None
    assert opened is not kept_open
    assert [loop["prompt"] for loop in loops["loops"]] == [_LOOP_PROMPT]


@pytest.mark.asyncio
async def test_a_client_declaring_other_client_tools_attaches_during_a_loop_turn(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server reopened alice's loop session; its loop's turn runs.
    _prompts(monkeypatch)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    loop_called = asyncio.Event()

    async def hold(action: Any, *args: Any, **kwargs: Any) -> Any:
        loop_called.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", hold)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(loop_called.wait(), timeout=10)
    await _until_parked(process_services, session_id)
    parked = process_services.open_sessions.parked(session_id)
    assert parked is not None
    kept_open = parked.root()

    # Do: her Desktop, now declaring more client tools, opens it meanwhile.
    await _open_resuming(second, "2", DESKTOP, client_tools=_browser_tools(tmp_path))
    resumed = await second.request("2", "session/resume", {"sessionId": session_id})

    # Assert: attached to the running session, its loop turn still running.
    attached = [
        root
        for server in second.servers
        if (root := server._server._root) is not None and root.session_id == session_id
    ]
    still_parked = process_services.open_sessions.parked(session_id)
    await second.close()
    assert "error" not in resumed, resumed
    assert resumed["result"]["state"]["turns"][-1]["status"] == "in_progress"
    assert still_parked is None
    assert attached == [kept_open]


@pytest.mark.asyncio
async def test_a_reopened_loop_session_can_still_be_deleted(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server keeps alice's fast loop session warm with no client.
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(
        DESKTOP, config_dir, tmp_path, process_services, interval="60s"
    )
    prompts.clear()
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_parked(process_services, session_id)
    await _until_fired(second, prompts)

    # Do: she deletes it.
    deleted = await second.request("1", "session/delete", {"sessionId": session_id})

    # Assert: its loop stops with it.
    parked = process_services.open_sessions.parked(session_id)
    await second.close()
    assert "error" not in deleted, deleted
    assert parked is None
    assert not (tmp_path / "dead" / "unified" / session_id).exists()


@pytest.mark.asyncio
async def test_a_delete_is_refused_when_closing_the_reopened_session_fails(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server keeps alice's fast loop session warm; closing it fails.
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(
        DESKTOP, config_dir, tmp_path, process_services, interval="60s"
    )
    prompts.clear()
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_parked(process_services, session_id)
    await _until_fired(second, prompts)

    closes: list[str] = []

    async def fail(self: ParkedChannel) -> None:
        closes.append(session_id)
        raise RuntimeError("close failed")

    # Do: she deletes it.
    with monkeypatch.context() as patch:
        patch.setattr(ParkedChannel, "stop", fail)
        deleted = await second.request("1", "session/delete", {"sessionId": session_id})

    # Assert: the delete is refused, and the session stays kept and stored.
    parked = process_services.open_sessions.parked(session_id)
    await second.close()
    assert closes == [session_id]
    assert deleted["error"]["code"] == "conflict", deleted
    assert parked is not None
    assert (tmp_path / "dead" / "unified" / session_id).exists()


@pytest.mark.asyncio
async def test_a_client_opening_an_unstamped_session_becomes_its_owner(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a loop session stored before sessions recorded their owner.
    _prompts(monkeypatch)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    owner_file = tmp_path / "dead" / "unified" / session_id / "owner.json"
    owner_file.unlink()
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)

    # Do: alice opens it.
    await server.rpc("1", "session/resume", {"sessionId": session_id})
    await server.rpc("1", "session/stop", {"sessionId": session_id})
    await server.closed("1")
    await server.open("2", **DESKTOP)
    listed = await server.rpc("2", "session/list", {"scheduledLoops": True})
    await server.close()

    # Assert: it is hers now, so the next restart reopens it.
    assert json.loads(owner_file.read_text())["account"]["userId"] == "u-1"
    assert [item["id"] for item in listed["items"]] == [session_id]


@pytest.mark.asyncio
async def test_a_client_closing_its_loop_session_closes_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice has a session with a loop open in her Desktop.
    _prompts(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP)
    await _open_resuming(server, "2", DESKTOP)
    session_id = await server.start("2", tmp_path)
    await server.turn("2", session_id, "say hi")
    await _read_once_idle(server, session_id, channel="2")
    await server.rpc(
        "2",
        "loops/create",
        {"sessionId": session_id, "interval": "1h", "prompt": _LOOP_PROMPT},
    )

    # Do: Desktop closes it, as it does to delete or archive it.
    await server.rpc("2", "session/stop", {"sessionId": session_id})
    await server.closed("2")
    parked = process_services.open_sessions.parked(session_id)
    await server.close()

    # Assert
    assert parked is None


@pytest.mark.asyncio
async def test_a_delete_during_the_server_s_reopen_waits_for_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server is reopening alice's overdue loop session after the restart.
    hold = asyncio.Event()

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        if _LOOP_PROMPT in json.dumps(action.model_dump(mode="json")):
            await hold.wait()
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    gate = asyncio.Event()
    second = _Resuming(process_services, gate)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(second.resuming.wait(), timeout=10)

    # Do: she deletes it while the overdue loop wake is in flight.
    deleting = asyncio.ensure_future(
        second.request("1", "session/delete", {"sessionId": session_id})
    )
    await asyncio.sleep(0.3)
    waited = not deleting.done()
    gate.set()
    deleted = await asyncio.wait_for(deleting, timeout=10)

    # Assert: the delete waited for the wake, then conflicted because the
    # overdue loop's turn started running.
    parked = process_services.open_sessions.parked(session_id)
    hold.set()
    await second.close()
    assert waited
    assert deleted["error"]["code"] == "conflict", deleted
    assert deleted["error"]["data"]["harnessCode"] == "session_busy"
    assert parked is not None
    assert (tmp_path / "dead" / "unified" / session_id).exists()


@pytest.mark.asyncio
async def test_a_left_turn_kept_open_for_its_loops_is_no_left_turn_once_it_ends(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a turn alice left in a session that also has a fast (<= 120s) loop.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    _loops_file(tmp_path, session_id).write_text(
        json.dumps({
            "format": "vibe.scheduled-loops/v1",
            "loops": [
                {
                    "id": "loop0001",
                    "interval_seconds": 60,
                    "prompt": _LOOP_PROMPT,
                    "next_fire_at": time.time() + 60,
                    "created_at": time.time(),
                }
            ],
        })
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)

    # Do: the server carries the turn on, which then ends.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_completed(second, "1", session_id)
    await _until_fired(second, ["the left turn"])
    left = await second.rpc("1", "session/leftTurns/read", {})
    stopped = await second.rpc("1", "session/leftTurns/interrupt", {})
    parked = process_services.open_sessions.parked(session_id)
    await second.close()

    # Assert: it stays open for its loop, but no left turn runs any more.
    assert parked is not None
    assert left["turns"] == []
    assert [turn["outcome"] for turn in stopped["turns"]] == ["already_ended"]


@pytest.mark.asyncio
async def test_a_loop_turn_after_the_left_turn_ended_is_no_left_turn(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: a turn alice left in a session whose loop is overdue.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    _loops_file(tmp_path, session_id).write_text(
        json.dumps({
            "format": "vibe.scheduled-loops/v1",
            "loops": [
                {
                    "id": "loop0001",
                    "interval_seconds": 3600,
                    "prompt": _LOOP_PROMPT,
                    "next_fire_at": time.time() - 60,
                    "created_at": time.time() - 3600,
                }
            ],
        })
    )
    loop_called = asyncio.Event()

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        if _LOOP_PROMPT in json.dumps(action.model_dump(mode="json")):
            loop_called.set()
            await asyncio.Event().wait()
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)

    # Do: the server carries the left turn on; once it ends, the loop fires.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(loop_called.wait(), timeout=10)
    left = await second.rpc("1", "session/leftTurns/read", {})
    stopped = await second.rpc("1", "session/leftTurns/interrupt", {})
    running = process_services.open_sessions.parked(session_id)
    await second.close()

    # Assert: the loop's turn runs on and is no left turn.
    assert left["turns"] == []
    assert [turn["outcome"] for turn in stopped["turns"]] == ["already_ended"]
    assert running is not None


@pytest.mark.asyncio
async def test_a_delete_leaves_a_reopened_session_alone_while_its_loop_turn_runs(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server reopened alice's loop session; its loop's turn runs.
    _prompts(monkeypatch)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    loop_called = asyncio.Event()

    async def hold(action: Any, *args: Any, **kwargs: Any) -> Any:
        loop_called.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", hold)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(loop_called.wait(), timeout=10)

    # Do: she deletes it meanwhile.
    deleted = await second.request("1", "session/delete", {"sessionId": session_id})

    # Assert: the delete is refused as busy, and the turn runs on.
    parked = process_services.open_sessions.parked(session_id)
    await second.close()
    assert deleted["error"]["code"] == "conflict", deleted
    assert parked is not None


@pytest.mark.asyncio
async def test_a_loop_reopen_ends_a_stopped_turn_past_its_recovery_cap(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    # Prepare: alice's loop session whose stopped turn failed recovery twice.
    from mistralai_vibe_local_harness.vibe._recovery_attempts import (
        MAX_RECOVERY_ATTEMPTS,
    )

    session_id = await _left_mid_turn_with_loop(
        config_dir,
        tmp_path,
        monkeypatch,
        process_services,
        failed_recoveries=MAX_RECOVERY_ATTEMPTS,
    )
    prompts = _prompts(monkeypatch)

    from mistralai_vibe_local_harness.vibe._recovery_attempts import interrupted_turn_id
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    # Do: her Desktop connects again and opts in.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await _until_fired(second, prompts)
    reported = await _reopen_reported(telemetry_events)
    await second.close()

    # Assert: the stopped turn never runs again, and ended, it is left for no
    # later launch to carry on; the loop fires once. The report says so.
    assert len(_carried_on(prompts)) == 0
    assert len(prompts) == 1
    store = UnifiedSessionStore(tmp_path / "dead", session_id)
    assert interrupted_turn_id(store.load()) is None
    assert (
        reported["outcome_counts"]["ended_turn"],
        reported["outcome_counts"]["reopened"],
        reported["overdue_fired_count"],
    ) == (1, 0, 1)


@pytest.mark.asyncio
async def test_a_stopped_turn_under_its_cap_is_resumed_once_as_a_left_turn(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's loop session left mid-turn, its turn never recovered.
    await _left_mid_turn_with_loop(
        config_dir, tmp_path, monkeypatch, process_services, failed_recoveries=0
    )
    prompts = _prompts(monkeypatch)

    # Do: her Desktop connects again and opts in.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    for _ in range(200):
        if any(_LOOP_PROMPT in prompt for prompt in prompts):
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the loop never fired")
    await _until_fired(second, prompts)
    await second.close()

    # Assert: the stopped turn is carried on once, not ended by the loop's
    # reopen; the loop fires once after it.
    assert len(_carried_on(prompts)) == 1
    assert len(prompts) == 2


@pytest.mark.asyncio
async def test_a_loop_turn_starting_after_a_carried_on_turn_is_no_left_turn(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from mistralai_vibe_local_harness.vibe._session import (
        UnifiedHarnessSessionBackend as Session,
    )

    # Prepare: alice's loop session left mid-turn; its overdue loop's turn is
    # held as it starts, once the left turn was carried on.
    session_id = await _left_mid_turn_with_loop(
        config_dir, tmp_path, monkeypatch, process_services, failed_recoveries=0
    )
    _prompts(monkeypatch)
    started = asyncio.Event()
    hold = asyncio.Event()
    start_scheduled_turn = Session.start_scheduled_turn

    async def held(
        self: Session, params: object, loop_id: str, **kwargs: Any
    ) -> object:
        result = await start_scheduled_turn(self, params, loop_id, **kwargs)
        started.set()
        await hold.wait()
        return result

    monkeypatch.setattr(Session, "start_scheduled_turn", held)

    # Do: her Desktop opts in; the left turn ends and the loop's turn starts.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    try:
        await asyncio.wait_for(started.wait(), 10)
        left = await second.rpc("1", "session/leftTurns/read", {})
    finally:
        hold.set()
    await second.close()

    # Assert: the loop's turn is not read as the left turn running on.
    assert [turn for turn in left["turns"] if turn["sessionId"] == session_id] == []


@pytest.mark.asyncio
async def test_a_turn_running_as_a_loop_turn_opens_is_not_the_loops(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from mistralai_vibe_local_harness.vibe._session import (
        UnifiedHarnessSessionBackend as Session,
    )
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter as Adapter,
    )
    from vibe.app_server.models import TextContentBlock
    from vibe.app_server.protocol import TurnStartParams

    # Prepare: alice's idle loop session, reopened for its overdue loop; a
    # turn of hers starts as the loop's turn is about to open, and holds.
    _prompts(monkeypatch)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)

    async def hold(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", hold)
    adapters: list[Adapter] = []
    start_scheduled_loop = Adapter._start_scheduled_loop

    async def after_her_turn(self: Adapter, scheduled: Any) -> None:
        adapters.append(self)
        await self.start_turn(
            TurnStartParams(
                session_id=self.session_id, message=[TextContentBlock(text="mine")]
            )
        )
        await start_scheduled_loop(self, scheduled)

    monkeypatch.setattr(Adapter, "_start_scheduled_loop", after_her_turn)
    opening = asyncio.Event()

    # Takes the loop's content meta too, though it never starts the turn.
    async def opened(
        self: Session, params: object, loop_id: str, **_kwargs: Any
    ) -> object:
        opening.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Session, "start_scheduled_turn", opened)

    # Do: her Desktop opts in; the loop's turn opens while her turn runs.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    try:
        await asyncio.wait_for(opening.wait(), 10)
        (adapter,) = adapters
        runs_loop_turn = adapter.runs_loop_turn
    finally:
        await second.close()

    # Assert: her running turn is not taken for the loop's.
    assert adapter.session_id == session_id
    assert runs_loop_turn is False


def _turn_left_after_the_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing of left turns finds none: a turn left after it started."""
    from tests.app_server import test_server_resumes_left_turns as resuming

    listed = resuming.list_on_own_channel

    async def list_on_own_channel(serve: Any, params: Any, kind: Any) -> list[str]:
        found = await listed(serve, params, kind)
        return found if kind == "loops" else []

    monkeypatch.setattr(resuming, "list_on_own_channel", list_on_own_channel)


@pytest.mark.asyncio
async def test_a_loop_reopen_carries_on_a_turn_left_after_the_listing(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    # Prepare: alice's loop session left mid-turn under its cap, which only
    # the loop listing finds.
    await _left_mid_turn_with_loop(
        config_dir, tmp_path, monkeypatch, process_services, failed_recoveries=0
    )
    _turn_left_after_the_listing(monkeypatch)
    prompts = _prompts(monkeypatch)

    # Do: her Desktop connects again and opts in.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    for _ in range(200):
        if any(_LOOP_PROMPT in prompt for prompt in prompts):
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the loop never fired")
    await _until_fired(second, prompts)
    reported = await _reopen_reported(telemetry_events)
    await second.close()

    # Assert: the server carries the turn on once rather than ending it; the
    # loop fires once after it. The report says so, and waits for no overdue
    # loop behind the carried-on turn.
    assert len(_carried_on(prompts)) == 1
    assert len(prompts) == 2
    assert (
        reported["outcome_counts"]["carried_on_turn"],
        reported["outcome_counts"]["ended_turn"],
        reported["overdue_count"],
    ) == (1, 0, 0)


@pytest.mark.asyncio
async def test_a_turn_a_loop_reopen_carries_on_can_be_read_and_stopped(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: as above; the carried-on turn's model call holds.
    session_id = await _left_mid_turn_with_loop(
        config_dir, tmp_path, monkeypatch, process_services, failed_recoveries=0
    )
    _turn_left_after_the_listing(monkeypatch)
    carried_on = asyncio.Event()

    async def hold(*_args: Any, **_kwargs: Any) -> Any:
        carried_on.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", hold)

    # Do: her Desktop opts in, reads the left turns, then stops them.
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    try:
        await asyncio.wait_for(carried_on.wait(), 10)
        await _until_parked(process_services, session_id)
        left = await second.rpc("1", "session/leftTurns/read", {})
        stopped = await second.rpc("1", "session/leftTurns/interrupt", {})
    finally:
        await second.close()

    # Assert: the turn reads as running, and the stop interrupts it.
    assert left["turns"] == [{"sessionId": session_id, "state": "running"}]
    assert stopped["turns"] == [{"sessionId": session_id, "outcome": "interrupted"}]


@pytest.mark.asyncio
async def test_a_delete_during_the_loop_listing_leaves_nothing_to_reopen(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests.app_server import test_server_resumes_left_turns as resuming

    # Prepare: the server lists alice's loop sessions after the restart; the
    # listing has found hers and has not answered yet.
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(DESKTOP, config_dir, tmp_path, process_services)
    prompts.clear()
    listed = resuming.list_on_own_channel
    found = asyncio.Event()
    answer = asyncio.Event()

    async def list_on_own_channel(serve: Any, params: Any, kind: Any) -> list[str]:
        sessions = await listed(serve, params, kind)
        if kind == "loops":
            found.set()
            await answer.wait()
        return sessions

    monkeypatch.setattr(resuming, "list_on_own_channel", list_on_own_channel)
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(found.wait(), timeout=10)

    # Do: she deletes it, then the listing answers.
    with caplog.at_level("WARNING"):
        deleted = await second.request("1", "session/delete", {"sessionId": session_id})
        answer.set()
        await asyncio.sleep(0.2)
        left = await second.rpc("1", "session/leftTurns/read", {})
    parked = process_services.open_sessions.parked(session_id)
    tracked = process_services.scheduled_loops.tracked_sessions((
        "desktop",
        "org-1",
        "ws-1",
        "u-1",
    ))
    await second.close()

    # Assert: the delete went through, and the registry dropped it quietly:
    # no loop fired, nothing was logged as failing.
    assert "error" not in deleted, deleted
    assert tracked == set()
    assert parked is None
    assert prompts == []
    assert left["turns"] == []
    assert not (tmp_path / "dead" / "unified" / session_id).exists()
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("vibe.app_server")
    ] == []


@pytest.mark.asyncio
async def test_a_session_never_listed_for_a_reopen_is_deleted_as_before(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's idle session has no loop: no listing ever names it.
    _prompts(monkeypatch)
    session_id = await _left_with_loop(
        DESKTOP, config_dir, tmp_path, process_services, with_loop=False
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)

    # Do: she deletes it.
    deleted = await second.request("1", "session/delete", {"sessionId": session_id})
    await second.close()

    # Assert: the delete takes it at once, with nothing to wait for.
    assert "error" not in deleted, deleted
    assert not process_services.open_sessions.resuming(session_id)
    assert not (tmp_path / "dead" / "unified" / session_id).exists()
