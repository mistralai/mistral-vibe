from __future__ import annotations

import subprocess
import sys

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
import pytest

from mistralai_vibe_local_harness import protocol as proto
from mistralai_vibe_local_harness.vibe import _genai_spans as genai_spans
from mistralai_vibe_local_harness.vibe._storage import ApprovalDecisionV1
from tests.app_server.backend_contract import conftest as backend_contract
from tests.stubs.process_services import fake_process_services
from vibe.app_server import protocol as app_protocol
from vibe.app_server._local_genai_spans import MAX_SPAN_CONTENT_CHARS, LocalGenAISpans
from vibe.app_server._otel import ProcessOtel
from vibe.app_server.models import ContentBlock, TextContentBlock
from vibe.core.config.otel import OtelConfig, OtelRedactionMode as Redaction
from vibe.core.config.vibe_schema import VibeConfigSchema

pytestmark = pytest.mark.one_path
_ENDPOINT = "http://collector.test:4318"
_USAGE = proto.RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2)
_TEXT = proto.RustTextContentBlock
_SUCCESS = proto.RustToolSuccessResult
_HEAD = genai_spans.SpanHeader


def _attrs(span) -> dict[str, object]:
    return dict(span.attributes or {})


def _completion(parts, finish: proto.RustCompletionFinishReason = "stop", usage=_USAGE):
    return proto.RustCompletionResult(parts=parts, finish_reason=finish, usage=usage)


def _model(
    session="s1",
    turn: str | None = "t1",
    provider="mistral",
    parent=None,
    error=None,
    **kwargs,
):
    action_id = kwargs.pop("action_id", "a1")
    purpose = kwargs.pop("purpose", "agent")
    head = _HEAD(session, turn, parent, 2, 3, error)
    return genai_spans.ModelSpan(head, action_id, purpose, "ms", provider, **kwargs)


def _tool(
    call_id="c1",
    name="bash",
    provided=False,
    args=None,
    result=None,
    error=None,
    session="s1",
    turn="t1",
    approval=None,
):
    head = _HEAD(session, turn, None, 2, 3, error)
    return genai_spans.ToolSpan(
        head, call_id, name, provided, args or {}, result, approval
    )


def _vibe_config(**kwargs) -> VibeConfigSchema:
    base = {"enable_telemetry": True, "enable_otel": True, "otel_endpoint": _ENDPOINT}
    return VibeConfigSchema(**(base | kwargs))


def _emit(events, redaction=Redaction.NONE, config_fn=None, *, otel_on=True):
    exporter, otel = InMemorySpanExporter(), ProcessOtel()
    cfg = OtelConfig(
        enable_otel=otel_on, otel_endpoint=_ENDPOINT, otel_redaction=redaction
    )
    otel.configure(cfg, span_exporter=exporter)
    spans = LocalGenAISpans(
        otel, config_fn or (lambda: _vibe_config(otel_redaction=redaction))
    )
    for item in events:
        spans.forget(item) if isinstance(item, str) else spans.record(item)
    otel.shutdown()
    return exporter.get_finished_spans()


def test_local_spans_hierarchy_tokens_caps_and_redaction() -> None:
    usage = proto.RustTokenUsage(
        input_tokens=11,
        output_tokens=7,
        total_tokens=18,
        cached_input_tokens=3,
        cache_write_tokens=2,
        reasoning_tokens=4,
    )
    reasoning = proto.RustReasoningPart(
        content=[proto.RustReasoningTextContent(text="ok")]
    )
    call = proto.RustCompletionResultToolCallPart(
        id="c1", name="echo", arguments_json="{}"
    )
    image = proto.RustImageContentBlock(data="AAAA", mime_type="image/png")
    sys_msg = proto.RustSystemMessage(content=[_TEXT(text="sys")])
    usr_msg = proto.RustUserMessage(content=[_TEXT(text="hi"), image])
    auto_approved = ApprovalDecisionV1(
        decision="execute", approval_type="always", approval_source="config"
    )
    ok_res = _SUCCESS(content=[_TEXT(text="plain")])
    fail_err = proto.RustProtocolError(
        code="tool_error", message="failed", retryable=False
    )
    bad_res = proto.RustToolFailureResult(content=[_TEXT(text="trace")], error=fail_err)
    answer = _TEXT(text="ans")
    root_mod, prov_tool, ext_tool, root_ag, err_mod, turn2, child_mod, child_ag = (
        _emit([
            _model(
                "root",
                "t1",
                messages=(sys_msg, usr_msg),
                result=_completion([reasoning, call], "tool_call", usage),
            ),
            _tool(
                "c1",
                "mcp.echo",
                True,
                {"x": 1},
                ok_res,
                session="root",
                turn="t1",
                approval=auto_approved,
            ),
            _tool(
                "c2",
                "run_typescript",
                False,
                {},
                bad_res,
                ("tool_error", "x"),
                session="root",
                turn="t1",
            ),
            genai_spans.TurnSpan(_HEAD("root", "t1", None, 10, 50)),
            _model("root", None, action_id="comp", purpose="compaction"),
            _model("root", "t1", action_id="a2", error=("provider_error", "boom")),
            genai_spans.TurnSpan(_HEAD("root", "t2", None, 5_050, 5_080)),
            _model(
                "child", "tc", "openai-responses", "root", result=_completion([answer])
            ),
            genai_spans.TurnSpan(
                _HEAD("child", "tc", "root", 5_150, 5_100), (answer,), "end_turn"
            ),
        ])
    )
    expected_names = [
        "invoke_agent mistral-vibe",
        "chat ms",
        "execute_tool mcp.echo",
        "execute_tool run_typescript",
    ]
    assert [
        span.name for span in (root_ag, root_mod, prov_tool, ext_tool)
    ] == expected_names
    assert root_ag.context and child_ag.context and not root_ag.parent
    assert (root_ag.start_time, root_ag.end_time) == (10, 50)
    assert (child_ag.start_time, child_ag.end_time) == (5_150, 5_150)
    traces = {
        span.context.trace_id for span in (root_ag, turn2, child_ag) if span.context
    }
    assert len(traces) == 3
    children = (root_mod, err_mod, prov_tool, ext_tool)
    assert {span.parent and span.parent.span_id for span in children} == {
        root_ag.context.span_id
    }
    assert child_mod.parent and child_mod.parent.span_id == child_ag.context.span_id
    assert _attrs(child_ag)["mistral.conversation.parent.id"] == "root"
    mod_attrs, prov_attrs = _attrs(root_mod), _attrs(prov_tool)
    input_text = str(mod_attrs["gen_ai.input.messages"])
    assert "payload_not_captured" in input_text and "AAAA" not in input_text
    token_keys = (
        "input_tokens",
        "output_tokens",
        "cache_read.input_tokens",
        "cache_creation.input_tokens",
        "reasoning.output_tokens",
    )
    assert [mod_attrs[f"gen_ai.usage.{key}"] for key in token_keys] == [11, 7, 3, 2, 4]
    assert prov_attrs["gen_ai.tool.type"] == "function"
    assert prov_attrs["gen_ai.tool.call.result"] == "plain"
    assert prov_attrs["mistral.tool.approval"] == "auto_approved"
    assert _attrs(ext_tool)["gen_ai.tool.type"] == "extension"
    assert "gen_ai.tool.definitions" not in mod_attrs
    assert ext_tool.status.status_code == err_mod.status.status_code == StatusCode.ERROR

    cap = MAX_SPAN_CONTENT_CHARS
    big = "line\n" * (cap // 3)
    no_nl, lead_nl = "x" * (cap + 500), "\n" + "y" * (cap + 500)
    big_txt = _TEXT(text=big)
    chat_span, tool_no_nl, tool_lead_nl, tool_big, turn_span = _emit([
        _model(
            messages=(
                proto.RustSystemMessage(content=[big_txt]),
                proto.RustUserMessage(content=[big_txt]),
            ),
            result=_completion([big_txt]),
        ),
        _tool(
            "c1",
            args={"cmd": big},
            result=_SUCCESS(content=[_TEXT(text=no_nl)]),
            error=("err", no_nl),
        ),
        _tool(
            "c2",
            args={"cmd": "ok"},
            result=_SUCCESS(content=[_TEXT(text=lead_nl)]),
            error=("err", lead_nl),
        ),
        _tool(
            "c3",
            args={"cmd": "ok"},
            result=_SUCCESS(content=[big_txt]),
            error=("err", big),
        ),
        genai_spans.TurnSpan(_HEAD("s1", "t1", None, 10, 20), (big_txt,), "end_turn"),
    ])
    for key in (
        "gen_ai.system_instructions",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
    ):
        val = str(_attrs(chat_span)[key])
        assert len(val) > cap and "truncated" not in val
    want_no = f"[truncated, {len(no_nl)} characters in total]"
    want_lead = f"\n[truncated, {len(lead_nl)} characters in total]"
    assert (
        _attrs(tool_no_nl)["gen_ai.tool.call.result"]
        == tool_no_nl.status.description
        == want_no
    )
    assert (
        _attrs(tool_lead_nl)["gen_ai.tool.call.result"]
        == tool_lead_nl.status.description
        == want_lead
    )
    assert str(_attrs(tool_big)["gen_ai.tool.call.result"]).endswith(
        f"\n[truncated, {len(big)} characters in total]"
    )
    assert "truncated" in str(_attrs(tool_no_nl)["gen_ai.tool.call.arguments"])
    assert "truncated" in str(_attrs(turn_span)["gen_ai.output.messages"])


def test_local_session_gating_and_forget(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="vibe"):
        events = [_model("s1", "t1"), _model("s1", "t2"), "s1", _model("s1", "t3")]
        assert (
            _emit(
                events,
                Redaction.DEFAULT,
                lambda: _vibe_config(otel_redaction=Redaction.STRICT),
            )
            == ()
        )
        warns = [rec for rec in caplog.records if "otel_redaction" in rec.getMessage()]
        assert len(warns) == 2

    exporter, otel = InMemorySpanExporter(), ProcessOtel()
    otel.configure(
        OtelConfig(enable_otel=True, otel_endpoint=_ENDPOINT), span_exporter=exporter
    )
    cfg = _vibe_config(enable_otel=False)
    spans = LocalGenAISpans(otel, lambda: cfg)
    spans.record(_model(turn="t_off"))
    cfg = _vibe_config(enable_otel=True)
    spans.record(_model(turn="t_on"))
    otel.shutdown()
    got = [
        _attrs(span).get("mistral.turn.id") for span in exporter.get_finished_spans()
    ]
    assert got == ["t_on"]


@pytest.mark.asyncio
async def test_local_session_emits_spans_end_to_end(
    tmp_path,
    monkeypatch,
    backend_contract_mistral_api,
    backend_contract_mistral_response,
    backend_contract_persistent_config,
) -> None:
    monkeypatch.setenv("VIBE_ENABLE_TELEMETRY", "true")
    monkeypatch.setenv("VIBE_ENABLE_OTEL", "true")
    monkeypatch.setenv("VIBE_OTEL_ENDPOINT", _ENDPOINT)
    exporter, otel = InMemorySpanExporter(), ProcessOtel()
    services = fake_process_services(otel=otel)
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "bash", "arguments": '{"command": "echo local-ok"}'},
    }
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("", tool_calls=[call]),
            backend_contract_mistral_response("All done"),
        ]
    )
    client = await backend_contract.connect_backend_contract_client(
        session_options=app_protocol.SessionOptions(),
        capabilities=app_protocol.ClientCapabilities(callback_kinds=["approval"]),
        process_services=services,
    )
    try:
        start_resp = await client.request(
            "session/start",
            app_protocol.SessionStartParams(
                agent_config=app_protocol.AgentConfig(
                    cwd=str(tmp_path), auto_approve=True
                )
            ),
        )
        session_id = app_protocol.SessionStartResponse.model_validate(
            start_resp
        ).state.session.id
        otel.configure(
            OtelConfig(
                enable_otel=True,
                otel_endpoint=_ENDPOINT,
                otel_redaction=Redaction.DEFAULT,
            ),
            span_exporter=exporter,
        )
        msg: list[ContentBlock] = [TextContentBlock(text="run")]
        turn_resp = await client.request(
            "turn/start",
            app_protocol.TurnStartParams(session_id=session_id, message=msg),
        )
        turn_id = app_protocol.TurnStartResponse.model_validate(turn_resp).turn.id
        await backend_contract.until_idle(client, session_id)
    finally:
        await client.close()
        await services.close()
    _, _, tool_span, agent_span = spans = sorted(
        exporter.get_finished_spans(), key=lambda span: span.name
    )
    assert [span.name for span in spans] == [
        "chat mistral-vibe-cli-latest",
        "chat mistral-vibe-cli-latest",
        "execute_tool file_system.bash",
        "invoke_agent mistral-vibe",
    ]
    assert agent_span.context and not agent_span.parent
    agent_attrs, tool_attrs = _attrs(agent_span), _attrs(tool_span)
    assert (agent_attrs["gen_ai.conversation.id"], agent_attrs["mistral.turn.id"]) == (
        session_id,
        turn_id,
    )
    assert {span.parent and span.parent.span_id for span in spans[:3]} == {
        agent_span.context.span_id
    }
    assert tool_attrs["mistral.tool.approval"] == "auto_approved"
    assert "local-ok" in str(tool_attrs["gen_ai.tool.call.result"])


def test_lazy_imports_and_startup_race() -> None:
    script = "\n".join([
        "import sys, types, vibe.app_server.stdio",
        "from vibe.app_server._eager_imports import EAGER_IMPORTS",
        "from vibe.app_server._otel import ProcessOtel",
        "assert 'vibe.app_server._local_genai_spans' not in EAGER_IMPORTS",
        "assert not [mod for mod in sys.modules if mod.startswith(('opentelemetry', 'mistralai.observability', 'vibe.app_server._local_genai_spans'))]",
        "from mistralai_vibe_local_harness import protocol as proto",
        "from mistralai_vibe_local_harness.vibe import _genai_spans as genai_spans",
        "from vibe.app_server._runtime import _LazyGenAISpanSink",
        "banned = ('opentelemetry.sdk', 'opentelemetry.exporter', 'mistralai.observability', 'vibe.app_server._local_genai_spans')",
        "otel = ProcessOtel()",
        "ev = genai_spans.ModelSpan(genai_spans.SpanHeader('s1', 't1', None, 1, 2), 'a0', 'agent', 'ms', 'mistral')",
        "for tel, on, want in ((False, True, False), (True, False, False), (True, True, True)):",
        "    sink = _LazyGenAISpanSink(otel, lambda t=tel, n=on: types.SimpleNamespace(enable_telemetry=t, enable_otel=n))",
        "    assert sink.enabled is want; sink(ev)",
        "ticks = iter([100, 500]); genai_spans.time_ns = lambda: next(ticks)",
        "from vibe.core.config.otel import OtelConfig, OtelRedactionMode",
        "cfg = types.SimpleNamespace(enable_telemetry=True, enable_otel=True, otel_endpoint='http://collector.test:4318', otel_redaction=OtelRedactionMode.DEFAULT, get_mistral_provider=lambda: None)",
        "sink = _LazyGenAISpanSink(otel, lambda: cfg); tracker = genai_spans.LocalSpanTracker('s1', None, lambda: sink)",
        "tracker.observe([proto.RustTurnStartedObservation(turn_id='t1', content=[])]); sink(ev)",
        "assert not [mod for mod in sys.modules if mod.startswith(banned)]",
        "from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter",
        "exp = InMemorySpanExporter(); otel.configure(OtelConfig(enable_otel=True, otel_endpoint='http://collector.test:4318'), span_exporter=exp)",
        "sink(genai_spans.ModelSpan(genai_spans.SpanHeader('s1', 't1', None, 200, 300), 'a1', 'agent', 'ms', 'mistral'))",
        "tracker.observe([proto.RustTurnCompletedObservation(turn_id='t1', output=[])]); otel.shutdown()",
        "chat_span, turn_span = exp.get_finished_spans()",
        "assert turn_span.name == 'invoke_agent mistral-vibe' and (turn_span.start_time, turn_span.end_time) == (100, 500) and turn_span.start_time <= chat_span.start_time",
    ])
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
