"""The GenAI spans a target runtime Session exports through ProcessOtel."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import tomllib
from typing import Any, cast

import httpx
from mistralai.vibe.harness.runtime.genai import (
    AgentOperationFinished,
    AgentOperationStarted,
    ModelOperationFinished,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    until_idle,
)
from tests.stubs.process_services import FakeOrgConfigServer
from vibe.app_server import _otel, _target_genai_spans, _target_session_store
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ConfigWriteOpWire,
    ConfigWriteParams,
    SessionDeleteParams,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
    TurnStartResponse,
)
from vibe.core.config import OtelRedactionMode
from vibe.core.config.otel import OtelConfig
from vibe.core.tracing import DEFAULT_OTEL_ENDPOINT

pytestmark = pytest.mark.one_path

_ENDPOINT = "http://collector.test:4318"
_COMMAND = "echo secret-output > note.txt"
_EMAIL = "alice@example.com"


def _set_config(config_dir: Path, **settings: Any) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _configure_otel(
    process_services: ProcessServices,
    *,
    enable_telemetry: bool = True,
    enable_otel: bool = True,
    endpoint: str = _ENDPOINT,
    redaction: OtelRedactionMode = OtelRedactionMode.DEFAULT,
) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    process_services.otel.configure(
        OtelConfig(
            enable_telemetry=enable_telemetry,
            enable_otel=enable_otel,
            otel_endpoint=endpoint,
            otel_redaction=redaction,
        ),
        span_exporter=exporter,
    )
    return exporter


def _exported(
    process_services: ProcessServices, exporter: InMemorySpanExporter
) -> list[ReadableSpan]:
    if (facade := process_services.otel.facade) is not None:
        facade.flush()
    return list(exporter.get_finished_spans())


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@pytest_asyncio.fixture
async def connect(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[Callable[[], Any]]:
    clients: list[AppServerClient] = []

    async def open_client() -> AppServerClient:
        client = await connect_backend_contract_client(
            session_options=SessionOptions(),
            capabilities=ClientCapabilities(callback_kinds=["approval"]),
            process_services=process_services,
        )
        clients.append(client)
        return client

    yield open_client
    for client in clients:
        await client.close()


async def _start_session(client: AppServerClient, workspace: Path) -> str:
    workspace.mkdir()
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    return started.state.session.id


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text=text)]
            ),
        )
    )
    await until_idle(client, session_id)
    return started.turn.id


@pytest.fixture
def bash_then_done(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> Callable[..., None]:
    """Script the model to run ``command``, then answer ``Done``, for one Turn."""

    def script(command: str = _COMMAND) -> None:
        target_model.mock(
            side_effect=[
                backend_contract_mistral_response(
                    "",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": command}),
                            },
                        }
                    ],
                ),
                backend_contract_mistral_response("Done"),
            ]
        )

    return script


def _attribute_text(spans: Sequence[ReadableSpan]) -> str:
    return " ".join(
        str(value) for span in spans for value in (span.attributes or {}).values()
    )


def test_disabled_target_genai_spans_imports_no_otel_modules(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "from mistralai.vibe.harness.runtime.genai import AgentOperationStarted\n"
        "from vibe.app_server._otel import ProcessOtel\n"
        "from vibe.app_server._target_genai_spans import TargetGenAISpans\n"
        "from vibe.core.config import VibeConfigSchema\n"
        "from vibe.core.config.harness_files import init_harness_files_manager\n"
        "from vibe.core.config.otel import OtelConfig\n"
        "init_harness_files_manager('user')\n"
        "for enable_tel, enable_otel in ((True, False), (False, True)):\n"
        "    otel = ProcessOtel()\n"
        "    otel.configure(OtelConfig(enable_telemetry=enable_tel, enable_otel=enable_otel, otel_endpoint='http://collector.test:4318'))\n"
        "    cfg = VibeConfigSchema(enable_telemetry=enable_tel, enable_otel=enable_otel)\n"
        "    spans = TargetGenAISpans(lambda _sid: cfg, otel=otel)\n"
        "    assert spans.trace_parent(session_id='s', turn_id='t', agent_config=None) is None\n"
        "    spans.emit(AgentOperationStarted.model_construct(session_id='s', turn_id='t'))\n"
        "    otel.shutdown()\n"
        "loaded = [m for m in sys.modules if m.startswith(("
        "'opentelemetry.sdk', 'opentelemetry.exporter', 'mistralai.observability', "
        "'mistralai.vibe.harness.runtime.genai_telemetry_sink'))]\n"
        "assert not loaded, loaded\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, "VIBE_HOME": str(tmp_path)},
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.asyncio
async def test_each_turn_is_one_trace_of_agent_model_and_tool_spans(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    bash_then_done: Callable[[], None],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Both ``enable_telemetry`` and ``enable_otel`` export one trace per Turn."""
    exporter = _configure_otel(process_services, redaction=OtelRedactionMode.NONE)
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction="none",
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()

    first = await _run_turn(client, session_id, f"secret-prompt {_EMAIL}")
    target_model.mock(return_value=backend_contract_mistral_response("Again"))
    second = await _run_turn(client, session_id, "second-prompt")

    spans = _exported(process_services, exporter)
    traces: dict[int, list[ReadableSpan]] = {}
    for span in spans:
        assert span.context is not None
        traces.setdefault(span.context.trace_id, []).append(span)
    assert len(traces) == 2
    turns: dict[str, list[str]] = {}
    for trace_spans in traces.values():
        [agent] = [s for s in trace_spans if s.name == "invoke_agent mistral-vibe"]
        assert agent.parent is None
        assert agent.resource.attributes["service.name"] == "mistral-vibe"
        assert agent.attributes is not None
        assert agent.attributes["gen_ai.conversation.id"] == session_id
        assert agent.context is not None
        for child in trace_spans:
            if child is not agent:
                assert child.parent is not None
                assert child.parent.span_id == agent.context.span_id
        turns[str(agent.attributes["mistral.turn.id"])] = sorted(
            span.name for span in trace_spans
        )
    assert turns == {
        first: sorted([
            "invoke_agent mistral-vibe",
            "chat mistral-vibe-cli-latest",
            "chat mistral-vibe-cli-latest",
            "execute_tool file_system.bash",
        ]),
        second: sorted(["invoke_agent mistral-vibe", "chat mistral-vibe-cli-latest"]),
    }
    text = _attribute_text(spans)
    for content in ("secret-prompt", _EMAIL, "secret-output", "Done", "Again"):
        assert content in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("redaction", "kept", "removed"),
    [
        (OtelRedactionMode.NONE, ["mail", _EMAIL], []),
        (OtelRedactionMode.DEFAULT, ["mail"], [_EMAIL]),
        (OtelRedactionMode.STRICT, [], ["mail", _EMAIL]),
    ],
)
async def test_otel_redaction_applies_to_what_is_exported(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    bash_then_done: Callable[..., None],
    redaction: OtelRedactionMode,
    kept: list[str],
    removed: list[str],
) -> None:
    """Process-level redaction covers prompts, tool args/results, and system instructions."""
    exporter = _configure_otel(process_services, redaction=redaction)
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction=redaction.value,
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done(f"echo mail {_EMAIL}")

    await _run_turn(client, session_id, f"mail {_EMAIL}")

    spans = _exported(process_services, exporter)
    assert {span.name for span in spans} == {
        "invoke_agent mistral-vibe",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
    }
    tool_spans = [span for span in spans if span.name.startswith("execute_tool")]
    for text in (_attribute_text(spans), _attribute_text(tool_spans)):
        for word in kept:
            assert word in text
        for word in removed:
            assert word not in text
    chat_spans = [span for span in spans if span.name.startswith("chat ")]
    sys_instructions = [
        (span.attributes or {}).get("gen_ai.system_instructions")
        for span in chat_spans
        if "gen_ai.system_instructions" in (span.attributes or {})
    ]
    assert sys_instructions
    if redaction is OtelRedactionMode.STRICT:
        assert all(value == "[REDACTED]" for value in sys_instructions)
    else:
        assert all(value != "[REDACTED]" for value in sys_instructions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_enable_telemetry", "user_enable_otel", "admin_toml"),
    [
        (False, True, None),
        (True, False, None),
        (True, True, "enable_otel = false\n"),
        (True, True, "enable_telemetry = false\n"),
    ],
    ids=[
        "user_telemetry_off",
        "user_otel_off",
        "live_admin_otel_off",
        "live_admin_telemetry_off",
    ],
)
async def test_nothing_is_exported_when_session_disables_otel(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
    user_enable_telemetry: bool,
    user_enable_otel: bool,
    admin_toml: str | None,
) -> None:
    """Per-Session gating blocks export when user config or live admin turns either setting off."""
    exporter = _configure_otel(process_services)
    _set_config(
        config_dir,
        enable_telemetry=user_enable_telemetry,
        enable_otel=user_enable_otel,
        otel_endpoint=_ENDPOINT,
    )
    if admin_toml is not None:
        monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
        org_server.serve(admin_toml)
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()

    await _run_turn(client, session_id, "secret-prompt")

    assert _exported(process_services, exporter) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("setting_path", ["/enable_otel", "/enable_telemetry"])
async def test_turning_otel_off_during_a_session_stops_its_export(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    setting_path: str,
) -> None:
    exporter = _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    first = await _run_turn(client, session_id, "first-prompt")

    await client.request(
        "config/write",
        ConfigWriteParams(
            session_id=session_id,
            ops=[
                ConfigWriteOpWire(
                    op="set", path=setting_path, value=False, target_layer="overrides"
                )
            ],
        ),
    )
    await _run_turn(client, session_id, "second-prompt")

    spans = _exported(process_services, exporter)
    assert {str((span.attributes or {})["mistral.turn.id"]) for span in spans} == {
        first
    }
    assert "second-prompt" not in _attribute_text(spans)


@pytest.mark.asyncio
async def test_events_of_a_traced_turn_are_dropped_once_its_session_stops_exporting(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    delivered: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def recording(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        delivered.append((self, event))
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", recording)
    exporter = _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "first-prompt")
    exported = len(_exported(process_services, exporter))
    await client.request(
        "config/write",
        ConfigWriteParams(
            session_id=session_id,
            ops=[
                ConfigWriteOpWire(
                    op="set", path="/enable_otel", value=False, target_layer="overrides"
                )
            ],
        ),
    )

    for spans, event in list(delivered):
        emit(spans, event)

    assert exported == 4
    assert len(_exported(process_services, exporter)) == exported


@pytest.mark.asyncio
async def test_a_model_call_ending_after_otel_is_turned_off_is_not_exported(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    held: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, ModelOperationFinished):
            held.append((self, event))
            return
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
    exporter = _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    await client.request(
        "config/write",
        ConfigWriteParams(
            session_id=session_id,
            ops=[
                ConfigWriteOpWire(
                    op="set", path="/enable_otel", value=False, target_layer="overrides"
                )
            ],
        ),
    )

    for spans, event in held:
        emit(spans, event)

    assert len(held) == 2
    assert sorted(span.name for span in _exported(process_services, exporter)) == [
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]
    sink = held[0][0]._sink
    assert sink is not None
    assert sink._model_spans == {}


@pytest.mark.asyncio
async def test_a_turn_still_running_when_its_session_leaves_keeps_exporting(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[..., None],
) -> None:
    stores: list[_target_session_store.TargetSessionStore] = []
    init = _target_session_store.TargetSessionStore.__init__

    def recording_init(
        self: _target_session_store.TargetSessionStore, *args: Any, **kwargs: Any
    ) -> None:
        init(self, *args, **kwargs)
        stores.append(self)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "__init__", recording_init
    )
    held: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, ModelOperationFinished | AgentOperationFinished):
            held.append((self, event))
            return
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
    exporter = _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    [store] = stores

    store._forget(session_id)
    for spans, event in held:
        emit(spans, event)

    assert len(held) == 3
    assert sorted(span.name for span in _exported(process_services, exporter)) == [
        "chat mistral-vibe-cli-latest",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]
    assert session_id not in held[0][0]._left


@pytest.mark.asyncio
async def test_a_turn_started_before_its_session_leaves_keeps_exporting(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[..., None],
) -> None:
    stores: list[_target_session_store.TargetSessionStore] = []
    init = _target_session_store.TargetSessionStore.__init__

    def recording_init(
        self: _target_session_store.TargetSessionStore, *args: Any, **kwargs: Any
    ) -> None:
        init(self, *args, **kwargs)
        stores.append(self)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "__init__", recording_init
    )
    held: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, AgentOperationStarted):
            emit(self, event)
            return
        held.append((self, event))

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
    exporter = _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    [store] = stores

    store._forget(session_id)
    for spans, event in held:
        emit(spans, event)

    assert sorted(span.name for span in _exported(process_services, exporter)) == [
        "chat mistral-vibe-cli-latest",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]


@pytest.mark.asyncio
async def test_a_turn_the_runtime_never_ran_does_not_keep_its_session(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    stores: list[_target_session_store.TargetSessionStore] = []
    init = _target_session_store.TargetSessionStore.__init__

    def recording_init(
        self: _target_session_store.TargetSessionStore, *args: Any, **kwargs: Any
    ) -> None:
        init(self, *args, **kwargs)
        stores.append(self)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "__init__", recording_init
    )
    _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(client, session_id, "first-prompt")
    [store] = stores
    spans = store._genai_spans
    assert (
        spans.trace_parent(
            session_id=session_id, turn_id="never-run", agent_config=cast(Any, None)
        )
        is not None
    )

    store._forget(session_id)

    assert session_id not in spans._left
    assert session_id not in spans._running


@pytest.mark.asyncio
async def test_a_deleted_session_leaves_no_model_span_in_the_sink(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    held: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, ModelOperationFinished):
            held.append((self, event))
            return
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
    _configure_otel(process_services)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    sink = held[0][0]._sink
    assert sink is not None
    assert len(sink._model_spans) == len(held) == 2

    await client.request("session/delete", SessionDeleteParams(session_id=session_id))

    assert sink._model_spans == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_endpoint", "expected_desired"),
    [
        ("http://other-collector.test:4318", "http://other-collector.test:4318"),
        ("", DEFAULT_OTEL_ENDPOINT),
    ],
    ids=["custom_to_custom", "custom_to_default"],
)
async def test_endpoint_mismatch_warns_once_and_exports_to_process_destination(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    caplog: pytest.LogCaptureFixture,
    session_endpoint: str,
    expected_desired: str,
) -> None:
    """Effective ``otel_endpoint`` differing from ``ProcessOtel`` warns once and still exports."""
    exporter = _configure_otel(process_services, endpoint=_ENDPOINT)
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=session_endpoint,
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    with caplog.at_level("WARNING", logger="vibe"):
        first = await _run_turn(client, session_id, "first-prompt")
        second = await _run_turn(client, session_id, "second-prompt")

    spans = _exported(process_services, exporter)
    assert {str((span.attributes or {})["mistral.turn.id"]) for span in spans} == {
        first,
        second,
    }
    warnings = [
        record.getMessage()
        for record in caplog.records
        if session_id in record.getMessage()
        and expected_desired in record.getMessage()
        and _ENDPOINT in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "restart" in warnings[0].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("process_redaction", "session_redaction"),
    [
        (OtelRedactionMode.NONE, OtelRedactionMode.DEFAULT),
        (OtelRedactionMode.DEFAULT, OtelRedactionMode.STRICT),
    ],
    ids=["none_to_default", "default_to_strict"],
)
async def test_stricter_session_redaction_warns_once_and_skips_export(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    caplog: pytest.LogCaptureFixture,
    process_redaction: OtelRedactionMode,
    session_redaction: OtelRedactionMode,
) -> None:
    """A Session requesting stricter ``otel_redaction`` than ``ProcessOtel`` warns once and does not export."""
    exporter = _configure_otel(
        process_services, endpoint=_ENDPOINT, redaction=process_redaction
    )
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction=session_redaction.value,
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    with caplog.at_level("WARNING", logger="vibe"):
        await _run_turn(client, session_id, f"secret {_EMAIL}")
        await _run_turn(client, session_id, "second-prompt")

    assert _exported(process_services, exporter) == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if session_id in record.getMessage()
        and "otel_redaction" in record.getMessage()
        and session_redaction.value in record.getMessage()
        and process_redaction.value in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "restart" in warnings[0].lower()


@pytest.mark.asyncio
async def test_looser_session_redaction_warns_once_and_exports_with_process_redaction(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Session requesting looser ``otel_redaction`` warns once without masking endpoint warnings and exports under process redaction."""
    other_endpoint = "http://other-collector.test:4318"
    exporter = _configure_otel(
        process_services, endpoint=_ENDPOINT, redaction=OtelRedactionMode.DEFAULT
    )
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=other_endpoint,
        otel_redaction=OtelRedactionMode.NONE.value,
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    with caplog.at_level("WARNING", logger="vibe"):
        first = await _run_turn(client, session_id, f"mail {_EMAIL}")
        second = await _run_turn(client, session_id, "second-prompt")

    spans = _exported(process_services, exporter)
    assert {str((span.attributes or {})["mistral.turn.id"]) for span in spans} == {
        first,
        second,
    }
    text = _attribute_text(spans)
    assert "mail" in text
    assert _EMAIL not in text
    redaction_warnings = [
        record.getMessage()
        for record in caplog.records
        if session_id in record.getMessage()
        and "otel_redaction" in record.getMessage()
        and "none" in record.getMessage()
        and "default" in record.getMessage()
    ]
    endpoint_warnings = [
        record.getMessage()
        for record in caplog.records
        if session_id in record.getMessage()
        and other_endpoint in record.getMessage()
        and _ENDPOINT in record.getMessage()
    ]
    assert len(redaction_warnings) == 1
    assert "restart" in redaction_warnings[0].lower()
    assert len(endpoint_warnings) == 1


@pytest.mark.asyncio
async def test_turn_during_in_flight_configure_does_not_warn_or_poison_warned(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Turn starting while ``ProcessOtel._configure`` is in flight emits no false
    restart warning and does not poison ``_warned`` for subsequent real mismatches.
    """
    other_endpoint = "http://other-collector.test:4318"
    exporter = InMemorySpanExporter()
    entered, release = threading.Event(), threading.Event()
    orig_create = _otel._create_observability

    def gated_create(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10.0)
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(_otel, "_create_observability", gated_create)
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=other_endpoint,
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    cfg_task = asyncio.create_task(
        asyncio.to_thread(
            process_services.otel.configure,
            OtelConfig(
                enable_otel=True,
                otel_endpoint=_ENDPOINT,
                otel_redaction=OtelRedactionMode.DEFAULT,
            ),
            span_exporter=exporter,
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 10.0)
        assert not process_services.otel.configured

        with caplog.at_level("WARNING", logger="vibe"):
            await _run_turn(client, session_id, "in-flight-prompt")
            assert not [
                record for record in caplog.records if session_id in record.getMessage()
            ]
            assert _exported(process_services, exporter) == []

            release.set()
            await cfg_task
            assert process_services.otel.configured and process_services.otel.enabled

            second = await _run_turn(client, session_id, "post-configure-prompt")
            third = await _run_turn(client, session_id, "third-prompt")
    finally:
        release.set()
        if not cfg_task.done():
            await cfg_task

    spans = _exported(process_services, exporter)
    assert {str((span.attributes or {})["mistral.turn.id"]) for span in spans} == {
        second,
        third,
    }
    mismatch_warnings = [
        record.getMessage()
        for record in caplog.records
        if session_id in record.getMessage()
        and other_endpoint in record.getMessage()
        and _ENDPOINT in record.getMessage()
    ]
    assert len(mismatch_warnings) == 1
    assert "restart" in mismatch_warnings[0].lower()
    assert not [
        record
        for record in caplog.records
        if "disabled at process startup" in record.getMessage()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("startup_telemetry", "startup_otel"),
    [(True, False), (False, True)],
    ids=["otel_off", "telemetry_off"],
)
async def test_startup_off_warns_once_when_session_enables_otel(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    caplog: pytest.LogCaptureFixture,
    startup_telemetry: bool,
    startup_otel: bool,
) -> None:
    """When OTel was off at startup, a Session enabling tracing warns once."""
    exporter = _configure_otel(
        process_services, enable_telemetry=startup_telemetry, enable_otel=startup_otel
    )
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    with caplog.at_level("WARNING", logger="vibe"):
        await _run_turn(client, session_id, "first-prompt")
        await _run_turn(client, session_id, "second-prompt")

    assert _exported(process_services, exporter) == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if session_id in record.getMessage()
        and "disabled at process startup" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "restart" in warnings[0].lower()


@pytest.mark.asyncio
async def test_a_subagents_turn_joins_the_trace_of_the_spawn_that_started_it(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    exporter = _configure_otel(process_services, redaction=OtelRedactionMode.NONE)
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction="none",
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")

    def answer(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        if any("child task" in str(item.get("content")) for item in messages):
            return backend_contract_mistral_response("child-answer")
        if any(item.get("role") == "tool" for item in messages):
            return backend_contract_mistral_response("delegated")
        code = (
            'return await tools.agents.spawn({instructions:"You help.",'
            'name:"helper",message:"child task"});'
        )
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({"code": code}),
                    },
                }
            ],
        )

    target_model.mock(side_effect=answer)

    await _run_turn(client, session_id, "delegate")
    waited = await client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )

    assert waited["settled"] is True
    spans = _exported(process_services, exporter)
    agents = [span for span in spans if span.name.startswith("invoke_agent")]
    assert len(agents) == 2
    assert len({span.context.trace_id for span in agents if span.context}) == 1
    assert "child-answer" in _attribute_text(spans)


@pytest.mark.asyncio
async def test_a_subagents_turn_running_when_its_root_leaves_keeps_exporting(
    connect: Callable[[], Any],
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores: list[_target_session_store.TargetSessionStore] = []
    init = _target_session_store.TargetSessionStore.__init__

    def recording_init(
        self: _target_session_store.TargetSessionStore, *args: Any, **kwargs: Any
    ) -> None:
        init(self, *args, **kwargs)
        stores.append(self)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "__init__", recording_init
    )
    exporter = _configure_otel(process_services, redaction=OtelRedactionMode.NONE)
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction="none",
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        if any("child task" in str(item.get("content")) for item in messages):
            return backend_contract_gated_mistral_response(
                "child-answer", started=child_started, release=child_release
            )
        if any(item.get("role") == "tool" for item in messages):
            return backend_contract_mistral_response("delegated")
        code = (
            'return await tools.agents.spawn({instructions:"You help.",'
            'name:"helper",message:"child task"});'
        )
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({"code": code}),
                    },
                }
            ],
        )

    target_model.mock(side_effect=answer)
    await _run_turn(client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    [store] = stores
    spans = store._genai_spans

    store._forget(session_id)
    child_release.set()
    async with asyncio.timeout(10):
        while session_id in spans._running:
            await asyncio.sleep(0.05)

    exported = _exported(process_services, exporter)
    agents = [span for span in exported if span.name.startswith("invoke_agent")]
    assert len(agents) == 2
    assert len({span.context.trace_id for span in agents if span.context}) == 1
    assert "child-answer" in _attribute_text(exported)
    assert session_id not in spans._left
