"""OpenAI Responses API adapter."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from http import HTTPStatus
import json
import logging
from typing import Any, ClassVar, TypedDict, cast

from pydantic import TypeAdapter

from mistralai_vibe_local_harness.vibe.adapters._provider_failure import (
    ProviderStreamError,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._base import (
    APIAdapter,
    ParsedStreamChunk,
    PreparedRequest,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._image import to_data_uri
from mistralai_vibe_local_harness.vibe.adapters.generic._model import (
    AvailableTool,
    FunctionCall,
    LLMChunk,
    LLMMessage,
    Role,
    StopInfo,
    StrToolChoice,
    ToolCall,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._provider import ProviderView
from mistralai_vibe_local_harness.vibe.completion_profile import (
    ReasoningSetting,
    ReasoningSupport,
    WireFormat,
    reasoning_wire_value,
)

logger = logging.getLogger(__name__)


_ERROR_HTTP_STATUS = {
    "authentication_error": HTTPStatus.UNAUTHORIZED,
    "invalid_api_key": HTTPStatus.UNAUTHORIZED,
    "too_many_requests": HTTPStatus.TOO_MANY_REQUESTS,
    "rate_limit": HTTPStatus.TOO_MANY_REQUESTS,
    "rate_limit_error": HTTPStatus.TOO_MANY_REQUESTS,
    "rate_limit_exceeded": HTTPStatus.TOO_MANY_REQUESTS,
    "server_error": HTTPStatus.INTERNAL_SERVER_ERROR,
}


def _terminal_reason(event_type: str, response: _ResponsesObject) -> str | None:
    """The finish reason of a terminal event, for the format's finish table.

    A finished response is ``completed``; an incomplete one gives its reason,
    such as ``max_output_tokens`` or ``content_filter``.
    """
    if event_type != "response.incomplete":
        return event_type.removeprefix("response.")
    details = response.get("incomplete_details") or {}
    return details.get("reason")


class OpenAIResponsesStreamError(ProviderStreamError):
    def __init__(self, error_type: str, message: str) -> None:
        self.error_type = error_type
        self.message = message
        super().__init__(
            f"OpenAI Responses stream error ({error_type}): {message}",
            _ERROR_HTTP_STATUS.get(error_type),
        )


class _ResponsesInputTokensDetails(TypedDict, total=False):
    cached_tokens: int


class _ResponsesOutputTokensDetails(TypedDict, total=False):
    reasoning_tokens: int


class _ResponsesUsageData(TypedDict, total=False):
    input_tokens: int
    output_tokens: int
    input_tokens_details: _ResponsesInputTokensDetails
    output_tokens_details: _ResponsesOutputTokensDetails


class _ResponsesFunctionCallItem(TypedDict, total=False):
    type: str
    id: str
    call_id: str
    name: str
    arguments: str


class _ResponsesContentBlock(TypedDict, total=False):
    type: str
    text: str


class _ResponsesSummaryBlock(TypedDict, total=False):
    type: str
    text: str


class _ResponsesMessageItem(TypedDict, total=False):
    type: str
    id: str
    role: str
    phase: str
    content: list[_ResponsesContentBlock]


class _ResponsesReasoningItem(TypedDict, total=False):
    type: str
    id: str
    encrypted_content: str | None
    summary: list[_ResponsesSummaryBlock]
    content: list[dict[str, Any]] | None
    status: str | None


class _ResponsesErrorData(TypedDict, total=False):
    type: str
    code: str | None
    message: str | None


class _ResponsesIncompleteDetails(TypedDict, total=False):
    reason: str | None


class _ResponsesObject(TypedDict, total=False):
    usage: _ResponsesUsageData | None
    output: list[dict[str, Any]]
    error: _ResponsesErrorData | None
    incomplete_details: _ResponsesIncompleteDetails | None


type _RawResponsesStreamEvent = dict[str, Any]

# Compatible providers can add fields or vary fields that Vibe does not read. Validate
# the event type at ingestion, then validate only the fields that its handler consumes.
# Keep these local schemas consistent with the published provider contracts:
# https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_stream_event.py
# https://github.com/Azure/azure-rest-api-specs/blob/main/specification/cognitiveservices/data-plane/AzureOpenAI/inference/preview/2025-04-01-preview/inference.yaml


class _ResponsesStreamEventEnvelope(TypedDict):
    type: str


class _ResponsesDeltaEvent(_ResponsesStreamEventEnvelope, total=False):
    output_index: int
    delta: str


class _ResponsesToolCallEvent(_ResponsesDeltaEvent, total=False):
    call_id: str
    name: str
    arguments: str


class _ResponsesOutputItemEvent(_ResponsesStreamEventEnvelope, total=False):
    output_index: int
    item: dict[str, Any]


class _ResponsesTerminalEvent(_ResponsesStreamEventEnvelope, total=False):
    response: _ResponsesObject


class _ResponsesErrorEvent(_ResponsesTerminalEvent, total=False):
    code: str | None
    message: str | None
    error: _ResponsesErrorData | None


_RESPONSES_OBJECT_ADAPTER = TypeAdapter(_ResponsesObject)
_RESPONSES_STREAM_EVENT_ENVELOPE_ADAPTER = TypeAdapter(_ResponsesStreamEventEnvelope)
_RESPONSES_DELTA_EVENT_ADAPTER = TypeAdapter(_ResponsesDeltaEvent)
_RESPONSES_TOOL_CALL_EVENT_ADAPTER = TypeAdapter(_ResponsesToolCallEvent)
_RESPONSES_OUTPUT_ITEM_EVENT_ADAPTER = TypeAdapter(_ResponsesOutputItemEvent)
_RESPONSES_TERMINAL_EVENT_ADAPTER = TypeAdapter(_ResponsesTerminalEvent)
_RESPONSES_ERROR_EVENT_ADAPTER = TypeAdapter(_ResponsesErrorEvent)
_RESPONSES_FUNCTION_CALL_ITEM_ADAPTER = TypeAdapter(_ResponsesFunctionCallItem)
_RESPONSES_MESSAGE_ITEM_ADAPTER = TypeAdapter(_ResponsesMessageItem)
_RESPONSES_REASONING_ITEM_ADAPTER = TypeAdapter(_ResponsesReasoningItem)
_RESPONSES_ERROR_DATA_ADAPTER = TypeAdapter(_ResponsesErrorData)


@dataclass(slots=True)
class _ResponsesToolCallState:
    call_id: str | None = None
    name: str | None = None
    arguments: str = ""
    name_emitted: bool = False
    arguments_emitted: bool = False


class _OpenAIResponsesStreamParser:
    def __init__(self) -> None:
        self._commentary_indices: set[int] = set()
        self._ignored_event_types: set[str] = set()
        self._tool_call_states: dict[int, _ResponsesToolCallState] = {}

    def reset(self) -> None:
        self._commentary_indices.clear()
        self._ignored_event_types.clear()
        self._tool_call_states.clear()

    def parse(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_STREAM_EVENT_ENVELOPE_ADAPTER.validate_python(data)
        handler = self._EVENT_HANDLERS.get(event["type"])
        if handler is not None:
            return handler(self, data)
        return self._on_unknown_event(event)

    @staticmethod
    def _is_commentary_message(item: dict[str, Any]) -> bool:
        return item.get("type") == "message" and item.get("phase") == "commentary"

    @staticmethod
    def _reasoning_payloads_from_output(
        output: list[dict[str, Any]],
    ) -> list[dict[str, Any]] | None:
        reasoning_payloads: list[dict[str, Any]] = []
        for item in output:
            if item.get("type") != "reasoning":
                continue
            reasoning_item = _RESPONSES_REASONING_ITEM_ADAPTER.validate_python(item)
            if reasoning_item.get("encrypted_content"):
                reasoning_payloads.append(item)
        return reasoning_payloads or None

    @staticmethod
    def _tool_call_from_item(
        item: _ResponsesFunctionCallItem, *, index: int | None = None
    ) -> ToolCall:
        item = _RESPONSES_FUNCTION_CALL_ITEM_ADAPTER.validate_python(item)
        return ToolCall(
            id=item.get("call_id") or item.get("id"),
            index=index,
            function=FunctionCall(
                name=item.get("name"), arguments=item.get("arguments", "")
            ),
        )

    @staticmethod
    def _empty_chunk() -> LLMChunk:
        return LLMChunk(message=LLMMessage(role=Role.assistant, content=""))

    @staticmethod
    def _assistant_text_chunk(text: str) -> LLMChunk:
        return LLMChunk(message=LLMMessage(role=Role.assistant, content=text))

    @staticmethod
    def _tool_call_chunk(
        call_id: str | None, name: str | None, arguments: str, index: int | None
    ) -> LLMChunk:
        if index is None:
            raise ValueError("Tool call chunk missing index")
        return LLMChunk(
            message=LLMMessage(
                role=Role.assistant,
                content="",
                tool_calls=[
                    ToolCall(
                        id=call_id,
                        index=index,
                        function=FunctionCall(name=name, arguments=arguments),
                    )
                ],
            )
        )

    @staticmethod
    def _reasoning_chunk(reasoning_content: str) -> LLMChunk:
        return LLMChunk(
            message=LLMMessage(
                role=Role.assistant, content="", reasoning_content=reasoning_content
            )
        )

    def _remember_tool_call_state(
        self,
        *,
        index: int,
        call_id: str | None,
        name: str | None,
        arguments: str | None,
        name_emitted: bool | None = None,
        arguments_emitted: bool | None = None,
    ) -> None:
        state = self._tool_call_states.setdefault(index, _ResponsesToolCallState())
        if call_id:
            state.call_id = call_id
        if name:
            state.name = name
        if arguments is not None:
            state.arguments = arguments
        if name_emitted is not None:
            state.name_emitted = name_emitted
        if arguments_emitted is not None:
            state.arguments_emitted = arguments_emitted

    def _finalize_tool_call(
        self,
        *,
        index: int | None,
        call_id: str | None,
        name: str | None,
        arguments: str | None,
    ) -> LLMChunk:
        if index is None:
            raise ValueError("Tool call chunk missing index")

        state = self._tool_call_states.get(index, _ResponsesToolCallState())
        resolved_call_id = call_id or state.call_id
        resolved_name = name or state.name
        previous_arguments = state.arguments
        final_arguments = arguments if arguments is not None else previous_arguments
        if (
            previous_arguments
            and final_arguments
            and not final_arguments.startswith(previous_arguments)
        ):
            logger.warning(
                "OpenAI Responses tool call arguments mismatch; using full final "
                "arguments from done event. previous=%r current=%r",
                previous_arguments,
                final_arguments,
            )

        should_emit_name = bool(resolved_name and not state.name_emitted)
        should_emit_arguments = bool(final_arguments) and not state.arguments_emitted

        self._remember_tool_call_state(
            index=index,
            call_id=resolved_call_id,
            name=resolved_name,
            arguments=final_arguments,
            name_emitted=state.name_emitted or should_emit_name,
            arguments_emitted=state.arguments_emitted or should_emit_arguments,
        )

        if not should_emit_name and not should_emit_arguments:
            return self._empty_chunk()

        return self._tool_call_chunk(
            call_id=resolved_call_id,
            name=resolved_name,
            arguments=final_arguments if should_emit_arguments else "",
            index=index,
        )

    def _on_response_created(self, _data: _RawResponsesStreamEvent) -> LLMChunk:
        self.reset()
        return self._empty_chunk()

    def _on_text_delta(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_DELTA_EVENT_ADAPTER.validate_python(data)
        delta = event.get("delta", "")
        if event.get("output_index", 0) not in self._commentary_indices:
            return self._assistant_text_chunk(delta)
        return self._reasoning_chunk(delta)

    def _on_reasoning_delta(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_DELTA_EVENT_ADAPTER.validate_python(data)
        return self._reasoning_chunk(event.get("delta", ""))

    def _on_tool_call_delta(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_TOOL_CALL_EVENT_ADAPTER.validate_python(data)
        delta = event.get("delta", "")
        if not delta and not event.get("name") and not event.get("call_id"):
            return self._empty_chunk()

        index = event.get("output_index")
        if index is None:
            raise ValueError("Tool call chunk missing index")

        state = self._tool_call_states.get(index, _ResponsesToolCallState())
        self._remember_tool_call_state(
            index=index,
            call_id=event.get("call_id"),
            name=event.get("name"),
            arguments=state.arguments + delta,
            name_emitted=state.name_emitted,
            arguments_emitted=state.arguments_emitted,
        )
        return self._empty_chunk()

    def _on_output_item_added(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_OUTPUT_ITEM_EVENT_ADAPTER.validate_python(data)
        item = event.get("item") or {}
        match item.get("type"):
            case "message" if self._is_commentary_message(item):
                self._commentary_indices.add(event.get("output_index", 0))
            case "function_call":
                item = _RESPONSES_FUNCTION_CALL_ITEM_ADAPTER.validate_python(item)
                index = event.get("output_index")
                if index is not None:
                    self._remember_tool_call_state(
                        index=index,
                        call_id=item.get("call_id") or item.get("id"),
                        name=item.get("name"),
                        arguments=item.get("arguments", ""),
                        name_emitted=bool(item.get("name")),
                        arguments_emitted=False,
                    )
                tool_call = self._tool_call_from_item(
                    cast(_ResponsesFunctionCallItem, item), index=index
                )
                return self._tool_call_chunk(
                    call_id=tool_call.id,
                    name=tool_call.function.name,
                    arguments="",
                    index=tool_call.index,
                )
        return self._empty_chunk()

    def _on_tool_call_done(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_TOOL_CALL_EVENT_ADAPTER.validate_python(data)
        return self._finalize_tool_call(
            index=event.get("output_index"),
            call_id=event.get("call_id"),
            name=event.get("name"),
            arguments=event.get("arguments"),
        )

    def _on_output_item_done(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_OUTPUT_ITEM_EVENT_ADAPTER.validate_python(data)
        item = event.get("item") or {}
        match item.get("type"):
            case "message" if self._is_commentary_message(item):
                self._commentary_indices.add(event.get("output_index", 0))
            case "function_call":
                item = _RESPONSES_FUNCTION_CALL_ITEM_ADAPTER.validate_python(item)
                return self._finalize_tool_call(
                    index=event.get("output_index"),
                    call_id=item.get("call_id") or item.get("id"),
                    name=item.get("name"),
                    arguments=item.get("arguments"),
                )
        return self._empty_chunk()

    def _on_response_terminal(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_TERMINAL_EVENT_ADAPTER.validate_python(data)
        response_obj = cast(_ResponsesObject, event.get("response") or {})
        self.reset()
        output = response_obj.get("output") or []
        item_types = [item.get("type") for item in output]
        if not any(
            item_type in {"reasoning", "function_call"} for item_type in item_types
        ):
            # Only this event carries the provider's own account of whether it
            # reasoned, and the parsed chunk keeps none of it. Record it for the
            # one response shape that ends a turn having produced nothing else.
            usage_data = response_obj.get("usage") or {}
            logger.debug(
                "OpenAI Responses %s returned neither reasoning nor a tool call: "
                "output_items=%s reasoning_tokens=%s",
                event["type"],
                item_types,
                (usage_data.get("output_tokens_details") or {}).get("reasoning_tokens"),
            )
        return LLMChunk(
            message=LLMMessage(
                role=Role.assistant,
                content="",
                reasoning_payloads=self._reasoning_payloads_from_output(output),
            ),
            stop=StopInfo(reason=_terminal_reason(event["type"], response_obj)),
        )

    def _on_error(self, data: _RawResponsesStreamEvent) -> LLMChunk:
        event = _RESPONSES_ERROR_EVENT_ADAPTER.validate_python(data)
        self.reset()
        response = event.get("response") or {}
        error_data = response.get("error") or event.get("error")
        if error_data is None:
            error_data = {"code": event.get("code"), "message": event.get("message")}
        error = _RESPONSES_ERROR_DATA_ADAPTER.validate_python(error_data)
        error_type = error.get("code") or error.get("type") or "unknown_error"
        error_message = error.get("message") or "Unknown streaming error"
        raise OpenAIResponsesStreamError(error_type, error_message)

    def _on_unknown_event(self, data: _ResponsesStreamEventEnvelope) -> LLMChunk:
        if event_type := data.get("type"):
            if event_type not in self._ignored_event_types:
                logger.debug(
                    "Ignoring OpenAI Responses stream event type: %s", event_type
                )
                self._ignored_event_types.add(event_type)
        return self._empty_chunk()

    _EVENT_HANDLERS: ClassVar[
        dict[
            str,
            Callable[
                [_OpenAIResponsesStreamParser, _RawResponsesStreamEvent], LLMChunk
            ],
        ]
    ] = {
        "response.created": _on_response_created,
        "response.output_text.delta": _on_text_delta,
        "response.reasoning_summary_text.delta": _on_reasoning_delta,
        "response.summary_text.delta": _on_reasoning_delta,
        "response.function_call_arguments.delta": _on_tool_call_delta,
        "response.function_call_arguments.done": _on_tool_call_done,
        "response.output_item.added": _on_output_item_added,
        "response.output_item.done": _on_output_item_done,
        "response.completed": _on_response_terminal,
        "response.incomplete": _on_response_terminal,
        "response.failed": _on_error,
        "error": _on_error,
    }


class OpenAIResponsesAdapter(APIAdapter):
    endpoint: ClassVar[str] = "/responses"

    def __init__(self) -> None:
        self._stream_parser = _OpenAIResponsesStreamParser()

    @staticmethod
    def _is_temperature_supported(model_name: str) -> bool:
        supported_prefixes = ("gpt-4", "gpt-3.5")
        return model_name.startswith(supported_prefixes)

    def _convert_messages(self, messages: Sequence[LLMMessage]) -> list[dict[str, Any]]:
        input_items: list[dict[str, Any]] = []

        for msg in messages:
            match msg.role:
                case Role.system:
                    input_items.append({"role": "system", "content": msg.content or ""})

                case Role.user:
                    if msg.images:
                        parts: list[dict[str, Any]] = []
                        if msg.content:
                            parts.append({"type": "input_text", "text": msg.content})
                        parts.extend(
                            {"type": "input_image", "image_url": to_data_uri(att)}
                            for att in msg.images
                        )
                        input_items.append({"role": "user", "content": parts})
                    else:
                        input_items.append({
                            "role": "user",
                            "content": msg.content or "",
                        })

                case Role.assistant:
                    input_items.extend(
                        item
                        for item in msg.reasoning_payloads or []
                        if item.get("type") == "reasoning"
                    )
                    # An assistant message the model never produced would sit
                    # between a reasoning item and the tool call it belongs to.
                    if msg.content:
                        input_items.append({
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": msg.content}],
                        })
                    for tc in msg.tool_calls or []:
                        input_items.append({
                            "type": "function_call",
                            "call_id": tc.id or "",
                            "name": tc.function.name or "",
                            "arguments": tc.function.arguments or "",
                        })

                case Role.tool:
                    output: str | list[dict[str, Any]] = msg.content or ""
                    if msg.images:
                        output = [
                            *(
                                [{"type": "input_text", "text": msg.content}]
                                if msg.content
                                else []
                            ),
                            *(
                                {"type": "input_image", "image_url": to_data_uri(att)}
                                for att in msg.images
                            ),
                        ]
                    input_items.append({
                        "type": "function_call_output",
                        "call_id": msg.tool_call_id or "",
                        "output": output,
                    })

                case _:
                    raise ValueError(f"Unsupported role: {msg.role}")

        return input_items

    def _convert_tool_for_responses(self, tool: AvailableTool) -> dict[str, Any]:
        return {
            "type": "function",
            "name": tool.function.name,
            "description": tool.function.description,
            "parameters": tool.function.parameters,
        }

    def build_payload(
        self,
        *,
        model_name: str,
        input_items: list[dict[str, Any]],
        temperature: float,
        tools: list[AvailableTool] | None,
        max_tokens: int | None,
        tool_choice: StrToolChoice | AvailableTool | None,
        thinking: ReasoningSetting | None,
        enable_streaming: bool,
        top_p: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_name,
            "input": input_items,
            "store": False,
            "include": ["reasoning.encrypted_content"],
        }
        if self._is_temperature_supported(model_name):
            payload["temperature"] = temperature
            if top_p is not None:
                payload["top_p"] = top_p

        if thinking is not None:
            payload["reasoning"] = {
                "effort": reasoning_wire_value(WireFormat.OPENAI_RESPONSES, thinking)
            }

        if tools:
            payload["tools"] = [
                self._convert_tool_for_responses(tool) for tool in tools
            ]

        if tools and tool_choice:
            if isinstance(tool_choice, str):
                payload["tool_choice"] = tool_choice
            else:
                payload["tool_choice"] = {
                    "type": "function",
                    "name": tool_choice.function.name,
                }

        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens

        if enable_streaming:
            payload["stream"] = True

        return payload

    def build_headers(self, api_key: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def prepare_request(  # noqa: PLR0913 - one keyword per request setting
        self,
        *,
        model_name: str,
        messages: Sequence[LLMMessage],
        temperature: float,
        tools: list[AvailableTool] | None,
        max_tokens: int | None,
        tool_choice: StrToolChoice | AvailableTool | None,
        enable_streaming: bool,
        provider: ProviderView,
        api_key: str | None = None,
        thinking: ReasoningSetting | None = None,
        top_p: float | None = None,
        reasoning_support: ReasoningSupport | None = None,
    ) -> PreparedRequest:
        input_items = self._convert_messages(messages)

        payload = self.build_payload(
            model_name=model_name,
            input_items=input_items,
            temperature=temperature,
            tools=tools,
            max_tokens=max_tokens,
            tool_choice=tool_choice,
            thinking=thinking,
            enable_streaming=enable_streaming,
            top_p=top_p,
        )

        headers = self.build_headers(api_key)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        return PreparedRequest(self.endpoint, headers, body)

    def _parse_output_items(self, output: list[dict[str, Any]]) -> LLMMessage:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for index, item in enumerate(output):
            match item.get("type"):
                case "message":
                    msg = _RESPONSES_MESSAGE_ITEM_ADAPTER.validate_python(item)
                    item_text_parts: list[str] = []
                    item_reasoning_parts: list[str] = []
                    is_commentary = self._stream_parser._is_commentary_message(item)

                    for block in msg.get("content", []):
                        block_type = block.get("type")
                        if is_commentary and block_type in {
                            "output_text",
                            "summary_text",
                            "reasoning_summary_text",
                        }:
                            item_reasoning_parts.append(block.get("text", ""))
                            continue

                        if block_type == "output_text":
                            item_text_parts.append(block.get("text", ""))

                    text = "".join(item_text_parts)
                    reasoning_content = "".join(item_reasoning_parts)
                    if is_commentary:
                        if reasoning_content:
                            reasoning_parts.append(reasoning_content)
                        continue
                    if text:
                        text_parts.append(text)
                    if reasoning_content:
                        reasoning_parts.append(reasoning_content)

                case "reasoning":
                    item = _RESPONSES_REASONING_ITEM_ADAPTER.validate_python(item)
                    for summary in item.get("summary", []):
                        if summary.get("type") in {
                            "summary_text",
                            "reasoning_summary_text",
                        }:
                            reasoning_parts.append(summary.get("text", ""))

                case "function_call":
                    tool_calls.append(
                        self._stream_parser._tool_call_from_item(
                            cast(_ResponsesFunctionCallItem, item), index=index
                        )
                    )

        return LLMMessage(
            role=Role.assistant,
            content="".join(text_parts),
            reasoning_content="".join(reasoning_parts) or None,
            reasoning_payloads=self._stream_parser._reasoning_payloads_from_output(
                output
            ),
            tool_calls=tool_calls or None,
        )

    def parse_response(self, data: dict[str, Any], provider: ProviderView) -> LLMChunk:
        event_type = data.get("type", "")

        if "output" in data and not event_type:
            response_data = _RESPONSES_OBJECT_ADAPTER.validate_python(data)
            output = response_data.get("output")
            if output is None:
                raise ValueError("OpenAI Responses response missing output")
            return LLMChunk(message=self._parse_output_items(output))

        return self._stream_parser.parse(data)

    async def parse_stream(
        self, responses: AsyncGenerator[dict[str, Any]], provider: ProviderView
    ) -> AsyncGenerator[ParsedStreamChunk]:
        self._stream_parser.reset()
        pending: list[ParsedStreamChunk] = []
        has_output = False

        async with aclosing(responses):
            async for data in responses:
                parsed = ParsedStreamChunk(data, self.parse_response(data, provider))
                if has_output:
                    yield parsed
                    continue
                if not self._has_stream_output(parsed.chunk):
                    pending.append(parsed)
                    continue

                has_output = True
                for pending_chunk in pending:
                    yield pending_chunk
                pending.clear()
                yield parsed

            for pending_chunk in pending:
                yield pending_chunk

    @staticmethod
    def _has_stream_output(chunk: LLMChunk) -> bool:
        message = chunk.message
        return bool(
            message.content
            or message.reasoning_content
            or message.reasoning_payloads
            or message.tool_calls
            or message.images
            or chunk.stop
        )


__all__ = ["OpenAIResponsesAdapter", "OpenAIResponsesStreamError"]
