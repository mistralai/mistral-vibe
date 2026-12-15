from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
import contextlib
import json
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    add_alternate_model,
    add_models,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import saved_selection
from vibe.app_server.events import ServerWarning, TurnCompleted
from vibe.app_server.models import FileImageSource, ImageAttachment
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ConfigWriteOpWire,
    ModelConfigWriteParams,
    ProtocolErrorCode,
    RuntimeMutationStatus,
    RuntimeUpdatedParams,
    SessionOptions,
    SessionReadParams,
)
from vibe.app_server.session import AppServerSession
from vibe.core.config import VibeConfigSchema


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_session_configuration_updates_and_reloads_through_the_backend(
    backend_contract_session: AppServerSession,
) -> None:
    await backend_contract_session.resources.sessions.update_settings(
        max_turns=4, max_tokens=1024
    )
    await backend_contract_session.resources.config.update({"theme": "nord"})
    active_policy = await backend_contract_session.resources.agents.switch_policy(
        "auto-approve"
    )
    stripped_history_images = await backend_contract_session.resources.config.reload(
        reload_runtime=False
    )

    assert backend_contract_session.resources.config.current.theme == "nord"
    assert active_policy.name == "auto-approve"
    assert stripped_history_images == 0


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_model_pick_goes_through_the_typed_write(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session on its configured model.
    *Do*: Pick the thinking level, the way `/thinking` does, from those offered.
    *Assert*: It lands. The CLI used to post a JSON pointer it escaped itself at
    `config/write`, which a running turn refuses outright; the typed operation
    is the one the app-server can park until the turn ends.
    """
    config = backend_contract_session.resources.config
    assert config.current.active_model.thinking == "off"
    assert "high" in config.current.active_model.thinking_levels

    await config.write_model(reasoning_effort="high")

    assert config.current.active_model.thinking == "high"


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_config_updates_refresh_the_public_runtime_tool_catalog(
    backend_contract_session: AppServerSession,
) -> None:
    assert backend_contract_session.resources.runtime.has_tool("grep")

    await backend_contract_session.resources.config.update(
        {"disabled_tools": ["grep"]}, reload_runtime=True
    )

    assert not backend_contract_session.resources.runtime.has_tool("grep")


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_active_model_update_preserves_usage_and_updates_prices(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: Configure prices and accumulate usage with the default model.
    *Do*: Switch to the differently priced built-in Mistral Large 4.
    *Assert*: Usage totals remain while prices change to the new model's rates.
    """
    # Prepare
    await backend_contract_session.resources.config.update(
        {
            "models": [
                {
                    "name": "mistral-vibe-cli-latest",
                    "provider": "mistral",
                    "alias": "devstral-latest",
                    "input_price": 1.0,
                    "output_price": 2.0,
                }
            ]
        },
        reload_runtime=True,
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("priced")
    )
    _ = [event async for event in backend_contract_session.act("count this turn")]
    before = backend_contract_session.resources.runtime.stats
    assert before.input_price_per_million == 1.0
    assert before.output_price_per_million == 2.0

    # Do
    await backend_contract_session.resources.config.update(
        {"active_model": "mistral-large-4-0"}, reload_runtime=True
    )

    # Assert
    after = backend_contract_session.resources.runtime.stats
    assert after.session_prompt_tokens == before.session_prompt_tokens
    assert after.session_completion_tokens == before.session_completion_tokens
    assert after.input_price_per_million == 0.7
    assert after.output_price_per_million == 2.1


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_config_subscribers_observe_updates_until_unsubscribed(
    backend_contract_session: AppServerSession,
) -> None:
    themes: list[str] = []
    unsubscribe = backend_contract_session.resources.config.subscribe(
        lambda config: themes.append(config.theme)
    )

    await backend_contract_session.resources.config.update({"theme": "monokai"})
    unsubscribe()
    await backend_contract_session.resources.config.update({"theme": "gruvbox"})

    assert themes == ["monokai"]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_active_model_is_pinned_on_first_turn_and_restored_on_resume(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = ""
    config["models"].append({
        "name": "alternate-model",
        "provider": "mistral",
        "alias": "alternate",
    })
    session_root = tmp_path / "sessions"
    config["session_logging"] = {"enabled": True, "save_dir": str(session_root)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        assert session.resources.config.current.active_model_pinned is False
        default_model = session.resources.config.current.active_model.alias
        await session.resources.config.update(
            {"active_model": "alternate"}, reload_runtime=True
        )
        assert session.resources.config.current.active_model.alias == "alternate"
        assert _session_model_is_persisted(session_root, session.session_id) is False
        await session.resources.config.update({"active_model": ""}, reload_runtime=True)
        _ = [event async for event in session.act("pin this model")]
        session_id = session.session_id
        assert session.resources.config.current.active_model_pinned is True

        await session.resources.config.update(
            {"active_model": "alternate"}, reload_runtime=True
        )
        assert session.resources.config.current.active_model.alias == "alternate"
        assert _stored_active_model(session_root, session_id) == (default_model)
        _ = [event async for event in session.act("persist the alternate model")]
        assert _stored_active_model(session_root, session_id) == ("alternate")

        await session.resources.config.update({"active_model": ""}, reload_runtime=True)
        assert session.resources.config.current.active_model.alias == default_model
        assert _stored_active_model(session_root, session_id) == "alternate"
        _ = [event async for event in session.act("persist the default model")]
        assert _stored_active_model(session_root, session_id) == default_model
    finally:
        await session.close()

    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    assert config["active_model"] == ""
    config["active_model"] = "alternate"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        assert resumed.resources.config.current.active_model.alias == default_model
        assert resumed.resources.config.current.active_model_pinned is True
        await resumed.clear_history()
        assert resumed.session_id != session_id
        assert resumed.resources.config.current.active_model.alias == "alternate"
    finally:
        await resumed.close()


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_layer", "updates_session_pin"), [("user-toml", False), ("overrides", True)]
)
async def test_explicit_active_model_target_controls_session_pin_update(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    target_layer: str,
    updates_session_pin: bool,
    process_services: ProcessServices,
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = ""
    config["models"].append({
        "name": "alternate-model",
        "provider": "mistral",
        "alias": "alternate",
    })
    session_root = tmp_path / "sessions"
    config["session_logging"] = {"enabled": True, "save_dir": str(session_root)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        _ = [event async for event in session.act("pin this model")]
        pinned_model = session.resources.config.current.active_model.alias
        assert _stored_active_model(session_root, session.session_id) == pinned_model

        await session.resources.config.update(
            {"active_model": "alternate"},
            target_layer=target_layer,
            reload_runtime=True,
        )

        active_model = "alternate" if updates_session_pin else pinned_model
        assert session.resources.config.current.active_model.alias == active_model
        assert _stored_active_model(session_root, session.session_id) == pinned_model

        _ = [event async for event in session.act("persist the selected model")]
        assert _stored_active_model(session_root, session.session_id) == active_model
    finally:
        await session.close()

    persisted_config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    assert persisted_config["active_model"] == (
        "" if updates_session_pin else "alternate"
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_queued_turn_pins_the_model_a_resume_restores(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session whose user moves the default to another model.
    *Do*: Send the prompt through the queue, as the CLI does, then move the
    default back and resume the session.
    *Assert*: The queued turn pinned its model, agent and approval policy, and
    the resumed
    session runs that model rather than the current default.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"].append({
        "name": "alternate-model",
        "provider": "mistral",
        "alias": "alternate",
    })
    session_root = tmp_path / "sessions"
    config["session_logging"] = {"enabled": True, "save_dir": str(session_root)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        default_model = session.resources.config.current.active_model.alias
        assert default_model != "alternate"
        await session.resources.config.update(
            {"active_model": "alternate"}, target_layer="user-toml", reload_runtime=True
        )
        assert session.resources.config.current.active_model.alias == "alternate"
        selection = (
            session.resources.agents.active.name,
            session.resources.agents.active_policy.name,
        )
        policies = [policy.name for policy in session.resources.agents.policies]
        await session.enqueue("pin this model")
        await asyncio.wait_for(_next_turn_completed(session), timeout=5)
        session_id = session.session_id
    finally:
        await session.close()

    assert _stored_active_model(session_root, session_id) == "alternate"
    assert _stored_selection(session_root, session_id, policies) == selection
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = default_model
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        assert resumed.resources.config.current.active_model.alias == "alternate"
        assert resumed.resources.config.current.active_model_pinned is True
    finally:
        await resumed.close()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_model_picked_mid_turn_is_pinned_by_the_turn_queued_behind_it(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session running a turn.
    *Do*: Queue a prompt and pick another model for this session while the
    turn runs, then let both turns finish.
    *Assert*: The queued turn records the pick, which only the session's own
    layer holds, and a resume runs it.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"].append({
        "name": "alternate-model",
        "provider": "mistral",
        "alias": "alternate",
    })
    session_root = tmp_path / "sessions"
    config["session_logging"] = {"enabled": True, "save_dir": str(session_root)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "first", started=started, release=release
            ),
            backend_contract_mistral_response("second"),
        ]
    )

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        default_model = session.resources.config.current.active_model.alias
        assert default_model != "alternate"
        await session.enqueue("first")
        await asyncio.wait_for(started.wait(), timeout=5)
        await session.enqueue("second")
        # Session-only, as the CLI's `s` key picks: nothing records it on the
        # session but the turn that runs on it.
        await connection.client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session.session_id,
                model_alias="alternate",
                session_only=True,
            ),
        )
        release.set()
        await asyncio.wait_for(_next_turn_completed(session), timeout=5)
        await asyncio.wait_for(_next_turn_completed(session), timeout=5)
        session_id = session.session_id
    finally:
        await session.close()

    assert _stored_active_model(session_root, session_id) == "alternate"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = default_model
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        assert resumed.resources.config.current.active_model.alias == "alternate"
    finally:
        await resumed.close()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_queued_turn_that_pins_the_model_announces_runtime_updated(
    config_dir: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A fresh idle session whose active model is not pinned yet.
    *Do*: Start the first turn through the prompt queue (``turn/enqueue``).
    *Assert*: Clients receive a ``runtime/updated`` notification reflecting the
    pinned model once the queued turn starts.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = ""
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("queued-first")]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    announced = asyncio.Event()
    dispatch = connection.client._dispatch

    async def record(message: dict[str, Any]) -> None:
        if message.get("method") == "runtime/updated":
            runtime = RuntimeUpdatedParams.model_validate(message["params"]).runtime
            if runtime.config.active_model_pinned:
                announced.set()
        await dispatch(message)

    connection.client._dispatch = record  # type: ignore[method-assign]
    try:
        assert session.resources.config.current.active_model_pinned is False
        await session.enqueue("hello from queue")
        await asyncio.wait_for(_next_turn_completed(session), timeout=5)
        await asyncio.wait_for(announced.wait(), timeout=2)
    finally:
        await session.close()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_model_picked_mid_turn_runs_the_next_turn(
    config_dir: Path,
    session_api_path: bool,
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session running a turn.
    *Do*: Pick another model while the turn runs, let it end, then send the
    next prompt.
    *Assert*: The pick waits for the turn to end, is announced, and the next
    turn runs on it. On the Session API path the Runtime's end-of-turn call and
    the ``turn_terminated`` event both settle it: whichever comes first lands it
    through ``config/write``, and the other finds nothing parked.
    """
    config_writes = _record_config_writes(monkeypatch)
    models = await _pick_a_model_mid_turn(
        config_dir,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
        process_services,
    )

    assert models[0] != "alternate-model"
    assert models[1:] == ["alternate-model"]
    assert len(config_writes) == (1 if session_api_path else 0)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_model_picked_mid_turn_lands_when_the_turn_terminated_event_arrives(
    config_dir: Path,
    session_api_path: bool,
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session on the Session API path whose Runtime does not call
    the app server back when a turn ends, as the target runtime will not.
    *Do*: Pick another model while a turn runs, let it end, then send the next
    prompt.
    *Assert*: The ``turn_terminated`` event lands the pick through
    ``config/write`` and announces it, so the next turn runs on it.
    """
    if not session_api_path:
        pytest.skip("Only the Session API path has a turn_terminated event")
    from mistralai_vibe_local_harness.vibe import UnifiedHarnessSessionBackend

    monkeypatch.setattr(
        UnifiedHarnessSessionBackend,
        "configure_turn_settlement",
        lambda _self, _settle: None,
    )
    config_writes = _record_config_writes(monkeypatch)
    models = await _pick_a_model_mid_turn(
        config_dir,
        backend_contract_mistral_api,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
        process_services,
    )

    assert models[0] != "alternate-model"
    assert models[1:] == ["alternate-model"]
    assert len(config_writes) == 1


_GATEWAY_BASE_URL = "https://gateway.test"

_GATEWAY_PROVIDER = {
    "name": "gateway",
    "api_base": f"{_GATEWAY_BASE_URL}/v1",
    "api_key_env_var": "GATEWAY_KEY",
    "backend": "generic",
    "api_style": "openai",
}

_GATEWAY_MODEL = {"name": "gateway-model", "provider": "gateway", "alias": "gateway"}


def _read_note_call() -> list[dict[str, Any]]:
    return [
        {
            "id": "call_read_note",
            "index": 0,
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "note.txt"}'},
        }
    ]


async def _run_turn(session: AppServerSession, text: str) -> None:
    _ = [event async for event in session.act(text)]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_model_of_another_provider_picked_mid_turn_keeps_the_running_turn_on_its_key(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session whose turn reads a file before it answers, on the
    default model, and a second provider, ``gateway``, that serves
    ``gateway-model`` under its own key.
    *Do*: While the turn waits on its first answer, pick ``gateway``; the pick
    waits for the turn to end, which then asks the model again. Do the same
    the other way round, picking the default model during a turn that runs on
    ``gateway``.
    *Assert*: Each request carries the key of the provider it is sent to. The
    running turn keeps its route until it ends, so it must keep that route's
    key too, not the key of the model picked to run next.
    """
    monkeypatch.setenv("GATEWAY_KEY", "gateway-key")
    add_models(config_dir, [_GATEWAY_MODEL], providers=[_GATEWAY_PROVIDER])
    (Path.cwd() / "note.txt").write_text("a note", encoding="utf-8")
    sent: list[tuple[str, str, str]] = []
    gates = [asyncio.Event(), asyncio.Event()]
    releases = [asyncio.Event(), asyncio.Event()]

    def respond(request: httpx.Request) -> httpx.Response:
        index = len(sent)
        sent.append((
            request.url.host,
            json.loads(request.content)["model"],
            request.headers.get("authorization", ""),
        ))
        if index in {0, 2}:
            return backend_contract_gated_mistral_response(
                "",
                tool_calls=_read_note_call(),
                started=gates[index // 2],
                release=releases[index // 2],
            )
        return backend_contract_mistral_response(f"answer-{index}")

    backend_contract_mistral_api.mock(side_effect=respond)
    respx_mock.post(f"{_GATEWAY_BASE_URL}/v1/chat/completions").mock(
        side_effect=respond
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    config = session.resources.config
    default_alias = config.current.active_model.alias
    try:
        for picked, gate, release in (
            ("gateway", gates[0], releases[0]),
            (default_alias, gates[1], releases[1]),
        ):
            turn = asyncio.create_task(_run_turn(session, "read the note"))
            await asyncio.wait_for(gate.wait(), timeout=5)
            assert await config.write_model(model_alias=picked) == (
                RuntimeMutationStatus.PENDING
            )
            release.set()
            await asyncio.wait_for(turn, timeout=5)
    finally:
        for release in releases:
            release.set()
        await session.close()

    mistral_model = "mistral-vibe-cli-latest"
    assert sent == [
        ("api.mistral.ai", mistral_model, "Bearer mock"),
        ("api.mistral.ai", mistral_model, "Bearer mock"),
        ("gateway.test", "gateway-model", "Bearer gateway-key"),
        ("gateway.test", "gateway-model", "Bearer gateway-key"),
    ]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_turn_ends_while_a_move_holds_the_configuration(
    config_dir: Path,
    session_api_path: bool,
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A session running a turn, with a model picked during it.
    *Do*: Hold the configuration the way a worktree move does, let the turn
    end, and read the session while still holding it, as the move does.
    *Assert*: The client hears the turn end and the read answers: the event
    stream does not wait for the configuration, which the read waits on. Once
    the configuration is free, the pick lands once and the next turn runs on it.
    """
    config_writes = _record_config_writes(monkeypatch)
    add_alternate_model(config_dir)
    started = asyncio.Event()
    release = asyncio.Event()
    models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)["model"])
        if len(models) == 1:
            return backend_contract_gated_mistral_response(
                "first", started=started, release=release
            )
        return backend_contract_mistral_response("second")

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    turn: asyncio.Task[None] | None = None
    try:

        async def consume_turn() -> None:
            _ = [event async for event in session.act("first")]

        turn = asyncio.create_task(consume_turn())
        await asyncio.wait_for(started.wait(), timeout=5)
        status = await session.resources.config.write_model(model_alias="alternate")
        assert status == RuntimeMutationStatus.PENDING
        (backend,) = opened_backends

        # Do
        async with backend._deferred.exclusive():
            release.set()
            await asyncio.wait_for(asyncio.shield(turn), timeout=5)
            read = await asyncio.wait_for(
                backend.read(SessionReadParams(session_id=session.session_id)),
                timeout=5,
            )
        _ = [event async for event in session.act("second")]
    finally:
        release.set()
        if turn is not None and not turn.done():
            turn.cancel()
            with contextlib.suppress(BaseException):
                await turn
        await session.close()

    # Assert
    assert read.state.session.id == session.session_id
    assert models[0] != "alternate-model"
    assert models[1:] == ["alternate-model"]
    assert len(config_writes) == (1 if session_api_path else 0)


def _record_config_writes(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The ``config/write`` requests the Session API accepted that switch to the
    alternate model. The app server also writes its tools when the session
    opens, which are not counted.
    """
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiTransport,
    )

    writes: list[object] = []
    request = LocalSessionApiTransport.request

    async def recording(
        self: LocalSessionApiTransport, method: str, params: Any, result_type: Any
    ) -> Any:
        response = await request(self, method, params, result_type)
        if (
            method == "app_server/session/config/write"
            and params.config.completion.get("model") == "alternate-model"
        ):
            writes.append(params)
        return response

    monkeypatch.setattr(LocalSessionApiTransport, "request", recording)
    return writes


async def _pick_a_model_mid_turn(
    config_dir: Path,
    mistral_api: respx.Route,
    mistral_response: Callable[[str], httpx.Response],
    gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> list[str]:
    """Pick ``alternate`` during a turn, then run one more as soon as the
    client hears it ended; the models asked.

    Fails unless ``runtime/updated`` announces the pick once the turn ends.
    """
    add_alternate_model(config_dir)
    started = asyncio.Event()
    release = asyncio.Event()
    models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)["model"])
        if len(models) == 1:
            return gated_mistral_response("first", started=started, release=release)
        return mistral_response("second")

    mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    announced = asyncio.Event()
    dispatch = connection.client._dispatch

    async def record(message: dict[str, Any]) -> None:
        if message.get("method") == "runtime/updated":
            runtime = RuntimeUpdatedParams.model_validate(message["params"]).runtime
            if runtime.config.active_model.alias == "alternate":
                announced.set()
        await dispatch(message)

    connection.client._dispatch = record  # type: ignore[method-assign]
    try:

        async def consume_turn() -> None:
            _ = [event async for event in session.act("first")]

        turn = asyncio.create_task(consume_turn())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            status = await session.resources.config.write_model(model_alias="alternate")
            assert status == RuntimeMutationStatus.PENDING
            # Parked: nothing announces it before the turn ends.
            assert not announced.is_set()
        finally:
            release.set()
            await turn
        _ = [event async for event in session.act("second")]
        await asyncio.wait_for(announced.wait(), timeout=5)
    finally:
        await session.close()
    return models


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_removed_session_active_model_falls_back_to_default(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    fallback_model = (
        VibeConfigSchema(active_model="removed-model").get_active_model().alias
    )
    config["active_model"] = "removed-model"
    config["models"].extend([
        {"name": "removed-model", "provider": "mistral", "alias": "removed-model"},
        {
            "name": "lower-layer-model",
            "provider": "mistral",
            "alias": "lower-layer-model",
        },
    ])
    session_root = tmp_path / "sessions"
    config["session_logging"] = {"enabled": True, "save_dir": str(session_root)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )

    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        _ = [event async for event in session.act("pin the removed model")]
        session_id = session.session_id
        assert _stored_active_model(session_root, session_id) == "removed-model"
    finally:
        await session.close()

    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "lower-layer-model"
    config["models"] = [
        model for model in config["models"] if model["alias"] != "removed-model"
    ]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        assert resumed.resources.config.current.active_model.alias == fallback_model
        assert (
            resumed.resources.config.current.active_model.alias != "lower-layer-model"
        )
        assert resumed.resources.config.current.active_model_pinned is False
        assert _stored_active_model(session_root, session_id) == "removed-model"
        _ = [event async for event in resumed.act("pin the default model")]
        assert resumed.resources.config.current.active_model_pinned is True
        assert _stored_active_model(session_root, session_id) == fallback_model
    finally:
        await resumed.close()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_removed_session_model_pin_is_not_matched_by_a_models_name(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A pin naming a removed model is dropped, even when it is another model's
    provider name: only a target Session's pin is looked up by name.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    fallback_model = (
        VibeConfigSchema(active_model="removed-model").get_active_model().alias
    )
    config["active_model"] = "removed-model"
    config["models"].append({
        "name": "removed-model",
        "provider": "mistral",
        "alias": "removed-model",
    })
    session_root = tmp_path / "sessions"
    config["session_logging"] = {"enabled": True, "save_dir": str(session_root)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        _ = [event async for event in session.act("pin the removed model")]
        session_id = session.session_id
    finally:
        await session.close()
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    del config["active_model"]
    config["models"] = [
        model for model in config["models"] if model["alias"] != "removed-model"
    ]
    config["models"].append({
        "name": "removed-model",
        "provider": "mistral",
        "alias": "renamed",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)

    # Assert
    try:
        assert resumed.resources.config.current.active_model.alias == fallback_model
    finally:
        await resumed.close()


def _stored_active_model(session_root: Path, session_id: str) -> str | None:
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    return (
        UnifiedSessionStore(session_root, session_id)
        .load()
        .runtime_state.session_metadata.active_model
    )


def _stored_selection(
    session_root: Path, session_id: str, policies: list[str]
) -> tuple[str | None, str | None]:
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    metadata = (
        UnifiedSessionStore(session_root, session_id)
        .load()
        .runtime_state.session_metadata
    )
    return saved_selection(metadata.agent_name, metadata.approval_policy, policies)


def _session_model_is_persisted(session_root: Path, session_id: str) -> bool:
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    return UnifiedSessionStore(session_root, session_id).exists


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_runtime_mutations_leave_the_connection_usable_with_the_updated_runtime(
    backend_contract_session: AppServerSession,
) -> None:
    active_policy = await backend_contract_session.resources.agents.switch_policy(
        "auto-approve"
    )
    await backend_contract_session.resources.config.update(
        {"disabled_tools": ["grep"]}, reload_runtime=True
    )
    injected = await backend_contract_session.inject_user_context(
        "The runtime update is complete", as_message=True, client_message_id="runtime-1"
    )

    assert active_policy.name == "auto-approve"
    assert (
        backend_contract_session.resources.agents.active_policy.name == "auto-approve"
    )
    assert not backend_contract_session.resources.runtime.has_tool("grep")
    assert injected[0].entry.id == "runtime-1"


@contextlib.asynccontextmanager
async def _turn_running(
    session: AppServerSession,
    gated_response: Callable[..., httpx.Response],
    mistral_api: respx.Route,
) -> AsyncIterator[None]:
    started = asyncio.Event()
    release = asyncio.Event()
    mistral_api.mock(
        return_value=gated_response("finished", started=started, release=release)
    )

    async def consume_turn() -> None:
        _ = [event async for event in session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        yield
    finally:
        release.set()
        await turn


@pytest.mark.one_path
@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["write", "mixed_write", "reload"])
async def test_turn_affecting_mutations_conflict_while_a_turn_is_running(
    operation: str,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    resources = backend_contract_session.resources
    async with _turn_running(
        backend_contract_session,
        backend_contract_gated_mistral_response,
        backend_contract_mistral_api,
    ):
        with pytest.raises(AppServerResponseError) as exc_info:
            match operation:
                case "write":
                    await resources.config.update({"disabled_tools": ["grep"]})
                case "mixed_write":
                    await resources.config.update({
                        "theme": "nord",
                        "disabled_tools": ["grep"],
                    })
                case _:
                    await resources.config.reload()

    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT


@pytest.mark.one_path
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("theme", "nord"),
        ("voice_mode_enabled", True),
        ("narrator_enabled", True),
        ("log_level", "DEBUG"),
    ],
)
async def test_display_settings_save_while_a_turn_is_running(
    key: str,
    value: str | bool,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    async with _turn_running(
        backend_contract_session,
        backend_contract_gated_mistral_response,
        backend_contract_mistral_api,
    ):
        response = await backend_contract_session.resources.config.write(
            [ConfigWriteOpWire(op="set", path=f"/{key}", value=value)],
            reason="display setting",
        )

    assert not response.rejected
    assert not response.failures
    assert getattr(response.runtime.config, key) == value


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_proxy_settings_save_while_a_turn_is_running(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    config = backend_contract_session.resources.config
    async with _turn_running(
        backend_contract_session,
        backend_contract_gated_mistral_response,
        backend_contract_mistral_api,
    ):
        await config.update_proxy({"HTTP_PROXY": "http://proxy.example.com:8080"})

    settings = await config.read_proxy()
    assert settings.values["HTTP_PROXY"] == "http://proxy.example.com:8080"


# A small model's window: its compaction threshold (16,384 tokens) still fits
# the generated system prompt and tool catalog (about 10,100 tokens), and the
# image message below does not fit it.
_CRAMPED_WINDOW = 32_768

# A valid 1x1 PNG: the Harness reads the file's dimensions to cost the image.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("pick", ["model_write", "config_write", "reload"])
async def test_a_refused_model_pick_leaves_the_session_and_config_on_the_old_model(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    pick: str,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session whose newest message holds an image and more text
    than a small model's compaction threshold. A message with an image cannot
    be truncated, so the context cannot move to that model.
    *Do*: Pick the small model, the way `/model` does (or through a raw
    `config/write`, or by shrinking its model in config.toml and running
    `/reload`), then queue a turn.
    *Assert*: The pick is refused as invalid params with Core's reason. The
    queued turn runs on the old model, and config.toml still names it. The pick used to be written to config.toml
    before Core refused it, then parked and retried at every turn start, so no
    queued turn ever started.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [
        {
            "name": "roomy-model",
            "provider": "mistral",
            "alias": "roomy",
            "supports_images": True,
        },
        {
            "name": "cramped-model",
            "provider": "mistral",
            "alias": "cramped",
            "supports_images": True,
            "max_context_length": _CRAMPED_WINDOW,
        },
    ]
    config["active_model"] = "roomy"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)["model"])
        return backend_contract_mistral_response("noted")

    backend_contract_mistral_api.mock(side_effect=respond)
    image = tmp_path / "shot.png"
    image.write_bytes(_PNG)
    attachment = ImageAttachment(
        source=FileImageSource(path=str(image)), alias="shot.png", mime_type="image/png"
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        _ = [
            event async for event in session.act("look " * 30_000, images=[attachment])
        ]
        models_before = len(models)

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            if pick == "model_write":
                await session.resources.config.write_model(model_alias="cramped")
            elif pick == "config_write":
                await session.resources.config.update(
                    {"active_model": "cramped"}, reload_runtime=True
                )
            else:
                # The session is pinned to its model by now, so a hand edit
                # reaches it by shrinking that model rather than naming another.
                edited = tomllib.loads(config_file.read_text(encoding="utf-8"))
                edited["models"][0]["max_context_length"] = _CRAMPED_WINDOW
                config_file.write_text(tomli_w.dumps(edited), encoding="utf-8")
                await session.resources.config.reload()
        await session.enqueue("still here?")
        await asyncio.wait_for(_next_turn_completed(session), timeout=5)
    finally:
        await session.close()

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "cannot move to a model" in refused.value.error.message
    assert len(models) > models_before
    assert set(models) == {"roomy-model"}
    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    assert persisted["active_model"] == "roomy"


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_mid_turn_pick_core_refuses_at_the_boundary_is_shown_and_the_session_carries_on(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session on a roomy model, mid-turn, whose context still
    fits a small model.
    *Do*: Pick the small model the way `/model` does, then let the turn add more
    than the small model can take, so Core refuses the pick at the boundary.
    Queue a turn.
    *Assert*: The refusal reaches the client as a warning with Core's reason,
    the session reports the roomy model it still runs, and the queued turn runs
    on it. A parked refusal used to fail every turn start after it, so no
    queued turn ever ran.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [
        {
            "name": "roomy-model",
            "provider": "mistral",
            "alias": "roomy",
            "supports_images": True,
        },
        {
            "name": "cramped-model",
            "provider": "mistral",
            "alias": "cramped",
            "supports_images": True,
            "max_context_length": 65_536,
        },
    ]
    config["active_model"] = "roomy"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    started = asyncio.Event()
    release = asyncio.Event()
    models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)["model"])
        if len(models) == 1:
            return backend_contract_gated_mistral_response(
                "noted", started=started, release=release
            )
        return backend_contract_mistral_response("noted")

    backend_contract_mistral_api.mock(side_effect=respond)
    image = tmp_path / "shot.png"
    image.write_bytes(_PNG)
    attachment = ImageAttachment(
        source=FileImageSource(path=str(image)), alias="shot.png", mime_type="image/png"
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path)),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:

        async def consume_turn() -> None:
            _ = [event async for event in session.act("look")]

        turn = asyncio.create_task(consume_turn())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)

            # Do
            await session.resources.config.write_model(model_alias="cramped")
            await session.inject_user_context(
                "look " * 120_000, images=[attachment], require_active_turn=True
            )
        finally:
            release.set()
            await turn
        await asyncio.wait_for(
            _next_warning(session, "cannot move to a model"), timeout=5
        )
        # The runtime is announced on its own channel, so it can trail.
        await asyncio.wait_for(_reported_model(session, "roomy"), timeout=5)
        await session.enqueue("still here?")
        await asyncio.wait_for(_next_turn_completed(session), timeout=5)
    finally:
        await session.close()

    # Assert
    assert len(models) == 3
    assert set(models) == {"roomy-model"}


async def _next_warning(session: AppServerSession, text: str) -> None:
    async for event in session.events():
        if isinstance(event, ServerWarning) and text in event.params.warning.message:
            return


async def _reported_model(session: AppServerSession, alias: str) -> None:
    while session.resources.config.current.active_model.alias != alias:
        await asyncio.sleep(0.01)


async def _next_turn_completed(session: AppServerSession) -> None:
    async for event in session.events():
        if isinstance(event, TurnCompleted):
            return


@pytest.mark.asyncio
async def test_a_config_the_schema_refuses_fails_session_start_with_its_reason(
    config_dir: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A saved config with ``auto_compact_threshold = 0``.
    *Do*: Open a session.
    *Assert*: Invalid params of kind configuration, carrying the validator's
    reason without pydantic's prefix, so clients show what to fix.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["auto_compact_threshold"] = 0
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )

    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await connection.host.open_session()

    # Assert
    error = exc_info.value.error
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert error.message == (
        "Cannot load the Vibe config. auto_compact_threshold: 0 is not allowed. "
        'There is no "off" value: set a positive threshold, or remove the '
        "setting to use the model's default."
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_config_write_the_schema_refuses_is_rejected_with_its_reason(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A running session.
    *Do*: Write only a bash default timeout above Vibe's maximum, which needs
    its maximum too.
    *Assert*: The write is refused with the schema's reason, so clients show
    what to fix rather than a bare "Invalid configuration edit".
    """
    # Do
    with pytest.raises(AppServerResponseError) as refused:
        await backend_contract_session.resources.config.update({
            "tools": {"bash": {"default_timeout": 600}}
        })

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert refused.value.error.message == (
        "Invalid configuration edit: tools: tools.bash: default_timeout is set"
        " without max_timeout_seconds. Set both, or neither."
    )
