"""Client RPCs targeting a session held open elsewhere route through the
holding channel or multiplexed process, with owner scoping, close-race
safety, listing cache invalidation, and ``session_busy`` for external holders.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from pathlib import Path
import time
import tomllib
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.app_server.test_parked_sessions import (
    _QUESTION_CALL,
    _close,
    _last_notification,
    _lease,
    _Multiplex,
    _released,
    _sse,
    _start_waiting_on_a_question,
)
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from vibe.app_server._parked_sessions import ParkedChannel
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._serving import serve_with
from vibe.app_server._shared_exit_report import runs_turn_work
from vibe.app_server._turns_in_flight import answer_for_process
from vibe.app_server._turns_in_flight_peers import APP_SERVERS, TurnsInFlightPeers
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair


def _meta(tmp_path: Path, session_id: str) -> dict[str, Any]:
    path = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _configure_sessions(config_dir: Path, tmp_path: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {
        "enabled": True,
        "save_dir": str(tmp_path / "sessions"),
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _start_multiplex_instance(
    config_dir: Path, *, process_id: int
) -> tuple[_Multiplex, ProcessServices, asyncio.Task[None]]:
    services = ProcessServices.create()
    # Give each instance a distinct process_id so two in-process instances play
    # two separate OS processes in Desktop's multiplexed pool.
    peers = TurnsInFlightPeers(
        answer_for_process(
            services.open_sessions,
            services.left_turns,
            services.session_hosts,
            services.session_states.tell_here,
        ),
        config_dir / APP_SERVERS,
        services.open_sessions.answer_held,
        process_id=process_id,
    )
    object.__setattr__(services, "turns_in_flight_peers", peers)
    peer, transport = memory_transport_pair()
    serving = asyncio.create_task(
        serve_with(
            transport,
            services,
            multiplex=True,
            additional_builtin_plugin_roots=(),
            agent_socket=None,
        )
    )
    client = _Multiplex(peer, serving)
    await client.poll(lambda: peers._server is not None, "peer listener")
    return client, services, serving


async def _stop_multiplex_instance(
    client: _Multiplex, services: ProcessServices, serving: asyncio.Task[None]
) -> None:
    await client.aclose()
    await serving
    await services.close()


@pytest.fixture
def simple_model(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")
    route.mock(side_effect=lambda _req: _sse("Got it"))
    return route


@pytest.fixture
def question_model(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")
    route.mock(side_effect=[_sse("", [_QUESTION_CALL]), _sse("Shipped")])
    return route


@pytest_asyncio.fixture
async def single_server(
    config_dir: Path, tmp_path: Path
) -> AsyncIterator[tuple[_Multiplex, ProcessServices]]:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)
    client, services, serving = await _start_multiplex_instance(
        config_dir, process_id=1000
    )
    try:
        yield client, services
    finally:
        await _stop_multiplex_instance(client, services, serving)


@pytest_asyncio.fixture
async def server_pair(
    config_dir: Path, tmp_path: Path
) -> AsyncIterator[tuple[_Multiplex, _Multiplex, ProcessServices, ProcessServices]]:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)
    first, services_a, task_a = await _start_multiplex_instance(
        config_dir, process_id=1001
    )
    second, services_b, task_b = await _start_multiplex_instance(
        config_dir, process_id=2002
    )
    try:
        yield first, second, services_a, services_b
    finally:
        await _stop_multiplex_instance(second, services_b, task_b)
        await _stop_multiplex_instance(first, services_a, task_a)


async def _start_saved_session(
    client: _Multiplex,
    channel: str,
    *,
    account: str | None = "alice",
    lends: str | None = "alice-token",
    cwd: Path | None = None,
    started_by: str | None = None,
) -> str:
    await client.initialize(channel, account=account, lends=lends)
    agent_config: dict[str, Any] = {}
    if cwd is not None:
        agent_config["cwd"] = str(cwd)
    start_params: dict[str, Any] = {"agentConfig": agent_config}
    if started_by is not None:
        start_params["startedBySessionId"] = started_by
    started = await client.request(channel, "session/start", start_params)
    session_id = started["state"]["session"]["id"]
    await client.request(
        channel,
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "hello"}]},
    )
    await client.wait_for_method(channel, "turn/completed")
    return session_id


async def _idle_holder(
    client: _Multiplex, services: ProcessServices, session_id: str
) -> AppServer:
    holder = next(
        channel
        for channel in services.open_sessions.channels()
        if isinstance(channel, AppServer)
        and (root := channel.held_root()) is not None
        and root.session_id == session_id
    )
    # A close before the turn settles can park the root instead of shutting down.
    await client.poll(lambda: not runs_turn_work(holder.held_root()), "settled turn")
    return holder


def _watch_drain(holder: AppServer, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The close or takeover has reached the in-flight request, not just started."""
    entered = asyncio.Event()
    drain = holder._held_requests_drained
    wait = drain.wait

    async def observed() -> bool:
        assert not drain.is_set(), "rename already drained"
        entered.set()
        return await wait()

    monkeypatch.setattr(drain, "wait", observed)
    return entered


async def _rename_during_close(
    client: _Multiplex,
    services: ProcessServices,
    session_id: str,
    title: str,
    monkeypatch: pytest.MonkeyPatch,
) -> asyncio.Task[dict[str, Any]]:
    """Send a rename and observe the server route it while close is held."""
    routing = asyncio.Event()
    closing = services.open_sessions._closing[session_id]
    answer = services.open_sessions.answer_held

    async def observed(target: str, method: str, *args: Any, **kwargs: Any) -> Any:
        if target != session_id or method != "session/rename":
            return await answer(target, method, *args, **kwargs)
        routing.set()
        result = await answer(target, method, *args, **kwargs)
        # The client can still be waiting on a lease lookup after an early fallback.
        assert closing.done(), "rename returned before the holder closed"
        return result

    monkeypatch.setattr(services.open_sessions, "answer_held", observed)
    renaming = asyncio.create_task(
        client.call("2", "session/rename", {"sessionId": session_id, "title": title})
    )
    await client.until(routing, "rename routed to the holder", renaming)
    assert not renaming.done(), "rename did not wait for close"
    return renaming


async def _list_item(
    client: _Multiplex, channel: str, session_id: str
) -> dict[str, Any]:
    listed = await client.request(
        channel, "session/list", {"includeArchived": True, "limit": 50}
    )
    return next(item for item in listed["items"] if item["id"] == session_id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_renaming_a_parked_scheduled_loop_session_succeeds(
    config_dir: Path, tmp_path: Path
) -> None:
    """*Prepare*: A session with a scheduled loop is reopened and parked by the
        app server (no client attached to it). Another channel (catalogue)
        has warmed its listing cache and subscribed to stored session changes.
    *Do*: The catalogue channel renames the parked session.
    *Assert*: Rename succeeds, title and ``title_source == "manual"`` persist
        across shutdown, the catalogue's listing cache reflects the new title,
        and ``session/stored/updated`` is emitted.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)

    first, services_1, task_1 = await _start_multiplex_instance(
        config_dir, process_id=1011
    )
    try:
        session_id = await _start_saved_session(first, "1", account="alice")
        await first.request(
            "1",
            "loops/create",
            {"sessionId": session_id, "interval": "60s", "prompt": "check CI"},
        )
    finally:
        await _stop_multiplex_instance(first, services_1, task_1)

    loops_path = tmp_path / "sessions" / "unified" / session_id / "scheduled-loops.json"
    stored_loops = json.loads(loops_path.read_text(encoding="utf-8"))
    for loop in stored_loops["loops"]:
        loop["next_fire_at"] = time.time() - 60
    loops_path.write_text(json.dumps(stored_loops), encoding="utf-8")

    second, services_2, task_2 = await _start_multiplex_instance(
        config_dir, process_id=1012
    )
    try:
        second.lends["2"] = "alice-token"
        await second.request(
            "2",
            "initialize",
            {
                "clientInfo": {
                    "name": "attach-test",
                    "version": "1",
                    "entrypoint": "desktop",
                },
                "capabilities": {
                    "callbackKinds": ["user_input"],
                    "resumeLeftTurns": True,
                    "platformCredentials": {
                        "version": 1,
                        "kind": "oauth_access_token",
                        "lifetime": "process",
                    },
                },
                "account": {
                    "organizationId": "org-1",
                    "workspaceId": "ws-1",
                    "userId": "alice",
                },
            },
        )
        await second._transport.send({
            "channelId": "2",
            "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
        })
        await second.request("2", "session/stored/subscribe", {})
        await second.poll(
            lambda: services_2.open_sessions.parked(session_id) is not None,
            "parked scheduled loop",
        )

        before = await _list_item(second, "2", session_id)
        assert before["title"] != "Renamed loop"

        renamed = await second.call(
            "2", "session/rename", {"sessionId": session_id, "title": "Renamed loop"}
        )

        assert "error" not in renamed, renamed
        assert renamed["result"]["title"] == "Renamed loop"
        after = await _list_item(second, "2", session_id)
        assert after["title"] == "Renamed loop"
        assert (
            _last_notification(second, "2", "session/stored/updated")["params"][
                "sessionId"
            ]
            == session_id
        )
    finally:
        await _stop_multiplex_instance(second, services_2, task_2)

    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "Renamed loop"
    assert meta["title_source"] == "manual"


@pytest.mark.asyncio
@pytest.mark.usefixtures("question_model")
async def test_same_process_pin_on_parked_session_survives_close(
    single_server: tuple[_Multiplex, ProcessServices], tmp_path: Path
) -> None:
    """*Prepare*: A session parked mid-turn waiting on a question.
    *Do*: Another channel pins it, then a third channel resumes and finishes
        the turn and closes cleanly.
    *Assert*: Pin routes through the parked holder so ``pinned_at`` is not
        clobbered when the session writes its metadata on close.
    """
    client, _services = single_server
    session_id = await _start_waiting_on_a_question(client, "1")
    await _close(client, "1")

    await client.initialize("2")
    await client.request("2", "session/stored/subscribe", {})
    before = await _list_item(client, "2", session_id)
    assert before["pinnedAt"] is None

    pinned = await client.call(
        "2", "session/pin", {"sessionId": session_id, "pinned": True}
    )
    assert "error" not in pinned, pinned
    assert pinned["result"]["pinnedAt"] is not None
    after = await _list_item(client, "2", session_id)
    assert after["pinnedAt"] == pinned["result"]["pinnedAt"]
    assert (
        _last_notification(client, "2", "session/stored/updated")["params"]["sessionId"]
        == session_id
    )

    await client.initialize("3")
    resumed = await client.request("3", "session/resume", {"sessionId": session_id})
    assert resumed["state"]["session"]["pinnedAt"] == pinned["result"]["pinnedAt"]
    call = await client.wait_for_method("3", "callback/call")
    await client.accept("3", call)
    await client.request(
        "3",
        "callback/result",
        {
            "sessionId": session_id,
            "result": {
                "callbackId": call["params"]["callback"]["callbackId"],
                "output": {
                    "type": "user_input",
                    "result": {"answers": [{"question": "Ship it?", "answer": "Yes"}]},
                },
            },
        },
    )
    await client.wait_for_method("3", "turn/completed")
    await _close(client, "3")

    assert _meta(tmp_path, session_id)["pinned_at"] is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_holder_closing_race_waits_for_shutdown_before_falling_back(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Channel 1 holds a session and enters ``shutdown`` while
        still holding the session lease.
    *Do*: Channel 2 sends ``session/rename`` during that shutdown window.
    *Assert*: Channel 2 waits for Channel 1 to finish closing rather than
        failing with ``session_busy`` or ``RuntimeError``, then renames cleanly.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)
    client, services, serving = await _start_multiplex_instance(
        config_dir, process_id=1021
    )
    in_shutdown = asyncio.Event()
    release_shutdown = asyncio.Event()
    try:
        session_id = await _start_saved_session(client, "1", account="alice")
        await client.initialize("2", account="alice", lends="alice-token")

        await _idle_holder(client, services, session_id)
        original_shutdown = UnifiedHarnessBackendHostAdapter.shutdown

        async def paused_shutdown(self: Any) -> None:
            if session_id in self._adapters:
                in_shutdown.set()
                await release_shutdown.wait()
            await original_shutdown(self)

        monkeypatch.setattr(
            UnifiedHarnessBackendHostAdapter, "shutdown", paused_shutdown
        )

        closing = asyncio.create_task(_close(client, "1"))
        await client.until(in_shutdown, "shutdown of the held session", closing)

        renaming = await _rename_during_close(
            client, services, session_id, "After close", monkeypatch
        )

        release_shutdown.set()
        await closing
        result = await renaming
        assert "error" not in result, result
        assert result["result"]["title"] == "After close"
    finally:
        release_shutdown.set()
        await _stop_multiplex_instance(client, services, serving)

    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "After close"
    assert meta["title_source"] == "manual"


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_holder_closing_race_waits_for_in_flight_rename_before_shutdown(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Channel 2's ``session/rename`` is already in flight inside
        Channel 1's holder.
    *Do*: Channel 1 closes while ``rename`` is suspended mid-call.
    *Assert*: Channel 1 waits for the in-flight rename to finish before
        shutting down its host, so rename neither fails with a closed-host
        ``RuntimeError`` nor loses ``title_source == "manual"``.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)
    client, services, serving = await _start_multiplex_instance(
        config_dir, process_id=1022
    )
    in_rename = asyncio.Event()
    release_rename = asyncio.Event()
    try:
        session_id = await _start_saved_session(client, "1", account="alice")
        await client.initialize("2", account="alice", lends="alice-token")

        holder = await _idle_holder(client, services, session_id)
        draining = _watch_drain(holder, monkeypatch)
        shutdown_started = asyncio.Event()
        original_rename = UnifiedHarnessBackendHostAdapter.rename
        original_shutdown = UnifiedHarnessBackendHostAdapter.shutdown

        async def paused_rename(self: Any, params: Any) -> Any:
            if params.session_id == session_id and session_id in self._adapters:
                in_rename.set()
                await release_rename.wait()
            return await original_rename(self, params)

        async def watched_shutdown(self: Any) -> None:
            if session_id in self._adapters:
                shutdown_started.set()
            await original_shutdown(self)

        monkeypatch.setattr(UnifiedHarnessBackendHostAdapter, "rename", paused_rename)
        monkeypatch.setattr(
            UnifiedHarnessBackendHostAdapter, "shutdown", watched_shutdown
        )

        renaming = asyncio.create_task(
            client.call(
                "2", "session/rename", {"sessionId": session_id, "title": "In flight"}
            )
        )
        await client.until(in_rename, "held rename", renaming)

        closing = asyncio.create_task(_close(client, "1"))
        await client.until(draining, "close waiting on the rename", closing)
        assert not shutdown_started.is_set()

        release_rename.set()
        result = await renaming
        await closing
        assert "error" not in result, result
        assert result["result"]["title"] == "In flight"
    finally:
        release_rename.set()
        await _stop_multiplex_instance(client, services, serving)

    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "In flight"
    assert meta["title_source"] == "manual"


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_holder_closing_race_while_waiting_for_lifecycle_lock(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Channel 1 holds a session and starts ``close()`` while its
        ``_lifecycle_lock`` is held.
    *Do*: Channel 2 sends ``session/rename`` before ``_lifecycle_lock`` releases.
    *Assert*: Channel 2 waits for Channel 1 to finish closing rather than
        falling through to the store while the lease is still held, then
        renames cleanly.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)
    client, services, serving = await _start_multiplex_instance(
        config_dir, process_id=1023
    )
    holder_server: Any = None
    try:
        session_id = await _start_saved_session(client, "1", account="alice")
        await client.initialize("2", account="alice", lends="alice-token")

        holder_server = await _idle_holder(client, services, session_id)
        await holder_server._lifecycle_lock.acquire()
        closing = asyncio.create_task(_close(client, "1"))
        # In close(), waiting on the lock.
        await client.poll(
            lambda: bool(
                holder_server._closing_root and holder_server._lifecycle_lock._waiters
            ),
            "close waiting for its lifecycle lock",
            closing,
        )

        renaming = await _rename_during_close(
            client, services, session_id, "After lock", monkeypatch
        )

        holder_server._lifecycle_lock.release()
        holder_server = None
        await closing
        result = await renaming
        assert "error" not in result, result
        assert result["result"]["title"] == "After lock"
    finally:
        if holder_server is not None and holder_server._lifecycle_lock.locked():
            holder_server._lifecycle_lock.release()
        await _stop_multiplex_instance(client, services, serving)

    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "After lock"
    assert meta["title_source"] == "manual"


@pytest.mark.asyncio
@pytest.mark.usefixtures("question_model")
async def test_resume_parked_session_waits_for_in_flight_rename_before_swapping(
    single_server: tuple[_Multiplex, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A parked session with an in-flight ``session/rename``
        suspended inside its holder.
    *Do*: Another channel calls ``session/resume`` while the rename is in flight.
    *Assert*: ``session/resume`` waits for the rename to finish before swapping
        runtimes; both succeed and the resumed snapshot has the new title.
    """
    client, services = single_server
    session_id = await _start_waiting_on_a_question(client, "1")
    await _close(client, "1")
    parked = services.open_sessions.parked(session_id)
    assert isinstance(parked, ParkedChannel)
    draining = _watch_drain(parked.server, monkeypatch)

    in_rename = asyncio.Event()
    release_rename = asyncio.Event()
    original_rename = UnifiedHarnessBackendHostAdapter.rename

    async def paused_rename(self: Any, params: Any) -> Any:
        if params.session_id == session_id and session_id in self._adapters:
            in_rename.set()
            await release_rename.wait()
        return await original_rename(self, params)

    monkeypatch.setattr(UnifiedHarnessBackendHostAdapter, "rename", paused_rename)
    try:
        await client.initialize("2")
        await client.initialize("3")

        renaming = asyncio.create_task(
            client.call(
                "2",
                "session/rename",
                {"sessionId": session_id, "title": "Before attach"},
            )
        )
        await client.until(in_rename, "held rename", renaming)

        resuming = asyncio.create_task(
            client.call("3", "session/resume", {"sessionId": session_id})
        )
        await client.until(draining, "resume waiting on the rename", resuming)
        assert not resuming.done(), "session/resume did not wait for in-flight rename"

        release_rename.set()
        renamed, resumed = await asyncio.gather(renaming, resuming)
        assert "error" not in renamed, renamed
        assert "error" not in resumed, resumed
        assert resumed["result"]["state"]["session"]["title"] == "Before attach"
    finally:
        release_rename.set()

    await _close(client, "3")
    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "Before attach"
    assert meta["title_source"] == "manual"


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_cross_process_mutations_route_to_holding_multiplexed_server(
    server_pair: tuple[_Multiplex, _Multiplex, ProcessServices, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Process A (1001) holds a session open for Alice. Process B
        (2002) serves Alice's catalogue channel with a warmed listing cache
        and ``session/stored/subscribe``.
    *Do*: Process B calls ``session/rename``, ``session/pin``,
        ``session/markAsUnseen``, ``session/markAsSeen``, and
        ``session/archive`` for that session.
    *Assert*: Every mutation routes across processes to Process A, succeeds,
        invalidates Process B's listing cache, emits
        ``session/stored/updated``, and survives Process A closing.
    """
    from vibe.app_server import _session_peer_routing

    server_a, server_b, _services_a, _services_b = server_pair
    session_id = await _start_saved_session(server_a, "1", account="alice")

    original_sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: original_sweep(root) | {session_id: 1001},
    )

    await server_b.initialize("2", account="alice", lends="alice-token")
    await server_b.request("2", "session/stored/subscribe", {})
    await _list_item(server_b, "2", session_id)

    # 1. Rename
    renamed = await server_b.call(
        "2", "session/rename", {"sessionId": session_id, "title": "Cross-proc"}
    )
    assert "error" not in renamed, renamed
    assert renamed["result"]["title"] == "Cross-proc"
    assert (await _list_item(server_b, "2", session_id))["title"] == "Cross-proc"
    assert (
        _last_notification(server_b, "2", "session/stored/updated")["params"][
            "sessionId"
        ]
        == session_id
    )

    # 2. Pin
    pinned = await server_b.call(
        "2", "session/pin", {"sessionId": session_id, "pinned": True}
    )
    assert "error" not in pinned, pinned
    assert pinned["result"]["pinnedAt"] is not None
    assert (await _list_item(server_b, "2", session_id))["pinnedAt"] == pinned[
        "result"
    ]["pinnedAt"]

    # 3. Mark as unseen / seen (DSK-2532)
    unseen = await server_b.call("2", "session/markAsUnseen", {"sessionId": session_id})
    assert "error" not in unseen, unseen
    assert (await _list_item(server_b, "2", session_id))["isUnseen"] is True

    seen = await server_b.call("2", "session/markAsSeen", {"sessionId": session_id})
    assert "error" not in seen, seen
    assert (await _list_item(server_b, "2", session_id))["isUnseen"] is False

    # 4. Archive
    archived = await server_b.call(
        "2",
        "session/archive",
        {"sessionId": session_id, "archived": True, "requireIdle": False},
    )
    assert "error" not in archived, archived
    assert archived["result"]["archivedAt"] is not None
    assert (await _list_item(server_b, "2", session_id))["archivedAt"] is not None

    await _close(server_a, "1")
    meta = _meta(tmp_path, session_id)
    assert meta["title"] == "Cross-proc"
    assert meta["title_source"] == "manual"
    assert meta["archived_at"] is not None
    assert meta["seen_at"] is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_cross_process_relocate_routes_to_holding_server(
    server_pair: tuple[_Multiplex, _Multiplex, ProcessServices, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Process A holds an idle session in ``origin``. Process B
        receives ``session/relocate`` to ``target``.
    *Do*: Process B sends ``session/relocate``.
    *Assert*: Routed to Process A; the live session relocates and its new cwd
        persists across Process A closing.
    """
    from vibe.app_server import _session_peer_routing

    server_a, server_b, _services_a, _services_b = server_pair
    origin = (tmp_path / "origin").resolve()
    target = (tmp_path / "target").resolve()
    origin.mkdir()
    target.mkdir()
    session_id = await _start_saved_session(server_a, "1", account="alice", cwd=origin)

    original_sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: original_sweep(root) | {session_id: 1001},
    )

    await server_b.initialize("2", account="alice", lends="alice-token")
    relocated = await server_b.call(
        "2", "session/relocate", {"sessionId": session_id, "cwd": str(target)}
    )
    assert "error" not in relocated, relocated
    assert relocated["result"]["state"]["session"]["cwd"] == str(target)

    await _close(server_a, "1")
    assert _meta(tmp_path, session_id)["environment"]["working_directory"] == str(
        target
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_cross_process_move_routes_to_holding_server(
    server_pair: tuple[_Multiplex, _Multiplex, ProcessServices, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Process A holds an idle session in ``origin``. Process B
        receives ``session/move`` to a local project in ``target``.
    *Do*: Process B sends ``session/move``.
    *Assert*: Routed to Process A; the live session moves to the project's
        folder and restamps its project, surviving Process A closing.
    """
    from vibe.app_server import _session_peer_routing
    from vibe.app_server._local_projects import LocalProjectStore

    server_a, server_b, _services_a, _services_b = server_pair
    origin = (tmp_path / "origin").resolve()
    target = (tmp_path / "target").resolve()
    origin.mkdir()
    target.mkdir()
    project = LocalProjectStore().create(name="target", root_path=target)
    session_id = await _start_saved_session(server_a, "1", account="alice", cwd=origin)

    original_sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: original_sweep(root) | {session_id: 1001},
    )

    await server_b.initialize("2", account="alice", lends="alice-token")
    moved = await server_b.call(
        "2",
        "session/move",
        {"sessionId": session_id, "project": {"kind": "local", "id": project.id}},
    )
    assert "error" not in moved, moved
    assert moved["result"]["state"]["session"]["cwd"] == str(target)

    await _close(server_a, "1")
    meta = _meta(tmp_path, session_id)
    assert meta["environment"]["working_directory"] == str(target)
    assert meta["project"] == {"kind": "local", "id": project.id}


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_same_process_archive_with_started_sessions_emits_single_stored_update(
    single_server: tuple[_Multiplex, ProcessServices],
) -> None:
    """*Prepare*: Parent on channel 1 started Child on channel 2 in the same
        process; channel 3 subscribes to ``session/stored/subscribe``.
    *Do*: Channel 3 archives Parent with ``includeStartedSessions=True``.
    *Assert*: Each archived session (Parent and Child) is announced once on
        ``session/stored/updated``, without duplicates.
    """
    client, services = single_server
    parent_id = await _start_saved_session(client, "1", account="alice")
    child_id = await _start_saved_session(
        client, "2", account="alice", started_by=parent_id
    )

    await client.initialize("3", account="alice", lends="alice-token")
    await client.request("3", "session/stored/subscribe", {})
    # Publication is synchronous. A second notification may still be in flight
    # when both first notifications reach the client.
    published: list[str] = []
    unsubscribe = services.open_sessions.stored_changes.subscribe(
        lambda session_id, _: published.append(session_id)
    )
    try:
        archived = await client.call(
            "3",
            "session/archive",
            {"sessionId": parent_id, "archived": True, "includeStartedSessions": True},
        )
    finally:
        unsubscribe()
    assert "error" not in archived, archived
    assert archived["result"]["startedSessions"]["archived"] == [child_id]

    def notified() -> list[str]:
        return [
            message["params"]["sessionId"]
            for message in client.received.get("3", [])
            if message is not None and message.get("method") == "session/stored/updated"
        ]

    await client.wait_for_frames(
        "3", "both stored updates", lambda: {parent_id, child_id} <= set(notified())
    )
    assert published.count(parent_id) == 1, published
    assert published.count(child_id) == 1, published

    assert notified().count(parent_id) == 1, notified()
    assert notified().count(child_id) == 1, notified()


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_archive_with_started_sessions_routes_open_children_across_processes(
    server_pair: tuple[_Multiplex, _Multiplex, ProcessServices, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Parent on Process A started Child (open on Process B) which
        started Grandchild (closed).
    *Do*: Archive Parent with ``includeStartedSessions=True``.
    *Assert*: Parent, Child (routed to Process B), and Grandchild are all
        archived, and Child's archive survives Process B closing.
    """
    from vibe.app_server import _session_peer_routing

    server_a, server_b, _services_a, _services_b = server_pair
    parent_id = await _start_saved_session(server_a, "1", account="alice")
    child_id = await _start_saved_session(
        server_b, "2", account="alice", started_by=parent_id
    )
    grandchild_id = await _start_saved_session(
        server_b, "3", account="alice", started_by=child_id
    )
    await _close(server_b, "3")
    await _released(_lease(tmp_path, grandchild_id), server_b)

    original_sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: original_sweep(root) | {child_id: 2002},
    )

    await server_a.initialize("4", account="alice", lends="alice-token")
    await server_a.request("4", "session/stored/subscribe", {})
    archived = await server_a.call(
        "4",
        "session/archive",
        {"sessionId": parent_id, "archived": True, "includeStartedSessions": True},
    )
    assert "error" not in archived, archived
    assert archived["result"]["startedSessions"]["archived"] == [
        child_id,
        grandchild_id,
    ]

    await _close(server_a, "1")
    await _close(server_b, "2")
    assert _meta(tmp_path, parent_id)["archived_at"] is not None
    assert _meta(tmp_path, child_id)["archived_at"] is not None
    assert _meta(tmp_path, grandchild_id)["archived_at"] is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
@pytest.mark.parametrize(
    ("method", "params_for"),
    [
        ("session/rename", lambda sid, _t: {"sessionId": sid, "title": "Nope"}),
        ("session/pin", lambda sid, _t: {"sessionId": sid, "pinned": True}),
        (
            "session/archive",
            lambda sid, _t: {"sessionId": sid, "archived": True, "requireIdle": False},
        ),
        ("session/markAsSeen", lambda sid, _t: {"sessionId": sid}),
        ("session/markAsUnseen", lambda sid, _t: {"sessionId": sid}),
        (
            "session/move",
            lambda sid, _t: {"sessionId": sid, "project": {"kind": "none"}},
        ),
        ("session/relocate", lambda sid, t: {"sessionId": sid, "cwd": str(t)}),
    ],
)
async def test_external_non_multiplexed_holder_returns_session_busy(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    params_for: Callable[[str, Path], dict[str, Any]],
) -> None:
    """*Prepare*: A saved session whose lease is held by an external
        non-multiplexed process (PID 4343, e.g. Vibe CLI).
    *Do*: A client sends a session mutation RPC.
    *Assert*: Returns ``CONFLICT`` with ``harnessCode == "session_busy"`` and
        ``details.process_id == 4343``, without mutating ``meta.json``.
    """
    from vibe.app_server import _session_peer_routing

    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _configure_sessions(config_dir, tmp_path)
    target_dir = (tmp_path / "relocate-target").resolve()
    target_dir.mkdir()
    client, services, serving = await _start_multiplex_instance(
        config_dir, process_id=1031
    )
    try:
        session_id = await _start_saved_session(client, "1", account="alice")
        await _close(client, "1")
        await _released(_lease(tmp_path, session_id), client)
        before = _meta(tmp_path, session_id)

        original_sweep = _session_peer_routing.sweep_session_leases
        monkeypatch.setattr(
            _session_peer_routing,
            "sweep_session_leases",
            lambda root: original_sweep(root) | {session_id: 4343},
        )

        await client.initialize("2", account="alice", lends="alice-token")
        response = await client.call("2", method, params_for(session_id, target_dir))
    finally:
        await _stop_multiplex_instance(client, services, serving)

    assert "error" in response, response
    error = response["error"]
    assert error["code"] == "conflict", error
    assert error["data"]["refusal"] == "busy", error
    assert error["data"]["harnessCode"] == "session_busy", error
    assert error["data"]["details"]["process_id"] == 4343, error
    assert _meta(tmp_path, session_id) == before


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
@pytest.mark.parametrize(
    ("method", "params_for"),
    [
        ("session/rename", lambda sid, _t: {"sessionId": sid, "title": "Hijacked"}),
        ("session/pin", lambda sid, _t: {"sessionId": sid, "pinned": True}),
        (
            "session/archive",
            lambda sid, _t: {"sessionId": sid, "archived": True, "requireIdle": False},
        ),
        ("session/markAsSeen", lambda sid, _t: {"sessionId": sid}),
        ("session/markAsUnseen", lambda sid, _t: {"sessionId": sid}),
        (
            "session/move",
            lambda sid, _t: {"sessionId": sid, "project": {"kind": "none"}},
        ),
        ("session/relocate", lambda sid, t: {"sessionId": sid, "cwd": str(t)}),
    ],
)
async def test_cross_owner_mutations_are_refused_same_process_and_cross_process(
    server_pair: tuple[_Multiplex, _Multiplex, ProcessServices, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    params_for: Callable[[str, Path], dict[str, Any]],
) -> None:
    """*Prepare*: Alice holds a session open in Process A.
    *Do*: Bob (and an offline client with no account) send mutations from
        Process A (same-process) and Process B (cross-process).
    *Assert*: Every call is refused with ``CONFLICT`` and Alice's session
        metadata is untouched.
    """
    from vibe.app_server import _session_peer_routing

    server_a, server_b, _services_a, _services_b = server_pair
    target_dir = (tmp_path / "relocate-target").resolve()
    target_dir.mkdir()
    session_id = await _start_saved_session(server_a, "1", account="alice")
    before = _meta(tmp_path, session_id)

    original_sweep = _session_peer_routing.sweep_session_leases
    monkeypatch.setattr(
        _session_peer_routing,
        "sweep_session_leases",
        lambda root: original_sweep(root) | {session_id: 1001},
    )

    # Same-process Bob
    await server_a.initialize("2", account="bob", lends="bob-token")
    same_bob = await server_a.call("2", method, params_for(session_id, target_dir))
    assert "error" in same_bob, same_bob
    assert same_bob["error"]["code"] == "conflict", same_bob
    assert "another account" in same_bob["error"]["message"], same_bob

    # Same-process offline (no account)
    await server_a.initialize("3", account=None)
    same_offline = await server_a.call("3", method, params_for(session_id, target_dir))
    assert "error" in same_offline, same_offline
    assert same_offline["error"]["code"] == "conflict", same_offline
    assert "another account" in same_offline["error"]["message"], same_offline

    # Cross-process Bob
    await server_b.initialize("4", account="bob", lends="bob-token")
    cross_bob = await server_b.call("4", method, params_for(session_id, target_dir))
    assert "error" in cross_bob, cross_bob
    assert cross_bob["error"]["code"] == "conflict", cross_bob
    assert "another account" in cross_bob["error"]["message"], cross_bob

    await _close(server_a, "1")
    after = _meta(tmp_path, session_id)
    assert after["title"] == before["title"]
    assert after.get("pinned_at") == before.get("pinned_at")
    assert after.get("archived_at") == before.get("archived_at")


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_cancelled_close_does_not_leave_closing_root_stuck(
    single_server: tuple[_Multiplex, ProcessServices], monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Channel 1 holds a session open and ``close()`` is cancelled
        while stopping background tasks, before parking or closing the root.
    *Do*: Channel 2 sends ``session/rename`` after the cancelled ``close()``.
    *Assert*: ``_closing_root`` is cleared on cancellation and the routed
        rename succeeds on the still-open holder.
    """
    client, services = single_server
    session_id = await _start_saved_session(client, "1", account="alice")
    holder = next(
        ch
        for ch in services.open_sessions.channels()
        if getattr(ch, "_root", None) is not None and ch._root.session_id == session_id  # type: ignore[union-attr]
    )

    entered = asyncio.Event()
    original_stop = holder._stop_background_tasks  # type: ignore[attr-defined]
    blocked_once = False

    async def blocked_stop(current: asyncio.Task[Any] | None) -> list[BaseException]:
        nonlocal blocked_once
        if not blocked_once:
            blocked_once = True
            entered.set()
            await asyncio.Future()
        return await original_stop(current)

    monkeypatch.setattr(holder, "_stop_background_tasks", blocked_stop)
    original_serve_task = holder._serve_task  # type: ignore[attr-defined]
    holder._serve_task = None  # type: ignore[attr-defined]
    close_task = asyncio.create_task(holder.close())  # type: ignore[attr-defined]
    await entered.wait()
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    holder._serve_task = original_serve_task  # type: ignore[attr-defined]

    assert not holder._closing_root  # type: ignore[attr-defined]
    await client.initialize("2", account="alice", lends="alice-token")
    renamed = await client.call(
        "2", "session/rename", {"sessionId": session_id, "title": "After Cancel"}
    )
    assert "error" not in renamed, renamed
    assert renamed["result"]["title"] == "After Cancel"


@pytest.mark.asyncio
@pytest.mark.usefixtures("simple_model")
async def test_closed_target_pin_raises_session_busy_when_lease_held(
    single_server: tuple[_Multiplex, ProcessServices],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A saved session has an active ``SessionLease`` held elsewhere,
        and its stored host reports ``runtime_type == "target"``.
    *Do*: Call ``pin()`` through the closed-session path.
    *Assert*: ``pin()`` refuses with ``session_busy`` instead of writing
        ``meta.json`` under ``_closed_metadata_lock`` alone.
    """
    from types import SimpleNamespace

    from mistralai_vibe_local_harness.vibe._storage import SessionLease
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server.protocol import ProtocolErrorCode, SessionPinParams

    client, services = single_server
    session_id = await _start_saved_session(client, "1", account="alice")
    await _close(client, "1")
    await _released(_lease(tmp_path, session_id), client)

    await client.initialize("2", account="alice", lends="alice-token")
    channel = services.open_sessions.channels()[-1]
    backend_host = channel._session_backend_host  # type: ignore[attr-defined]

    async def fake_stored_host(_storage_root: str, _sid: str) -> Any:
        return SimpleNamespace(runtime_type="target")

    monkeypatch.setattr(backend_host, "_stored_session_host", fake_stored_host)

    lease = SessionLease(tmp_path / "sessions", session_id)
    lease.acquire()
    try:
        with pytest.raises(SessionBackendError) as exc_info:
            await backend_host.pin(SessionPinParams(session_id=session_id, pinned=True))
    finally:
        lease.release()

    assert exc_info.value.code is ProtocolErrorCode.CONFLICT
    assert isinstance(exc_info.value.data, dict)
    assert exc_info.value.data.get("harnessCode") == "session_busy"
    assert _meta(tmp_path, session_id).get("pinned_at") is None
