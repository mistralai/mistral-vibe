from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, aclosing
from functools import partial
from html import escape
from http import HTTPStatus
import json
import re
from typing import Any, cast

import httpx2
from mistralai.client import Mistral, models
from mistralai.client.errors import ResponseValidationError
from mistralai.client.httpclient import AsyncHttpClient, HttpClient
from mistralai.client.models.chatcompletionstreamrequest import (
    ChatCompletionStreamRequestMessageTypedDict,
)
from mistralai.client.models.completionevent import CompletionEvent
from mistralai.client.utils.retries import BackoffStrategy, RetryConfig
from pydantic import TypeAdapter

from mistralai_vibe_local_harness.protocol import (
    JsonObject,
    RustAssistantMessage,
    RustCompletionFinishReason,
    RustCompletionResult,
    RustCompletionResultPart,
    RustCompletionResultToolCallPart,
    RustEmbeddedResourceContentBlock,
    RustImageContentBlock,
    RustMessage,
    RustModelToolCallPart,
    RustReasoningContent,
    RustReasoningPart,
    RustReasoningTextContent,
    RustResourceLinkContentBlock,
    RustSystemMessage,
    RustTextContentBlock,
    RustTextResourceContents,
    RustTokenUsage,
    RustToolDefinition,
    RustToolMessage,
    RustUserMessage,
    tool_call_wire_arguments,
)
from mistralai_vibe_local_harness.vibe._credentials import ProviderCredentialSnapshot
from mistralai_vibe_local_harness.vibe._http_pool import UNUSED_SYNC_HTTP_CLIENT
from mistralai_vibe_local_harness.vibe._http_transport import (
    env_proxy_transport,
    keepalive_socket_options,
    proxy_settings,
)
from mistralai_vibe_local_harness.vibe._request_size import costly_to_build_for_the_sdk
from mistralai_vibe_local_harness.vibe._runtime_config import (
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    ProviderDeltaObserver,
    ProviderRetryObserver,
    ProviderStreamDelta,
    current_request_images,
)
from mistralai_vibe_local_harness.vibe._ssl import build_ssl_context
from mistralai_vibe_local_harness.vibe.adapters._correlation import correlation_hook
from mistralai_vibe_local_harness.vibe.adapters._provider_failure import (
    IncompleteProviderStream,
    ProviderStreamError,
    is_read_timeout,
    until_connection_lost,
)
from mistralai_vibe_local_harness.vibe.adapters._reply_usage import (
    has_reply_usage,
    reply_token_usage,
)
from mistralai_vibe_local_harness.vibe.adapters._request_log import (
    log_completion_request,
)
from mistralai_vibe_local_harness.vibe.adapters._retry import (
    ProviderAttempt,
    RetryNotices,
    call_with_retries,
)
from mistralai_vibe_local_harness.vibe.adapters._tool_call_finish import (
    CompletionSource,
    MalformedToolCalls,
    align_finish_reason,
)
from mistralai_vibe_local_harness.vibe.completion_profile import (
    WireFormat,
    finish_reason as map_finish_reason,
    reasoning_wire_value,
    takes_reasoning_input,
    takes_signed_reasoning_input,
)

# The image limit of a request whose Core configuration states none: a Turn
# replayed under settings saved without `max_images` runs under them until it
# ends. The Mistral API refuses more images than the route takes, which is 8 on
# many routes, so such a request keeps the 8 most recent images. It is also the
# limit a refusal for too many images falls to when its sentence names none.
FALLBACK_IMAGE_LIMIT = 8

# Mistral's in-band signal that it aborted a generation part way.
_ABORTED_FINISH_REASON = "error"
# Retries run in call_with_retries, which announces each backoff before sleeping
# and covers reading the stream, not only opening it.
_NO_SDK_RETRIES = RetryConfig(
    strategy="none", backoff=BackoffStrategy(0, 0, 0, 0), retry_connection_errors=False
)


def _sampling(route: LocalModelRoute) -> dict[str, float]:
    """The temperature and top_p to send; none to a model that picks its own."""
    if route.picks_own_sampling:
        return {}
    if route.top_p is None:
        return {"temperature": route.temperature}
    return {"temperature": route.temperature, "top_p": route.top_p}


async def execute_mistral_completion(
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    config: LocalRuntimeAdapterConfig,
    credential: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    *,
    stream: bool = True,
    metadata: Mapping[str, str] | None = None,
    on_retry: ProviderRetryObserver | None = None,
    on_delta: ProviderDeltaObserver | None = None,
    malformed: MalformedToolCalls | None = None,
) -> RustCompletionResult:
    """Run one completion against the Mistral API.

    The image limit of the caller's ``request_images`` is the limit of the Core
    configuration this request was built
    under, which Core already cut the images to: the request keeps the most recent
    ``image_limit`` images, so it sends every image Core gave it and its prefix
    holds from one call to the next. Without a limit it keeps the
    ``FALLBACK_IMAGE_LIMIT`` most recent images.

    The route's reasoning setting, or the request's own, goes out as
    ``reasoning_effort``; off goes out only to a model known to reason, since a
    model without adjustable reasoning may reject it. Earlier reasoning goes back
    only to a model that takes it, so a switch from a reasoning model works.
    """
    notices = RetryNotices(on_retry)
    read_timeout_s = config.stream_guard().read_timeout_seconds
    timeout = httpx2.Timeout(config.timeout_s, read=read_timeout_s)
    response_hooks = (correlation_hook(config), notices.clear_on_success)
    if config.http_transport_pool is not None:
        http_client_cm: AbstractAsyncContextManager[AsyncHttpClient] = cast(
            AbstractAsyncContextManager[AsyncHttpClient],
            config.http_transport_pool.borrow_client(
                pool_class="completion",
                timeout=timeout,
                use_system_trust_store=config.enable_system_trust_store,
                client_certificate=config.client_certificate,
                follow_redirects=credential.follow_redirects,
                headers=credential.headers,
                response_hooks=response_hooks,
            ),
        )
        sync_client: HttpClient | None = cast(HttpClient, UNUSED_SYNC_HTTP_CLIENT)
    else:
        http_client_cm = cast(
            AbstractAsyncContextManager[AsyncHttpClient],
            httpx2.AsyncClient(
                timeout=timeout,
                transport=env_proxy_transport(
                    proxies=proxy_settings(),
                    verify=build_ssl_context(
                        use_system_trust_store=config.enable_system_trust_store,
                        client_certificate=config.client_certificate,
                    ),
                    socket_options=keepalive_socket_options(),
                ),
                follow_redirects=credential.follow_redirects,
                headers=dict(credential.headers),
                # Capture the provider correlation id at the transport level so both the
                # streaming and non-streaming paths report it; the parsed complete_async
                # response drops headers.
                event_hooks={"response": list(response_hooks)},
            ),
        )
        sync_client = None
    async with http_client_cm as http_client:
        client = Mistral(
            api_key=credential.token,
            server_url=_server_url_from_api_base(config.base_url),
            client=sync_client,
            async_client=http_client,
            retry_config=_NO_SDK_RETRIES,
            # The SDK applies this one timeout to every phase of a request.
            timeout_ms=int(read_timeout_s * 1000),
        )
        thinking = route.reasoning_setting(WireFormat.MISTRAL)
        replay_reasoning = takes_reasoning_input(
            WireFormat.MISTRAL, route.thinking, route.reasoning, route.request_thinking
        )
        replay_signed_thinking = takes_signed_reasoning_input(
            WireFormat.MISTRAL,
            route.thinking,
            route.reasoning,
            route.request_thinking,
            signed_thinking_blocks=route.signed_thinking_blocks,
        )
        build = partial(
            _sdk_inputs,
            tuple(messages),
            tuple(tools),
            replay_reasoning=replay_reasoning,
            replay_signed_thinking=replay_signed_thinking,
            stream=stream,
            image_limit=current_request_images().limit,
        )
        sdk_messages, sdk_tools = (
            await asyncio.to_thread(build)
            if costly_to_build_for_the_sdk(messages, len(tools))
            else build()
        )
        kwargs: dict[str, Any] = {
            "model": route.model,
            "messages": sdk_messages,
            **_sampling(route),
        }
        if thinking is not None:
            kwargs["reasoning_effort"] = reasoning_wire_value(
                WireFormat.MISTRAL, thinking
            )
        if (max_tokens := config.output_token_cap(route)) is not None:
            kwargs["max_tokens"] = max_tokens
        if metadata:
            kwargs["metadata"] = dict(metadata)
        if headers := config.request_headers():
            kwargs["http_headers"] = headers
        if sdk_tools:
            kwargs["tools"] = sdk_tools
            kwargs["parallel_tool_calls"] = True
        log_completion_request(
            config.provider, route.model, WireFormat.MISTRAL, thinking
        )
        source = CompletionSource(provider=config.provider, model=route.model)
        if stream:

            async def stream_once(
                provider_attempt: ProviderAttempt,
            ) -> RustCompletionResult:
                opened = False

                # The guard watches the request from the start, so silence before
                # the response headers ends at the first-output wait, like silence
                # after them. A read timeout before the headers stays an ordinary
                # failure: only one after them is a stall.
                async def open_events() -> AsyncGenerator[CompletionEvent]:
                    nonlocal opened
                    async with await client.chat.stream_async(**kwargs) as events:
                        opened = True
                        provider_attempt.accept()
                        try:
                            async for event in events:
                                yield event
                        except ResponseValidationError as error:
                            if (stream_error := _stream_error_event(error)) is None:
                                raise
                            raise stream_error from error

                async with aclosing(open_events()) as events:
                    return await _read_stream(
                        config.stream_guard().watch(
                            events,
                            starts_output=_carries_model_output,
                            is_read_timeout=lambda error: (
                                opened and is_read_timeout(error)
                            ),
                        ),
                        on_delta,
                        emits_finish_reason=config.emits_finish_reason,
                        source=source,
                        record=malformed,
                        provider_attempt=provider_attempt,
                    )

            return await call_with_retries(
                stream_once,
                max_elapsed_time_s=config.retry_max_elapsed_time_s,
                max_time_with_sleep_s=config.retry_max_time_with_sleep_s,
                notices=notices,
                completion_budget=config.completion_budget,
                pricing=route.pricing,
            )

        # Reading the response is part of the attempt, so a response with only
        # unusable tool calls is retried like a failed request.
        async def complete_once(
            provider_attempt: ProviderAttempt,
        ) -> RustCompletionResult:
            response = await client.chat.complete_async(**kwargs)
            provider_attempt.accept()
            return _read_completion(
                response,
                source=source,
                record=malformed,
                provider_attempt=provider_attempt,
            )

        return await call_with_retries(
            complete_once,
            max_elapsed_time_s=config.retry_max_elapsed_time_s,
            max_time_with_sleep_s=config.retry_max_time_with_sleep_s,
            notices=notices,
            completion_budget=config.completion_budget,
            pricing=route.pricing,
        )


def _read_completion(
    response: Any,
    *,
    source: CompletionSource,
    record: MalformedToolCalls | None = None,
    provider_attempt: ProviderAttempt | None = None,
) -> RustCompletionResult:
    choice = _first_choice(response)
    if choice is None:
        raise ValueError("Completion response has no choices")
    message = _read_field(choice, "message")
    reply_parts = _OrderedReplyParts(streamed=False)
    reply_parts.add_content(_read_field(message, "content"))
    parts = reply_parts.finish({})
    tool_calls = _read_field(message, "tool_calls")
    tool_call_parts = _message_tool_call_parts(tool_calls)
    parts.extend(tool_call_parts)
    usage = _report_provider_usage(_read_field(response, "usage"), provider_attempt)
    reason = _read_field(choice, "finish_reason")
    finish_reason = align_finish_reason(
        map_finish_reason(WireFormat.MISTRAL, reason)
        if isinstance(reason, str)
        else None,
        kept_tool_calls=len(tool_call_parts),
        dropped_tool_calls=(len(tool_calls) if isinstance(tool_calls, list) else 0)
        - len(tool_call_parts),
        source=source,
        record=record,
    )
    if not parts:
        raise ValueError("Completion response has no content")
    return RustCompletionResult(parts=parts, finish_reason=finish_reason, usage=usage)


def _carries_model_output(event: Any) -> bool:
    """Whether a stream event holds model output rather than a preamble.

    The first event often carries only the assistant role and empty content.
    """
    choice = _first_choice(_event_data(event))
    if choice is None:
        return False
    delta = _read_field(choice, "delta")
    content = _read_field(delta, "content")
    return bool(_has_content_output(content) or _read_field(delta, "tool_calls"))


async def _read_stream(
    stream: Any,
    on_delta: ProviderDeltaObserver | None = None,
    *,
    emits_finish_reason: bool,
    source: CompletionSource,
    record: MalformedToolCalls | None = None,
    provider_attempt: ProviderAttempt | None = None,
) -> RustCompletionResult:
    reply_parts = _OrderedReplyParts(streamed=True)
    tool_calls: dict[int, dict[str, str]] = {}
    # The usage the stream reports last; Mistral sends it on the final chunk.
    raw_usage: object = None
    finish_reason: RustCompletionFinishReason | None = None
    async for event in until_connection_lost(
        # Read when the stream fails, so it must see the latest chunk.
        stream,
        complete=lambda: (
            finish_reason is not None  # noqa: B023
            and has_reply_usage(WireFormat.MISTRAL, raw_usage)  # noqa: B023
        ),
    ):
        chunk = _event_data(event)
        if (reported := _read_field(chunk, "usage")) is not None:
            raw_usage = reported
            if provider_attempt is not None and has_reply_usage(
                WireFormat.MISTRAL, raw_usage
            ):
                _report_provider_usage(raw_usage, provider_attempt)
        choice = _first_choice(chunk)
        if choice is None:
            continue
        delta = _read_field(choice, "delta")
        delta_text, delta_reasoning = reply_parts.add_content(
            _read_field(delta, "content")
        )
        delta_tool_call, new_tool_indices = _collect_tool_call_deltas(
            tool_calls, _read_field(delta, "tool_calls")
        )
        if new_tool_indices:
            reply_parts.mark_tool_calls(new_tool_indices)
        if isinstance(reason := _read_field(choice, "finish_reason"), str):
            if reason == _ABORTED_FINISH_REASON:
                raise IncompleteProviderStream(
                    "Model stream ended with the error finish reason."
                )
            finish_reason = map_finish_reason(WireFormat.MISTRAL, reason)
        if on_delta is not None and (delta_text or delta_reasoning or delta_tool_call):
            await on_delta(
                ProviderStreamDelta(
                    text=delta_text,
                    reasoning=delta_reasoning,
                    tool_call=delta_tool_call,
                )
            )
    if finish_reason is None and emits_finish_reason:
        # The last chunk of a complete stream carries a finish reason, and the
        # SDK also ends iteration when the body closes early.
        raise IncompleteProviderStream("Model stream ended without a finish reason.")
    tool_calls_by_index = _tool_call_parts_by_index(tool_calls)
    parts = reply_parts.finish(tool_calls_by_index)
    if not parts:
        parts.append(RustTextContentBlock(text=" "))
    return RustCompletionResult(
        parts=parts,
        finish_reason=align_finish_reason(
            finish_reason,
            kept_tool_calls=len(tool_calls_by_index),
            dropped_tool_calls=len(tool_calls) - len(tool_calls_by_index),
            source=source,
            record=record,
        ),
        usage=_report_provider_usage(raw_usage, provider_attempt),
    )


def _stream_error_event(error: ResponseValidationError) -> ProviderStreamError | None:
    """The `data: {"error": ...}` event the SDK failed to decode as a chunk, if any."""
    try:
        event = json.loads(error.body or "")
    except ValueError:
        return None
    # The SDK decodes the whole server-sent event, so the chunk sits under `data`.
    data = event.get("data") if isinstance(event, dict) else None
    body = data.get("error") if isinstance(data, dict) else None
    if body is None:
        return None
    if not isinstance(body, dict):
        body = {"message": str(body)}
    code = body.get("code") or body.get("type") or "unknown_error"
    message = body.get("message") or "Unknown streaming error"
    status = body.get("raw_status_code")
    # The request was accepted, so without an error status a resampled reply can succeed.
    if not isinstance(status, int) or status < HTTPStatus.BAD_REQUEST:
        status = HTTPStatus.BAD_GATEWAY
    return ProviderStreamError(
        f"Mistral stream error ({code}): {message}",
        status,
        body=json.dumps({"error": body}),
    )


def _report_provider_usage(
    raw_usage: object, provider_attempt: ProviderAttempt | None
) -> RustTokenUsage:
    usage = reply_token_usage(WireFormat.MISTRAL, raw_usage)
    if provider_attempt is not None:
        provider_attempt.report_usage(usage)
    return usage


class _OrderedReplyParts:
    """Assemble Mistral reply chunks in exact wire order for streaming and non-streaming.

    Mistral types content as ``str | list[ContentChunk]`` and may interleave
    ``thinking``, ``text``, and ``tool_calls`` or switch between the ``str`` and
    ``list`` arms mid-stream. Preserving each block boundary keeps interleaved
    reasoning ordered and keeps each signed thinking block separate with its
    ``{"signature", "closed"}`` metadata.
    """

    def __init__(self, *, streamed: bool) -> None:
        self._streamed = streamed
        self._entries: list[RustCompletionResultPart | int] = []
        self._text_buffer: list[str] = []
        self._thinking_items: list[str] = []
        self._thinking_closed: bool | None = None

    def add_content(self, content: object) -> tuple[str, str]:
        """Ingest one content payload and return ``(delta_text, delta_reasoning)``."""
        if isinstance(content, str):
            if content:
                self._flush_thinking()
                self._text_buffer.append(content)
            return content, ""
        if not isinstance(content, list):
            return "", ""

        text_deltas: list[str] = []
        reasoning_deltas: list[str] = []
        for chunk in cast(list[object], content):
            chunk_type = _read_field(chunk, "type")
            if chunk_type == "text":
                if isinstance(text := _read_field(chunk, "text"), str) and text:
                    self._flush_thinking()
                    self._text_buffer.append(text)
                    text_deltas.append(text)
            elif chunk_type == "thinking":
                reasoning_deltas.extend(self._add_thinking_chunk(chunk))
        return "".join(text_deltas), "".join(reasoning_deltas)

    def mark_tool_calls(self, indices: Sequence[int]) -> None:
        """Close open content blocks and record slots for newly started tool calls."""
        if not indices:
            return
        self._flush_thinking()
        self._flush_text()
        self._entries.extend(indices)

    def finish(
        self, tool_calls_by_index: Mapping[int, RustCompletionResultToolCallPart]
    ) -> list[RustCompletionResultPart]:
        self._flush_thinking()
        self._flush_text()
        parts: list[RustCompletionResultPart] = []
        for entry in self._entries:
            if isinstance(entry, int):
                if (tool_call := tool_calls_by_index.get(entry)) is not None:
                    parts.append(tool_call)
            else:
                parts.append(entry)
        return parts

    def _add_thinking_chunk(self, chunk: object) -> list[str]:
        chunk_texts: list[str] = []
        thinking = _read_field(chunk, "thinking")
        if isinstance(thinking, list):
            for inner in cast(list[object], thinking):
                if (text := _thinking_inner_text(inner)) is not None and text:
                    chunk_texts.append(text)

        raw_signature = _read_field(chunk, "signature")
        signature = (
            raw_signature if isinstance(raw_signature, str) and raw_signature else None
        )
        raw_closed = _read_field(chunk, "closed")
        closed = raw_closed if isinstance(raw_closed, bool) else None

        if chunk_texts:
            self._flush_text()
            self._thinking_items.extend(chunk_texts)

        # Only attach ``closed`` when a thinking block is actually open so an
        # orphan metadata-only chunk cannot leak onto a later thinking block.
        if self._thinking_items and closed is not None:
            self._thinking_closed = closed

        if signature is not None:
            # A signature seals the currently open thinking block; if no text
            # was opened, the orphan signature is dropped. Do not flush on
            # ``closed=True`` alone: Mistral sends ``closed=True`` on
            # intermediate deltas, and a signature may arrive on a trailing
            # empty-text chunk in either streaming or non-streaming replies.
            self._flush_thinking(signature=signature)

        return chunk_texts

    def _flush_text(self) -> None:
        if not self._text_buffer:
            return
        self._entries.append(RustTextContentBlock(text="".join(self._text_buffer)))
        self._text_buffer.clear()

    def _flush_thinking(self, *, signature: str | None = None) -> None:
        if not self._thinking_items:
            self._thinking_closed = None
            return
        content: list[RustReasoningContent] = (
            [RustReasoningTextContent(text="".join(self._thinking_items))]
            if self._streamed
            else [RustReasoningTextContent(text=item) for item in self._thinking_items]
        )
        meta: JsonObject = {}
        if signature is not None:
            meta["signature"] = signature
        if self._thinking_closed is not None:
            meta["closed"] = self._thinking_closed
        self._entries.append(RustReasoningPart(content=content, _meta=meta or None))
        self._thinking_items.clear()
        self._thinking_closed = None


def _has_content_output(content: object) -> bool:
    if isinstance(content, str):
        return bool(content)
    if not isinstance(content, list):
        return False
    for chunk in cast(list[object], content):
        chunk_type = _read_field(chunk, "type")
        if chunk_type == "text":
            if isinstance(text := _read_field(chunk, "text"), str) and text:
                return True
        elif chunk_type == "thinking":
            thinking = _read_field(chunk, "thinking")
            if isinstance(thinking, list):
                for inner in cast(list[object], thinking):
                    if (text := _thinking_inner_text(inner)) is not None and text:
                        return True
    return False


def _thinking_inner_text(inner: object) -> str | None:
    """Read text from one ``thinking`` inner item, accepting both dicts and raw strings."""
    if isinstance(inner, str):
        return inner
    if isinstance(text := _read_field(inner, "text"), str):
        return text
    return None


def _server_url_from_api_base(api_base: str) -> str | None:
    if match := re.match(r"(https?://.+)(/v\d+.*)", api_base):
        return match.group(1)
    return api_base.rstrip("/") or None


def _message_payload(
    message: RustMessage,
    *,
    replay_reasoning: bool = True,
    replay_signed_thinking: bool = False,
) -> ChatCompletionStreamRequestMessageTypedDict:
    if isinstance(message, RustSystemMessage | RustUserMessage):
        return cast(
            ChatCompletionStreamRequestMessageTypedDict,
            {"role": message.role, "content": _content(message.content)},
        )
    if isinstance(message, RustAssistantMessage):
        payload: dict[str, Any] = {
            "role": "assistant",
            "content": _assistant_content(
                message.content,
                replay_reasoning=replay_reasoning,
                replay_signed_thinking=replay_signed_thinking,
            ),
        }
        tool_calls = [
            _assistant_tool_call_payload(part)
            for part in message.content
            if isinstance(part, RustModelToolCallPart)
        ]
        if tool_calls:
            payload["tool_calls"] = tool_calls
        return cast(ChatCompletionStreamRequestMessageTypedDict, payload)
    if isinstance(message, RustToolMessage):
        # Tool results may carry image blocks; the API accepts chunked
        # content on tool messages, so pass the blocks through unchanged
        # instead of flattening to text.
        return cast(
            ChatCompletionStreamRequestMessageTypedDict,
            {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "name": message.name,
                "content": _content(message.content),
            },
        )
    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def sent_image_count(messages: Sequence[RustMessage], image_limit: int | None) -> int:
    """How many images a request of ``messages`` sends under ``image_limit``.

    Every role counts: the request sends the images of each message it holds.
    """
    held = sum(
        isinstance(block, RustImageContentBlock)
        for message in messages
        for block in message.content
    )
    return min(held, FALLBACK_IMAGE_LIMIT if image_limit is None else image_limit)


def _assistant_content(
    content: Sequence[Any], *, replay_reasoning: bool, replay_signed_thinking: bool
) -> str | list[dict[str, Any]] | None:
    """Build assistant message content, preserving exact block order when replaying reasoning."""
    if not replay_reasoning or not any(
        isinstance(block, RustReasoningPart) and _thinking_chunk_items(block)
        for block in content
    ):
        return _content(content) or None

    entries: list[tuple[dict[str, Any], int]] = []
    pending_text: list[str] = []
    segment = 0

    def flush_text() -> None:
        if not pending_text:
            return
        joined = "\n\n".join(pending_text)
        pending_text.clear()
        if joined:
            entries.append(({"type": "text", "text": joined}, segment))

    for block in content:
        if isinstance(block, RustModelToolCallPart):
            # Tool calls travel outside ``content``; track the boundary so
            # pre-tool unsigned reasoning is never merged into a post-tool
            # signed thinking block.
            flush_text()
            segment += 1
        elif isinstance(block, RustReasoningPart):
            thinking_items = _thinking_chunk_items(block)
            if not thinking_items:
                continue
            flush_text()
            chunk: dict[str, Any] = {"type": "thinking", "thinking": thinking_items}
            if replay_signed_thinking and (signed_meta := _signed_thinking_meta(block)):
                chunk.update(signed_meta)
            entries.append((chunk, segment))
        elif isinstance(block, RustImageContentBlock):
            flush_text()
            entries.append((
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{block.mime_type};base64,{block.data}"},
                },
                segment,
            ))
        elif (text := _block_text(block)) is not None and text:
            pending_text.append(text)
    flush_text()
    chunks = _coalesce_adjacent_thinking(
        entries, replay_signed_thinking=replay_signed_thinking
    )
    return chunks or None


def _thinking_chunk_items(block: RustReasoningPart) -> list[dict[str, str]]:
    return [
        {"type": "text", "text": item.text}
        for item in block.content
        if isinstance(item, RustReasoningTextContent) and item.text
    ]


def _signed_thinking_meta(block: RustReasoningPart) -> dict[str, Any]:
    """Read ``signature`` and ``closed`` from Mistral reasoning metadata."""
    meta = block.meta
    if not isinstance(meta, Mapping):
        return {}
    result: dict[str, Any] = {}
    if isinstance(signature := meta.get("signature"), str) and signature:
        result["signature"] = signature
    if isinstance(closed := meta.get("closed"), bool):
        result["closed"] = closed
    return result


def _coalesce_adjacent_thinking(
    entries: list[tuple[dict[str, Any], int]], *, replay_signed_thinking: bool
) -> list[dict[str, Any]]:
    """Collapse each contiguous run of thinking chunks into one ``ThinkChunk``.

    Because tool calls travel outside ``content``, a message with thinking
    around a tool call (``[thinking, tool_call, thinking]``) produces adjacent
    thinking chunks in ``content``, and Mistral's request validator allows at
    most one leading ``ThinkChunk``.

    When ``replay_signed_thinking`` is enabled and the run ends with a signed
    block, keep only that final signed block within its own tool-call segment
    (including any directly adjacent preceding unsigned deltas from the same
    block, such as rolled-back target-runtime history) so neither earlier
    signatures nor pre-tool reasoning text are merged into its signed text.
    Otherwise, merge all thinking items in the run into a single unsigned
    ``ThinkChunk``. Interleaved runs separated by text or images stay distinct.
    """
    coalesced: list[dict[str, Any]] = []
    run: list[tuple[dict[str, Any], int]] = []

    def flush_run() -> None:
        if not run:
            return
        last_chunk, last_segment = run[-1]
        last_signature = last_chunk.get("signature") if replay_signed_thinking else None
        if isinstance(last_signature, str) and last_signature:
            segment_start = next(
                index for index, (_, seg) in enumerate(run) if seg == last_segment
            )
            block_start = max(
                (
                    index + 1
                    for index, (chunk, _) in enumerate(run[:-1])
                    if index >= segment_start
                    and isinstance(sig := chunk.get("signature"), str)
                    and sig
                    and sig != last_signature
                ),
                default=segment_start,
            )
            kept = [chunk for chunk, _ in run[block_start:]]
            merged: dict[str, Any] = {
                "type": "thinking",
                "thinking": [item for chunk in kept for item in chunk["thinking"]],
                "signature": last_signature,
            }
            closed = next(
                (
                    chunk["closed"]
                    for chunk in reversed(kept)
                    if isinstance(chunk.get("closed"), bool)
                ),
                None,
            )
            if closed is not None:
                merged["closed"] = closed
            coalesced.append(merged)
        else:
            coalesced.append({
                "type": "thinking",
                "thinking": [item for chunk, _ in run for item in chunk["thinking"]],
            })
        run.clear()

    for chunk, seg in entries:
        if chunk.get("type") == "thinking":
            run.append((chunk, seg))
        else:
            flush_run()
            coalesced.append(chunk)
    flush_run()
    return coalesced


def _keep_recent_images(
    payloads: list[ChatCompletionStreamRequestMessageTypedDict], limit: int
) -> list[ChatCompletionStreamRequestMessageTypedDict]:
    """Replace every image before the ``limit`` most recent ones with a text chunk,
    in place, so the request stays within the route's limit.

    Core already cut the images to its configuration's limit, so under that limit
    this replaces nothing and the request keeps the prefix of the one before.
    """
    kept = 0
    for payload in reversed(payloads):
        content = payload.get("content")
        if not isinstance(content, list):
            continue
        for index in range(len(content) - 1, -1, -1):
            if cast(dict[str, Any], content[index]).get("type") != "image_url":
                continue
            if kept < limit:
                kept += 1
                continue
            content[index] = cast(
                Any,
                {
                    "type": "text",
                    "text": f"[Image removed: only the {limit} most recent images are sent]",
                },
            )
    return payloads


def _content(content: Sequence[Any]) -> str | list[dict[str, Any]]:
    if not any(isinstance(block, RustImageContentBlock) for block in content):
        return _text(content)

    parts: list[dict[str, Any]] = []
    for block in content:
        if (text := _block_text(block)) is not None:
            parts.append({"type": "text", "text": text})
        elif isinstance(block, RustImageContentBlock):
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{block.mime_type};base64,{block.data}"},
            })
    return parts


def _text(content: Sequence[Any]) -> str:
    parts: list[str] = []
    for block in content:
        if (text := _block_text(block)) is not None:
            parts.append(text)
    return "\n\n".join(parts)


def _block_text(block: Any) -> str | None:
    if isinstance(block, RustTextContentBlock):
        return block.text
    if isinstance(block, RustEmbeddedResourceContentBlock) and isinstance(
        block.resource, RustTextResourceContents
    ):
        return _resource_text(block.resource)
    if isinstance(block, RustEmbeddedResourceContentBlock):
        # Embedded file data has no text form; the model gets its link.
        return f"[resource: {block.resource.uri}]"
    if isinstance(block, RustResourceLinkContentBlock):
        return f"[resource: {block.uri}]"
    return None


def _resource_text(resource: RustTextResourceContents) -> str:
    uri = escape(resource.uri, quote=True)
    fence = "````"
    while fence in resource.text:
        fence += "`"
    return f"Resource: {uri}\n{fence}\n{resource.text}\n{fence}"


def _assistant_tool_call_payload(part: RustModelToolCallPart) -> dict[str, Any]:
    return {
        "id": part.id,
        "type": "function",
        "function": {
            "name": part.name,
            "arguments": tool_call_wire_arguments(part.arguments),
        },
    }


# By whether the request streams: the type adapters building the SDK's models
# for its messages and tools, which it would otherwise make on every call.
# Made at import: about 20 to 40 ms, next to the ~570 ms this module's imports
# take.
_SDK_ADAPTERS: dict[bool, tuple[TypeAdapter[list[Any]], TypeAdapter[list[Any]]]] = {
    stream: (TypeAdapter(list[message_type]), TypeAdapter(list[tool_type]))
    for stream, (message_type, tool_type) in {
        True: (
            models.ChatCompletionStreamRequestMessage,
            models.ChatCompletionStreamRequestTool,
        ),
        False: (models.ChatCompletionRequestMessage, models.ChatCompletionRequestTool),
    }.items()
}


def _sdk_inputs(
    messages: Sequence[RustMessage],
    tools: Sequence[RustToolDefinition],
    *,
    replay_reasoning: bool,
    replay_signed_thinking: bool = False,
    stream: bool,
    image_limit: int | None,
) -> tuple[list[Any], list[Any]]:
    message_adapter, tool_adapter = _SDK_ADAPTERS[stream]
    payloads = _keep_recent_images(
        [
            _message_payload(
                message,
                replay_reasoning=replay_reasoning,
                replay_signed_thinking=replay_signed_thinking,
            )
            for message in messages
        ],
        FALLBACK_IMAGE_LIMIT if image_limit is None else image_limit,
    )
    return (
        message_adapter.validate_python(payloads),
        tool_adapter.validate_python([_tool_payload(tool) for tool in tools]),
    )


def _tool_payload(tool: RustToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


def _collect_tool_call_deltas(
    tool_calls: dict[int, dict[str, str]], deltas: object
) -> tuple[bool, list[int]]:
    """Merge a chunk's tool call fragments; return ``(had_deltas, new_indices)``."""
    if not isinstance(deltas, list):
        return False, []
    new_indices: list[int] = []
    for delta in deltas:
        raw_index = _read_field(delta, "index")
        index = raw_index if isinstance(raw_index, int) else len(tool_calls)
        if index not in tool_calls:
            tool_calls[index] = {"id": "", "name": "", "arguments": ""}
            new_indices.append(index)
        current = tool_calls[index]
        if (
            isinstance(identifier := _read_field(delta, "id"), str)
            and identifier != "null"
        ):
            current["id"] = _merge_streamed_value(current["id"], identifier)
        function = _read_field(delta, "function")
        if isinstance(name := _read_field(function, "name"), str) and name:
            current["name"] += name
        if isinstance(arguments := _read_field(function, "arguments"), str):
            current["arguments"] += arguments
    return bool(deltas), new_indices


def _merge_streamed_value(current: str, fragment: str) -> str:
    if not current or fragment.startswith(current):
        return fragment
    if current.endswith(fragment):
        return current
    return current + fragment


def _tool_call_parts_by_index(
    tool_calls: dict[int, dict[str, str]],
) -> dict[int, RustCompletionResultToolCallPart]:
    return {
        index: RustCompletionResultToolCallPart(
            id=values["id"] or f"tool_call_{index}",
            name=values["name"],
            arguments_json=values["arguments"] or "{}",
        )
        for index, values in tool_calls.items()
        if values["name"]
    }


def _message_tool_call_parts(
    tool_calls: object,
) -> list[RustCompletionResultToolCallPart]:
    """Convert a non-streaming message's ``tool_calls`` array to result parts.

    The streaming path accumulates deltas into ``{index: {id, name, arguments}}``
    and renders them through :func:`_tool_call_parts_by_index`. The non-streaming response
    carries complete tool calls under ``message.tool_calls`` with ``id`` and
    ``function.name``/``function.arguments`` fields; this maps that shape to the
    same result parts so both paths produce equivalent ``RustCompletionResult``
    values.
    """
    if not isinstance(tool_calls, list):
        return []
    parts: list[RustCompletionResultToolCallPart] = []
    for index, call in enumerate(tool_calls):
        identifier = _read_field(call, "id")
        function = _read_field(call, "function")
        name = _read_field(function, "name")
        arguments = _read_field(function, "arguments")
        if not isinstance(name, str) or not name:
            continue
        # The SDK types arguments as dict | str; serialise object-shaped
        # arguments so the payload is not silently dropped.
        if isinstance(arguments, str):
            arguments_json = arguments or "{}"
        elif isinstance(arguments, dict):
            arguments_json = json.dumps(arguments, separators=(",", ":"))
        else:
            arguments_json = "{}"
        parts.append(
            RustCompletionResultToolCallPart(
                id=identifier
                if isinstance(identifier, str) and identifier
                else f"tool_call_{index}",
                name=name,
                arguments_json=arguments_json,
            )
        )
    return parts


def _event_data(event: object) -> object:
    return getattr(event, "data", event)


def _read_field(value: object, name: str) -> object:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _first_choice(chunk: object) -> object | None:
    choices = _read_field(chunk, "choices")
    if isinstance(choices, list) and not choices:
        return None
    if not isinstance(choices, list):
        raise ValueError("provider chunk has no first choice")
    return choices[0]


__all__ = ["FALLBACK_IMAGE_LIMIT", "execute_mistral_completion", "sent_image_count"]
