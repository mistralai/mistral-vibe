"""End-to-end unanswered approval prompt timeout on both Session API and direct paths."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from pathlib import Path
import time
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import CallbackRequested
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    FailedEffectState,
    PublicEffectEntry,
)
from vibe.app_server.protocol import (
    ClientCapabilities,
    ProtocolErrorCode,
    SessionOptions,
)
from vibe.app_server.session import AppServerResponseError

pytestmark = pytest.mark.both_paths


def _set_config(config_dir: Path, **updates: Any) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(updates)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _bash_call(
    response: Callable[..., httpx.Response], command: str, *, call_id: str = "b1"
) -> httpx.Response:
    return response(
        "",
        tool_calls=[
            {
                "id": call_id,
                "index": 0,
                "function": {
                    "name": "bash",
                    "arguments": json.dumps({"command": command, "timeout_seconds": 5}),
                },
            }
        ],
    )


@pytest.mark.asyncio
async def test_unanswered_approval_times_out_and_model_continues(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    _set_config(config_dir, approval_timeout_seconds=1)
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "touch marker.txt"),
            backend_contract_mistral_response("recovered without bash"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="ask"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        callbacks: list[CallbackRequested] = []
        async for event in session.act("run touch marker.txt"):
            if isinstance(event, CallbackRequested):
                callbacks.append(event)

        effects = [
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        ]
        assert len(callbacks) == 1
        assert len(effects) == 1
        assert isinstance(effects[0].state, FailedEffectState)
        assert effects[0].state.error.code == "tool_denied"
        assert "timed out" in effects[0].state.error.message.lower()
        assert not (tmp_path / "marker.txt").exists()
        # The ACP agent withdraws the editor's permission request on this.
        await asyncio.wait_for(
            session.wait_for_callback_close(callbacks[0].callback.callback_id),
            timeout=5,
        )

        # Late human reply after timeout is cleanly rejected as callback_closed.
        with pytest.raises(AppServerResponseError) as exc_info:
            await session.respond_to_callback(
                callbacks[0].callback.callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                ),
            )
        assert exc_info.value.error.code in {
            ProtocolErrorCode.CALLBACK_CLOSED,
            ProtocolErrorCode.CONFLICT,
        }
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_three_consecutive_timeouts_fast_fail_and_user_message_resets(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    notified_ids: list[str] = []
    orig_notify = UnifiedHarnessBackendAdapter._notify_callback_opened

    def _track_notify(self: UnifiedHarnessBackendAdapter, callback: Any) -> None:
        notified_ids.append(callback.callback_id)
        orig_notify(self, callback)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_notify_callback_opened", _track_notify
    )
    _set_config(config_dir, approval_timeout_seconds=1)
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "touch a.txt", call_id="c1"),
            _bash_call(backend_contract_mistral_response, "touch b.txt", call_id="c2"),
            _bash_call(backend_contract_mistral_response, "touch c.txt", call_id="c3"),
            _bash_call(backend_contract_mistral_response, "touch d.txt", call_id="c4"),
            backend_contract_mistral_response("done turn 1"),
            _bash_call(backend_contract_mistral_response, "touch e.txt", call_id="c5"),
            backend_contract_mistral_response("done turn 2"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="ask"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        callbacks: list[CallbackRequested] = []
        async for event in session.act("try four commands"):
            if isinstance(event, CallbackRequested):
                callbacks.append(event)

        # Fourth call fast-failed silently without flashing a callback prompt
        # or firing notification hooks; the first three still fired once each.
        assert len(callbacks) == 3
        assert len(notified_ids) == 3
        effects = [
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        ]
        assert len(effects) == 4
        assert all(isinstance(e.state, FailedEffectState) for e in effects)
        fourth_msg = effects[3].state.error.message.lower()  # type: ignore[union-attr]
        assert "without waiting" in fourth_msg

        # A new user message resets the consecutive timeout counter, so the
        # next prompt waits instead of fast-failing and accepts a human approval.
        started = time.monotonic()
        answered = False
        async for event in session.act("now try e.txt"):
            if isinstance(event, CallbackRequested):
                await asyncio.sleep(0.15)
                await session.respond_to_callback(
                    event.callback.callback_id,
                    ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                    ),
                )
                answered = True
        assert answered is True
        assert (tmp_path / "e.txt").exists()
        assert time.monotonic() - started < 5.0
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_timeout_zero_disables_timeout_and_allows_human_answer(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    _set_config(config_dir, approval_timeout_seconds=0)
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "touch ok.txt"),
            backend_contract_mistral_response("done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="ask"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        answered = False
        async for event in session.act("run touch ok.txt"):
            if isinstance(event, CallbackRequested):
                await asyncio.sleep(0.1)
                await session.respond_to_callback(
                    event.callback.callback_id,
                    ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                    ),
                )
                answered = True
        assert answered is True
        assert (tmp_path / "ok.txt").exists()
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_smart_approve_timeout_resets_streak_keeps_denied_and_emits_telemetry(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.telemetry.send import TelemetryClient

    recorded: list[tuple[str, dict[str, Any]]] = []
    orig_send = TelemetryClient.send_telemetry_event

    def _capture(
        self: TelemetryClient, event_name: str, properties: dict[str, Any]
    ) -> None:
        recorded.append((event_name, dict(properties)))
        orig_send(self, event_name, properties)

    monkeypatch.setattr(TelemetryClient, "send_telemetry_event", _capture)
    _set_config(
        config_dir,
        smart_approve_available=True,
        smart_approve_in_app_server=True,
        approval_timeout_seconds=1,
    )
    risky = '{"safe": false, "risk_level": "high", "user_authorization": "unknown", "reason": "Writes outside workspace"}'
    backend_contract_mistral_api.mock(
        side_effect=[
            # Call 1 (risky) -> deny-and-continue (streak=1)
            _bash_call(
                backend_contract_mistral_response, "touch one.txt", call_id="s1"
            ),
            backend_contract_mistral_response(risky),
            # Repeat of Call 1 -> escalates to prompt -> times out (streak reset to 0)
            _bash_call(
                backend_contract_mistral_response, "touch one.txt", call_id="s2"
            ),
            backend_contract_mistral_response(risky),
            # Call 3 (different risky command) -> deny-and-continue again (proves streak=0!)
            _bash_call(
                backend_contract_mistral_response, "touch two.txt", call_id="s3"
            ),
            backend_contract_mistral_response(risky),
            backend_contract_mistral_response("finished safely"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="smart-approve"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        callbacks: list[CallbackRequested] = []
        async for event in session.act("do risky stuff"):
            if isinstance(event, CallbackRequested):
                callbacks.append(event)

        # Only the repeated call escalated (s2); s3 got deny-and-continue without prompting.
        assert len(callbacks) == 1
        effects = [
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        ]
        assert len(effects) == 3
        assert isinstance(effects[1].state, FailedEffectState)
        assert "timed out" in effects[1].state.error.message.lower()
        assert isinstance(effects[2].state, FailedEffectState)
        assert "smart approve blocked" in effects[2].state.error.message.lower()

        approval_events = [
            props for name, props in recorded if name == "vibe.tool_approval.resolved"
        ]
        assert any(e.get("decision") == "timed_out" for e in approval_events)
        classify_events = [
            props for name, props in recorded if name == "vibe.tool_classification"
        ]
        assert any(e.get("outcome") == "escalated_timed_out" for e in classify_events)
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_unsubscribed_session_times_out_approval_via_session_follower(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    from typing import cast

    from tests.stubs.app_server import FakeSessionBackendServices
    from vibe.app_server.local import HarnessProcess
    from vibe.app_server.models import TextContentBlock
    from vibe.app_server.protocol import (
        SessionReadParams,
        SessionStartParams,
        TurnStartParams,
    )

    _set_config(config_dir, approval_timeout_seconds=1)
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "touch unsub.txt"),
            backend_contract_mistral_response("done unattended"),
        ]
    )
    process = HarnessProcess(services=process_services)
    host = cast(
        Any,
        process.create_session_backend_host(cast(Any, FakeSessionBackendServices())),
    )
    try:
        started = await host.start(
            SessionStartParams(
                agent_config=SessionOptions(
                    cwd=str(tmp_path), enabled_tools=["bash"], agent="ask"
                )
            )
        )
        backend = started.backend
        assert not backend._events_subscribed
        result = await backend.start_turn(
            TurnStartParams(
                session_id=backend.session_id,
                message=[TextContentBlock(text="run unattended")],
            )
        )
        if result.after_response is not None:
            result.after_response()
        deadline = time.monotonic() + 5.0
        state = None
        while time.monotonic() < deadline:
            read = await backend.read(SessionReadParams(session_id=backend.session_id))
            if read.state.session.status.type == "idle" and any(
                isinstance(entry, PublicEffectEntry) for entry in read.state.history
            ):
                state = read.state
                break
            await asyncio.sleep(0.05)
        assert state is not None
        effects = [
            entry for entry in state.history if isinstance(entry, PublicEffectEntry)
        ]
        assert len(effects) == 1
        assert isinstance(effects[0].state, FailedEffectState)
        assert "timed out" in effects[0].state.error.message.lower()
        assert not (tmp_path / "unsub.txt").exists()
    finally:
        await host.shutdown()
        await process.close()
