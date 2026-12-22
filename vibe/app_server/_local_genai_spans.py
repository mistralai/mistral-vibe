from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
from typing import TYPE_CHECKING, cast

from mistralai_vibe_local_harness import protocol as proto
from mistralai_vibe_local_harness.vibe import _genai_spans as genai_spans
from vibe.app_server._otel import ProcessOtel, SessionOtelGate
from vibe.core.tracing import VIBE_AGENT_NAME

if TYPE_CHECKING:
    from mistralai.observability.otel import Observability, models as otel_models

    from vibe.core.config.vibe_schema import VibeConfigSchema

    type _AttrVal = otel_models.EventAttributeValue
    type _GenAiMsg = otel_models.GenAiMessage
    type _JsonDict = dict[str, object]
    type _Comp = tuple[list[_GenAiMsg] | None, str | None, proto.RustTokenUsage | None]

MAX_SPAN_CONTENT_CHARS = 32 * 1024
_APPROVALS = {"always": "auto_approved", "ask": "allowed_once"}
_JSON_ARGS = proto.RustJsonToolArguments
_TEXT_BLK = proto.RustTextContentBlock
_REASONING = (proto.RustReasoningTextContent, proto.RustReasoningSummaryContent)
_TOOL_CALL = (proto.RustCompletionResultToolCallPart, proto.RustModelToolCallPart)
_MEDIA = (proto.RustImageContentBlock, proto.RustAudioContentBlock)
_PROVIDERS = {
    "mistral": "mistral_ai",
    "reasoning": "mistral_ai",
    "openai_responses": "openai",
    "vertex_anthropic": "gcp.vertex_ai",
    "bedrock_anthropic": "aws.bedrock",
}


def _json_len(obj: object) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str))


def _cap_text(text: str) -> str:
    if len(text) <= MAX_SPAN_CONTENT_CHARS:
        return text
    cut = text.rfind("\n", 0, MAX_SPAN_CONTENT_CHARS) + 1
    return f"{text[:cut]}[truncated, {len(text)} characters in total]"


def _cap_value(value: object) -> _AttrVal:
    if isinstance(value, str):
        return _cap_text(value)
    if (total := _json_len(value)) <= MAX_SPAN_CONTENT_CHARS:
        return cast("_AttrVal", value)
    return {"truncated": True, "total_characters": total}


def _assistant_output(
    parts: list[_JsonDict], finish: str | None, *, cap: bool = False
) -> list[_GenAiMsg]:
    msg: _JsonDict = {"role": "assistant", "parts": parts}
    if finish is not None:
        msg["finish_reason"] = finish
    if cap and (total := _json_len([msg])) > MAX_SPAN_CONTENT_CHARS:
        notice = f"[truncated, {total} characters in total]"
        msg["parts"] = [{"type": "text", "content": notice}]
    return cast("list[_GenAiMsg]", [msg])


class LocalGenAISpans:
    def __init__(
        self, otel: ProcessOtel, session_config: Callable[[], VibeConfigSchema]
    ) -> None:
        self._gate = SessionOtelGate(otel, "local")
        self._session_config = session_config

    def forget(self, session_id: str) -> None:
        self._gate.forget(session_id)

    def record(self, event: genai_spans.LocalGenAISpanEvent) -> None:
        head = event.head
        if isinstance(event, genai_spans.ModelSpan) and head.turn_id is None:
            return
        config = self._session_config()
        owner = head.parent_session_id or head.session_id
        if (facade := self._gate.resolve_facade(owner, config)) is None:
            return
        raw = f"\0{head.session_id}\0{head.turn_id or ''}".encode()
        trace_id = (
            int.from_bytes(
                hashlib.blake2b(b"turn-trace" + raw, digest_size=16).digest()
            )
            or 1
        )
        span_id = (
            int.from_bytes(hashlib.blake2b(b"turn-span" + raw, digest_size=8).digest())
            or 1
        )
        root_ids: tuple[int | None, int | None] = (None, None)
        comp: _Comp | None = None
        if isinstance(event, genai_spans.TurnSpan):
            blocks = [_block(item) for item in event.output_content]
            stop = event.stop_reason
            out = (
                _assistant_output(blocks, stop or "stop", cap=True) if blocks else None
            )
            span_op, root_ids = facade.agent(), (trace_id, span_id)
            comp, extra = (out, stop, None), {}
        elif isinstance(event, genai_spans.ModelSpan):
            span_op, comp = self._model_span(facade, event, (trace_id, span_id))
            extra = {"mistral.model.purpose": event.purpose}
        else:
            span_op, approval = self._tool_span(facade, event, (trace_id, span_id))
            extra = {"mistral.tool.approval": approval}
        self._emit(span_op, head, root_ids, comp, extra)

    def _model_span(
        self, facade: Observability, event: genai_spans.ModelSpan, ids: tuple[int, int]
    ) -> tuple[otel_models.Operation, _Comp]:
        sys_inst, inputs = _split_messages(event.messages)
        provider = _PROVIDERS.get(event.provider.replace("-", "_"), event.provider)
        span_op = facade.operation(
            "chat",
            model=event.model,
            provider=provider,
            trace_id=ids[0],
            parent_span_id=ids[1],
            request_max_tokens=event.max_tokens,
            request_temperature=event.temperature,
            system_instructions=cast("_AttrVal | None", sys_inst),
            input_messages=inputs or None,
        )
        res = event.result
        finish, usage = (res.finish_reason, res.usage) if res else (None, None)
        parts = _parts(res.parts) if res and res.parts else None
        out = _assistant_output(parts, finish) if parts else None
        return span_op, (out, finish, usage)

    def _tool_span(
        self, facade: Observability, event: genai_spans.ToolSpan, ids: tuple[int, int]
    ) -> tuple[otel_models.Operation, str | None]:
        res = event.result
        app = res.meta.get("approval") if res and isinstance(res.meta, dict) else None
        approval = None
        if isinstance(app, dict):
            skip = app.get("decision") == "skip"
            approval = (
                "denied" if skip else _APPROVALS.get(str(app.get("approvalType")))
            )
        payload: object = res.structured_content if res else None
        if res and payload is None:
            if isinstance(res, proto.RustToolSuccessResult) or res.content:
                payload = _blocks_or_text(res.content, wrap=True)
        span_op = facade.tool(
            event.tool_name,
            call_id=event.call_id,
            tool_type="function" if event.is_provided else "extension",
            arguments=_cap_value(event.arguments),
            result=_cap_value(payload) if payload is not None else None,
            trace_id=ids[0],
            parent_span_id=ids[1],
        )
        return span_op, approval

    def _emit(
        self,
        span_op: otel_models.Operation,
        head: genai_spans.SpanHeader,
        root_ids: tuple[int | None, int | None],
        comp: _Comp | None,
        extra: Mapping[str, str | None],
    ) -> None:
        span_op.agent_name, span_op.conversation_id = VIBE_AGENT_NAME, head.session_id
        span_op.include_content = True
        attrs = {
            "mistral.turn.id": head.turn_id,
            "mistral.conversation.parent.id": head.parent_session_id,
            **extra,
        }
        span_op.attributes = {key: val for key, val in attrs.items() if val is not None}
        span_op.start(
            set_current_context=False,
            trace_id=root_ids[0],
            span_id=root_ids[1],
            start_time_unix_nano=head.started_at_ns,
        )
        if comp is not None and any(comp):
            out, finish, tok = comp
            span_op.completion(
                output_messages=out,
                finish_reasons=[finish] if finish else None,
                input_tokens=tok and tok.input_tokens,
                output_tokens=tok and tok.output_tokens,
                cache_read_input_tokens=tok and (tok.cached_input_tokens or None),
                cache_creation_input_tokens=tok and (tok.cache_write_tokens or None),
                reasoning_output_tokens=tok and (tok.reasoning_tokens or None),
            )
        err_type, err_msg = head.error or (None, None)
        capped = _cap_text(err_msg) if err_msg is not None else None
        end_ns = max(head.ended_at_ns, head.started_at_ns)
        span_op.end(
            error_type=err_type, error_message=capped, end_time_unix_nano=end_ns
        )


def _blocks_or_text(
    blocks: Sequence[proto.RustContentBlock], *, wrap: bool = False
) -> object:
    if len(blocks) == 1 and isinstance(blocks[0], _TEXT_BLK):
        return blocks[0].text
    items = [_block(item) for item in blocks]
    return {"content": items} if wrap else items


def _block(block: proto.RustContentBlock) -> _JsonDict:
    if isinstance(block, _TEXT_BLK):
        return {"type": "text", "content": block.text}
    if isinstance(block, _MEDIA):
        blob = {"type": "blob", "modality": block.type, "mime_type": block.mime_type}
        return {**blob, "stripped_reason": "payload_not_captured"}
    if isinstance(block, proto.RustResourceLinkContentBlock):
        return {"type": "resource_link", "uri": block.uri, "name": block.name}
    res = block.resource
    out: _JsonDict = {"type": "resource", "uri": res.uri}
    if isinstance(res, proto.RustTextResourceContents):
        out["content"] = res.text
    if res.mime_type is not None:
        out["mime_type"] = res.mime_type
    return out


def _parts(
    seq: Sequence[proto.RustAssistantPart | proto.RustCompletionResultPart],
) -> list[_JsonDict]:
    out: list[_JsonDict] = []
    for part in seq:
        if isinstance(part, proto.RustReasoningPart):
            for item in part.content:
                txt = item.text if isinstance(item, _REASONING) else "[redacted]"
                out.append({"type": "reasoning", "content": txt})
        elif isinstance(part, _TOOL_CALL):
            if isinstance(part, proto.RustCompletionResultToolCallPart):
                try:
                    args: object = json.loads(part.arguments_json)
                except json.JSONDecodeError:
                    args = part.arguments_json
            else:
                raw = part.arguments
                args = raw.value if isinstance(raw, _JSON_ARGS) else raw.raw
            call = {"type": "tool_call", "id": part.id, "name": part.name}
            out.append({**call, "arguments": args})
        else:
            out.append(_block(part))
    return out


def _split_messages(
    messages: Sequence[proto.RustMessage],
) -> tuple[list[_JsonDict] | None, list[_GenAiMsg]]:
    sys_parts: list[_JsonDict] = []
    inputs: list[_JsonDict] = []
    for msg in messages:
        if isinstance(msg, proto.RustSystemMessage):
            for blk in msg.content:
                if isinstance(blk, _TEXT_BLK) and blk.text:
                    sys_parts.append({"type": "text", "content": blk.text})
        elif isinstance(msg, proto.RustUserMessage):
            parts = [_block(blk) for blk in msg.content]
            inputs.append({"role": "user", "parts": parts})
        elif isinstance(msg, proto.RustAssistantMessage):
            inputs.append({"role": "assistant", "parts": _parts(msg.content)})
        else:
            part = {"type": "tool_call_response", "id": msg.tool_call_id}
            resp = _blocks_or_text(msg.content)
            inputs.append({"role": "tool", "parts": [{**part, "response": resp}]})
    return (sys_parts or None, cast("list[_GenAiMsg]", inputs))
