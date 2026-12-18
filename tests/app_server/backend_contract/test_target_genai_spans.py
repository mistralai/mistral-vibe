"""The GenAI spans a target runtime Session exports when the user turns them on."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
import json
from pathlib import Path
import threading
import time
import tomllib
from typing import Any, cast

import httpx
from mistralai.observability.otel import observability
from mistralai.vibe.harness.runtime.genai import (
    AgentOperationFinished,
    AgentOperationStarted,
    ModelOperationFinished,
)
from opentelemetry.exporter.otlp.proto.http import trace_exporter
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    until_idle,
)
from vibe.app_server import _target_genai_spans, _target_session_store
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
    SessionResumeParams,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
    TurnStartResponse,
)

pytestmark = pytest.mark.one_path

_ENDPOINT = "http://collector.test:4318"
_COMMAND = "echo secret-output > note.txt"
_EMAIL = "alice@example.com"


class _Collector(SpanExporter):
    """Stands in for the OTLP exporter: keeps what it would send."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.spans: list[ReadableSpan] = []

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _new_process(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A span pipeline not built yet, as in a new app server process."""
    monkeypatch.setattr(
        _target_genai_spans, "_PROCESS", _target_genai_spans._ProcessSpans()
    )
    yield
    observability.shutdown()


@pytest.fixture(autouse=True)
def collectors(monkeypatch: pytest.MonkeyPatch) -> list[_Collector]:
    """Each OTLP span exporter Vibe builds from now on.

    Autouse: a real exporter retries the unreachable ``_ENDPOINT`` with backoff
    until the teardown's shutdown, which then eats most of the test's timeout.
    """
    built: list[_Collector] = []

    def build(**kwargs: Any) -> _Collector:
        collector = _Collector(**kwargs)
        built.append(collector)
        return collector

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", build)
    return built


def _set_config(config_dir: Path, **settings: Any) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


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


def _exported(collectors: list[_Collector]) -> list[ReadableSpan]:
    observability.flush()
    return [span for collector in collectors for span in collector.spans]


def _attribute_text(spans: Sequence[ReadableSpan]) -> str:
    return " ".join(
        str(value) for span in spans for value in (span.attributes or {}).values()
    )


@pytest.mark.asyncio
async def test_each_turn_is_one_trace_of_agent_model_and_tool_spans(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    bash_then_done: Callable[[], None],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: Both settings on, a custom ``otel_endpoint``, no redaction,
        and a model that runs ``bash`` then answers, then answers at once.
    *Do*: Run two Turns in one target Session.
    *Assert*: The spans go to the endpoint, as ``mistral-vibe``; each Turn is
        one trace whose ``invoke_agent mistral-vibe`` span parents its ``chat``
        and ``execute_tool`` spans, which carry the prompt, an email address in
        it as written, the command and the answer.
    """
    # Prepare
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

    # Do
    first = await _run_turn(client, session_id, f"secret-prompt {_EMAIL}")
    target_model.mock(return_value=backend_contract_mistral_response("Again"))
    second = await _run_turn(client, session_id, "second-prompt")

    # Assert
    spans = _exported(collectors)
    assert [collector.kwargs["endpoint"] for collector in collectors] == [
        f"{_ENDPOINT}/v1/traces"
    ]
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
        ("none", ["mail", _EMAIL], []),
        ("default", ["mail"], [_EMAIL]),
        ("strict", [], ["mail", _EMAIL]),
    ],
)
async def test_otel_redaction_applies_to_what_is_exported(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    bash_then_done: Callable[..., None],
    redaction: str,
    kept: list[str],
    removed: list[str],
) -> None:
    """*Prepare*: Both settings on, with ``otel_redaction`` set.
    *Do*: Run a Turn whose prompt holds an email address, and whose ``bash``
        call echoes it, so the tool's arguments and result hold it too.
    *Assert*: ``none`` keeps both, in every span and in the ``execute_tool``
        span on its own; ``default`` removes the address and keeps the words;
        ``strict`` removes the prompt, the command and its output.
    """
    # Prepare
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction=redaction,
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done(f"echo mail {_EMAIL}")

    # Do
    await _run_turn(client, session_id, f"mail {_EMAIL}")

    # Assert
    spans = _exported(collectors)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [
        {"enable_telemetry": False, "enable_otel": True},
        {"enable_telemetry": True, "enable_otel": False},
    ],
    ids=["telemetry_off", "otel_off"],
)
async def test_nothing_is_exported_with_either_setting_off(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    bash_then_done: Callable[[], None],
    settings: dict[str, bool],
) -> None:
    """*Prepare*: One of ``enable_telemetry`` and ``enable_otel`` off.
    *Do*: Run a Turn that calls a tool.
    *Assert*: No exporter is built, so nothing leaves the process.
    """
    # Prepare
    _set_config(config_dir, otel_endpoint=_ENDPOINT, **settings)
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()

    # Do
    await _run_turn(client, session_id, "secret-prompt")

    # Assert
    assert collectors == []


@pytest.mark.asyncio
async def test_turning_otel_off_during_a_session_stops_its_export(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session with both settings on that ran one Turn.
    *Do*: Turn ``enable_otel`` off in the Session's config, then run a Turn.
    *Assert*: Only the first Turn is exported.
    """
    # Prepare
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    first = await _run_turn(client, session_id, "first-prompt")

    # Do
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
    await _run_turn(client, session_id, "second-prompt")

    # Assert
    spans = _exported(collectors)
    assert {str((span.attributes or {})["mistral.turn.id"]) for span in spans} == {
        first
    }
    assert "second-prompt" not in _attribute_text(spans)


@pytest.mark.asyncio
async def test_events_of_a_traced_turn_are_dropped_once_its_session_stops_exporting(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    """*Prepare*: A target Session with both settings on that ran a traced Turn,
        whose span events were recorded, then turned ``enable_otel`` off.
    *Do*: Deliver the recorded events again, as a Turn traced before the
        change, such as one a stopped process left running, delivers its last
        ones.
    *Assert*: None of them is exported.
    """
    # Prepare
    delivered: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def recording(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        delivered.append((self, event))
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", recording)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "first-prompt")
    exported = len(_exported(collectors))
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

    # Do
    for spans, event in list(delivered):
        emit(spans, event)

    # Assert
    assert exported == 4
    assert len(_exported(collectors)) == exported


@pytest.mark.asyncio
async def test_a_model_call_ending_after_otel_is_turned_off_is_not_exported(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    """*Prepare*: A target Session with both settings on, whose model calls'
        ends are held back during a Turn, so they are still in flight when it
        turns ``enable_otel`` off.
    *Do*: Deliver the held ends.
    *Assert*: Their ``chat`` spans, which would carry the prompt and the
        answer, are not exported, and the sink no longer holds them; the
        Turn's tool and agent spans were exported.
    """
    # Prepare
    held: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, ModelOperationFinished):
            held.append((self, event))
            return
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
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

    # Do
    for spans, event in held:
        emit(spans, event)

    # Assert
    assert len(held) == 2
    assert sorted(span.name for span in _exported(collectors)) == [
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]
    sink = _target_genai_spans._PROCESS.built
    assert sink is not None
    assert sink._model_spans == {}


@pytest.mark.asyncio
async def test_a_turn_still_running_when_its_session_leaves_keeps_exporting(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[..., None],
) -> None:
    """*Prepare*: A target Session with both settings on, whose model calls'
        ends and agent span end are held back during a Turn, so the Turn is
        still running.
    *Do*: The store forgets the Session, as when its view shuts down while the
        target manager carries on the Turn; then deliver the held ends.
    *Assert*: The Turn's ``chat`` and agent spans are exported with its tool
        span, and the Session's destination goes once the Turn has ended.
    """
    # Prepare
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
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    [store] = stores

    # Do
    store._forget(session_id)
    for spans, event in held:
        emit(spans, event)

    # Assert
    assert len(held) == 3
    assert sorted(span.name for span in _exported(collectors)) == [
        "chat mistral-vibe-cli-latest",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]
    assert session_id not in held[0][0]._destinations


@pytest.mark.asyncio
async def test_a_turn_started_before_its_session_leaves_keeps_exporting(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[..., None],
) -> None:
    """*Prepare*: A target Session with both settings on, whose Turn's span
        events are all held back, so only its start has reached the spans.
    *Do*: The store forgets the Session, as when its view shuts down right
        after the runtime accepts the Turn; then deliver the held events.
    *Assert*: The whole Turn is exported: both ``chat`` spans, the tool span
        and the agent span.
    """
    # Prepare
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
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    [store] = stores

    # Do
    store._forget(session_id)
    for spans, event in held:
        emit(spans, event)

    # Assert
    assert sorted(span.name for span in _exported(collectors)) == [
        "chat mistral-vibe-cli-latest",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]


@pytest.mark.asyncio
async def test_a_turn_the_runtime_never_ran_does_not_keep_its_session(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session with both settings on that ran a Turn, and
        a trace parent given for another Turn that never runs, as for a
        ``turn/start`` the runtime refuses.
    *Do*: The store forgets the Session.
    *Assert*: Its destination goes at once: no Turn of it is running.
    """
    # Prepare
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

    # Do
    store._forget(session_id)

    # Assert
    assert session_id not in spans._destinations
    assert session_id not in spans._left


@pytest.mark.asyncio
async def test_a_deleted_session_leaves_no_model_span_in_the_sink(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    """*Prepare*: A target Session with both settings on, whose model calls'
        ends are held back during a Turn, as if they never arrive.
    *Do*: Delete the Session.
    *Assert*: The sink no longer holds the calls' ``chat`` spans, nor their
        prompts.
    """
    # Prepare
    held: list[Any] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, ModelOperationFinished):
            held.append(event)
            return
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    sink = _target_genai_spans._PROCESS.built
    assert sink is not None
    assert len(sink._model_spans) == len(held) == 2

    # Do
    await client.request("session/delete", SessionDeleteParams(session_id=session_id))

    # Assert
    assert sink._model_spans == {}


@pytest.mark.asyncio
async def test_a_reopen_keeps_exporting_the_turn_its_earlier_open_left_running(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
) -> None:
    """*Prepare*: A target Session with both settings on, whose model calls'
        ends are held back during a Turn, as if still in flight.
    *Do*: Resume the Session from the same client, delivering the held ends
        while the reopen reads its destination (off the event loop).
    *Assert*: The Turn's ``chat`` spans are exported with its tool and agent
        spans: the settings did not change.
    """
    # Prepare
    held: list[tuple[_target_genai_spans.TargetGenAISpans, Any]] = []
    emit = _target_genai_spans.TargetGenAISpans.emit

    def holding(self: _target_genai_spans.TargetGenAISpans, event: Any) -> None:
        if isinstance(event, ModelOperationFinished):
            held.append((self, event))
            return
        emit(self, event)

    monkeypatch.setattr(_target_genai_spans.TargetGenAISpans, "emit", holding)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")
    admit = _target_genai_spans._ProcessSpans.admit

    def admit_while_running(self: _target_genai_spans._ProcessSpans, *args: Any) -> Any:
        for spans, event in held:
            emit(spans, event)
        return admit(self, *args)

    monkeypatch.setattr(_target_genai_spans._ProcessSpans, "admit", admit_while_running)

    # Do
    await client.request("session/resume", SessionResumeParams(session_id=session_id))

    # Assert
    assert len(held) == 2
    assert sorted(span.name for span in _exported(collectors)) == [
        "chat mistral-vibe-cli-latest",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]


@pytest.mark.asyncio
async def test_a_provider_change_keeps_a_custom_collector_exporting(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session exporting to ``otel_endpoint``.
    *Do*: Change the Mistral provider's API key variable in its config, then
        run a Turn.
    *Assert*: The Turn is exported: a custom collector does not use the
        provider.
    """
    # Prepare
    monkeypatch.setenv("OTHER_MISTRAL_API_KEY", "other-key")
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    session_id = await _start_session(client, tmp_path / "workspace")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await client.request(
        "config/write",
        ConfigWriteParams(
            session_id=session_id,
            ops=[
                ConfigWriteOpWire(
                    op="set",
                    path="/providers",
                    value=[
                        {
                            "name": "mistral",
                            "api_base": "https://api.mistral.ai/v1",
                            "api_key_env_var": "OTHER_MISTRAL_API_KEY",
                            "backend": "mistral",
                        }
                    ],
                    target_layer="overrides",
                )
            ],
        ),
    )
    turn = await _run_turn(client, session_id, "after-the-change")

    # Assert
    spans = _exported(collectors)
    assert {str((span.attributes or {})["mistral.turn.id"]) for span in spans} == {turn}


@pytest.mark.asyncio
async def test_a_session_whose_destination_differs_from_the_first_is_not_exported(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session exporting with ``otel_redaction = "none"``.
    *Do*: Open a second Session whose config asks for ``strict`` redaction to
        another endpoint, and run a Turn in it.
    *Assert*: The process exports only the first Session's Turn, through the
        one exporter its config named: the second's prompt never leaves.
    """
    # Prepare
    _set_config(
        config_dir,
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint=_ENDPOINT,
        otel_redaction="none",
    )
    first_client = await connect()
    first = await _start_session(first_client, tmp_path / "first")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(first_client, first, "first-prompt")

    # Do
    _set_config(
        config_dir,
        otel_endpoint="http://other-collector.test:4318",
        otel_redaction="strict",
    )
    second_client = await connect()
    second = await _start_session(second_client, tmp_path / "second")
    await _run_turn(second_client, second, "second-prompt")

    # Assert
    spans = _exported(collectors)
    assert [collector.kwargs["endpoint"] for collector in collectors] == [
        f"{_ENDPOINT}/v1/traces"
    ]
    assert {
        str((span.attributes or {})["gen_ai.conversation.id"]) for span in spans
    } == {first}
    assert "second-prompt" not in _attribute_text(spans)


@pytest.mark.asyncio
async def test_sessions_after_a_failed_export_setup_say_why_they_are_not_traced(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: Both settings on, and an OpenTelemetry pipeline whose build
        fails for the first target Session.
    *Do*: Open a second target Session.
    *Assert*: The log names the second Session as not exported, with why.
    """

    # Prepare
    def failing_build(*args: object) -> object:
        raise RuntimeError("no exporter")

    monkeypatch.setattr(_target_genai_spans, "_build_sink", failing_build)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    await _start_session(client, tmp_path / "first")

    # Do
    with caplog.at_level("WARNING", logger="vibe"):
        second = await _start_session(client, tmp_path / "second")

    # Assert
    assert any(
        second in record.getMessage()
        and "setting up OpenTelemetry export failed earlier" in record.getMessage()
        for record in caplog.records
    )


class _Failing(_Collector):
    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        raise ConnectionError("collector down")


class _Stuck(_Collector):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.release = threading.Event()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.release.wait(timeout=30)
        return SpanExportResult.FAILURE


@pytest.mark.asyncio
@pytest.mark.parametrize("exporter", [_Failing, _Stuck], ids=["failing", "stuck"])
async def test_a_failing_or_stuck_exporter_never_affects_the_session(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bash_then_done: Callable[[], None],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    exporter: type[_Collector],
) -> None:
    """*Prepare*: Both settings on, an exporter that raises or never returns,
        and a Turn that called a tool.
    *Do*: Flush the spans, as closing the store does, then run another Turn.
    *Assert*: The flush gives up after its limit, and both Turns answer.
    """
    # Prepare
    built: list[_Collector] = []

    def build(**kwargs: Any) -> _Collector:
        built.append(exporter(**kwargs))
        return built[-1]

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", build)
    monkeypatch.setattr(_target_genai_spans, "_FLUSH_TIMEOUT_SECONDS", 0.5)
    _set_config(
        config_dir, enable_telemetry=True, enable_otel=True, otel_endpoint=_ENDPOINT
    )
    client = await connect()
    workspace = tmp_path / "workspace"
    session_id = await _start_session(client, workspace)
    bash_then_done()
    await _run_turn(client, session_id, "secret-prompt")

    try:
        # Do
        started = time.monotonic()
        await asyncio.to_thread(
            _target_genai_spans.TargetGenAISpans(lambda _session_id: None).flush
        )
        flush_seconds = time.monotonic() - started
        target_model.mock(return_value=backend_contract_mistral_response("Again"))
        started = time.monotonic()
        await _run_turn(client, session_id, "second-prompt")
        turn_seconds = time.monotonic() - started

        # Assert
        assert len(built) == 1
        assert flush_seconds < 5
        assert turn_seconds < 5
        assert target_model.call_count == 3
        assert (workspace / "note.txt").read_text().strip() == "secret-output"
    finally:
        for stuck in built:
            if isinstance(stuck, _Stuck):
                stuck.release.set()


@pytest.mark.asyncio
async def test_a_subagents_turn_joins_the_trace_of_the_spawn_that_started_it(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: Both settings on, and a model whose root program spawns a
        subagent that answers ``child-answer``.
    *Do*: Run the root's Turn and wait for the subagent.
    *Assert*: The subagent's agent and ``chat`` spans are exported in the
        root Turn's trace, under the root's conversation.
    """
    # Prepare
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

    # Do
    await _run_turn(client, session_id, "delegate")
    waited = await client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )

    # Assert
    assert waited["settled"] is True
    spans = _exported(collectors)
    agents = [span for span in spans if span.name.startswith("invoke_agent")]
    assert len(agents) == 2
    assert len({span.context.trace_id for span in agents if span.context}) == 1
    assert "child-answer" in _attribute_text(spans)


@pytest.mark.asyncio
async def test_a_subagents_turn_running_when_its_root_leaves_keeps_exporting(
    connect: Callable[[], Any],
    config_dir: Path,
    tmp_path: Path,
    collectors: list[_Collector],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Both settings on, and a root whose program spawns a
        subagent whose model call is held back.
    *Do*: The store forgets the root while the subagent's Turn runs, then the
        subagent's model call ends.
    *Assert*: The subagent's agent span is exported in the root's trace, and
        the root's export state goes once that Turn has ended.
    """
    # Prepare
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

    # Do
    store._forget(session_id)
    child_release.set()
    async with asyncio.timeout(10):
        while session_id in spans._running:
            await asyncio.sleep(0.05)

    # Assert
    exported = _exported(collectors)
    agents = [span for span in exported if span.name.startswith("invoke_agent")]
    assert len(agents) == 2
    assert len({span.context.trace_id for span in agents if span.context}) == 1
    assert "child-answer" in _attribute_text(exported)
    assert session_id not in spans._left
