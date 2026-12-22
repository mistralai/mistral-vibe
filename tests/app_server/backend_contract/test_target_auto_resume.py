"""Auto-resume, owner stamping, interrupted listing, and cross-owner guards
for target-runtime Sessions.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
import json
from pathlib import Path
import time
from typing import Any, cast

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.vibe._recovery_attempts import (
    MAX_RECOVERY_ATTEMPTS,
    record_recovery_attempt,
    recovery_exhausted,
)
from mistralai_vibe_local_harness.vibe._session_owner import read_owner
from mistralai_vibe_local_harness.vibe._storage import SessionLease
from tests.app_server.backend_contract.test_target_runtime import (
    _has_tool_result,
    _is_child_call,
    _spawn_call,
)
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    OTHER_USER,
    _Multiplexed,
    _read_once_idle,
)
from tests.app_server.test_server_resumes_left_turns import _Resuming, _until_completed
from vibe.app_server import (
    _idle_release,
    _left_turns,
    _target_recovery,
    _target_runtime,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host_port import TARGET_JOURNAL, sessions_dir
from vibe.app_server._target_runtime import TargetRuntimeHost
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.trusted_folders import trusted_folders_manager

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_Leave = Callable[..., Coroutine[Any, Any, str]]


@pytest.fixture(autouse=True)
def _target_auto_resume_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    monkeypatch.setattr(_left_turns, "STARTUP_GRACE_S", 0.0)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 0.0)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    trusted_folders_manager.add_trusted(folder)
    return folder


@pytest.fixture
def sessions(tmp_path: Path) -> Path:
    return sessions_dir(str(tmp_path / "sessions"))


class _LendingResuming(_Resuming):
    """Answer Desktop ``platformCredentials/resolve`` requests in the background."""

    def __init__(
        self, services: ProcessServices, gate: asyncio.Event | None = None
    ) -> None:
        super().__init__(services, gate=gate)
        self.services = services
        self._answers: dict[tuple[str, int], asyncio.Future[Any]] = {}
        self._notifications: list[tuple[str, dict[str, Any]]] = []
        self._activity = asyncio.Event()
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        async for frame in self._incoming:
            channel, msg = frame["channelId"], frame["message"]
            if msg is None:
                continue
            if msg.get("method") == "platformCredentials/resolve":
                with suppress(Exception):
                    await self.client.send({
                        "channelId": channel,
                        "message": {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {
                                "status": "ready",
                                "kind": "oauth_access_token",
                                "token": "desktop-token",
                                "audience": msg["params"]["audience"],
                                "expiresAt": 2_000_000_000_000,
                                "revision": "rev-1",
                            },
                        },
                    })
                continue
            if "method" not in msg:
                fut = self._answers.pop((channel, msg.get("id")), None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
            elif "id" not in msg:
                self._notifications.append((channel, msg))
                self._activity.set()

    async def request(self, channel: str, method: str, params: dict[str, Any]) -> Any:
        self._request_id += 1
        req_id = self._request_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._answers[(channel, req_id)] = fut
        await self.client.send({
            "channelId": channel,
            "message": {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params,
            },
        })
        return await asyncio.wait_for(fut, timeout=10)

    async def wait_for_notification(self, channel: str, method: str) -> dict[str, Any]:
        async with asyncio.timeout(10):
            while True:
                for ch, msg in self._notifications:
                    if ch == channel and msg.get("method") == method:
                        return msg
                self._activity.clear()
                await self._activity.wait()

    async def close(self) -> None:
        await super().close()
        self._reader.cancel()
        with suppress(asyncio.CancelledError):
            await self._reader


async def _open_channel(
    srv: _Resuming,
    channel: str,
    owner: dict[str, Any],
    *,
    resuming: bool = False,
    idle_release: bool = False,
) -> None:
    caps: dict[str, Any] = {}
    if owner["entrypoint"] == "desktop":
        caps["platformCredentials"] = {
            "version": 1,
            "kind": "oauth_access_token",
            "lifetime": "process",
        }
    if resuming:
        caps["resumeLeftTurns"] = True
    if idle_release:
        caps["idleSessionRelease"] = True
    params: dict[str, Any] = {
        "clientInfo": {
            "name": "target-auto-resume-test",
            "version": "1",
            "entrypoint": owner["entrypoint"],
        },
        "capabilities": caps,
    }
    if owner.get("account") is not None:
        params["account"] = owner["account"]
    await srv.rpc(channel, "initialize", params)
    await srv.client.send({
        "channelId": channel,
        "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
    })


@asynccontextmanager
async def _server(
    *owners: dict[str, Any], resuming: bool = False, gate: asyncio.Event | None = None
) -> AsyncIterator[_LendingResuming]:
    services = ProcessServices.create()
    srv = _LendingResuming(services, gate=gate)
    await srv.started()
    try:
        for i, owner in enumerate(owners, start=1):
            await _open_channel(srv, str(i), owner, resuming=resuming and i == 1)
        yield srv
    finally:
        await srv.close()
        await services.close()


async def _ids(srv: _Multiplexed, ch: str, **params: Any) -> list[str]:
    return [s["id"] for s in (await srv.rpc(ch, "session/list", params))["items"]]


async def _status(srv: _Multiplexed, ch: str, sid: str, *, via: str = "list") -> str:
    if via == "read":
        read = await srv.rpc(ch, "session/read", {"sessionId": sid})
        return read["state"]["session"]["status"]["type"]
    items = (await srv.rpc(ch, "session/list", {}))["items"]
    return {s["id"]: s["status"]["type"] for s in items}[sid]


@pytest.fixture
def leave(
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> _Leave:
    build, gated = (
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
    )

    async def _run(*, subagent: bool = False, hold_root: bool = False) -> str:
        rs, rr = asyncio.Event(), asyncio.Event()
        cs, cr = asyncio.Event(), asyncio.Event()
        child_calls = 0

        def answer(req: httpx.Request) -> httpx.Response:
            nonlocal child_calls
            if not subagent:
                return gated("held", started=rs, release=rr)
            if _is_child_call(req):
                child_calls += 1
                if child_calls == 1:
                    return gated("c", started=cs, release=cr)
                return build("ok")
            if _has_tool_result(req):
                return (
                    gated("r", started=rs, release=rr)
                    if hold_root
                    else build("delegated")
                )
            return _spawn_call(build)

        target_model.mock(side_effect=answer)
        try:
            async with _server(DESKTOP) as srv:
                sid = await srv.start("1", workspace)
                await srv.turn("1", sid, "work")
                if not subagent or hold_root:
                    await asyncio.wait_for(rs.wait(), timeout=10)
                else:
                    await _read_once_idle(srv, sid)
                if subagent:
                    await asyncio.wait_for(cs.wait(), timeout=10)
                await srv.rpc("1", "session/stop", {"sessionId": sid})
                return sid
        finally:
            rr.set()
            cr.set()

    return _run


@pytest.mark.asyncio
async def test_owner_stamping_queued_turn_and_idle_leaf_perf_guard(
    workspace: Path,
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target_model.mock(side_effect=lambda _: backend_contract_mistral_response("ok"))
    async with _server(DESKTOP) as srv:
        sid = await srv.start("1", workspace)
        session_dir = sessions / sid
        assert not (session_dir / "owner.json").exists()
        await srv.turn("1", sid, "hello")
        await _read_once_idle(srv, sid)
        assert read_owner(session_dir) == DESKTOP
        await srv.rpc("1", "session/stop", {"sessionId": sid})

    def _forbid(*_a: object, **_k: object) -> Any:
        raise AssertionError("idle leaf must skip journal read and lease probe")

    async with _server(DESKTOP, OTHER_USER) as srv:
        with monkeypatch.context() as scoped:
            scoped.setattr(_target_recovery, "load_reopen_state", _forbid)
            scoped.setattr(_target_recovery, "held_session_ids", _forbid)
            assert await _ids(srv, "1", interrupted=True) == []
        await srv.rpc("2", "session/resume", {"sessionId": sid})
        assert read_owner(session_dir) == DESKTOP
        await srv.turn("2", sid, "take over")
        await _read_once_idle(srv, sid, channel="2")
        assert read_owner(session_dir) == OTHER_USER
        await srv.rpc("2", "session/stop", {"sessionId": sid})

    journal = session_dir / TARGET_JOURNAL
    state = json.loads(journal.read_text(encoding="utf-8"))
    state["turns_to_drive"] = ["turn-queued"]
    journal.write_text(json.dumps(state), encoding="utf-8")
    journal.with_name(f"{journal.stem}.summary.json").unlink()
    async with _server(OTHER_USER, DESKTOP) as srv:
        listed = (await srv.rpc("1", "session/list", {"interrupted": True}))["items"]
        assert [(s["id"], s["status"]) for s in listed] == [
            (sid, {"type": "running", "activeTurnId": "turn-queued"})
        ]
        refused = await srv.request("2", "session/resume", {"sessionId": sid})
        assert refused["error"]["data"]["harnessCode"] == "session_busy"

    host = TargetRuntimeHost(str(sessions.parent))
    try:
        assert not await host.stamp_owner(sid, DESKTOP, only_unstamped=True)
        assert await host.stamp_owner(sid, OTHER_USER, only_unstamped=True)
        assert not await host.stamp_owner(sid, None)
        assert read_owner(session_dir) is None
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_interrupted_listing_live_lease_and_cross_owner_recovery(
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    leave: _Leave,
) -> None:
    sid = await leave()
    calls_before = target_model.call_count
    session_dir = sessions / sid
    meta_file = session_dir / "meta.json"
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    meta["owed_replies"] = [{"to_session_id": "caller", "turn_id": "turn-1"}]
    meta_file.write_text(json.dumps(meta), encoding="utf-8")

    async with _server(
        DESKTOP, OTHER_USER, {"entrypoint": "cli", "account": None}
    ) as srv:
        mine = (await srv.rpc("1", "session/list", {"interrupted": True}))["items"]
        assert [(s["id"], s["status"]["type"]) for s in mine] == [(sid, "running")]
        turn_id = mine[0]["status"]["activeTurnId"]
        assert await _ids(srv, "2", interrupted=True) == []
        assert await _ids(srv, "3", interrupted=True) == []
        assert await _ids(srv, "1", owesReply=True) == [sid]
        assert await _ids(srv, "2", owesReply=True) == []
        assert await _status(srv, "1", sid) == "idle"
        assert sid in await _ids(srv, "2")
        read = await srv.rpc("1", "session/read", {"sessionId": sid})
        assert read["state"]["session"]["status"]["type"] == "idle"
        assert read["state"]["turns"][-1]["status"] == "interrupted"

        lease = SessionLease(sessions.parent, sid)
        lease.acquire()
        try:
            assert await _ids(srv, "1", interrupted=True) == []
            assert await _status(srv, "1", sid) == "running"
            assert await _status(srv, "1", sid, via="read") == "running"
        finally:
            lease.release()

        assert await _status(srv, "2", sid, via="read") == "idle"
        for extra in ({}, {"interruptUnrecoverableLeftTurn": True}):
            refused = await srv.request(
                "2", "session/resume", {"sessionId": sid, **extra}
            )
            assert refused["error"]["code"] == ProtocolErrorCode.CONFLICT
            assert refused["error"]["data"]["harnessCode"] == "session_busy"
        assert read_owner(session_dir) == DESKTOP
        assert await _ids(srv, "1", interrupted=True) == [sid]

    target_root = session_dir / "target"
    for _ in range(MAX_RECOVERY_ATTEMPTS):
        record_recovery_attempt(target_root, turn_id)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)
    async with _server(DESKTOP, OTHER_USER, resuming=True, gate=asyncio.Event()) as srv:
        assert await _status(srv, "1", sid) == "idle"
        assert await _status(srv, "1", sid, via="read") == "idle"
        still_busy = await srv.request("2", "session/resume", {"sessionId": sid})
        assert still_busy["error"]["data"]["harnessCode"] == "session_busy"
        params = {"sessionId": sid, "interruptUnrecoverableLeftTurn": True}
        await srv.rpc("2", "session/resume", params)
        settled = await _read_once_idle(srv, sid, channel="2")
        assert settled["state"]["turns"][-1]["status"] == "interrupted"
        assert target_model.call_count == calls_before
        assert not recovery_exhausted(target_root, turn_id)


@pytest.mark.asyncio
async def test_desktop_auto_resumes_left_turn_and_preserves_projection(
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    leave: _Leave,
) -> None:
    sid = await leave()
    target_model.mock(return_value=backend_contract_mistral_response("carried on"))
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)
    gate = asyncio.Event()

    def _forbid_live(*_a: object, **_k: object) -> bool:
        raise AssertionError("lease probe must not run for unexhausted resuming turn")

    async with _server(DESKTOP, OTHER_USER, resuming=True, gate=gate) as srv:
        assert await _status(srv, "1", sid, via="read") == "running"
        assert await _status(srv, "2", sid, via="read") == "idle"
        with monkeypatch.context() as scoped:
            scoped.setattr(_target_runtime, "held_session_ids", _forbid_live)
            assert await _status(srv, "1", sid) == "running"

        await asyncio.wait_for(srv.resuming.wait(), timeout=10)
        assert await _status(srv, "1", sid) == "running"
        assert await _status(srv, "1", sid, via="read") == "running"

        gate.set()
        completed = await _until_completed(srv, "1", sid)
        assert completed["state"]["turns"][-1]["status"] == "completed"
        assert await _ids(srv, "1", interrupted=True) == []


@pytest.mark.asyncio
async def test_subagent_left_turn_listing_guard_interrupt_and_exhausted_grace(
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    leave: _Leave,
) -> None:
    idle_root_sid = await leave(subagent=True)
    calls_before = target_model.call_count
    async with _server(DESKTOP, OTHER_USER) as srv:
        assert await _ids(srv, "1", interrupted=True) == [idle_root_sid]
        assert await _ids(srv, "2", interrupted=True) == []
        refused = await srv.request("2", "session/resume", {"sessionId": idle_root_sid})
        assert refused["error"]["code"] == ProtocolErrorCode.CONFLICT
        assert refused["error"]["data"]["harnessCode"] == "session_busy"
        params = {"sessionId": idle_root_sid, "interruptLeftTurn": True}
        await srv.rpc("2", "session/resume", params)
        await _read_once_idle(srv, idle_root_sid, channel="2")
        assert target_model.call_count == calls_before
        await srv.rpc("2", "session/stop", {"sessionId": idle_root_sid})
        assert await _ids(srv, "1", interrupted=True) == []

    held_root_sid = await leave(subagent=True, hold_root=True)
    left = await _target_recovery.TargetRecoveryTracker(
        sessions, local_live=set
    ).saved_left_turns(held_root_sid)
    child_id, child_turn = next((m, t) for m, t in left if m != held_root_sid)
    for _ in range(MAX_RECOVERY_ATTEMPTS):
        record_recovery_attempt(sessions / child_id / "target", child_turn)
    monkeypatch.setattr(_left_turns, "LISTING_GRACE_S", 60.0)
    async with _server(DESKTOP, resuming=True, gate=asyncio.Event()) as srv:
        assert await _status(srv, "1", held_root_sid) == "idle"
        assert await _status(srv, "1", held_root_sid, via="read") == "idle"


def _set_loop_fire_at(sessions: Path, sid: str, fire_at: float) -> Path:
    path = sessions / sid / "scheduled-loops.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    for loop in stored["loops"]:
        loop["next_fire_at"] = fire_at
    path.write_text(json.dumps(stored), encoding="utf-8")
    return path


async def _wait_for_loop_fire(path: Path, seen: list[str], prompt: str) -> None:
    async with asyncio.timeout(10):
        while not (
            any(prompt in body for body in seen)
            and json.loads(path.read_text(encoding="utf-8"))["loops"][0]["next_fire_at"]
            > time.time() + 3000
        ):
            await asyncio.sleep(0.05)


async def _wait_until_listed(
    srv: _Multiplexed, channel: str, expected: list[str]
) -> None:
    async with asyncio.timeout(10):
        while await _ids(srv, channel, scheduledLoops=True) != expected:
            await asyncio.sleep(0.05)


async def _save_idle(
    srv: _Multiplexed, ch: str, workspace: Path, *, prompt: str = "hi", loop: str = ""
) -> str:
    sid = await srv.start(ch, workspace)
    await srv.turn(ch, sid, prompt)
    await _read_once_idle(srv, sid, channel=ch)
    if loop:
        await srv.rpc(
            ch, "loops/create", {"sessionId": sid, "interval": "1h", "prompt": loop}
        )
    await srv.rpc(ch, "session/stop", {"sessionId": sid})
    return sid


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_scheduled_loops_listing_parity_filters_unheld_owned_roots(
    workspace: Path,
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    target: bool,
) -> None:
    if not target:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
    target_model.mock(side_effect=lambda _: backend_contract_mistral_response("ok"))

    async with _server(DESKTOP, DESKTOP) as srv:
        with_loop = await _save_idle(srv, "1", workspace, loop="check status")
        without_loop = await _save_idle(srv, "2", workspace)

    async with _server(
        DESKTOP, OTHER_USER, {"entrypoint": "cli", "account": None}, DESKTOP
    ) as srv:

        async def listed(ch: str = "1", **extra: Any) -> list[str]:
            return await _ids(srv, ch, scheduledLoops=True, **extra)

        assert await listed() == [with_loop]
        assert not await listed(sessionIds=[without_loop])
        assert not await listed(parentSessionId=with_loop)
        assert not await listed("2") and not await listed("3")

        lease = SessionLease(sessions.parent, with_loop)
        lease.acquire()
        try:
            assert not await listed()
        finally:
            lease.release()

        owner_file = sessions / with_loop / "owner.json"
        saved_owner = owner_file.read_text(encoding="utf-8")
        owner_file.unlink()
        assert not await listed()
        owner_file.write_text(saved_owner, encoding="utf-8")

        for archived in (True, False):
            await srv.rpc(
                "1", "session/archive", {"sessionId": with_loop, "archived": archived}
            )
            assert await listed() == ([] if archived else [with_loop])

        await srv.rpc("4", "session/resume", {"sessionId": with_loop})
        assert not await listed()
        if not target:
            await srv.rpc("4", "session/stop", {"sessionId": with_loop})
            assert await listed() == [with_loop]
            return

        fresh = TargetRuntimeHost(str(sessions.parent))
        assert not await fresh.list_sessions(
            unheld_owned=True, owner=DESKTOP, session_ids={"local-only"}
        )
        assert not await fresh.list_sessions(session_ids={"local-only"})
        assert fresh._store is None

        host = srv.services.target_runtimes.for_storage_root(str(sessions.parent))
        assert host._store is not None
        async with host._store._manager.following(with_loop):
            await srv.rpc("4", "session/stop", {"sessionId": with_loop})
            assert not await listed()
        await _wait_until_listed(srv, "1", [with_loop])

        monkeypatch.setattr(host._store, "catalog", lambda: pytest.fail("catalog"))
        host._store._leases[with_loop] = cast(Any, object())
        try:
            for ids in ({with_loop}, {"local-only"}):
                assert not await host.list_sessions(
                    unheld_owned=True, owner=DESKTOP, session_ids=ids
                )
        finally:
            host._store._leases.pop(with_loop, None)


@pytest.mark.asyncio
async def test_target_scheduled_loop_reopens_and_fires_after_restart(
    workspace: Path,
    sessions: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    seen: list[str] = []
    spawned = False

    def answer(req: httpx.Request) -> httpx.Response:
        nonlocal spawned
        seen.append(req.content.decode("utf-8", errors="replace"))
        if not spawned and not _is_child_call(req) and not _has_tool_result(req):
            spawned = True
            return _spawn_call(backend_contract_mistral_response)
        return backend_contract_mistral_response("done")

    target_model.mock(side_effect=answer)
    async with _server(DESKTOP, DESKTOP) as srv:
        root_with_child = await _save_idle(srv, "2", workspace, prompt="delegate once")
        sid = await _save_idle(srv, "1", workspace, loop="check target status")

    child = next(
        d
        for d in sessions.iterdir()
        if d.is_dir()
        and d.name not in {root_with_child, sid}
        and (d / TARGET_JOURNAL).is_file()
    )
    loops_path = _set_loop_fire_at(sessions, sid, time.time() - 600)
    for name in ("scheduled-loops.json", "owner.json"):
        (child / name).write_text(
            (sessions / sid / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    seen.clear()

    async with _server(DESKTOP, resuming=True) as srv:
        await _wait_for_loop_fire(loops_path, seen, "check target status")
        await _wait_until_listed(srv, "1", [sid])
        assert not (await srv.rpc("1", "session/leftTurns/read", {}))["turns"]


@pytest.mark.asyncio
async def test_ephemeral_target_loop_promotes_persists_and_fires_after_idle_release(
    workspace: Path,
    sessions: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.2)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)
    seen: list[str] = []

    def answer(req: httpx.Request) -> httpx.Response:
        seen.append(req.content.decode("utf-8", errors="replace"))
        return backend_contract_mistral_response("checked")

    target_model.mock(side_effect=answer)
    async with _server(DESKTOP, resuming=True) as srv:
        await _open_channel(srv, "2", DESKTOP, idle_release=True)
        observed: list[tuple[bool, bool]] = []
        orig = srv.services.scheduled_loops.notify_session_changed

        def record(owner: Any, session_id: str, **kw: Any) -> None:
            d = sessions / session_id
            observed.append((
                (d / "meta.json").is_file(),
                (d / "open_options.json").is_file(),
            ))
            orig(owner, session_id, **kw)

        monkeypatch.setattr(
            srv.services.scheduled_loops, "notify_session_changed", record
        )
        started = await srv.rpc(
            "2",
            "session/start",
            {"agentConfig": {"cwd": str(workspace), "maxTurns": 5}},
        )
        sid = started["state"]["session"]["id"]
        session_dir = sessions / sid
        assert not (session_dir / TARGET_JOURNAL).exists()

        await srv.rpc(
            "2",
            "loops/create",
            {"sessionId": sid, "interval": "1h", "prompt": "check promoted target"},
        )
        assert observed[:1] == [(True, True)]
        assert (session_dir / TARGET_JOURNAL).is_file()
        assert read_owner(session_dir) == DESKTOP
        meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert (meta["runtime"], meta["environment"]["working_directory"]) == (
            "target",
            str(workspace),
        )

        released = await srv.wait_for_notification("2", "session/released")
        assert (released["params"]["sessionId"], released["params"]["reason"]) == (
            sid,
            "idle",
        )
        await srv.client.send({"channelId": "2", "message": None})
        await _wait_until_listed(srv, "1", [sid])

        loops_path = _set_loop_fire_at(sessions, sid, time.time() + 0.1)
        srv.services.scheduled_loops.notify_session_changed(
            ("desktop", "org-1", "ws-1", "u-1"), sid
        )
        await _wait_for_loop_fire(loops_path, seen, "check promoted target")
