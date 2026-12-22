"""End-to-end backend-contract regressions for JSON-RPC ``hooks/invoke`` client hooks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

from mistralai.vibe.harness.runtime.hosts.local.journal import JsonFileSessionJournal
import pytest

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    until_idle,
)
from tests.app_server.backend_contract.test_target_runtime import (
    _last_user_texts,
    _system_prompt,
)
from tests.app_server.backend_contract.test_target_telemetry import (
    _has_tool_result,
    _is_child_call,
    _run_turn,
    _settled,
    _start,
    _stop,
    _tool_call,
)
from vibe.app_server import _client_hooks
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AgentSwitchParams,
    AppServerResponseError,
    ClientCapabilities,
    ClientHookDefinitionParams,
    ClientInfo,
    ProtocolErrorCode,
    RuntimeMutationResponse,
    ServerRequest,
    SessionOptions,
)
from vibe.app_server.transport import memory_transport_pair

pytestmark = pytest.mark.one_path


async def _persisted_client_hook_counts(root: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in root.rglob("session.json"):
        state = await JsonFileSessionJournal(path).load()
        if state is None:
            continue
        session_id = path.parent.parent.name
        counts[session_id] = sum(
            1
            for binding in state.config.capabilities.hook_bindings
            if binding.id.startswith("client:")
        )
    return counts


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["true", "false"])
async def test_reconnect_without_hooks_preserves_open_session_strict_bindings(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    target: str,
) -> None:
    """Reconnecting without hooks and resuming an open session keeps strict bindings."""
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", target)
    target_model.mock(side_effect=lambda _req: backend_contract_mistral_response("ok"))

    c_trans, s_trans = memory_transport_pair()
    server = await create_harness_server(
        s_trans,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(c_trans, run_peer=server.serve)
    caps = ClientCapabilities(
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(
                id="strict-gate", type="pre_llm", on_error="block"
            )
        ],
    )
    info = ClientInfo(name="client", version="1")
    outcomes: list[tuple[Any, ...]] = []
    orig_record = _client_hooks.ClientHookOutcomeSink.record

    def _capture_record(self: Any, *args: Any) -> None:
        outcomes.append(args)
        orig_record(self, *args)

    monkeypatch.setattr(_client_hooks.ClientHookOutcomeSink, "record", _capture_record)

    async def _respond() -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                await client.respond(msg.id, {"decision": "allow"})

    responder = asyncio.create_task(_respond())
    workspace = tmp_path / "workspace"
    try:
        await client.initialize(info, caps)
        await client.notify("initialized")
        session_id = await _start(client, workspace, auto_approve=False)
        await _run_turn(client, session_id, "first", "msg1")
        assert outcomes == [("pre_llm", "allow", "block")]
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        await client.close()

    if target == "true":
        assert (await _persisted_client_hook_counts(tmp_path))[session_id] == 1

    reconnected = server.connect_client()
    try:
        await reconnected.initialize(info, ClientCapabilities())
        await reconnected.notify("initialized")
        await reconnected.request(
            "session/resume",
            {"sessionId": session_id, "agentConfig": {"cwd": str(workspace)}},
        )
        await _run_turn(reconnected, session_id, "second", "msg2")
        assert target_model.call_count == 1
        assert outcomes[-1] == ("pre_llm", "error", "block")
        if target == "true":
            assert (await _persisted_client_hook_counts(tmp_path))[session_id] == 1
    finally:
        await _stop(reconnected, session_id)
        await reconnected.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["true", "false"])
async def test_agent_switch_updates_live_hook_matching_and_payload(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    config_dir: Path,
    target: str,
) -> None:
    """Switching the root agent updates hook match evaluation and agentName."""
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", target)
    (config_dir / "agents").mkdir(exist_ok=True)
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )
    target_model.mock(side_effect=lambda _req: backend_contract_mistral_response("ok"))

    caps = ClientCapabilities(
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(id="any", type="pre_llm"),
            ClientHookDefinitionParams(
                id="review", type="pre_llm", match="reviewer", on_error="block"
            ),
        ],
    )
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    seen: list[tuple[str, str | None]] = []

    async def _respond() -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                params = cast(dict[str, Any], msg.params)
                hook_id = str(params["hookId"])
                agent_name = params.get("agentName")
                seen.append((
                    hook_id,
                    str(agent_name) if agent_name is not None else None,
                ))
                await client.respond(
                    msg.id, {"decision": "deny" if hook_id == "review" else "allow"}
                )

    responder = asyncio.create_task(_respond())
    try:
        session_id = await _start(client, tmp_path / "workspace", auto_approve=True)
        await _run_turn(client, session_id, "first", "msg1")
        switched = RuntimeMutationResponse.model_validate(
            await client.request(
                "session/agent/update",
                AgentSwitchParams(session_id=session_id, agent_name="reviewer"),
            )
        )
        assert switched.runtime.active_agent.name == "reviewer"
        await _run_turn(client, session_id, "second", "msg2")
        await _stop(client, session_id)
        assert target_model.call_count == 1
        assert ("any", "default") in seen
        assert ("review", "reviewer") in seen
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        await client.close()


@pytest.mark.asyncio
async def test_target_cold_resume_with_real_idle_subagent_rejects_hook_change_before_mutating_root(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
) -> None:
    """Resuming a settled target tree with a real spawned idle subagent rejects hook drift atomically."""
    from dataclasses import replace as dc_replace

    from mistralai.vibe.harness.app_server.session import local_store

    from vibe.app_server import _target_tail_reads

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    if (reads := _target_tail_reads.TAIL_READS) is not None:
        monkeypatch.setattr(
            _target_tail_reads,
            "TAIL_READS",
            dc_replace(
                reads,
                residency_policy=dc_replace(
                    reads.residency_policy, resident_history_bytes=1
                ),
            ),
        )

    def _answer(request: Any) -> Any:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": (
                    'return await tools.agents.spawn({instructions:"You help.",'
                    'name:"helper",message:"child task"});'
                )
            },
        )

    target_model.mock(side_effect=_answer)
    workspace = tmp_path / "workspace"

    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        root_id = await _start(c1, workspace, auto_approve=True)
        await _run_turn(c1, root_id, "delegate", "msg1")
        await _settled(c1, root_id)
        assert any(_is_child_call(call.request) for call in target_model.calls)
        await _run_turn(c1, root_id, "wrap it up", "msg2")
        await _stop(c1, root_id)
    finally:
        await c1.close()

    before_counts = await _persisted_client_hook_counts(tmp_path)
    assert len(before_counts) >= 2
    assert all(count == 0 for count in before_counts.values())

    # Resuming with newly registered client hooks must fail with CONFLICT and
    # leave both root and child journals untouched.
    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(
            callback_kinds=["approval"],
            client_hooks=["hooks/invoke"],
            client_hook_definitions=[
                ClientHookDefinitionParams(
                    id="new-gate", type="pre_tool", on_error="block"
                )
            ],
        ),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await c2.request(
                "session/resume",
                {"sessionId": root_id, "agentConfig": {"cwd": str(workspace)}},
            )
        assert exc_info.value.error.code == ProtocolErrorCode.CONFLICT
    finally:
        await c2.close()

    after_counts = await _persisted_client_hook_counts(tmp_path)
    assert after_counts == before_counts

    # Resuming with the matching (empty) hook set still succeeds, uses bounded
    # snapshot reads, and does not reopen or lock the unloaded idle child.
    import sys

    if _target_tail_reads.TAIL_READS is not None:

        def _forbid_whole_snapshot(*_args: object, **_kwargs: object) -> Any:
            raise AssertionError("whole saved snapshot read during cold child precheck")

        monkeypatch.setattr(local_store, "_load_snapshot", _forbid_whole_snapshot)

    child_ids = [sid for sid in before_counts if sid != root_id]
    assert len(child_ids) == 1
    child_id = child_ids[0]
    child_dir = f"/{child_id}/target/"
    child_opens: list[str] = []
    tracking_opens = False

    def _audit_open(event: str, args: tuple[Any, ...]) -> None:
        if not tracking_opens or event != "open" or not args:
            return
        path_arg = args[0]
        if isinstance(path_arg, (str, Path)):
            path_str = str(path_arg)
            if child_dir in path_str:
                child_opens.append(Path(path_str).name)

    sys.addaudithook(_audit_open)

    c3 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        tracking_opens = True
        try:
            await c3.request(
                "session/resume",
                {"sessionId": root_id, "agentConfig": {"cwd": str(workspace)}},
            )
        finally:
            tracking_opens = False
        assert "session.lock" not in child_opens
        assert "session.record.json" not in child_opens
        assert not any(name.startswith("session.events.") for name in child_opens)
        await _stop(c3, root_id)
    finally:
        await c3.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["true", "false"])
async def test_reconnect_without_hooks_does_not_resurrect_closed_session_hooks(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    target: str,
) -> None:
    """Reconnecting without hooks and resuming a closed session does not resurrect obsolete hooks."""
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", target)
    target_model.mock(side_effect=lambda _req: backend_contract_mistral_response("ok"))

    c_trans, s_trans = memory_transport_pair()
    server = await create_harness_server(
        s_trans,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(c_trans, run_peer=server.serve)
    caps = ClientCapabilities(
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(
                id="strict-gate", type="pre_llm", on_error="block"
            )
        ],
    )
    info = ClientInfo(name="client", version="1")

    async def _respond() -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                await client.respond(msg.id, {"decision": "allow"})

    responder = asyncio.create_task(_respond())
    workspace = tmp_path / "workspace"
    try:
        await client.initialize(info, caps)
        await client.notify("initialized")
        session_a = await _start(client, workspace, auto_approve=False)
        await _run_turn(client, session_a, "first", "msg1")
        # Starting a second session on the dedicated server closes session A
        # while leaving its closed adapter cached.
        await _start(client, workspace, auto_approve=False)
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        await client.close()

    assert target_model.call_count == 1

    reconnected = server.connect_client()
    try:
        await reconnected.initialize(info, ClientCapabilities())
        await reconnected.notify("initialized")
        await reconnected.request(
            "session/resume",
            {"sessionId": session_a, "agentConfig": {"cwd": str(workspace)}},
        )
        await _run_turn(reconnected, session_a, "second", "msg2")
        assert target_model.call_count == 2
    finally:
        await _stop(reconnected, session_a)
        await reconnected.close()


@pytest.mark.asyncio
async def test_target_unreadable_child_journal_fails_before_interrupting_saved_root_turn(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
) -> None:
    """An unreadable child journal fails cold resume before interruptLeftTurn cancels the saved root turn."""
    from mistralai.vibe.harness.runtime.session.events.state import ProducerTurnState

    from vibe.app_server._target_recovery import TargetRecoveryTracker

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")

    def _answer(request: Any) -> Any:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": (
                    'return await tools.agents.spawn({instructions:"You help.",'
                    'name:"helper",message:"child task"});'
                )
            },
        )

    target_model.mock(side_effect=_answer)
    workspace = tmp_path / "workspace"

    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        root_id = await _start(c1, workspace, auto_approve=True)
        await _run_turn(c1, root_id, "delegate", "msg1")
        await _settled(c1, root_id)
        await _run_turn(c1, root_id, "wrap it up", "msg2")
        await _stop(c1, root_id)
    finally:
        await c1.close()

    journals = {
        path.parent.parent.name: path for path in tmp_path.rglob("session.json")
    }
    child_id = next(sid for sid in journals if sid != root_id)
    root_journal = journals[root_id]
    child_journal = journals[child_id]
    sessions_dir = root_journal.parent.parent.parent

    # Persist an unfinished active turn on root and corrupt the child's journal.
    root_state = await JsonFileSessionJournal(root_journal).load()
    assert root_state is not None
    await JsonFileSessionJournal(root_journal).save(
        root_state.model_copy(
            update={
                "event_producer": root_state.event_producer.model_copy(
                    update={
                        "active_turn": ProducerTurnState(
                            turn_id="turn-saved-1", started_at=100
                        )
                    }
                )
            }
        )
    )
    child_journal.write_text("{truncated", encoding="utf-8")

    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    assert await tracker.saved_left_turns(root_id) == [(root_id, "turn-saved-1")]

    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError):
            await c2.request(
                "session/resume",
                {
                    "sessionId": root_id,
                    "agentConfig": {"cwd": str(workspace)},
                    "interruptLeftTurn": True,
                },
            )
    finally:
        await c2.close()

    # The saved unfinished root turn must survive the rejected resume intact.
    assert await tracker.saved_left_turns(root_id) == [(root_id, "turn-saved-1")]


@pytest.mark.asyncio
async def test_target_divergent_child_hook_conflict_with_saved_root_turn_preserves_recovery_attempts(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
) -> None:
    """Hookless non-interrupting resume on a divergent tree with a saved root turn refuses before charging recovery attempts."""
    from mistralai.vibe.harness.core import protocol as core_protocol
    from mistralai.vibe.harness.runtime.session.events.state import ProducerTurnState

    from vibe.app_server._target_recovery import TargetRecoveryTracker

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")

    def _answer(request: Any) -> Any:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": (
                    'return await tools.agents.spawn({instructions:"You help.",'
                    'name:"helper",message:"child task"});'
                )
            },
        )

    target_model.mock(side_effect=_answer)
    workspace = tmp_path / "workspace"

    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        root_id = await _start(c1, workspace, auto_approve=True)
        await _run_turn(c1, root_id, "delegate", "msg1")
        await _settled(c1, root_id)
        await _run_turn(c1, root_id, "wrap it up", "msg2")
        await _stop(c1, root_id)
    finally:
        await c1.close()

    journals = {
        path.parent.parent.name: path for path in tmp_path.rglob("session.json")
    }
    child_id = next(sid for sid in journals if sid != root_id)
    root_journal = journals[root_id]
    child_journal = journals[child_id]
    sessions_dir = root_journal.parent.parent.parent

    # Simulate a prior failed rebind that stripped root hooks (bumping capability
    # revision) while leaving the idle child's client:* hook binding intact.
    root_state = await JsonFileSessionJournal(root_journal).load()
    child_state = await JsonFileSessionJournal(child_journal).load()
    assert root_state is not None and child_state is not None
    rebound_root_state = root_state.model_copy(
        update={
            "active_capability_revision": 1,
            "next_capability_revision": 2,
            "capability_materializations": {},
        }
    )
    await JsonFileSessionJournal(root_journal).save(rebound_root_state)
    child_binding = core_protocol.HarnessHookBinding(
        id="client:pre_tool:block:legacy-gate",
        point="pre_tool_call",
        order=0,
        selector=core_protocol.AlwaysHookSelector(),
    )
    child_cfg = child_state.config.model_copy(
        update={
            "capabilities": child_state.config.capabilities.model_copy(
                update={
                    "hook_bindings": [
                        *child_state.config.capabilities.hook_bindings,
                        child_binding,
                    ]
                }
            )
        }
    )
    await JsonFileSessionJournal(child_journal).save(
        child_state.model_copy(update={"base_config": child_cfg, "config": child_cfg})
    )

    root_bytes_before = root_journal.read_bytes()

    # 1. Settled divergent tree must reject hookless resume with CONFLICT without
    #    mutating root configuration.
    c_settled = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError) as settled_exc:
            await c_settled.request(
                "session/resume",
                {"sessionId": root_id, "agentConfig": {"cwd": str(workspace)}},
            )
        assert settled_exc.value.error.code == ProtocolErrorCode.CONFLICT
    finally:
        await c_settled.close()

    assert root_journal.read_bytes() == root_bytes_before

    # 2. Divergent tree with an unfinished root turn must reject non-interrupting
    #    hookless resume before writing recovery-attempts.json or touching the turn.
    await JsonFileSessionJournal(root_journal).save(
        rebound_root_state.model_copy(
            update={
                "event_producer": rebound_root_state.event_producer.model_copy(
                    update={
                        "active_turn": ProducerTurnState(
                            turn_id="turn-saved-1", started_at=100
                        )
                    }
                )
            }
        )
    )

    attempts_file = root_journal.parent / "recovery-attempts.json"
    assert not attempts_file.exists()

    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await c2.request(
                "session/resume",
                {"sessionId": root_id, "agentConfig": {"cwd": str(workspace)}},
            )
        assert exc_info.value.error.code == ProtocolErrorCode.CONFLICT
    finally:
        await c2.close()

    # Neither recovery-attempts.json nor the saved root turn may be mutated on refusal.
    assert not attempts_file.exists()
    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    assert await tracker.saved_left_turns(root_id) == [(root_id, "turn-saved-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["true", "false"])
async def test_post_tool_deny_replaces_output_and_chains_to_subsequent_post_tool_hooks(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    target: str,
) -> None:
    """A post_tool denial replaces the tool result and passes the replacement to later post_tool hooks."""
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", target)

    def _answer(request: Any) -> Any:
        if _has_tool_result(request):
            return backend_contract_mistral_response("done")
        return _tool_call(
            backend_contract_mistral_response, "read_file", {"path": "a.txt"}
        )

    target_model.mock(side_effect=_answer)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("Hi", encoding="utf-8")

    caps = ClientCapabilities(
        callback_kinds=["approval"],
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(id="first", type="post_tool"),
            ClientHookDefinitionParams(id="second", type="post_tool"),
        ],
    )
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    seen: list[tuple[str, str | None]] = []

    async def _respond() -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                params = cast(dict[str, Any], msg.params)
                hook_id = str(params["hookId"])
                hook_input = cast(dict[str, Any], params["input"])
                tool_output_text = hook_input.get("toolOutputText")
                seen.append((
                    hook_id,
                    str(tool_output_text) if tool_output_text is not None else None,
                ))
                await client.respond(
                    msg.id,
                    {"decision": "deny", "reason": "replaced by first"}
                    if hook_id == "first"
                    else {"decision": "allow"},
                )

    responder = asyncio.create_task(_respond())
    try:
        session_id = await _start(client, workspace, auto_approve=True)
        await _run_turn(client, session_id, "read a.txt now", "msg1")
        await _stop(client, session_id)
        assert [hook_id for hook_id, _ in seen] == ["first", "second"]
        assert "Hi" in (seen[0][1] or "")
        assert seen[1][1] == "replaced by first"
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resume_mode", ["none", "live", "cold", "live_then_cold", "cold_transient_scan"]
)
async def test_target_pending_mid_turn_agent_switch_keeps_running_turn_hook_scope(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    backend_contract_gated_mistral_response: Any,
    config_dir: Path,
    resume_mode: str,
) -> None:
    """A pending mid-turn agent switch must keep the running turn's applied agent
    for strict hook matching and agentName (including across live resume and cold
    recovery), then apply the new agent on the next turn.
    """
    from tests.app_server.backend_contract.conftest import until_idle

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    agents_dir = config_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "reviewer.toml").write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    caps = ClientCapabilities(
        callback_kinds=["approval"],
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(
                id="before-reviewer", type="pre_llm", match="reviewer", on_error="block"
            ),
            ClientHookDefinitionParams(
                id="after-reviewer", type="post_llm", match="reviewer", on_error="block"
            ),
            ClientHookDefinitionParams(
                id="after-default", type="post_llm", match="default", on_error="block"
            ),
        ],
    )
    if resume_mode in {"cold", "live_then_cold", "cold_transient_scan"}:
        req_started = asyncio.Event()
        req_release = asyncio.Event()
        target_model.mock(
            side_effect=lambda _req: (
                backend_contract_gated_mistral_response(
                    "original", started=req_started, release=req_release
                )
                if not req_release.is_set()
                else backend_contract_mistral_response("recovered")
            )
        )
        seen: list[tuple[str, str | None]] = []

        async def _respond_cold(c: AppServerClient) -> None:
            async for msg in c.incoming():
                if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                    params = cast(dict[str, Any], msg.params)
                    agent_name = params.get("agentName")
                    seen.append((
                        str(params["hookId"]),
                        str(agent_name) if agent_name is not None else None,
                    ))
                    await c.respond(msg.id, {"decision": "allow"})

        c1 = await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=caps,
            process_services=process_services,
        )
        r1 = asyncio.create_task(_respond_cold(c1))
        try:
            sid = await _start(c1, workspace, auto_approve=True)
            await c1.request(
                "session/agent/update",
                AgentSwitchParams(session_id=sid, agent_name="reviewer"),
            )
            await c1.request(
                "turn/start",
                {
                    "sessionId": sid,
                    "message": [{"type": "text", "text": "first"}],
                    "clientUserMessageId": "msg1",
                },
            )
            async with asyncio.timeout(5):
                await req_started.wait()
            if resume_mode == "live_then_cold":
                await c1.request(
                    "session/resume",
                    {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
                )
            pending = RuntimeMutationResponse.model_validate(
                await c1.request(
                    "session/agent/update",
                    AgentSwitchParams(session_id=sid, agent_name="default"),
                )
            )
            assert pending.status == "pending"
            await _stop(c1, sid)
        finally:
            req_release.set()
            r1.cancel()
            await asyncio.gather(r1, return_exceptions=True)
            await c1.close()

        seen.clear()
        if resume_mode == "cold_transient_scan":
            from vibe.app_server import _target_recovery

            real_load = _target_recovery.TargetRecoveryTracker.load_journal_state
            real_scan = _target_recovery.TargetRecoveryTracker.saved_left_turns
            in_preflight = False
            denied_once = False

            async def _checked_scan(
                tracker: Any, session_id: str, *, verify_child_checkpoints: bool = False
            ) -> Any:
                nonlocal in_preflight
                in_preflight = verify_child_checkpoints
                try:
                    return await real_scan(
                        tracker,
                        session_id,
                        verify_child_checkpoints=verify_child_checkpoints,
                    )
                finally:
                    in_preflight = False

            async def _fail_once(tracker: Any, journal: Path, member_id: str) -> Any:
                nonlocal denied_once
                if in_preflight and not denied_once and member_id == sid:
                    denied_once = True
                    raise PermissionError(13, "Permission denied", str(journal))
                return await real_load(tracker, journal, member_id)

            monkeypatch.setattr(
                _target_recovery.TargetRecoveryTracker,
                "saved_left_turns",
                _checked_scan,
            )
            monkeypatch.setattr(
                _target_recovery.TargetRecoveryTracker, "load_journal_state", _fail_once
            )

        c2 = await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=caps,
            process_services=process_services,
        )
        r2 = asyncio.create_task(_respond_cold(c2))
        try:
            if resume_mode == "cold_transient_scan":
                with pytest.raises(AppServerResponseError) as err:
                    await c2.request(
                        "session/resume",
                        {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
                    )
                assert err.value.error.code == ProtocolErrorCode.CONFLICT.value
            await c2.request(
                "session/resume",
                {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
            )
            await until_idle(c2, sid)
            assert seen == [("after-reviewer", "reviewer")]
            await _run_turn(c2, sid, "second", "msg2")
            assert seen == [
                ("after-reviewer", "reviewer"),
                ("after-default", "default"),
            ]
            await _stop(c2, sid)
        finally:
            r2.cancel()
            await asyncio.gather(r2, return_exceptions=True)
            await c2.close()
        return

    target_model.mock(
        side_effect=lambda _req: backend_contract_mistral_response("reviewed")
    )
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    paused = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def _respond() -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                params = cast(dict[str, Any], msg.params)
                hook_id = str(params["hookId"])
                agent_name = params.get("agentName")
                seen.append((
                    hook_id,
                    str(agent_name) if agent_name is not None else None,
                ))
                if hook_id == "before-reviewer":
                    paused.set()
                    await release.wait()
                await client.respond(msg.id, {"decision": "allow"})

    responder = asyncio.create_task(_respond())
    turn: asyncio.Task[None] | None = None
    try:
        sid = await _start(client, workspace, auto_approve=True)
        await client.request(
            "session/agent/update",
            AgentSwitchParams(session_id=sid, agent_name="reviewer"),
        )
        turn = asyncio.create_task(_run_turn(client, sid, "first", "msg1"))
        async with asyncio.timeout(5):
            await paused.wait()
            pending = RuntimeMutationResponse.model_validate(
                await client.request(
                    "session/agent/update",
                    AgentSwitchParams(session_id=sid, agent_name="default"),
                )
            )
            assert pending.status == "pending"
            if resume_mode == "live":
                await client.request(
                    "session/resume",
                    {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
                )
        release.set()
        await turn
        assert seen == [("before-reviewer", "reviewer"), ("after-reviewer", "reviewer")]
        # Next turn runs with the newly applied default agent.
        await _run_turn(client, sid, "second", "msg2")
        assert seen == [
            ("before-reviewer", "reviewer"),
            ("after-reviewer", "reviewer"),
            ("after-default", "default"),
        ]
        await _stop(client, sid)
    finally:
        release.set()
        if turn is not None:
            turn.cancel()
        responder.cancel()
        await asyncio.gather(
            *(task for task in (turn, responder) if task is not None),
            return_exceptions=True,
        )
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_hooks", "damage", "expected_code"),
    [
        (True, "missing", ProtocolErrorCode.NOT_FOUND),
        (True, "lock", ProtocolErrorCode.CONFLICT),
        (False, "lock", ProtocolErrorCode.CONFLICT),
        (False, "in_use", ProtocolErrorCode.CONFLICT),
        (False, "corrupt", ProtocolErrorCode.CONFLICT),
        (False, "snapshot", ProtocolErrorCode.CONFLICT),
        (False, "checkpoint", ProtocolErrorCode.CONFLICT),
    ],
)
async def test_target_unreadable_running_child_journal_does_not_consume_recovery_attempts(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    backend_contract_gated_mistral_response: Any,
    with_hooks: bool,
    damage: str,
    expected_code: ProtocolErrorCode,
) -> None:
    """A missing or corrupt running-child journal must fail reopen preflight before
    recording a recovery attempt or issuing any recovered model call.
    """
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    child_started = asyncio.Event()
    root_started = asyncio.Event()
    release = asyncio.Event()

    def _answer(request: Any) -> Any:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child wait", started=child_started, release=release
            )
        if _has_tool_result(request):
            return backend_contract_gated_mistral_response(
                "parent wait", started=root_started, release=release
            )
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": (
                    'return await tools.agents.spawn({instructions:"You help.",'
                    'name:"helper",message:"child task"});'
                )
            },
        )

    target_model.mock(side_effect=_answer)
    workspace = tmp_path / "workspace"
    caps = (
        ClientCapabilities(
            callback_kinds=["approval"],
            client_hooks=["hooks/invoke"],
            client_hook_definitions=[
                ClientHookDefinitionParams(
                    id="gate", type="pre_tool", match="read_file", on_error="block"
                )
            ],
        )
        if with_hooks
        else ClientCapabilities(callback_kinds=["approval"])
    )
    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    try:
        root_id = await _start(c1, workspace, auto_approve=True)
        await c1.request(
            "turn/start",
            {
                "sessionId": root_id,
                "message": [{"type": "text", "text": "delegate"}],
                "clientUserMessageId": "msg1",
            },
        )
        async with asyncio.timeout(5):
            await asyncio.gather(child_started.wait(), root_started.wait())
        await _stop(c1, root_id)
    finally:
        release.set()
        await c1.close()

    journals = {p.parent.parent.name: p for p in tmp_path.rglob("session.json")}
    child_id = next(sid for sid in journals if sid != root_id)
    child_journal = journals[child_id]
    attempts_file = journals[root_id].parent / "recovery-attempts.json"
    calls_at_stop = target_model.call_count
    assert not attempts_file.exists()

    child_lock = child_journal.with_name("session.lock")
    if damage == "missing":
        child_journal.unlink()
    elif damage in {"lock", "in_use"}:
        from mistralai.vibe.harness.app_server.session import local_store

        real_acquire = local_store.FileSessionLock.acquire

        def fail_child_lock(self: Any) -> bool:
            if self.path == child_lock:
                if damage == "in_use":
                    return False
                raise PermissionError(13, "Permission denied", str(self.path))
            return real_acquire(self)

        monkeypatch.setattr(local_store.FileSessionLock, "acquire", fail_child_lock)
    elif damage == "snapshot":
        child_journal.with_name("session.record.json").unlink()
    elif damage == "checkpoint":
        saved_journal = json.loads(child_journal.read_text(encoding="utf-8"))
        saved_journal["core_checkpoint"] = saved_journal["core_checkpoint"][:16]
        child_journal.write_text(json.dumps(saved_journal), encoding="utf-8")
    else:
        child_journal.write_text("{truncated", encoding="utf-8")

    expected_message_fragment = {
        "missing": "missing its saved journal",
        "in_use": "already open in another process",
        "lock": "unreadable session lock",
    }.get(damage, "unreadable saved journal")

    target_model.mock(
        side_effect=lambda _req: backend_contract_mistral_response("resumed")
    )
    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    try:
        with pytest.raises(AppServerResponseError) as err:
            await c2.request(
                "session/resume",
                {"sessionId": root_id, "agentConfig": {"cwd": str(workspace)}},
            )
        assert err.value.error.code == expected_code.value
        assert expected_message_fragment in err.value.error.message
        assert str(child_lock) not in err.value.error.message
    finally:
        await c2.close()

    assert not attempts_file.exists()
    assert target_model.call_count == calls_at_stop


@pytest.mark.asyncio
async def test_target_cold_resume_verifies_idle_child_once_after_config_change(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
) -> None:
    """Cold resume after an unrelated root config revision must not read idle
    children twice across preflight and post-reopen verification.
    """
    from vibe.app_server import _target_session_store

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")

    def _answer(request: Any) -> Any:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": (
                    'return await tools.agents.spawn({instructions:"You help.",'
                    'name:"helper",message:"child task"});'
                )
            },
        )

    target_model.mock(side_effect=_answer)
    workspace = tmp_path / "workspace"

    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        root_id = await _start(c1, workspace, auto_approve=True)
        await _run_turn(c1, root_id, "delegate", "msg1")
        await _settled(c1, root_id)
        await _run_turn(c1, root_id, "wrap it up", "msg2")
        await _stop(c1, root_id)
    finally:
        await c1.close()

    # Bump root capability revision with an unrelated maxTurns change.
    c_change = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        await c_change.request(
            "session/resume",
            {
                "sessionId": root_id,
                "agentConfig": {"cwd": str(workspace), "maxTurns": 12},
            },
        )
        await _stop(c_change, root_id)
    finally:
        await c_change.close()

    child_ids = [
        p.parent.parent.name
        for p in tmp_path.rglob("session.json")
        if p.parent.parent.name != root_id
    ]
    assert len(child_ids) == 1
    child_id = child_ids[0]

    orig_load_state = _target_session_store.load_reopen_state
    child_state_reads = 0

    async def _counting_load_state(journal: Path, sid: str) -> Any:
        nonlocal child_state_reads
        if sid == child_id:
            child_state_reads += 1
        return await orig_load_state(journal, sid)

    monkeypatch.setattr(
        _target_session_store, "load_reopen_state", _counting_load_state
    )

    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        await c2.request(
            "session/resume",
            {"sessionId": root_id, "agentConfig": {"cwd": str(workspace)}},
        )
        assert child_state_reads == 1
        await _stop(c2, root_id)
    finally:
        await c2.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["next_prompt", "damaged_pin", "null_meta", "removed_agent"]
)
async def test_target_cold_recovery_agent_scope_and_instructions(
    tmp_path: Path,
    config_dir: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    backend_contract_gated_mistral_response: Any,
    case: str,
) -> None:
    """Cold recovery must preserve applied agent hook scope even if the profile
    was removed, refuse damaged running-turn pins before debiting recovery
    attempts, and apply pending agent instructions before the next turn.
    """
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    (config_dir / "agents").mkdir(exist_ok=True)
    reviewer = config_dir / "agents" / "reviewer.toml"
    marker = "Review the code."
    reviewer.write_text(
        f'display_name = "Reviewer"\ninstructions = "{marker}"\n', encoding="utf-8"
    )
    workspace = tmp_path / "workspace"
    seen: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    caps = ClientCapabilities(
        callback_kinds=["approval"],
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(
                id=agent, type="post_llm", match=agent, on_error="block"
            )
            for agent in ("default", "reviewer")
        ],
    )
    target_model.mock(
        side_effect=lambda _req: (
            backend_contract_gated_mistral_response(
                "original", started=started, release=release
            )
            if not release.is_set()
            else backend_contract_mistral_response("recovered")
        )
    )

    async def _respond(client: AppServerClient) -> None:
        async for message in client.incoming():
            if isinstance(message, ServerRequest) and message.method == "hooks/invoke":
                params = cast(dict[str, Any], message.params)
                seen.append(str(params["hookId"]))
                await client.respond(message.id, {"decision": "allow"})

    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    r1 = asyncio.create_task(_respond(c1))
    try:
        sid = await _start(c1, workspace, auto_approve=True)
        if case != "next_prompt":
            await c1.request(
                "session/agent/update",
                AgentSwitchParams(session_id=sid, agent_name="reviewer"),
            )
        await c1.request(
            "turn/start",
            {
                "sessionId": sid,
                "message": [{"type": "text", "text": "first"}],
                "clientUserMessageId": "msg1",
            },
        )
        async with asyncio.timeout(5):
            await started.wait()
        if case != "removed_agent":
            next_agent = "reviewer" if case == "next_prompt" else "default"
            pending = RuntimeMutationResponse.model_validate(
                await c1.request(
                    "session/agent/update",
                    AgentSwitchParams(session_id=sid, agent_name=next_agent),
                )
            )
            assert pending.status == "pending"
        await _stop(c1, sid)
    finally:
        release.set()
        r1.cancel()
        await asyncio.gather(r1, return_exceptions=True)
        await c1.close()

    meta_file = next(tmp_path.rglob("meta.json"))
    attempts_file = (
        next(tmp_path.rglob("session.json")).parent / "recovery-attempts.json"
    )
    calls_at_stop = target_model.call_count
    if case == "damaged_pin":
        saved = json.loads(meta_file.read_text(encoding="utf-8"))
        saved["running_turn_agent"] = {
            "turn_id": saved["running_turn_agent"]["turn_id"]
        }
        meta_file.write_text(json.dumps(saved), encoding="utf-8")
    elif case == "null_meta":
        meta_file.write_text("null", encoding="utf-8")
    elif case == "removed_agent":
        reviewer.unlink()

    from vibe.app_server._session_data_store import SessionDataStore

    seen.clear()
    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    r2 = asyncio.create_task(_respond(c2))
    try:
        if case in {"damaged_pin", "null_meta"}:
            assert SessionDataStore(meta_file.parent).read_running_turn_agent() == (
                None,
                True,
            )
            with pytest.raises(AppServerResponseError) as err:
                await c2.request(
                    "session/resume",
                    {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
                )
            expected_code = (
                ProtocolErrorCode.CONFLICT.value
                if case == "damaged_pin"
                else ProtocolErrorCode.INTERNAL_ERROR.value
            )
            assert err.value.error.code == expected_code
            assert not attempts_file.exists()
            assert target_model.call_count == calls_at_stop
            return

        await c2.request(
            "session/resume", {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}}
        )
        await until_idle(c2, sid)
        if case == "removed_agent":
            assert seen == ["reviewer"]
        else:
            assert seen == ["default"]
            await _run_turn(c2, sid, "second", "msg2")
            assert seen == ["default", "reviewer"]
            assert marker in _system_prompt(target_model) or marker in _last_user_texts(
                target_model
            )
        await _stop(c2, sid)
    finally:
        r2.cancel()
        await asyncio.gather(r2, return_exceptions=True)
        await c2.close()


@pytest.mark.asyncio
async def test_target_failed_resident_resume_never_dispatches_live_hooks_to_new_client(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    backend_contract_gated_mistral_response: Any,
    config_dir: Path,
) -> None:
    """An incoming resident resume that fails hook preflight must never receive
    hook callbacks or supply credentials/runtime state to the still-running turn.
    """
    from contextlib import AsyncExitStack
    from dataclasses import replace

    from tests.app_server.backend_contract.test_target_runtime import (
        _edit_mistral_provider,
    )
    from tests.app_server.backend_contract.test_target_telemetry import (
        _has_tool_result,
        _is_child_call,
        _settled,
        _tool_call,
    )
    from vibe.app_server import _target_session_store, _target_tail_reads

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    reads = _target_tail_reads.TAIL_READS
    assert reads is not None
    monkeypatch.setattr(
        _target_tail_reads,
        "TAIL_READS",
        replace(
            reads,
            residency_policy=replace(reads.residency_policy, idle_timeout_seconds=0.05),
        ),
    )
    model_waiting, model_continue = asyncio.Event(), asyncio.Event()
    io_waiting, io_continue = asyncio.Event(), asyncio.Event()
    workspace = tmp_path / "workspace"
    _edit_mistral_provider(config_dir, extra_headers={"x-client": "a"})
    followup_headers: list[str | None] = []

    async def answer(request: Any) -> Any:
        last = json.loads(request.content)["messages"][-1]
        if (
            "wait for answer" in str(last.get("content"))
            and last.get("role") != "tool"
            and not model_waiting.is_set()
        ):
            model_waiting.set()
            await model_continue.wait()
            return _tool_call(backend_contract_mistral_response, "nonexistent_tool", {})
        if _is_child_call(request) or _has_tool_result(request):
            if model_waiting.is_set() and last.get("role") == "tool":
                followup_headers.append(request.headers.get("x-client"))
            return backend_contract_mistral_response("done")
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": 'return await tools.agents.spawn({instructions:"You help.",name:"helper",message:"child task"});'
            },
        )

    target_model.mock(side_effect=answer)

    async def connect(extra: bool) -> Any:
        hook_defs = [
            ClientHookDefinitionParams(id="gate", type="post_llm", on_error="allow")
        ]
        if extra:
            hook_defs.append(
                ClientHookDefinitionParams(id="added", type="pre_llm", on_error="block")
            )
        caps = ClientCapabilities(
            callback_kinds=["approval"],
            client_hooks=["hooks/invoke"],
            client_hook_definitions=hook_defs,
        )
        return await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=caps,
            process_services=process_services,
        )

    b_seen: list[str] = []

    async def react(client: Any, record_seen: bool) -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                await client.respond(msg.id, {"decision": "allow"})
                if record_seen:
                    b_seen.append(str(msg.params["hookId"]))

    async with AsyncExitStack() as hold:
        hold.callback(model_continue.set)
        c1 = await connect(False)
        r1 = asyncio.create_task(react(c1, False))
        try:
            sid = await _start(c1, workspace, auto_approve=True)
            await _run_turn(c1, sid, "delegate", "msg1")
            await _settled(c1, sid)
            store = process_services.target_runtimes.for_storage_root(
                str(tmp_path / "sessions")
            )._store
            live = await hold.enter_async_context(store._manager.following(sid))
            child_id = next(
                p.parent.parent.name
                for p in tmp_path.rglob("target/session.json")
                if p.parent.parent.name != sid
            )
            await c1.request(
                "turn/start",
                {
                    "sessionId": sid,
                    "message": [{"type": "text", "text": "wait for answer"}],
                    "clientUserMessageId": "msg2",
                },
            )
            await asyncio.wait_for(model_waiting.wait(), 5)
            turn = live.state.active_turn_id
            assert turn
            await _stop(c1, sid)
        finally:
            await c1.close()
            r1.cancel()
            await asyncio.gather(r1, return_exceptions=True)

        async with asyncio.timeout(5):
            while child_id not in store._manager._sessions.unloaded_children:
                await asyncio.sleep(0.01)

        actual_load = _target_session_store.load_reopen_state

        async def paused_read(journal: Path, member_id: str) -> Any:
            if member_id == child_id:
                io_waiting.set()
                await io_continue.wait()
            return await actual_load(journal, member_id)

        monkeypatch.setattr(_target_session_store, "load_reopen_state", paused_read)
        _edit_mistral_provider(config_dir, extra_headers={"x-client": "b"})
        c2 = await connect(True)
        r2 = asyncio.create_task(react(c2, True))
        resume = asyncio.create_task(
            c2.request(
                "session/resume",
                {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
            )
        )
        try:
            await asyncio.wait_for(io_waiting.wait(), 5)
            model_continue.set()
            async with asyncio.timeout(5):
                while live.state.active_turn_id == turn:
                    await asyncio.sleep(0.01)
            assert not resume.done()
            io_continue.set()
            with pytest.raises(AppServerResponseError) as err:
                await resume
            assert err.value.error.code == ProtocolErrorCode.CONFLICT.value
            assert b_seen == []
            assert followup_headers == ["a"]
        finally:
            io_continue.set()
            model_continue.set()
            if not resume.done():
                resume.cancel()
            await asyncio.gather(resume, return_exceptions=True)
            await c2.close()
            r2.cancel()
            await asyncio.gather(r2, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["pending_switch", "removed_agent"])
async def test_target_resident_resume_preserves_pending_switch_hook_scope(
    tmp_path: Path,
    config_dir: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_gated_mistral_response: Any,
    case: str,
) -> None:
    """Resuming a resident session whose running turn has a pending agent switch
    or whose agent profile was removed while detached must keep firing the
    running turn's applied agent hook scope.
    """
    from contextlib import AsyncExitStack

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    agents = config_dir / "agents"
    agents.mkdir(exist_ok=True)
    reviewer_file = agents / "reviewer.toml"
    reviewer_file.write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )
    entered, release = asyncio.Event(), asyncio.Event()
    workspace = tmp_path / "workspace"
    caps = ClientCapabilities(
        callback_kinds=["approval"],
        client_hooks=["hooks/invoke"],
        client_hook_definitions=[
            ClientHookDefinitionParams(
                id=agent, match=agent, type="post_llm", on_error="block"
            )
            for agent in ("reviewer", "default")
        ],
    )
    target_model.mock(
        side_effect=lambda _: backend_contract_gated_mistral_response(
            "answer", started=entered, release=release
        )
    )

    seen: list[tuple[str, str]] = []

    async def record(client: Any) -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                seen.append((str(msg.params["hookId"]), str(msg.params["agentName"])))
                await client.respond(msg.id, {"decision": "allow"})

    async with AsyncExitStack() as hold:
        hold.callback(release.set)
        c1 = await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=caps,
            process_services=process_services,
        )
        r1 = asyncio.create_task(record(c1))
        try:
            sid = await _start(c1, workspace, auto_approve=True)
            await c1.request(
                "session/agent/update",
                AgentSwitchParams(session_id=sid, agent_name="reviewer"),
            )
            await c1.request(
                "turn/start",
                {
                    "sessionId": sid,
                    "message": [{"type": "text", "text": "one"}],
                    "clientUserMessageId": "msg1",
                },
            )
            await asyncio.wait_for(entered.wait(), 5)
            if case == "pending_switch":
                picked = await c1.request(
                    "session/agent/update",
                    AgentSwitchParams(session_id=sid, agent_name="default"),
                )
                assert picked["status"] == "pending"
            store = process_services.target_runtimes.for_storage_root(
                str(tmp_path / "sessions")
            )._store
            live = await hold.enter_async_context(store._manager.following(sid))
            turn = live.state.active_turn_id
            assert turn
            await _stop(c1, sid)
        finally:
            await c1.close()
            r1.cancel()
            await asyncio.gather(r1, return_exceptions=True)

        if case == "removed_agent":
            reviewer_file.unlink()
        assert sid not in store._open
        assert live.state.active_turn_id == turn
        c2 = await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=caps,
            process_services=process_services,
        )
        r2 = asyncio.create_task(record(c2))
        try:
            await c2.request(
                "session/resume",
                {"sessionId": sid, "agentConfig": {"cwd": str(workspace)}},
            )
            release.set()
            await until_idle(c2, sid)
            assert seen == [("reviewer", "reviewer")]
        finally:
            release.set()
            await c2.close()
            r2.cancel()
            await asyncio.gather(r2, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "reopen_cwd",
        "fork_journal",
        "resume_lock",
        "fork_lock",
        "resume_lock_hookless",
        "fork_lock_hookless",
        "resume_snapshot",
        "fork_snapshot",
        "resume_stat",
        "fork_stat",
    ],
)
async def test_target_unreadable_root_journal_returns_path_free_conflict(
    tmp_path: Path,
    process_services: Any,
    backend_contract_persistent_config: Any,
    monkeypatch: pytest.MonkeyPatch,
    target_model: Any,
    backend_contract_mistral_response: Any,
    case: str,
) -> None:
    """Root saved-journal, snapshot, stat, and lock OSErrors during
    session/resume and session/fork must return path-free CONFLICT errors
    instead of 500s.
    """
    from mistralai.vibe.harness.app_server.session import local_store
    from mistralai.vibe.harness.runtime.agents.control_plane import (
        SessionControlPlaneError,
    )

    from vibe.app_server import _target_recovery, _target_session_store

    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    target_model.mock(side_effect=lambda _req: backend_contract_mistral_response("ok"))
    hookless = case.endswith("_hookless")
    caps = (
        ClientCapabilities(callback_kinds=["approval"])
        if hookless
        else ClientCapabilities(
            callback_kinds=["approval"],
            client_hooks=["hooks/invoke"],
            client_hook_definitions=[
                ClientHookDefinitionParams(id="gate", type="pre_llm", on_error="block")
            ],
        )
    )

    async def allow(client: Any) -> None:
        async for msg in client.incoming():
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                await client.respond(msg.id, {"decision": "allow"})

    workspace = tmp_path / "workspace"
    c1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    r1 = asyncio.create_task(allow(c1))
    try:
        sid = await _start(c1, workspace, auto_approve=True)
        await _run_turn(c1, sid, "one", "msg1")
        await _stop(c1, sid)
    finally:
        await c1.close()
        r1.cancel()
        await asyncio.gather(r1, return_exceptions=True)

    journal = next(tmp_path.rglob("target/session.json"))
    assert journal.parent.parent.name == sid
    real_load = _target_session_store.load_reopen_state
    real_snap = _target_session_store.load_reopen_snapshot
    real_lock = local_store.LocalSessionFiles.lock
    real_acquire = local_store.FileSessionLock.acquire
    real_stat = Path.stat

    lock_path = journal.parent / "session.lock"
    if case == "reopen_cwd":
        failed_once = False

        async def deny_once(path: Path, member_id: str) -> Any:
            nonlocal failed_once
            if member_id == sid and not failed_once:
                failed_once = True
                raise PermissionError(13, "Permission denied", str(path))
            return await real_load(path, member_id)

        monkeypatch.setattr(_target_session_store, "load_reopen_state", deny_once)
        monkeypatch.setattr(_target_recovery, "load_reopen_state", deny_once)
    elif case == "fork_journal":

        async def deny_load(path: Path, member_id: str) -> Any:
            if member_id == sid:
                raise PermissionError(13, "Permission denied", str(path))
            return await real_load(path, member_id)

        monkeypatch.setattr(_target_session_store, "load_reopen_state", deny_load)
        monkeypatch.setattr(_target_recovery, "load_reopen_state", deny_load)
    elif hookless:

        def deny_file_lock(self: Any) -> bool:
            if self.path == lock_path:
                raise PermissionError(13, "Permission denied", str(self.path))
            return real_acquire(self)

        monkeypatch.setattr(local_store.FileSessionLock, "acquire", deny_file_lock)
    elif case in {"resume_snapshot", "fork_snapshot"}:

        async def deny_snap(path: Path, member_id: str) -> Any:
            if member_id == sid:
                raise SessionControlPlaneError("session_unreadable", "unreadable")
            return await real_snap(path, member_id)

        async def deny_lock_snap(self: Any, session_id: str) -> Any:
            if session_id == sid:
                raise SessionControlPlaneError("session_unreadable", "unreadable")
            return await real_lock(self, session_id)

        monkeypatch.setattr(_target_session_store, "load_reopen_snapshot", deny_snap)
        monkeypatch.setattr(local_store.LocalSessionFiles, "lock", deny_lock_snap)
    elif case in {"resume_stat", "fork_stat"}:
        stat_failed = False

        def deny_stat(self: Path, *, follow_symlinks: bool = True) -> Any:
            nonlocal stat_failed
            if self == journal and not stat_failed:
                stat_failed = True
                raise PermissionError(13, "Permission denied", str(self))
            return real_stat(self, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", deny_stat)
    else:

        async def deny_lock(self: Any, session_id: str) -> Any:
            if session_id == sid:
                raise PermissionError(13, "Permission denied", str(journal.parent))
            return await real_lock(self, session_id)

        monkeypatch.setattr(local_store.LocalSessionFiles, "lock", deny_lock)

    method = "session/fork" if case.startswith("fork_") else "session/resume"

    c2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    try:
        id_key = "sourceSessionId" if method == "session/fork" else "sessionId"
        with pytest.raises(AppServerResponseError) as failure:
            await c2.request(
                method, {id_key: sid, "agentConfig": {"cwd": str(workspace)}}
            )
        assert failure.value.error.code == ProtocolErrorCode.CONFLICT.value
        assert str(journal) not in failure.value.error.message
        assert str(journal.parent) not in failure.value.error.message
    finally:
        await c2.close()
