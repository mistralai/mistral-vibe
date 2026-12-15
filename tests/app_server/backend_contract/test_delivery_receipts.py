"""Tests for opaque runtimeGeneration fencing, delivery receipts, and turn/steered replay."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    until_idle,
)
from vibe.app_server._delivery_receipts import (
    SessionDeliveryReceipts,
    direct_turn_steered_events,
)
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_commands import DirectCommands
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import (
    ClientProjection,
    TurnSteered,
    UnknownNotificationError,
)
from vibe.app_server.models import (
    PublicMessageEntry,
    PublicTurn,
    PublicTurnStatus,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AgentConfig,
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    EventBatch,
    EventsReadParams,
    Notification,
    ProtocolErrorCode,
    SessionForkParams,
    SessionForkResponse,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnStartedParams,
    TurnStartParams,
    TurnStartResponse,
    TurnSteeredParams,
    TurnSteerParams,
    TurnSteerResponse,
)
from vibe.app_server.transport import memory_transport_pair

_TARGET_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"
_WAIT_S = 10


def _assert_opaque_generation(value: str | None) -> str:
    assert isinstance(value, str) and value.strip()
    return value


async def _start_session(
    client: AppServerClient, workspace: Path, *, history_limit: int | None = None
) -> SessionStartResponse:
    params = (
        SessionStartParams(agent_config=AgentConfig(cwd=str(workspace)))
        if history_limit is None
        else SessionStartParams(
            agent_config=AgentConfig(cwd=str(workspace)), history_limit=history_limit
        )
    )
    return SessionStartResponse.model_validate(
        await client.request("session/start", params)
    )


async def _start_turn(
    client: AppServerClient,
    session_id: str,
    text: str,
    *,
    delivery_id: str | None = None,
    expected_runtime_generation: str | None = None,
) -> TurnStartResponse:
    return TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                delivery_id=delivery_id,
                expected_runtime_generation=expected_runtime_generation,
            ),
        )
    )


async def _steer_turn(
    client: AppServerClient,
    session_id: str,
    expected_turn_id: str,
    text: str,
    *,
    delivery_id: str | None = None,
    idempotency_key: str | None = None,
    client_user_message_id: str | None = None,
    expected_runtime_generation: str | None = None,
) -> TurnSteerResponse:
    return TurnSteerResponse.model_validate(
        await client.request(
            "turn/steer",
            TurnSteerParams(
                session_id=session_id,
                expected_turn_id=expected_turn_id,
                message=[TextContentBlock(text=text)],
                delivery_id=delivery_id,
                idempotency_key=idempotency_key,
                client_user_message_id=client_user_message_id,
                expected_runtime_generation=expected_runtime_generation,
            ),
        )
    )


@pytest.mark.one_path
def test_delivery_id_and_runtime_generation_wire_validation_and_backwards_compat() -> (
    None
):
    start_p = validate_wire(
        TurnStartParams,
        {
            "sessionId": "s1",
            "message": [{"type": "text", "text": "hi"}],
            "deliveryId": "del-1",
            "expectedRuntimeGeneration": "gen-abc",
        },
    )
    assert (start_p.delivery_id, start_p.idempotency_key) == ("del-1", "del-1")
    assert start_p.expected_runtime_generation == "gen-abc"

    steer_p = validate_wire(
        TurnSteerParams,
        {
            "sessionId": "s1",
            "expectedTurnId": "t1",
            "message": [{"type": "text", "text": "steer"}],
            "deliveryId": "del-2",
            "idempotencyKey": "del-2",
            "expectedRuntimeGeneration": "gen-xyz",
        },
    )
    assert (steer_p.delivery_id, steer_p.idempotency_key) == ("del-2", "del-2")
    assert steer_p.expected_runtime_generation == "gen-xyz"

    for model, base in (
        (
            TurnStartParams,
            {"sessionId": "s1", "message": [{"type": "text", "text": "hi"}]},
        ),
        (
            TurnSteerParams,
            {
                "sessionId": "s1",
                "expectedTurnId": "t1",
                "message": [{"type": "text", "text": "hi"}],
            },
        ),
    ):
        with pytest.raises(ValidationError, match="must match"):
            validate_wire(
                model, {**base, "deliveryId": "del-a", "idempotencyKey": "key-b"}
            )
        with pytest.raises(ValidationError, match="empty"):
            validate_wire(model, {**base, "deliveryId": "   "})
        for bad_gen in ("", "   ", 1):
            with pytest.raises(ValidationError):
                validate_wire(model, {**base, "expectedRuntimeGeneration": bad_gen})

    # Optional fields stay omitted on wire when unset (backwards compatibility).
    assert TurnSteerResponse(accepted=True, last_event_id=7).model_dump(
        by_alias=True
    ) == {"accepted": True, "lastEventId": 7}
    dumped_start = TurnStartResponse(
        turn=PublicTurn(
            id="t1", session_id="s1", status=PublicTurnStatus.IN_PROGRESS, started_at=1
        ),
        last_event_id=7,
    ).model_dump(by_alias=True)
    assert "deliveryId" not in dumped_start and "runtimeGeneration" not in dumped_start

    # Missing history must not fabricate a turn/steered confirmation.
    from vibe.app_server.models import (
        PublicSession,
        PublicSessionState,
        RunningSessionStatus,
    )

    turn0 = PublicTurn(
        id="t1",
        session_id="s1",
        status=PublicTurnStatus.IN_PROGRESS,
        input_entry_id="m0",
        started_at=1,
    )
    prev_state = PublicSessionState(
        event_id=1,
        session=PublicSession(
            id="s1",
            status=RunningSessionStatus(active_turn_id="t1"),
            created_at=1,
            updated_at=1,
        ),
        turns=[turn0],
        history=[],
    )
    next_state = prev_state.model_copy(
        update={"turns": [turn0.model_copy(update={"input_entry_id": "m-missing"})]}
    )
    assert direct_turn_steered_events(prev_state, next_state, [], {}) == []


@pytest.mark.asyncio
@pytest.mark.one_path
async def test_server_fails_closed_when_backend_has_no_runtime_generation() -> None:
    from vibe.app_server.server import AppServer

    class _MinimalBackend:
        session_id = "s-nogenerations"

    with pytest.raises(Exception) as exc_info:
        AppServer._check_expected_runtime_generation(
            _MinimalBackend(),  # type: ignore[arg-type]
            "s-nogenerations",
            "gen-1",
        )
    assert getattr(exc_info.value, "code", None) is (
        ProtocolErrorCode.STALE_RUNTIME_GENERATION
    )
    assert getattr(exc_info.value, "data", None) == {
        "sessionId": "s-nogenerations",
        "expectedRuntimeGeneration": "gen-1",
        "activeRuntimeGeneration": None,
    }


@pytest.mark.asyncio
@pytest.mark.both_paths
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_runtime_generation_fencing_across_reopen_fork_and_paused_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_api_path: bool,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("OK.")
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    client1 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        # Fresh connection with no attached root fails closed on fenced writes,
        # while unfenced requests keep the legacy CONFLICT error.
        with pytest.raises(AppServerResponseError) as no_root_fenced:
            await _start_turn(
                client1, "s-none", "hi", expected_runtime_generation="old-gen"
            )
        assert (
            no_root_fenced.value.error.code
            is ProtocolErrorCode.STALE_RUNTIME_GENERATION
        )
        assert no_root_fenced.value.error.data == {
            "sessionId": "s-none",
            "expectedRuntimeGeneration": "old-gen",
            "activeRuntimeGeneration": None,
        }
        with pytest.raises(AppServerResponseError) as no_root_legacy:
            await _start_turn(client1, "s-none", "hi")
        assert no_root_legacy.value.error.code is ProtocolErrorCode.CONFLICT

        started = await _start_session(client1, workspace)
        session_id = started.state.session.id
        gen1 = _assert_opaque_generation(started.runtime_generation)
        assert (await read_session(client1, session_id)).runtime_generation == gen1

        with pytest.raises(AppServerResponseError) as stale:
            await _start_turn(
                client1, session_id, "stale", expected_runtime_generation="stale-token"
            )
        assert stale.value.error.code is ProtocolErrorCode.STALE_RUNTIME_GENERATION
        assert stale.value.error.data == {
            "sessionId": session_id,
            "expectedRuntimeGeneration": "stale-token",
            "activeRuntimeGeneration": gen1,
        }
        assert len(backend_contract_mistral_api.calls) == 0

        turn1 = await _start_turn(
            client1,
            session_id,
            "hello",
            delivery_id="shared-key",
            expected_runtime_generation=gen1,
        )
        assert turn1.runtime_generation == gen1
        assert turn1.turn.input_entry_id is not None
        await until_idle(client1, session_id)

        # Paused fenced write must fail closed if the attachment closes before dispatch
        # (including inside SessionApiCommands.ensure_open on the Session API path).
        entered_gate, release_gate = asyncio.Event(), asyncio.Event()
        orig_ensure_open = SessionApiCommands.ensure_open
        orig_prepare = UnifiedHarnessBackendAdapter._prepared_turn_params
        if session_api_path:

            async def _paused_ensure_open(self: SessionApiCommands) -> None:
                entered_gate.set()
                await release_gate.wait()
                await orig_ensure_open(self)

            monkeypatch.setattr(SessionApiCommands, "ensure_open", _paused_ensure_open)
        else:

            async def _paused_prepare(
                self: UnifiedHarnessBackendAdapter, *args: Any, **kwargs: Any
            ) -> Any:
                entered_gate.set()
                await release_gate.wait()
                return await orig_prepare(self, *args, **kwargs)

            monkeypatch.setattr(
                UnifiedHarnessBackendAdapter, "_prepared_turn_params", _paused_prepare
            )
        paused_task = asyncio.create_task(
            _start_turn(client1, session_id, "paused", expected_runtime_generation=gen1)
        )
        await asyncio.wait_for(entered_gate.wait(), timeout=_WAIT_S)
        if session_api_path:
            monkeypatch.setattr(SessionApiCommands, "ensure_open", orig_ensure_open)
        else:
            monkeypatch.setattr(
                UnifiedHarnessBackendAdapter, "_prepared_turn_params", orig_prepare
            )
        other = await _start_session(client1, workspace)
        release_gate.set()
        with pytest.raises(AppServerResponseError) as paused_err:
            await paused_task
        assert paused_err.value.error.code is ProtocolErrorCode.STALE_RUNTIME_GENERATION
        assert len(backend_contract_mistral_api.calls) == 1

        # Cross-session receipt isolation: a delayed request naming the old
        # session must not return the new session's receipt for the same key.
        other_turn = await _start_turn(
            client1,
            other.state.session.id,
            "other turn",
            delivery_id="shared-key",
            expected_runtime_generation=other.runtime_generation,
        )
        await until_idle(client1, other.state.session.id)
        with pytest.raises(AppServerResponseError) as wrong_session:
            await _start_turn(
                client1,
                session_id,
                "stale session",
                delivery_id="shared-key",
                expected_runtime_generation=other.runtime_generation,
            )
        assert wrong_session.value.error.code is ProtocolErrorCode.NOT_FOUND
        assert other_turn.turn.session_id == other.state.session.id
    finally:
        await client1.close()

    # Reopening yields a fresh opaque token and fences gen1; attached fork gets its own.
    client2 = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        resumed = SessionResumeResponse.model_validate(
            await client2.request(
                "session/resume", SessionResumeParams(session_id=session_id)
            )
        )
        gen2 = _assert_opaque_generation(resumed.runtime_generation)
        assert gen2 != gen1

        with pytest.raises(AppServerResponseError) as stale_resume:
            await _start_turn(
                client2, session_id, "old gen1", expected_runtime_generation=gen1
            )
        assert (
            stale_resume.value.error.code is ProtocolErrorCode.STALE_RUNTIME_GENERATION
        )
        assert stale_resume.value.error.data == {
            "sessionId": session_id,
            "expectedRuntimeGeneration": gen1,
            "activeRuntimeGeneration": gen2,
        }
        assert len(backend_contract_mistral_api.calls) == 2

        detached_fork = SessionForkResponse.model_validate(
            await client2.request(
                "session/fork",
                SessionForkParams(source_session_id=session_id, attach=False),
            )
        )
        assert detached_fork.runtime_generation is None
        attached_fork = SessionForkResponse.model_validate(
            await client2.request(
                "session/fork",
                SessionForkParams(source_session_id=session_id, attach=True),
            )
        )
        assert _assert_opaque_generation(attached_fork.runtime_generation) not in {
            gen1,
            gen2,
        }
    finally:
        await client2.close()


@pytest.mark.asyncio
@pytest.mark.both_paths
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_admission_receipts_idempotency_and_steer_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_api_path: bool,
) -> None:
    first_call_started, release_first_call = asyncio.Event(), asyncio.Event()
    replies = iter([
        backend_contract_gated_mistral_response(
            "Reply 1", started=first_call_started, release=release_first_call
        )
    ])
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: (
            next(replies, None) or backend_contract_mistral_response("Reply 2")
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        started = await _start_session(client, workspace)
        session_id = started.state.session.id
        gen = _assert_opaque_generation(started.runtime_generation)

        turn_start = await _start_turn(
            client,
            session_id,
            "first",
            delivery_id="del-start-1",
            expected_runtime_generation=gen,
        )
        assert (turn_start.delivery_id, turn_start.runtime_generation) == (
            "del-start-1",
            gen,
        )
        assert turn_start.turn.input_entry_id is not None

        retry_start = await _start_turn(
            client,
            session_id,
            "first",
            delivery_id="del-start-1",
            expected_runtime_generation=gen,
        )
        assert (retry_start.turn.id, retry_start.turn.input_entry_id) == (
            turn_start.turn.id,
            turn_start.turn.input_entry_id,
        )

        with pytest.raises(AppServerResponseError) as cross_method:
            await _steer_turn(
                client,
                session_id,
                turn_start.turn.id,
                "wrong reuse",
                delivery_id="del-start-1",
                expected_runtime_generation=gen,
            )
        assert cross_method.value.error.code is ProtocolErrorCode.CONFLICT

        await asyncio.wait_for(first_call_started.wait(), timeout=_WAIT_S)

        with pytest.raises(AppServerResponseError) as stale_steer:
            await _steer_turn(
                client,
                session_id,
                turn_start.turn.id,
                "stale",
                delivery_id="del-stale",
                expected_runtime_generation="wrong-gen",
            )
        assert (
            stale_steer.value.error.code is ProtocolErrorCode.STALE_RUNTIME_GENERATION
        )

        # Definite steer rejection (wrong expectedTurnId) releases the key for reuse.
        with pytest.raises(AppServerResponseError):
            await _steer_turn(
                client,
                session_id,
                "turn-does-not-exist",
                "rejected",
                delivery_id="del-reusable",
                expected_runtime_generation=gen,
            )

        # Reusing a history entry ID already claimed by turn/start is rejected.
        with pytest.raises(AppServerResponseError) as dup_start_mid:
            await _steer_turn(
                client,
                session_id,
                turn_start.turn.id,
                "reuse start mid",
                delivery_id="del-dup-start-mid",
                client_user_message_id=turn_start.turn.input_entry_id,
                expected_runtime_generation=gen,
            )
        assert dup_start_mid.value.error.code is ProtocolErrorCode.CONFLICT

        # Ambiguous steer retry keeps canonical messageEntryId and works across
        # idempotencyKey -> deliveryId alias switches on both local paths.
        target_cls: type[SessionApiCommands] | type[DirectCommands] = (
            SessionApiCommands if session_api_path else DirectCommands
        )
        orig_steer = target_cls.steer_turn
        drop_once = True

        async def _drop_reply_once(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal drop_once
            res = await orig_steer(self, *args, **kwargs)
            if drop_once:
                drop_once = False
                raise RuntimeError("dropped reply after acceptance")
            return res

        monkeypatch.setattr(target_cls, "steer_turn", _drop_reply_once)
        with pytest.raises(AppServerResponseError):
            await _steer_turn(
                client,
                session_id,
                turn_start.turn.id,
                "ambig steer",
                idempotency_key="del-reusable",
                client_user_message_id="canonical-steer-mid",
                expected_runtime_generation=gen,
            )
        monkeypatch.setattr(target_cls, "steer_turn", orig_steer)

        steer = await _steer_turn(
            client,
            session_id,
            turn_start.turn.id,
            "ambig steer",
            delivery_id="del-reusable",
            client_user_message_id="different-retry-mid",
            expected_runtime_generation=gen,
        )
        assert (
            steer.accepted,
            steer.turn_id,
            steer.message_entry_id,
            steer.delivery_id,
            steer.runtime_generation,
        ) == (True, turn_start.turn.id, "canonical-steer-mid", "del-reusable", gen)

        # A second delivery claiming the same clientUserMessageId is rejected.
        with pytest.raises(AppServerResponseError) as dup_steer_mid:
            await _steer_turn(
                client,
                session_id,
                turn_start.turn.id,
                "duplicate entry id",
                delivery_id="del-dup-steer-mid",
                client_user_message_id="canonical-steer-mid",
                expected_runtime_generation=gen,
            )
        assert dup_steer_mid.value.error.code is ProtocolErrorCode.CONFLICT

        # Ambiguous steer whose turn finishes before retry recovers its receipt
        # from history and never frees the key for a conflicting turn/start.
        drop_after_finish = True

        async def _drop_for_finish(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal drop_after_finish
            res = await orig_steer(self, *args, **kwargs)
            if drop_after_finish:
                drop_after_finish = False
                raise RuntimeError("dropped reply before turn finish")
            return res

        monkeypatch.setattr(target_cls, "steer_turn", _drop_for_finish)
        with pytest.raises(AppServerResponseError):
            await _steer_turn(
                client,
                session_id,
                turn_start.turn.id,
                "finish-before-retry",
                delivery_id="del-post-finish",
                client_user_message_id="post-finish-mid",
                expected_runtime_generation=gen,
            )
        monkeypatch.setattr(target_cls, "steer_turn", orig_steer)

        steer_retry = await _steer_turn(
            client,
            session_id,
            turn_start.turn.id,
            "ambig steer",
            delivery_id="del-reusable",
            expected_runtime_generation=gen,
        )
        assert (steer_retry.turn_id, steer_retry.message_entry_id) == (
            steer.turn_id,
            steer.message_entry_id,
        )

        release_first_call.set()
        await until_idle(client, session_id)

        recovered = await _steer_turn(
            client,
            session_id,
            turn_start.turn.id,
            "finish-before-retry",
            delivery_id="del-post-finish",
            expected_runtime_generation=gen,
        )
        assert (recovered.accepted, recovered.turn_id, recovered.message_entry_id) == (
            True,
            turn_start.turn.id,
            "post-finish-mid",
        )
        with pytest.raises(AppServerResponseError) as reuse_after_recover:
            await _start_turn(
                client,
                session_id,
                "should conflict",
                delivery_id="del-post-finish",
                expected_runtime_generation=gen,
            )
        assert reuse_after_recover.value.error.code is ProtocolErrorCode.CONFLICT

        entry_ids = [
            entry.id
            for entry in ((await read_session(client, session_id)).state.history or [])
        ]
        assert turn_start.turn.input_entry_id in entry_ids
        assert steer.message_entry_id in entry_ids
        assert "post-finish-mid" in entry_ids
        assert "different-retry-mid" not in entry_ids
    finally:
        release_first_call.set()
        await client.close()


@pytest.mark.asyncio
@pytest.mark.one_path
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_admission_receipts_and_fencing_on_target_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    monkeypatch.setenv(_TARGET_OPT_IN, "1")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Target reply.")
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        started = await _start_session(client, workspace)
        session_id = started.state.session.id
        gen = _assert_opaque_generation(started.runtime_generation)

        turn = await _start_turn(
            client,
            session_id,
            "hello target",
            delivery_id="del-target-1",
            expected_runtime_generation=gen,
        )
        assert (turn.delivery_id, turn.runtime_generation) == ("del-target-1", gen)
        assert turn.turn.input_entry_id is not None
        await until_idle(client, session_id)

        history = (await read_session(client, session_id)).state.history or []
        assert any(
            isinstance(e, PublicMessageEntry) and e.id == turn.turn.input_entry_id
            for e in history
        )
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.both_paths
@pytest.mark.parametrize("turn_steered_cap", [False, True])
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_turn_steered_notification_and_events_read_replay_under_small_history_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_api_path: bool,
    turn_steered_cap: bool,
) -> None:
    monkeypatch.delenv(_TARGET_OPT_IN, raising=False)
    started, release = asyncio.Event(), asyncio.Event()
    replies = iter([
        backend_contract_gated_mistral_response(
            "Working on it.", started=started, release=release
        )
    ])
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: (
            next(replies, None) or backend_contract_mistral_response("Steer received.")
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(turn_steered=turn_steered_cap),
        process_services=process_services,
    )
    events = client.incoming()
    try:
        session_resp = await _start_session(client, workspace, history_limit=1)
        session_id = session_resp.state.session.id
        gen = _assert_opaque_generation(session_resp.runtime_generation)
        projection = ClientProjection(session_resp.state)

        turn = await _start_turn(
            client,
            session_id,
            "initial",
            delivery_id="del-direct-start",
            expected_runtime_generation=gen,
        )
        await asyncio.wait_for(started.wait(), timeout=_WAIT_S)

        turn_started_params: TurnStartedParams | None = None
        async with asyncio.timeout(_WAIT_S):
            while turn_started_params is None:
                message = await anext(events)
                if not isinstance(message, Notification):
                    continue
                try:
                    projection.consume(message)
                except UnknownNotificationError:
                    continue
                if message.method == "turn/started":
                    turn_started_params = TurnStartedParams.model_validate(
                        message.params
                    )
        assert turn_started_params.turn.input_entry_id == turn.turn.input_entry_id
        replay_cursor = projection.last_event_id

        steer1 = await _steer_turn(
            client,
            session_id,
            turn.turn.id,
            "steer one",
            delivery_id="del-direct-steer-1",
            expected_runtime_generation=gen,
        )
        steer2 = await _steer_turn(
            client,
            session_id,
            turn.turn.id,
            "steer two",
            delivery_id="del-direct-steer-2",
            expected_runtime_generation=gen,
        )
        release.set()

        steered_notifications: list[TurnSteeredParams] = []
        steered_events: list[TurnSteered] = []
        async with asyncio.timeout(_WAIT_S):
            while True:
                message = await anext(events)
                if not isinstance(message, Notification):
                    continue
                try:
                    emitted = projection.consume(message)
                except UnknownNotificationError:
                    continue
                if isinstance(emitted, TurnSteered):
                    steered_events.append(emitted)
                if message.method == "turn/steered":
                    steered_notifications.append(
                        TurnSteeredParams.model_validate(message.params)
                    )
                if message.method == "turn/completed":
                    break

        replay = EventBatch.model_validate(
            await client.request(
                "events/read", EventsReadParams(after_event_id=replay_cursor)
            )
        )
        replayed = [
            validate_wire(TurnSteeredParams, item.params)
            for item in replay.events
            if item.method == "turn/steered"
        ]

        if session_api_path or not turn_steered_cap:
            assert steered_notifications == []
            assert steered_events == []
            assert replayed == []
            return

        expected = [
            (turn.turn.id, steer1.message_entry_id, "del-direct-steer-1"),
            (turn.turn.id, steer2.message_entry_id, "del-direct-steer-2"),
        ]
        assert [
            (n.turn_id, n.message_entry_id, n.delivery_id)
            for n in steered_notifications
        ] == expected
        assert [
            (e.turn_id, e.message_entry_id, e.delivery_id) for e in steered_events
        ] == expected
        assert [(p.turn_id, p.message_entry_id, p.delivery_id) for p in replayed] == (
            expected
        )
        plain_read = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        assert plain_read.runtime_generation == gen
    finally:
        release.set()
        await client.close()


@pytest.mark.asyncio
@pytest.mark.one_path
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_runtime_generation_fences_during_closing_and_recovers_on_cancel_or_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("OK.")
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    await client.start()
    try:
        await client.initialize(
            ClientInfo(name="closing-test", version="0"), ClientCapabilities()
        )
        await client.notify("initialized")
        started = await _start_session(client, workspace)
        session_id = started.state.session.id
        gen = _assert_opaque_generation(started.runtime_generation)

        adapter = harness._server._root
        assert isinstance(adapter, UnifiedHarnessBackendAdapter)
        assert adapter.runtime_generation == gen
        original_move = adapter._await_project_move

        # (a) While shutdown() is paused inside _await_project_move() before
        # _closed is set, runtime_generation is None and fenced writes fail closed.
        move_entered = asyncio.Event()
        move_release = asyncio.Event()

        async def paused_move() -> None:
            move_entered.set()
            await move_release.wait()

        monkeypatch.setattr(adapter, "_await_project_move", paused_move)
        shutdown_task = asyncio.create_task(adapter.shutdown())
        await asyncio.wait_for(move_entered.wait(), timeout=_WAIT_S)

        assert adapter._closed is False
        assert adapter.runtime_generation is None
        closing_read = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        assert closing_read.runtime_generation is None

        with pytest.raises(AppServerResponseError) as closing_err:
            await _start_turn(
                client, session_id, "during close", expected_runtime_generation=gen
            )
        assert (
            closing_err.value.error.code is ProtocolErrorCode.STALE_RUNTIME_GENERATION
        )
        assert closing_err.value.error.data == {
            "sessionId": session_id,
            "expectedRuntimeGeneration": gen,
            "activeRuntimeGeneration": None,
        }

        # (b1) Cancelling shutdown() before _closed=True resets _closing so the
        # still-live adapter resumes serving with its original runtimeGeneration.
        shutdown_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await shutdown_task
        monkeypatch.setattr(adapter, "_await_project_move", original_move)
        assert adapter._closed is False
        assert adapter.runtime_generation == gen
        recovered_read = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        assert recovered_read.runtime_generation == gen

        turn_after_cancel = await _start_turn(
            client, session_id, "after cancel", expected_runtime_generation=gen
        )
        assert turn_after_cancel.runtime_generation == gen
        await until_idle(client, session_id)

        # (b2) An exception raised by _await_project_move() before _closed=True
        # also resets _closing and leaves the original runtimeGeneration intact.
        async def failing_move() -> None:
            raise RuntimeError("project move failed")

        monkeypatch.setattr(adapter, "_await_project_move", failing_move)
        with pytest.raises(RuntimeError, match="project move failed"):
            await adapter.shutdown()
        monkeypatch.setattr(adapter, "_await_project_move", original_move)
        assert adapter._closed is False
        assert adapter.runtime_generation == gen

        turn_after_error = await _start_turn(
            client, session_id, "after error", expected_runtime_generation=gen
        )
        assert turn_after_error.runtime_generation == gen
        await until_idle(client, session_id)
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.one_path
async def test_session_delivery_receipts_bounds_memory_with_consistent_lru_eviction() -> (
    None
):
    receipts = SessionDeliveryReceipts(max_entries=3)

    def _start_resp(idx: int) -> TurnStartResponse:
        return TurnStartResponse(
            turn=PublicTurn(
                id=f"t-{idx}",
                session_id="s1",
                status=PublicTurnStatus.IN_PROGRESS,
                input_entry_id=f"m-{idx}",
                started_at=idx,
            ),
            last_event_id=idx,
            delivery_id=f"d-{idx}",
            runtime_generation="gen-1",
        )

    def _start_params(idx: int) -> TurnStartParams:
        return TurnStartParams(
            session_id="s1",
            message=[TextContentBlock(text=f"msg {idx}")],
            delivery_id=f"d-{idx}",
        )

    # Record 3 keyed receipts, touch d-1 (LRU refresh), then add d-4 -> evicts d-2.
    for i in (1, 2, 3):
        receipts.claim_entry(f"m-{i}", key=f"d-{i}")
        receipts.record_start(f"d-{i}", _start_resp(i))
    assert receipts.lookup_start(_start_params(1), last_event_id=99) is not None

    receipts.claim_entry("m-4", key="d-4")
    receipts.record_start("d-4", _start_resp(4))

    assert len(receipts._receipts) == 3
    assert len(receipts._claimed_entries) == 3
    assert len(receipts._entry_delivery_ids) == 3
    assert receipts.lookup_start(_start_params(2), last_event_id=100) is None
    assert "m-2" not in receipts._claimed_entries
    assert "m-2" not in receipts.entry_delivery_ids
    # Active/recent keys stay deduplicated and entry claims still conflict.
    assert receipts.lookup_start(_start_params(1), last_event_id=100) is not None
    with pytest.raises(SessionBackendError) as conflict_err:
        receipts.claim_entry("m-1", key="d-other")
    assert conflict_err.value.code is ProtocolErrorCode.CONFLICT

    # Keyless deliveries (object() sentinels) stay bounded and evict stale
    # keyed receipts consistently when their claims leave the window.
    for i in range(5):
        assert receipts.claim_entry(f"keyless-{i}", key=None) is True
    assert len(receipts._claimed_entries) == 3
    assert len(receipts._receipts) == 0
    assert len(receipts.entry_delivery_ids) == 0

    # An in-flight key is protected from eviction while serialized.
    async with receipts.serialize_key("d-inflight", "turn/start"):
        receipts.claim_entry("m-inflight", key="d-inflight")
        for i in range(4):
            receipts.claim_entry(f"burst-{i}", key=None)
        assert receipts._claimed_entries.get("m-inflight") == "d-inflight"
        assert len(receipts._claimed_entries) == 3

    # Ambiguous steers are also bounded consistently across all maps.
    for i in range(5):
        steer_params = TurnSteerParams(
            session_id="s1",
            expected_turn_id="t-active",
            message=[TextContentBlock(text=f"steer {i}")],
            delivery_id=f"steer-{i}",
        )
        receipts.begin_steer("s1", steer_params)
    assert len(receipts._ambiguous_steers) == 3
    assert len(receipts._claimed_entries) == 3
    assert len(receipts.entry_delivery_ids) == 3
