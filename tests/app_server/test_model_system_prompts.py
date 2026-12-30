"""Per-model system prompt composition and live mid-session model switching."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from mistralai_vibe_local_harness.protocol import (
    RustCompletionSucceededEvent,
    RustLLMCallAction,
    RustTextContentBlock,
)
from tests.stubs.local_sandbox import EXECUTE_COMPLETION
from vibe.app_server import _runtime as runtime_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._surface_instructions import (
    ClientSurface,
    with_surface_instructions,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import (
    GrowthbookLayer,
    VibeConfigSchema,
    build_default_orchestrator,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.model_catalog import ModelCatalogLayer
from vibe.core.experiments import cache as experiments_cache
from vibe.core.experiments.active import ExperimentName
from vibe.core.experiments.models import EvalResponse
from vibe.core.model_catalog.models import (
    ModelCatalogCapabilities,
    ModelCatalogEntry,
    ModelCatalogResponse,
)

_LARGE_PROMPT = "LARGE_MODEL_GUIDANCE_SNIPPET."
_SMALL_PROMPT = "SMALL_MODEL_GUIDANCE_SNIPPET."
# A second Mistral model to switch to, which each test config defines.
_SMALL_ALIAS = "mistral-small"
_SMALL_NAME = "mistral-small-latest"
_SMALL_MODEL = {"name": _SMALL_NAME, "provider": "mistral", "alias": _SMALL_ALIAS}


async def _config_with_growthbook(
    variants: dict[str, object],
    *,
    overrides: dict[str, object] | None = None,
    catalog: ModelCatalogResponse | None = None,
) -> VibeConfigSchema:
    orchestrator = await build_default_orchestrator(
        {"models": [_SMALL_MODEL], **(overrides or {})},
        harness_files=HarnessFilesManager(sources=()),
    )
    if catalog is not None:
        catalog_layer = orchestrator.get_layer(ModelCatalogLayer.NAME)
        assert isinstance(catalog_layer, ModelCatalogLayer)
        catalog_layer.set_catalog(catalog)
    layer = orchestrator.get_layer(GrowthbookLayer.NAME)
    assert isinstance(layer, GrowthbookLayer)
    layer.set_variants(variants)
    await orchestrator.reload()
    return orchestrator.config


class _Request:
    def __init__(self, purpose: str, messages: list[Any]) -> None:
        self.purpose = purpose
        self.roles = [getattr(message, "role", None) for message in messages]
        self.texts = [_text(message) for message in messages]

    @property
    def system(self) -> str:
        return self.texts[0] if self.roles[:1] == ["system"] else ""


def _text(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    return "\n".join(
        part.text
        for part in content or ()
        if isinstance(getattr(part, "text", None), str)
    )


class _RecordingModel:
    def __init__(self) -> None:
        self.requests: list[_Request] = []
        self.hold: asyncio.Event | None = None
        self.held = asyncio.Event()

    @property
    def agent_requests(self) -> list[_Request]:
        return [request for request in self.requests if request.purpose == "agent"]

    async def __call__(
        self,
        action: RustLLMCallAction,
        messages: list[Any],
        _tools: object,
        _config: object,
        **_sinks: object,
    ) -> RustCompletionSucceededEvent:
        self.requests.append(_Request(action.purpose, list(messages)))
        if (hold := self.hold) is not None and action.purpose == "agent":
            self.hold = None
            self.held.set()
            await hold.wait()
        return RustCompletionSucceededEvent.model_validate({
            "action_id": action.action_id,
            "result": {
                "parts": [RustTextContentBlock(text="ok").model_dump(mode="json")],
                "finish_reason": "stop",
                "usage": {"input_tokens": 0, "output_tokens": 1, "total_tokens": 1},
            },
        })


@asynccontextmanager
async def _client(
    process_services: ProcessServices, capabilities: dict[str, Any] | None = None
) -> AsyncIterator[AppServerClient]:
    from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo

    process = HarnessProcess(services=process_services)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.initialize(
            ClientInfo(name="test", version="1"),
            ClientCapabilities.model_validate(capabilities or {}),
        )
        await client.notify("initialized")
        yield client
    finally:
        await client.close()
        await process.close()


async def _start_session(
    client: AppServerClient, cwd: Path, *, headless: bool = True, todo_plan: bool = True
) -> str:
    started: dict[str, Any] = await client.request(
        "session/start",
        {"agentConfig": {"cwd": str(cwd), "headless": headless, "todoPlan": todo_plan}},
    )
    return started["state"]["session"]["id"]


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    incoming = client.incoming()
    try:
        await client.request(
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": text}]},
        )
        async for message in incoming:
            if getattr(message, "method", None) == "turn/completed":
                return
    finally:
        await incoming.aclose()


async def _switch_model(
    client: AppServerClient, session_id: str, model_alias: str
) -> None:
    await client.request(
        "config/model/write",
        {"sessionId": session_id, "modelAlias": model_alias, "sessionOnly": True},
    )


def _add_small_model(config: dict[str, Any]) -> None:
    config["models"] = [*config.get("models", []), _SMALL_MODEL]


async def _seed_cached_model_prompts(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, prompts: dict[str, str]
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    _add_small_model(config)
    config["active_model"] = "mistral-large-4-0"
    config["enable_telemetry"] = True
    # Disable live GrowthBook network refresh so the cached eval is the sole source.
    config["experiments"] = {"enable": True, "api_host": ""}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    response = EvalResponse.model_validate({
        "features": {
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                "defaultValue": {},
                "rules": [{"force": prompts}],
            }
        }
    })
    experiments_cache.store_cached_eval_response(orchestrator.config, response)


@pytest.mark.asyncio
async def test_empty_model_system_prompts_produces_zero_change(tmp_path: Path) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)
    baseline = await _config_with_growthbook({})
    with_empty = await _config_with_growthbook({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {}
    })

    baseline_instructions = runtime_module._build_unified_system_instructions(
        baseline, harness_files, cwd=tmp_path, surface="cli"
    )
    empty_instructions = runtime_module._build_unified_system_instructions(
        with_empty, harness_files, cwd=tmp_path, surface="cli"
    )

    assert empty_instructions == baseline_instructions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "surface_heading"),
    [
        ("cli", "### Surface: Vibe CLI"),
        ("desktop", "### Surface: Vibe Desktop"),
        ("neutral", "### Surface: unspecified client"),
    ],
)
async def test_model_prompt_appends_at_end_of_behavior_before_surface_instructions(
    tmp_path: Path, surface: ClientSurface, surface_heading: str
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from mistralai_vibe_local_harness.vibe import build_vibe_code_system_instructions

    config = await _config_with_growthbook({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {"mistral-large-4-0": _LARGE_PROMPT}
    })
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config, harness_files, cwd=tmp_path, surface=surface
    )

    base_behavior = build_vibe_code_system_instructions(variant=config.system_prompt_id)
    expected_prefix = with_surface_instructions(
        f"{base_behavior}\n\n{_LARGE_PROMPT}",
        variant=config.system_prompt_id,
        surface=surface,
        loadable_skills=(),
        final_message=False,
    )
    assert instructions.startswith(expected_prefix)
    assert instructions.index(_LARGE_PROMPT) > instructions.index(base_behavior)
    assert instructions.index(_LARGE_PROMPT) < instructions.index(surface_heading)


@pytest.mark.asyncio
async def test_model_prompt_composes_after_growthbook_behavior_before_surface(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    config = await _config_with_growthbook({
        ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: "Remote behavior text.",
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {"mistral-large-4-0": _LARGE_PROMPT},
    })
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config, harness_files, cwd=tmp_path, surface="desktop"
    )

    expected_prefix = with_surface_instructions(
        f"Remote behavior text.\n\n{_LARGE_PROMPT}",
        variant=None,
        surface="desktop",
        loadable_skills=(),
        final_message=False,
    )
    assert instructions.startswith(expected_prefix)
    assert instructions.index("Remote behavior text.") < instructions.index(
        _LARGE_PROMPT
    )
    assert instructions.index(_LARGE_PROMPT) < instructions.index(
        "### Surface: Vibe Desktop"
    )


@pytest.mark.asyncio
async def test_matches_model_by_alias_then_name_with_alias_precedence(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    by_name_config = await _config_with_growthbook(
        {ExperimentName.MODEL_SYSTEM_PROMPTS.value: {_SMALL_NAME: "MATCHED_BY_NAME."}},
        overrides={"active_model": _SMALL_ALIAS},
    )
    by_name = runtime_module._build_unified_system_instructions(
        by_name_config, harness_files, cwd=tmp_path, surface="cli"
    )
    assert "MATCHED_BY_NAME." in by_name

    both_config = await _config_with_growthbook(
        {
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                _SMALL_ALIAS: "MATCHED_BY_ALIAS.",
                _SMALL_NAME: "MATCHED_BY_NAME.",
            }
        },
        overrides={"active_model": _SMALL_ALIAS},
    )
    both = runtime_module._build_unified_system_instructions(
        both_config, harness_files, cwd=tmp_path, surface="cli"
    )
    assert "MATCHED_BY_ALIAS." in both
    assert "MATCHED_BY_NAME." not in both


@pytest.mark.asyncio
async def test_matches_model_by_catalog_alias_fallback(tmp_path: Path) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)
    catalog = ModelCatalogResponse(
        models=[
            ModelCatalogEntry(
                id="mistral-large-4-0",
                label="Mistral Large 4",
                aliases=["legacy-large-id"],
                capabilities=ModelCatalogCapabilities(function_calling=True),
            )
        ]
    )

    config = await _config_with_growthbook(
        {
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                "legacy-large-id": "MATCHED_BY_CATALOG_ALIAS."
            }
        },
        catalog=catalog,
    )
    instructions = runtime_module._build_unified_system_instructions(
        config, harness_files, cwd=tmp_path, surface="cli"
    )

    assert "MATCHED_BY_CATALOG_ALIAS." in instructions


@pytest.mark.asyncio
async def test_user_system_prompt_id_overrides_growthbook_model_prompt(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    config = await _config_with_growthbook(
        {
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                "mistral-large-4-0": _LARGE_PROMPT
            }
        },
        overrides={"system_prompt_id": "cli_2026-07_v2"},
    )
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config, harness_files, cwd=tmp_path, surface="cli"
    )

    assert _LARGE_PROMPT not in instructions
    assert "Scale verification to the change." in instructions


@pytest.mark.asyncio
async def test_base_prompt_wins_over_growthbook_model_prompt(tmp_path: Path) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    config = await _config_with_growthbook({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {"mistral-large-4-0": _LARGE_PROMPT}
    })
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config,
        harness_files,
        cwd=tmp_path,
        surface="desktop",
        base="Agent custom base prompt.",
    )

    assert instructions.startswith("Agent custom base prompt.")
    assert _LARGE_PROMPT not in instructions


@pytest.mark.asyncio
async def test_ignores_model_system_prompts_from_non_growthbook_layer(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    config = await _config_with_growthbook(
        {},
        overrides={
            "model_system_prompts": {"mistral-large-4-0": "Injected by non-GB layer."}
        },
    )
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config, harness_files, cwd=tmp_path, surface="cli"
    )

    assert "Injected by non-GB layer." not in instructions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headless", "todo_plan", "asks_for_a_plan"),
    [(False, True, True), (True, True, False), (False, False, False)],
)
async def test_a_client_declaring_todo_plan_gets_the_plans_section_in_sessions_it_shows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    headless: bool,
    todo_plan: bool,
    asks_for_a_plan: bool,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    async with _client(process_services, {"todoPlan": True}) as client:
        session_id = await _start_session(
            client, tmp_path, headless=headless, todo_plan=todo_plan
        )
        await _run_turn(client, session_id, "plan this")

    (request,) = recording.agent_requests
    assert ("## Plans" in request.system) is asks_for_a_plan


@pytest.mark.asyncio
async def test_idle_model_switch_reconfigures_system_prompt_for_next_turn(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session that ran Turn 1 on `mistral-large-4-0` with per-model
    GrowthBook prompts configured for both models.
    *Do*: Switch to `mistral-small`, run Turn 2, then switch back to
    `mistral-large-4-0` and run Turn 3.
    *Assert*: Turn 1 has large's snippet, Turn 2 has small's snippet (not
    large's), and Turn 3 restores large's snippet (not small's).
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    await _seed_cached_model_prompts(
        config_dir,
        monkeypatch,
        {"mistral-large-4-0": _LARGE_PROMPT, _SMALL_ALIAS: _SMALL_PROMPT},
    )
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path)
        await _run_turn(client, session_id, "first")
        await _switch_model(client, session_id, _SMALL_ALIAS)
        await _run_turn(client, session_id, "second")
        await _switch_model(client, session_id, "mistral-large-4-0")
        await _run_turn(client, session_id, "third")

    first, second, third = recording.agent_requests
    assert _LARGE_PROMPT in first.system
    assert _SMALL_PROMPT not in first.system

    assert _SMALL_PROMPT in second.system
    assert _LARGE_PROMPT not in second.system

    assert _LARGE_PROMPT in third.system
    assert _SMALL_PROMPT not in third.system


@pytest.mark.asyncio
async def test_idle_model_switch_to_model_without_prompt_clears_previous_snippet(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: Only `mistral-large-4-0` has a per-model prompt.
    *Do*: Run Turn 1 on `mistral-large-4-0`, switch to `mistral-small`,
    and run Turn 2.
    *Assert*: Turn 1 has large's snippet; Turn 2 no longer has it.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    await _seed_cached_model_prompts(
        config_dir, monkeypatch, {"mistral-large-4-0": _LARGE_PROMPT}
    )
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path)
        await _run_turn(client, session_id, "first")
        await _switch_model(client, session_id, _SMALL_ALIAS)
        await _run_turn(client, session_id, "second")

    first, second = recording.agent_requests
    assert _LARGE_PROMPT in first.system
    assert _LARGE_PROMPT not in second.system


@pytest.mark.asyncio
async def test_mid_turn_model_switch_reconfigures_before_next_turn(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session running Turn 1 on `mistral-large-4-0` with prompts
    configured for both models.
    *Do*: Switch to `mistral-small` while Turn 1 is in flight, let Turn 1
    finish, then run Turn 2.
    *Assert*: Turn 1 keeps large's snippet; Turn 2 runs with small's snippet.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    await _seed_cached_model_prompts(
        config_dir,
        monkeypatch,
        {"mistral-large-4-0": _LARGE_PROMPT, _SMALL_ALIAS: _SMALL_PROMPT},
    )
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path)
        release = asyncio.Event()
        recording.hold = release
        incoming = client.incoming()
        try:
            await client.request(
                "turn/start",
                {"sessionId": session_id, "message": [{"type": "text", "text": "one"}]},
            )
            await asyncio.wait_for(recording.held.wait(), timeout=10)
            await _switch_model(client, session_id, _SMALL_ALIAS)
            release.set()
            async for message in incoming:
                if getattr(message, "method", None) == "turn/completed":
                    break
        finally:
            await incoming.aclose()
        await _run_turn(client, session_id, "two")

    first, second = recording.agent_requests
    assert _LARGE_PROMPT in first.system
    assert _SMALL_PROMPT not in first.system
    assert _SMALL_PROMPT in second.system
    assert _LARGE_PROMPT not in second.system


@pytest.mark.asyncio
async def test_model_switch_without_per_model_prompts_skips_reconfigure(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: No per-model prompts are configured.
    *Do*: Run Turn 1 on `mistral-large-4-0`, switch to `mistral-small`,
    and run Turn 2.
    *Assert*: ``reconfigure_system_instructions`` is never called, avoiding
    unnecessary prompt cache invalidation.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("VIBE_EXPERIMENTS__API_HOST", "")
    config_file = config_dir / "config.toml"
    cfg = tomllib.loads(config_file.read_text(encoding="utf-8"))
    _add_small_model(cfg)
    config_file.write_text(tomli_w.dumps(cfg), encoding="utf-8")
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    reconfigure_calls: list[str] = []
    original = UnifiedHarnessSessionBackend.reconfigure_system_instructions

    async def spy(self: UnifiedHarnessSessionBackend, instructions: str) -> None:
        reconfigure_calls.append(instructions)
        await original(self, instructions)

    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "reconfigure_system_instructions", spy
    )

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path)
        await _run_turn(client, session_id, "first")
        await _switch_model(client, session_id, _SMALL_ALIAS)
        await _run_turn(client, session_id, "second")

    assert reconfigure_calls == []
    assert len(recording.agent_requests) == 2


@pytest.mark.asyncio
async def test_resumed_session_model_switch_clears_stale_persisted_model_prompt(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A persistent session ran Turn 1 on `mistral-large-4-0` with
    `_LARGE_PROMPT` active, persisting that system prompt to disk. The eval
    cache is then cleared before resuming in a fresh process (simulating a
    cold/expired cache or cleared flag between runs).
    *Do*: Resume the session, switch to `mistral-small` (whose resolved
    snippet is `None`), and run Turn 2.
    *Assert*: Turn 1 had `_LARGE_PROMPT`, and Turn 2 after resume + model
    switch reconfigures Core so `_LARGE_PROMPT` is no longer present.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    await _seed_cached_model_prompts(
        config_dir, monkeypatch, {"mistral-large-4-0": _LARGE_PROMPT}
    )
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    first_services = ProcessServices.create()
    try:
        async with _client(first_services) as client:
            session_id = await _start_session(client, tmp_path, headless=False)
            await _run_turn(client, session_id, "first")
    finally:
        await first_services.close()

    # Simulate cold/expired eval cache or cleared GrowthBook flag on restart.
    experiments_cache.clear_cached_eval_responses()

    second_services = ProcessServices.create()
    try:
        async with _client(second_services) as client:
            await client.request("session/resume", {"sessionId": session_id})
            await _switch_model(client, session_id, _SMALL_ALIAS)
            await _run_turn(client, session_id, "second")
    finally:
        await second_services.close()

    first, second = recording.agent_requests
    assert _LARGE_PROMPT in first.system
    assert _LARGE_PROMPT not in second.system


@pytest.mark.asyncio
async def test_session_api_model_switch_with_differing_model_prompts_uses_config_write(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A promoted Session API session with per-model prompts
    configured for both `mistral-large-4-0` and `mistral-small`.
    *Do*: Switch from `mistral-large-4-0` to `mistral-small`.
    *Assert*: ``SessionApiCommands._write_model`` handles the model switch via
    Session API ``config/write`` (not bypassed because ``system_instructions``
    differed), and the next turn receives `_SMALL_PROMPT`.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_api_commands import SessionApiCommands

    await _seed_cached_model_prompts(
        config_dir,
        monkeypatch,
        {"mistral-large-4-0": _LARGE_PROMPT, _SMALL_ALIAS: _SMALL_PROMPT},
    )
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    write_model_calls: list[str] = []
    original_write_model = SessionApiCommands._write_model

    async def spy_write_model(self: SessionApiCommands, config: Any) -> None:
        write_model_calls.append(config.local.active_model.model)
        await original_write_model(self, config)

    monkeypatch.setattr(SessionApiCommands, "_write_model", spy_write_model)

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path)
        await _run_turn(client, session_id, "first")
        await _switch_model(client, session_id, _SMALL_ALIAS)
        await _run_turn(client, session_id, "second")

    assert write_model_calls == [_SMALL_NAME]
    first, second = recording.agent_requests
    assert _LARGE_PROMPT in first.system
    assert _SMALL_PROMPT in second.system
    assert _LARGE_PROMPT not in second.system


@pytest.mark.asyncio
@pytest.mark.parametrize("headless", [False, True])
async def test_declared_subagent_with_own_active_model_gets_its_own_model_prompt(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    headless: bool,
) -> None:
    """*Prepare*: A declared subagent pinning `active_model = "mistral-small"`
    with no custom `instructions` or `system_prompt_id`, while the parent
    session runs `mistral-large-4-0` and GrowthBook configures distinct
    per-model prompts for both models.
    *Do*: Build the session context and resolve its plugin/agent-type binding.
    *Assert*: The bound `DeclaredAgentTypeProfile` for that subagent carries
    its own model prompt and retains the parent's interaction mode.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server.protocol import SessionOptions

    await _seed_cached_model_prompts(
        config_dir,
        monkeypatch,
        {"mistral-large-4-0": _LARGE_PROMPT, _SMALL_ALIAS: _SMALL_PROMPT},
    )
    agents_dir = config_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "small_helper.toml").write_text(
        'agent_type = "subagent"\n'
        'description = "Helper running on small model"\n'
        'active_model = "mistral-small"\n',
        encoding="utf-8",
    )

    process = HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path), headless=headless)
    )
    assert context.plugin_provider is not None
    # No prior ``context.derive()`` required: reads live config directly.
    projection = context.plugin_provider._project(context.plugins)

    profiles = {p.agent_type: p for p in projection.agent_profiles}
    assert "small_helper" in profiles
    helper_instructions = profiles["small_helper"].instructions
    assert helper_instructions is not None
    assert _SMALL_PROMPT in helper_instructions
    assert _LARGE_PROMPT not in helper_instructions
    assert ("## Non-interactive run" in helper_instructions) is headless


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("todo_plan", "system_prompt"),
    [(True, None), (True, "Custom base prompt."), (False, None)],
)
async def test_a_declared_subagent_without_its_own_prompt_runs_the_parents_without_plans(
    tmp_path: Path,
    config_dir: Path,
    process_services: ProcessServices,
    todo_plan: bool,
    system_prompt: str | None,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.protocol import SessionOptions

    (tmp_path / "AGENTS.md").write_text("Project rule: keep tabs.\n", encoding="utf-8")
    agents_dir = config_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "helper.toml").write_text(
        'agent_type = "subagent"\ndescription = "Helper on the session model"\n',
        encoding="utf-8",
    )

    process = HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(
            cwd=str(tmp_path), trust_workspace=True, system_prompt=system_prompt
        ),
        todo_plan=todo_plan,
    )
    assert context.plugin_provider is not None
    parent = context.derive(UnifiedSessionSettings()).core_config.system_instructions
    profiles = {
        p.agent_type: p
        for p in context.plugin_provider._project(context.plugins).agent_profiles
    }

    helper_instructions = profiles["helper"].instructions
    assert ("## Plans" in parent) is todo_plan
    if not todo_plan:
        assert helper_instructions is None
        return
    assert helper_instructions is not None
    assert "## Plans" not in helper_instructions
    for kept in ("Project rule: keep tabs.", system_prompt):
        if kept is not None:
            assert kept in helper_instructions
            assert kept in parent


@pytest.mark.asyncio
async def test_a_declared_subagent_without_its_own_prompt_is_not_told_a_process_end_wakes_it(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.protocol import SessionOptions

    monkeypatch.setenv("VIBE_WAKE_ON_PROCESS_END", "true")
    (tmp_path / "AGENTS.md").write_text("Project rule: keep tabs.\n", encoding="utf-8")
    agents_dir = config_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "helper.toml").write_text(
        'agent_type = "subagent"\ndescription = "Helper on the session model"\n',
        encoding="utf-8",
    )

    process = HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=True),
        entrypoint="desktop",
        require_api_key=False,
    )
    assert context.plugin_provider is not None
    parent = context.derive(UnifiedSessionSettings()).core_config.system_instructions
    profiles = {
        p.agent_type: p
        for p in context.plugin_provider._project(context.plugins).agent_profiles
    }

    wake_line = "So do not call `wait` for a background process"
    helper_instructions = profiles["helper"].instructions
    assert wake_line in parent
    assert helper_instructions is not None
    assert wake_line not in helper_instructions
    assert "Project rule: keep tabs." in helper_instructions


@pytest.mark.asyncio
async def test_declared_subagent_instructions_stay_isolated_from_preflight_and_follow_live_growthbook(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session opened with a cold eval cache and a declared
    subagent pinning `active_model = "mistral-small"`.
    *Do*:
      1. Run ``preflight`` with a speculative config overriding
         ``system_prompt_id`` (uncommitted).
      2. Commit GrowthBook variants for an unrelated model -> subagent keeps
         ``instructions is None`` (no eager freeze when snippets match).
      3. Commit GrowthBook variants for `mistral-small` without calling
         ``context.derive()`` -> subagent immediately resolves ``_SMALL_PROMPT``.
    *Assert*: Preflight never leaks uncommitted state, unrelated-model flags
    keep ``instructions is None``, and live GrowthBook updates take effect.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.protocol import SessionOptions
    from vibe.core.config.layers.growthbook import set_variants_and_reload

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    config_file = config_dir / "config.toml"
    cfg = tomllib.loads(config_file.read_text(encoding="utf-8"))
    _add_small_model(cfg)
    cfg["active_model"] = "mistral-large-4-0"
    config_file.write_text(tomli_w.dumps(cfg), encoding="utf-8")

    agents_dir = config_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "small_helper.toml").write_text(
        'agent_type = "subagent"\n'
        'description = "Helper running on small model"\n'
        'active_model = "mistral-small"\n',
        encoding="utf-8",
    )

    process = HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path))
    )
    assert context.plugin_provider is not None
    layer = context.config_orchestrator.get_layer(GrowthbookLayer.NAME)
    assert isinstance(layer, GrowthbookLayer)

    # 1. Unrelated model in GrowthBook map -> parent and child snippets both None -> inherit.
    await set_variants_and_reload(
        context.config_orchestrator,
        layer,
        {ExperimentName.MODEL_SYSTEM_PROMPTS.value: {"other-model": "OTHER."}},
    )
    projection = context.plugin_provider._project(context.plugins)
    profiles = {p.agent_type: p for p in projection.agent_profiles}
    assert profiles["small_helper"].instructions is None

    # 2. Live GrowthBook commit for child model -> immediately reflected without derive().
    await set_variants_and_reload(
        context.config_orchestrator,
        layer,
        {ExperimentName.MODEL_SYSTEM_PROMPTS.value: {_SMALL_ALIAS: _SMALL_PROMPT}},
    )
    # 3. Speculative preflight with an uncommitted system_prompt_id must not corrupt live projection.
    assert context.preflight is not None
    speculative = await build_default_orchestrator(
        {"system_prompt_id": "cli_2026-07_v2"},
        harness_files=HarnessFilesManager(sources=()),
    )
    await context.preflight(speculative.config, UnifiedSessionSettings())

    projection_after = context.plugin_provider._project(context.plugins)
    profiles_after = {p.agent_type: p for p in projection_after.agent_profiles}
    helper_instructions = profiles_after["small_helper"].instructions
    assert helper_instructions is not None
    assert _SMALL_PROMPT in helper_instructions


@pytest.mark.asyncio
async def test_declared_subagent_inherited_instructions_respect_disabled_skill_tool(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A desktop session with `disabled_tools = ["skill"]` and a
    declared subagent pinning `active_model = "mistral-small"` with a
    distinct GrowthBook per-model prompt.
    *Do*: Project the plugin/agent-type bindings.
    *Assert*: The subagent's inherited desktop instructions include
    `_SMALL_PROMPT` and do NOT tell it to load `vibe:vibe` when the `skill`
    tool is disabled.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server.protocol import SessionOptions
    from vibe.core.config.layers.growthbook import set_variants_and_reload

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    config_file = config_dir / "config.toml"
    cfg = tomllib.loads(config_file.read_text(encoding="utf-8"))
    _add_small_model(cfg)
    cfg["active_model"] = "mistral-large-4-0"
    cfg["disabled_tools"] = ["skill"]
    config_file.write_text(tomli_w.dumps(cfg), encoding="utf-8")

    agents_dir = config_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "small_helper.toml").write_text(
        'agent_type = "subagent"\n'
        'description = "Helper running on small model"\n'
        'active_model = "mistral-small"\n',
        encoding="utf-8",
    )

    process = HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path)), entrypoint="desktop", require_api_key=False
    )
    layer = context.config_orchestrator.get_layer(GrowthbookLayer.NAME)
    assert isinstance(layer, GrowthbookLayer)
    await set_variants_and_reload(
        context.config_orchestrator,
        layer,
        {
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                "mistral-large-4-0": _LARGE_PROMPT,
                _SMALL_ALIAS: _SMALL_PROMPT,
            }
        },
    )
    assert context.plugin_provider is not None
    projection = context.plugin_provider._project(context.plugins)
    profiles = {p.agent_type: p for p in projection.agent_profiles}
    helper_instructions = profiles["small_helper"].instructions
    assert helper_instructions is not None
    assert _SMALL_PROMPT in helper_instructions
    assert "vibe:vibe" not in helper_instructions


@pytest.mark.asyncio
async def test_apply_derivation_after_reload_changing_active_model_reconfigures_prompt(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session that ran Turn 1 on `mistral-large-4-0` with
    distinct per-model GrowthBook prompts for `mistral-large-4-0` and
    `mistral-small`. User `config.toml` is then updated on disk with
    `allowed_models = ["mistral-small-latest"]`.
    *Do*: Grant workspace trust via `workspace/trust/decision`, which reloads
    config and pushes via `_apply_derivation()`, then run Turn 2.
    *Assert*: Turn 1 has `_LARGE_PROMPT`; Turn 2 has `_SMALL_PROMPT` and not
    `_LARGE_PROMPT` (verifying `_apply_derivation()` invokes
    `_tell_running_agent()`).
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    await _seed_cached_model_prompts(
        config_dir,
        monkeypatch,
        {"mistral-large-4-0": _LARGE_PROMPT, _SMALL_ALIAS: _SMALL_PROMPT},
    )
    (tmp_path / "AGENTS.md").write_text("Project instructions\n", encoding="utf-8")
    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path, headless=False)
        await _run_turn(client, session_id, "first")

        # Update config.toml so the trust-grant reload moves active_model to
        # mistral-small (allowed_models matches model.name) and pushes
        # through `_apply_derivation()`.
        config_file = config_dir / "config.toml"
        cfg = tomllib.loads(config_file.read_text(encoding="utf-8"))
        cfg["allowed_models"] = [_SMALL_NAME]
        config_file.write_text(tomli_w.dumps(cfg), encoding="utf-8")

        trust_resp = await client.request(
            "workspace/trust/decision",
            {"sessionId": session_id, "decision": "trust_cwd"},
        )
        assert trust_resp["status"] == "trusted"
        await _run_turn(client, session_id, "second")

    first, second = recording.agent_requests
    assert _LARGE_PROMPT in first.system
    assert _SMALL_PROMPT not in first.system
    assert _SMALL_PROMPT in second.system
    assert _LARGE_PROMPT not in second.system


@pytest.mark.asyncio
async def test_workspace_assets_base_prompt_cache_keys_on_model_prompt(
    tmp_path: Path,
) -> None:
    """*Prepare*: A shared `WorkspaceAssetsCache` and two configs differing
    only in `active_model` under `vibe_cli_model_system_prompts`.
    *Do*: Build Unified system instructions for both models through the same
    `workspace_assets` cache.
    *Assert*: Each model receives its own per-model snippet rather than a
    stale cached base prompt.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._workspace_assets import WorkspaceAssetsCache

    cache = WorkspaceAssetsCache()
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)
    variants: dict[str, object] = {
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
            "mistral-large-4-0": _LARGE_PROMPT,
            _SMALL_ALIAS: _SMALL_PROMPT,
        }
    }
    large_cfg = await _config_with_growthbook(
        variants, overrides={"active_model": "mistral-large-4-0"}
    )
    small_cfg = await _config_with_growthbook(
        variants, overrides={"active_model": _SMALL_ALIAS}
    )

    large_prompt = runtime_module._build_unified_system_instructions(
        large_cfg, harness_files, cwd=tmp_path, surface="cli", workspace_assets=cache
    )
    small_prompt = runtime_module._build_unified_system_instructions(
        small_cfg, harness_files, cwd=tmp_path, surface="cli", workspace_assets=cache
    )

    assert _LARGE_PROMPT in large_prompt
    assert _SMALL_PROMPT not in large_prompt
    assert _SMALL_PROMPT in small_prompt
    assert _LARGE_PROMPT not in small_prompt


@pytest.mark.asyncio
async def test_the_final_message_experiment_sets_the_surface_block_through_the_cache(
    tmp_path: Path,
) -> None:
    """*Prepare*: A shared `WorkspaceAssetsCache` and two configs differing
    only in the `vibe_cli_final_message_guidance` variant.
    *Do*: Build Unified system instructions for both through the same
    `workspace_assets` cache, off first.
    *Assert*: Only the session in the experiment gets the final-message
    paragraph, and the cached base prompt of the other does not leak into it.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._workspace_assets import WorkspaceAssetsCache

    cache = WorkspaceAssetsCache()
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)
    off_cfg = await _config_with_growthbook({})
    on_cfg = await _config_with_growthbook({
        ExperimentName.FINAL_MESSAGE_GUIDANCE.value: True
    })

    off_prompt = runtime_module._build_unified_system_instructions(
        off_cfg, harness_files, cwd=tmp_path, surface="cli", workspace_assets=cache
    )
    on_prompt = runtime_module._build_unified_system_instructions(
        on_cfg, harness_files, cwd=tmp_path, surface="cli", workspace_assets=cache
    )

    assert "**Final message.**" not in off_prompt
    assert on_prompt.count("**Final message.**") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("process_end_wake", [True, False])
async def test_the_process_end_wake_line_comes_only_with_its_switch(
    tmp_path: Path, process_end_wake: bool
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    config = await _config_with_growthbook({})
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config,
        harness_files,
        cwd=tmp_path,
        surface="desktop",
        background_processes=True,
        process_end_wake=process_end_wake,
    )

    assert (
        "So do not call `wait` for a background process" in instructions
    ) is process_end_wake


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_images", [True, False])
async def test_screenshot_guidance_follows_whether_the_model_sees_images(
    tmp_path: Path, supports_images: bool
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from mistralai_vibe_local_harness.vibe import IMAGE_GUIDANCE

    config = await _config_with_growthbook(
        {}, overrides={"system_prompt_id": "cli_ml4_2026-10_v2"}
    )
    model = config.get_active_model().model_copy(
        update={"supports_images": supports_images}
    )
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)

    instructions = runtime_module._build_unified_system_instructions(
        config, harness_files, cwd=tmp_path, surface="cli", model=model
    )

    assert (IMAGE_GUIDANCE in instructions) is supports_images


@pytest.mark.asyncio
async def test_minimal_harness_prompt_omits_surface_block_through_the_cache(
    tmp_path: Path,
) -> None:
    """*Prepare*: A shared `WorkspaceAssetsCache` and two configs differing
    only in `vibe_cli_minimal_harness_prompt`.
    *Do*: Build Unified system instructions for both through the same cache.
    *Assert*: Control keeps `Surface: Vibe CLI`; treatment omits it without
    reading the cached control prompt.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._workspace_assets import WorkspaceAssetsCache

    cache = WorkspaceAssetsCache()
    harness_files = HarnessFilesManager(sources=()).for_session(tmp_path)
    off_cfg = await _config_with_growthbook({})
    on_cfg = await _config_with_growthbook({
        ExperimentName.MINIMAL_HARNESS_PROMPT.value: True
    })

    off_prompt = runtime_module._build_unified_system_instructions(
        off_cfg, harness_files, cwd=tmp_path, surface="cli", workspace_assets=cache
    )
    on_prompt = runtime_module._build_unified_system_instructions(
        on_cfg, harness_files, cwd=tmp_path, surface="cli", workspace_assets=cache
    )

    assert "### Surface: Vibe CLI" in off_prompt
    assert "### Surface: Vibe CLI" not in on_prompt


def test_session_builtin_plugin_roots_drops_only_packaged_self_help_when_minimal(
    tmp_path: Path,
) -> None:
    from vibe.app_server._plugins import (
        packaged_builtin_plugin_roots,
        packaged_cli_plugin_root,
        session_builtin_plugin_roots,
    )

    desktop_plugin_root = tmp_path / "desktop-feature-plugins"
    desktop_plugin_root.mkdir()
    all_roots = [
        *packaged_builtin_plugin_roots(),
        packaged_cli_plugin_root(),
        desktop_plugin_root,
    ]

    assert (
        session_builtin_plugin_roots(all_roots, minimal_harness_prompt=False)
        == all_roots
    )
    assert session_builtin_plugin_roots(all_roots, minimal_harness_prompt=True) == [
        packaged_cli_plugin_root() / "herdr",
        desktop_plugin_root,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("opened_minimal", [False, True])
async def test_minimal_harness_prompt_stays_pinned_after_mid_session_growthbook_flip(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    opened_minimal: bool,
) -> None:
    """*Prepare*: A session context opened with `vibe_cli_minimal_harness_prompt`
    set to `opened_minimal`.
    *Do*: Flip the flag in the live GrowthBook layer and derive config again.
    *Assert*: Guidance and surface instructions keep the session-open value so
    they never split from the session's resolved plugins.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.protocol import SessionOptions
    from vibe.core.config.layers.growthbook import set_variants_and_reload

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    config_file = config_dir / "config.toml"
    cfg = tomllib.loads(config_file.read_text(encoding="utf-8"))
    cfg["enable_telemetry"] = True
    cfg["experiments"] = {"enable": True, "api_host": ""}
    config_file.write_text(tomli_w.dumps(cfg), encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    response = EvalResponse.model_validate({
        "features": {
            ExperimentName.MINIMAL_HARNESS_PROMPT.value: {
                "defaultValue": False,
                "rules": [{"force": opened_minimal}],
            }
        }
    })
    experiments_cache.store_cached_eval_response(orchestrator.config, response)

    process = HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path))
        )
        layer = context.config_orchestrator.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)
        await set_variants_and_reload(
            context.config_orchestrator,
            layer,
            {ExperimentName.MINIMAL_HARNESS_PROMPT.value: not opened_minimal},
        )
        derivation = context.derive(UnifiedSessionSettings())
    finally:
        await process.close()

    expected_guidance = "none" if opened_minimal else "stock"
    assert derivation.core_config.settings.prompts.guidance == expected_guidance
    assert ("### Surface:" in derivation.core_config.system_instructions) is (
        not opened_minimal
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("minimal", [False, True])
@pytest.mark.parametrize("headless", [False, True])
async def test_minimal_harness_prompt_omits_stock_guidance_surface_and_self_help_plugins(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    minimal: bool,
    headless: bool,
) -> None:
    """*Prepare*: Cached GrowthBook sets `vibe_cli_minimal_harness_prompt` to
    `minimal`.
    *Do*: Start a session and run one turn through the Unified app server.
    *Assert*: Headless always omits stock guidance, surface and self-help plugins.
    Interactive sessions follow the experiment.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_telemetry"] = True
    config["experiments"] = {"enable": True, "api_host": ""}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    response = EvalResponse.model_validate({
        "features": {
            ExperimentName.MINIMAL_HARNESS_PROMPT.value: {
                "defaultValue": False,
                "rules": [{"force": minimal}],
            }
        }
    })
    experiments_cache.store_cached_eval_response(orchestrator.config, response)

    recording = _RecordingModel()
    monkeypatch.setattr(EXECUTE_COMPLETION, recording)

    async with _client(process_services) as client:
        session_id = await _start_session(client, tmp_path, headless=headless)
        await _run_turn(client, session_id, "hi")

    (request,) = recording.agent_requests
    assert ("## Non-interactive run" in request.system) is headless
    assert ("### Surface:" in request.system) is (not (minimal or headless))
    assert ("## Autonomy and initiative" in request.system) is (
        not (minimal or headless)
    )
    assert ("vibe:vibe" in request.system) is (not (minimal or headless))
