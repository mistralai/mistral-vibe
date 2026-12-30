from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from http import HTTPStatus
import json
import logging
import time

from mistralai_vibe_local_harness.protocol import (
    JsonObject,
    RustCompletionFailedEvent,
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustLLMCallAction,
    RustMessage,
    RustProtocolError,
    RustReasoningPart,
    RustReasoningTextContent,
    RustTextContentBlock,
    RustTokenUsage,
    RustToolDefinition,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe._completion_budget import (
    CompletionBudgetAccountingDeferred,
)
from mistralai_vibe_local_harness.vibe._credential_wait import resolve_credential
from mistralai_vibe_local_harness.vibe._credentials import (
    ProviderAuthRequired,
    ProviderCredentialResult,
    ProviderCredentialSnapshot,
    ProviderRejectionReason,
)
from mistralai_vibe_local_harness.vibe._request_images import without_refused_images
from mistralai_vibe_local_harness.vibe._request_size import request_json_bytes
from mistralai_vibe_local_harness.vibe._route_profile import adapter_capabilities
from mistralai_vibe_local_harness.vibe._runtime_config import (
    CompletionDelta,
    CompletionDeltaSink,
    CompletionPurpose,
    ImageLimitRefusal,
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    MalformedToolCallsTelemetry,
    ModelRequest,
    ProviderRetry,
    ProviderRetrySink,
    ProviderStreamDelta,
    RequestSentTelemetry,
    current_request_images,
)
from mistralai_vibe_local_harness.vibe._session_metadata import provider_metadata
from mistralai_vibe_local_harness.vibe.adapters._aws_errors import (
    refuses_aws_credential,
)
from mistralai_vibe_local_harness.vibe.adapters._correlation import (
    CORRELATION_ID_HEADER,
)
from mistralai_vibe_local_harness.vibe.adapters._provider_failure import (
    ProviderFailure,
    ProviderRefusal,
    read_provider_failure,
)
from mistralai_vibe_local_harness.vibe.adapters._tool_call_finish import (
    MalformedToolCalls,
)
from mistralai_vibe_local_harness.vibe.adapters.generic import (
    execute_generic_completion,
)
from mistralai_vibe_local_harness.vibe.adapters.mistral import (
    FALLBACK_IMAGE_LIMIT,
    execute_mistral_completion,
    sent_image_count,
)
from mistralai_vibe_local_harness.vibe.completion_profile import (
    REASONING_LOWEST,
    REASONING_OFF,
    ProfileError,
    ReasoningSetting,
)
from mistralai_vibe_local_harness.vibe.completion_profile.image_count import (
    UNREAD_IMAGE_LIMIT,
    mistral_image_count_refusal,
)

logger = logging.getLogger(__name__)

# The failure code of a model call whose credential the Host could not check
# within ``LocalRuntimeAdapterConfig.credential_wait_s``.
CREDENTIAL_UNAVAILABLE_CODE = "model_credential_unavailable"

# Stable user-facing message for a rejected credential. The Host authentication
# contract asserts this value character-for-character.
INVALID_API_KEY_MESSAGE = "Invalid API key. Please check your API key and try again."


def invalid_api_key_message(api_key_source: str | None) -> str:
    """The rejection sentence, naming where the key came from.

    ``api_key_source`` is the Host's description of the origin, such as
    "env var MISTRAL_API_KEY" or "the keyring": which places a credential can
    come from is the Host's knowledge, not the Harness's.
    """
    if not api_key_source:
        return INVALID_API_KEY_MESSAGE
    return f"Invalid API key (from {api_key_source}). Please check your API key and try again."


_REJECTION_REASONS: dict[int, ProviderRejectionReason] = {
    HTTPStatus.UNAUTHORIZED: "http_unauthorized",
    HTTPStatus.FORBIDDEN: "http_forbidden",
}

# Publication window for provisional completion fragments. The first fragment
# goes out immediately so visible output appears as soon as the model starts
# answering; later fragments coalesce into one sink call per window so the
# projection's cost stays flat no matter how fast the provider chunks.
_PROVISIONAL_FLUSH_INTERVAL_S = 0.075


class _ProvisionalDeltaEmitter:
    """Coalesce provider chunks into provisional-publication deltas.

    The sink runs while the provider stream is live, so publication is
    best-effort: a sink error is logged and the fragment dropped, never
    surfaced to the model or the turn as a provider failure.
    """

    def __init__(self, action_id: str, turn_id: str, sink: CompletionDeltaSink) -> None:
        self._action_id = action_id
        self._turn_id = turn_id
        self._sink = sink
        self._text = ""
        self._reasoning = ""
        self._last_flush = 0.0
        self._published = False
        # Two producers reach the sink: the provider's chunks and the pump.
        # Fragments append to the entry the projector already holds, so their
        # order is the answer's order -- serialise here rather than leaning on
        # the fairness of a lock two layers down in the runtime.
        self._lock = asyncio.Lock()
        self._pump = asyncio.create_task(self._drain_buffer())

    async def observe(self, delta: ProviderStreamDelta) -> None:
        if not (delta.text or delta.reasoning):
            return
        self._text += delta.text
        self._reasoning += delta.reasoning
        now = time.monotonic()
        if self._published and now - self._last_flush < _PROVISIONAL_FLUSH_INTERVAL_S:
            return
        await self._flush(now)

    async def _drain_buffer(self) -> None:
        """Publish a buffered tail the stream stopped feeding.

        ``observe`` only flushes when a chunk arrives, so without this the last
        fragment of a stalled or finished stream would sit unpublished for as
        long as the stall lasts -- and be lost outright if the user interrupts
        meanwhile. The window bounds staleness instead of the chunk rate doing it.
        """
        while True:
            await asyncio.sleep(_PROVISIONAL_FLUSH_INTERVAL_S)
            if self._text or self._reasoning:
                await self._flush(time.monotonic())

    async def restart(self) -> None:
        """Discard the failed attempt's projected output before a retry."""
        async with self._lock:
            if not self._published and not (self._text or self._reasoning):
                return
            self._text = ""
            self._reasoning = ""
            self._published = False
            self._last_flush = time.monotonic()
            await self._emit(
                CompletionDelta(
                    action_id=self._action_id, turn_id=self._turn_id, restart=True
                )
            )

    async def aclose(self) -> None:
        """Stop the pump and publish whatever it had not yet sent.

        On success the flush is redundant -- the committed entry supersedes the
        projection moments later. On failure or on the interrupt that cancelled
        the stream, it is what keeps the tail of a half-finished answer on
        screen, so the turn settles the whole of what the model produced rather
        than a truncation.
        """
        self._pump.cancel()
        with suppress(asyncio.CancelledError):
            await self._pump
        try:
            await self._flush(time.monotonic())
        finally:
            self._text = ""
            self._reasoning = ""

    async def _flush(self, now: float) -> None:
        async with self._lock:
            self._last_flush = now
            text, reasoning = self._text, self._reasoning
            if not (text or reasoning):
                return
            # The opening fragment resets the action's projection: a recovered or
            # re-dispatched completion carries the same action id, and its stream
            # restates content from the beginning rather than continuing where the
            # abandoned attempt stopped.
            restart = not self._published
            await self._emit(
                CompletionDelta(
                    action_id=self._action_id,
                    turn_id=self._turn_id,
                    text=text,
                    reasoning=reasoning,
                    restart=restart,
                )
            )
            # Dropped from the buffer only once the sink has taken it. A cancel
            # mid-send therefore leaves the fragment for ``aclose`` to resend
            # rather than losing it, and cannot hand back one the projector
            # already applied. ``observe`` appends while the sink runs, so trim
            # the prefix that went out instead of clearing.
            self._text = self._text[len(text) :]
            self._reasoning = self._reasoning[len(reasoning) :]
            self._published = True

    async def _emit(self, delta: CompletionDelta) -> None:
        try:
            await self._sink(delta)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Could not project provisional completion content", exc_info=True
            )


async def execute_completion(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    config: LocalRuntimeAdapterConfig,
    retry_sink: ProviderRetrySink | None = None,
    delta_sink: CompletionDeltaSink | None = None,
) -> RustCompletionSucceededEvent | RustCompletionFailedEvent:
    """Run one Core model call, with the images of the caller's ``request_images``."""
    route = request_route(action, config)
    request_config = _request_config(action, config, route)
    # A standalone compaction request carries the history as a transcript and
    # runs without tools and without reasoning, so it shares nothing with the
    # in-context request that failed and cannot be answered from its cache.
    if action.purpose == "compaction" and action.request == "standalone":
        tools = []
    try:
        credential = await _wait_for_credential(config, action, retry_sink)
    except Exception as exc:
        # A resolver is not allowed to fail the turn with an untyped error.
        return _logged_failure(
            action,
            _stream_failed_event(action, exc, provider=config.provider, route=route),
            cause=exc,
            elapsed_s=None,
        )
    if isinstance(credential, ProviderAuthRequired):
        return _auth_required_event(action, credential)

    messages = without_refused_images(messages, request_config)

    # Emit before the provider call and outside the try so a sink error is not
    # misclassified as a provider stream failure.
    _emit_request_sent(action, messages, config, route)
    started = time.perf_counter()

    # Built last: the emitter owns a publication task that only ``aclose`` stops,
    # so no return may sit between here and the block whose ``finally`` closes it.
    # ``CompletionDelta.turn_id`` says why a turn is required, and the protocol
    # already guarantees agent calls carry one; this narrows rather than checks.
    emitter = (
        _ProvisionalDeltaEmitter(action.action_id, action.turn_id, delta_sink)
        if delta_sink is not None
        and action.purpose == "agent"
        and action.turn_id is not None
        else None
    )

    reasoning_watch = _reasoning_watch(action, config)
    # Whether this call's retry notice is up, so its end can take it down.
    retry_shown = False

    async def on_retry(retry: ProviderRetry | None) -> None:
        nonlocal retry_shown
        # Only a real retry restarts the projection; a ``None`` payload is the
        # "recovered" signal the adapters send once an attempt succeeds.
        if retry is not None and emitter is not None:
            await emitter.restart()
        if retry is not None and reasoning_watch is not None:
            reasoning_watch.restart()
        if retry_sink is None or action.turn_id is None:
            return
        retry_shown = retry is not None
        try:
            await retry_sink(
                turn_id=action.turn_id, call_id=action.action_id, retry=retry
            )
        except Exception:
            logger.warning("Could not report provider retry", exc_info=True)

    retry_observer = (
        on_retry
        if (retry_sink is not None and action.turn_id is not None)
        or emitter is not None
        or reasoning_watch is not None
        else None
    )
    on_delta = (
        emitter.observe
        if emitter is not None
        else reasoning_watch.observe
        if reasoning_watch is not None
        else None
    )
    malformed = MalformedToolCalls()
    succeeded = False
    # The credential the request carries; a refused one may be replaced once.
    sent = _SentCredential(credential)
    try:
        result = await _call_with_replay(
            lambda current: _call_provider(
                action,
                messages,
                tools,
                request_config,
                current,
                route,
                on_retry=retry_observer,
                on_delta=on_delta,
                malformed=malformed,
            ),
            sent,
            lambda exc: _replacement_after_refusal(
                action,
                exc,
                config,
                sent.credential,
                route,
                retry_sink,
                elapsed_s=time.perf_counter() - started,
            ),
            on_replay=lambda: _before_replay(emitter, reasoning_watch, on_retry),
        )
        if isinstance(result, RustCompletionFailedEvent):
            return _report_refusal(action, messages, tools, config, result)
        succeeded = True
    except CompactionReasoningLimitExceeded as stopped:
        succeeded = True
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=_reasoning_cut_off_result(stopped, messages, tools),
        )
    except Exception as exc:
        if isinstance(exc, ProviderRefusal) and emitter is not None:
            # Text streamed before a refusal is not an answer. Withdraw it, as a
            # retry does, instead of letting the failed turn settle it.
            await emitter.restart()
        return _report_refusal(
            action,
            messages,
            tools,
            config,
            await _call_failure(
                action,
                exc,
                config,
                sent.credential,
                route,
                elapsed_s=time.perf_counter() - started,
                report_image_limit=partial(
                    _report_image_limit_refusal,
                    config=request_config,
                    route=route,
                    messages=messages,
                ),
            ),
        )
    finally:
        if emitter is not None:
            await emitter.aclose()
        # A call that fails for good after announcing a retry is not recovered,
        # so nothing else takes its notice down before the Turn goes on.
        if retry_shown:
            await on_retry(None)
        _report_malformed_tool_calls(
            action, config, route, malformed, succeeded=succeeded
        )
    # Reported once the call succeeded, so the input a Host holds always pairs
    # with the usage this result reports; outside the try so a sink error is not
    # misclassified as a provider stream failure.
    _emit_model_request(action, messages, tools, config)
    return RustCompletionSucceededEvent(action_id=action.action_id, result=result)


@dataclass(slots=True)
class _SentCredential:
    """The credential the current request carries."""

    credential: ProviderCredentialSnapshot


async def _call_with_replay(
    call: Callable[[ProviderCredentialSnapshot], Awaitable[RustCompletionResult]],
    sent: _SentCredential,
    replacement_after_refusal: Callable[
        [Exception], Awaitable[ProviderCredentialSnapshot | RustCompletionFailedEvent]
    ],
    *,
    on_replay: Callable[[], Awaitable[None]],
) -> RustCompletionResult | RustCompletionFailedEvent:
    """Run ``call``, replaying it once with a replacement credential when the
    provider refuses the one it sent with HTTP 401.

    Any other failure, and a refusal of the replay, propagates.
    """
    try:
        return await call(sent.credential)
    except Exception as exc:
        if (
            credential_rejection(read_provider_failure(exc), sent.credential)
            != "http_unauthorized"
        ):
            raise
        replacement = await replacement_after_refusal(exc)
    if isinstance(replacement, RustCompletionFailedEvent):
        return replacement
    await on_replay()
    sent.credential = replacement
    return await call(replacement)


async def _before_replay(
    emitter: _ProvisionalDeltaEmitter | None,
    reasoning_watch: _ReasoningWatch | None,
    on_retry: Callable[[ProviderRetry | None], Awaitable[None]],
) -> None:
    """Withdraw a refused attempt's output before its replay, as a retry does,
    and the retry notice it may have left up: a retry that ends in a refusal
    is never recovered, so nothing else clears it.
    """
    if emitter is not None:
        await emitter.restart()
    if reasoning_watch is not None:
        reasoning_watch.restart()
    await on_retry(None)


async def _call_provider(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    request_config: LocalRuntimeAdapterConfig,
    credential: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    *,
    on_retry: Callable[[ProviderRetry | None], Awaitable[None]] | None,
    on_delta: Callable[[ProviderStreamDelta], Awaitable[None]] | None,
    malformed: MalformedToolCalls,
) -> RustCompletionResult:
    """Run the completion on the configured backend with ``credential``."""
    metadata = provider_metadata(request_config, action.purpose, action.iteration)
    if request_config.backend == "mistral":
        # Compaction streams too, although nothing is published from it: a
        # long summary sent as one plain response transfers no bytes until
        # it is complete, and proxies that close idle connections cut it.
        return await execute_mistral_completion(
            messages,
            tools,
            request_config,
            credential,
            route,
            stream=True,
            metadata=metadata,
            on_retry=on_retry,
            on_delta=on_delta,
            malformed=malformed,
        )
    if request_config.backend == "generic":
        return await execute_generic_completion(
            messages,
            tools,
            request_config,
            credential,
            route=route,
            metadata=metadata,
            on_retry=on_retry,
            on_delta=on_delta,
            malformed=malformed,
        )
    raise ValueError(f"Unsupported completion backend: {request_config.backend}")


def _report_image_limit_refusal(
    failure: ProviderFailure,
    *,
    config: LocalRuntimeAdapterConfig,
    route: LocalModelRoute,
    messages: Sequence[RustMessage],
) -> None:
    """Tell the call's refusal sink the route's image limit, when ``failure``
    refused the request for holding more images than the route takes.
    """
    images = current_request_images()
    sink = images.refusal_sink
    if sink is None:
        return
    sent_images = sent_image_count(messages, images.limit)
    limit = refused_image_limit(failure, sent_images)
    if limit is None:
        return
    logger.info(
        "The provider refused %d images; the route takes %d", sent_images, limit
    )
    try:
        sink(
            ImageLimitRefusal(base_url=config.base_url, model=route.model, limit=limit)
        )
    except Exception:
        logger.warning("Could not report the refused image limit", exc_info=True)


def refused_image_limit(failure: ProviderFailure, sent_images: int) -> int | None:
    """The image limit a Mistral API refusal of a request of ``sent_images`` images
    gives, or None when it is not a refusal for too many images.

    The completion profile's rule reads the refusal (``mistral_image_count_refusal``).
    A count refusal whose limit cannot be read falls to ``FALLBACK_IMAGE_LIMIT``, which many routes take, when the request held
    more: without a limit, every later request would be refused too.
    """
    status = None if failure.response is None else failure.response.status
    refused = mistral_image_count_refusal(status, failure.body)
    if refused != UNREAD_IMAGE_LIMIT:
        return refused
    return FALLBACK_IMAGE_LIMIT if sent_images > FALLBACK_IMAGE_LIMIT else None


async def _replacement_after_refusal(
    action: RustLLMCallAction,
    exc: Exception,
    config: LocalRuntimeAdapterConfig,
    sent: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    retry_sink: ProviderRetrySink | None,
    *,
    elapsed_s: float,
) -> ProviderCredentialSnapshot | RustCompletionFailedEvent:
    """The credential to replay a request the provider refused with HTTP 401,
    or the call's failure when there is none.

    A credential can expire while its request is in flight, for example when
    the computer sleeps during a long stream and the retry after the wake
    sends it again. Its owner may already hold a replacement, or issue one
    when told of the refusal. Only a credential whose revision changed is
    replayed, and only once: an unchanged credential, such as a static API
    key, or a second refusal fails the call as before. When the owner instead
    answers ``ProviderAuthRequired``, its typed reason, retryability and
    message are surfaced directly (for example, an expired sign-in or a
    credential that stays unavailable past the wait).
    """
    await config.credentials.reject(
        observed_revision=sent.revision, reason="http_unauthorized"
    )
    try:
        replacement = await _wait_for_credential(config, action, retry_sink)
    except Exception:
        logger.warning("Could not resolve a replacement credential", exc_info=True)
        replacement = None
    if (
        isinstance(replacement, ProviderCredentialSnapshot)
        and replacement.revision != sent.revision
    ):
        logger.info(
            "Provider refused credential revision %s; replaying the request once "
            "with revision %s (turn_id=%s action_id=%s)",
            sent.revision,
            replacement.revision,
            action.turn_id,
            action.action_id,
        )
        return replacement
    failure_event = _refusal_failure_event(
        action,
        exc,
        config,
        sent,
        route,
        "http_unauthorized",
        replacement if isinstance(replacement, ProviderAuthRequired) else None,
    )
    return _logged_failure(action, failure_event, cause=exc, elapsed_s=elapsed_s)


async def _wait_for_credential(
    config: LocalRuntimeAdapterConfig,
    action: RustLLMCallAction,
    retry_sink: ProviderRetrySink | None,
) -> ProviderCredentialResult:
    """Resolve the call's credential, showing a wait for an unchecked one as a
    retry of the call.
    """
    turn_id = action.turn_id

    async def notice(retry: ProviderRetry | None) -> None:
        if retry_sink is None or turn_id is None:
            return
        try:
            await retry_sink(turn_id=turn_id, call_id=action.action_id, retry=retry)
        except Exception:
            logger.warning("Could not report the credential wait", exc_info=True)

    return await resolve_credential(
        config.credentials, wait_s=config.credential_wait_s, notices=notice
    )


async def _call_failure(
    action: RustLLMCallAction,
    exc: Exception,
    config: LocalRuntimeAdapterConfig,
    credential: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    *,
    elapsed_s: float,
    report_image_limit: Callable[[ProviderFailure], None],
) -> RustCompletionFailedEvent:
    """Type a provider call's failure, and report a refused credential or image
    count.
    """
    failure = read_provider_failure(exc)
    report_image_limit(failure)
    rejection = credential_rejection(failure, credential)
    if rejection is None:
        failure_event = (
            _refusal_event(action, exc, provider=config.provider, route=route)
            if isinstance(exc, ProviderRefusal)
            else _stream_failed_event(
                action, exc, provider=config.provider, route=route
            )
        )
        return _logged_failure(action, failure_event, cause=exc, elapsed_s=elapsed_s)
    # Tell the credential's owner what the borrower observed, so the
    # material just refused is not re-sent on the next turn.
    await config.credentials.reject(
        observed_revision=credential.revision, reason=rejection
    )
    after_refusal: ProviderAuthRequired | None = None
    if rejection == "http_unauthorized":
        # A replayed credential that fails 401 again may leave the owner in a
        # typed auth-required state (for example, unauthorized after refresh);
        # check once without waiting or replaying so its wording surfaces on
        # this turn rather than falling back to a generic invalid-key message.
        try:
            resolved = await config.credentials.resolve()
        except Exception:
            logger.warning(
                "Could not inspect credential state after refusal", exc_info=True
            )
            resolved = None
        if isinstance(resolved, ProviderAuthRequired):
            after_refusal = resolved
    return _logged_failure(
        action,
        _refusal_failure_event(
            action, exc, config, credential, route, rejection, after_refusal
        ),
        cause=exc,
        elapsed_s=elapsed_s,
    )


def _refusal_failure_event(
    action: RustLLMCallAction,
    exc: Exception,
    config: LocalRuntimeAdapterConfig,
    credential: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    reason: ProviderRejectionReason,
    auth_required: ProviderAuthRequired | None,
) -> RustCompletionFailedEvent:
    details = _failure_details(action, config.provider, route, exc)
    if auth_required is not None:
        return _auth_required_event(action, auth_required, details=details)
    return _unauthorized_event(
        action,
        reason,
        credential.api_key_source,
        details=details,
        failure=read_provider_failure(exc),
    )


def _reasoning_watch(
    action: RustLLMCallAction, config: LocalRuntimeAdapterConfig
) -> _ReasoningWatch | None:
    """Watch an in-context compaction request's reasoning, if a limit is set.

    The standalone request is not watched: it already runs without reasoning.
    """
    limit_tokens = config.compaction_reasoning_limit_tokens
    if (
        action.purpose != "compaction"
        or action.request == "standalone"
        or limit_tokens is None
    ):
        return None
    return _ReasoningWatch(limit_tokens)


class CompactionReasoningLimitExceeded(CompletionBudgetAccountingDeferred):
    """An in-context compaction request reasoned past its limit.

    Raised from the stream observer, so the provider call stops reading the
    stream and closes it. The call is not retried: it is reported as a reply
    cut off at its output limit, which Core answers with its cut-off retry, the
    standalone request without reasoning. The limit needs no failure code.
    """

    def __init__(
        self, limit_tokens: int, estimated_tokens: int, reasoning: str
    ) -> None:
        super().__init__(
            f"Compaction reasoning reached about {estimated_tokens} tokens, past "
            f"the {limit_tokens}-token limit."
        )
        self.limit_tokens = limit_tokens
        self.estimated_tokens = estimated_tokens
        self.reasoning = reasoning


def _reasoning_cut_off_result(
    stopped: CompactionReasoningLimitExceeded,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
) -> RustCompletionResult:
    """The reply a stopped compaction request is reported as.

    It holds the reasoning read so far and no answer, with the output limit as
    its finish reason. The provider sent no usage, so the usage is estimated
    from the request and the reasoning.
    """
    input_tokens = _approximate_tokens(request_json_bytes(messages, tools))
    return RustCompletionResult(
        parts=[
            RustReasoningPart(
                content=[RustReasoningTextContent(text=stopped.reasoning)]
            )
        ],
        finish_reason="length",
        usage=RustTokenUsage(
            input_tokens=input_tokens,
            output_tokens=stopped.estimated_tokens,
            total_tokens=input_tokens + stopped.estimated_tokens,
        ),
    )


class _ReasoningWatch:
    """Stop an in-context compaction request that keeps reasoning.

    A summary needs little reasoning. A request that reasons for tens of
    thousands of tokens is spending its output budget on the conversation
    rather than summarizing it, so it is abandoned early instead of running to
    the output cap. It stops on the delta that takes the count past the limit.

    Only a reply that is still reasoning is stopped: once answer text or a tool
    call arrives, what the model writes is kept whatever its reasoning cost, as
    in the agents_sdk runtime. The chunk that starts the answer is not counted,
    even when it carries reasoning too. Redacted reasoning carries no text, reasoning or
    tool call, so the watch never sees it: it stays on and the opaque bytes,
    which have no token meaning, are not counted.
    """

    def __init__(self, limit_tokens: int) -> None:
        self._limit_tokens = limit_tokens
        self._reasoning: list[str] = []
        self._reasoning_bytes = 0
        self._answering = False

    def restart(self) -> None:
        self._reasoning = []
        self._reasoning_bytes = 0
        self._answering = False

    async def observe(self, delta: ProviderStreamDelta) -> None:
        if self._answering:
            return
        if delta.text or delta.tool_call:
            # The answer has started: what this chunk reasons is not counted.
            self._answering = True
            return
        if delta.reasoning:
            self._reasoning.append(delta.reasoning)
        self._reasoning_bytes += len(delta.reasoning.encode())
        estimated_tokens = _approximate_tokens(self._reasoning_bytes)
        if estimated_tokens > self._limit_tokens:
            raise CompactionReasoningLimitExceeded(
                self._limit_tokens, estimated_tokens, "".join(self._reasoning)
            )


def request_route(
    action: RustLLMCallAction, config: LocalRuntimeAdapterConfig
) -> LocalModelRoute:
    """The model route one Core request runs on.

    Compaction runs on the compaction route. The in-context request keeps the
    route's reasoning, so it shares the agent request's prefix; the standalone
    request asks for the least reasoning the model takes. That is the request's
    own setting, so the adapter still knows whether the route reasons.
    """
    if action.purpose != "compaction":
        return config.active_model
    route = config.compaction_model
    if action.request == "standalone":
        return replace(route, request_thinking=REASONING_LOWEST)
    return route


def _request_config(
    action: RustLLMCallAction, config: LocalRuntimeAdapterConfig, route: LocalModelRoute
) -> LocalRuntimeAdapterConfig:
    """The config one Core request is sent with.

    The output cap for the request's purpose becomes its ``max_tokens``, held to
    the model's known max output, to the room its window leaves at the
    compaction threshold, and to the session's own pin.
    """
    cap = (
        config.compaction_max_tokens
        if action.purpose == "compaction"
        else config.agent_max_tokens
    )
    if cap is None:
        return config
    for bound in (route.max_output_tokens, route.output_room, config.max_tokens):
        if bound is not None:
            cap = min(cap, bound)
    return replace(config, max_tokens=cap)


_APPROX_BYTES_PER_TOKEN = 4


def _approximate_tokens(byte_count: int) -> int:
    return -(-max(byte_count, 0) // _APPROX_BYTES_PER_TOKEN)


def _text_length(content: Iterable[object]) -> int:
    """Sum text-block characters, ignoring non-text parts (images, tool calls).

    Harness messages carry typed content blocks, so only ``text`` blocks count.
    """
    return sum(
        len(block.text) for block in content if isinstance(block, RustTextContentBlock)
    )


def report_request_sent(
    messages: list[RustMessage],
    config: LocalRuntimeAdapterConfig,
    route: LocalModelRoute,
    *,
    purpose: CompletionPurpose,
    iteration: int,
    turn_id: str | None = None,
) -> None:
    """Report a completion request's shape to the Host's telemetry sink.

    Counts text characters across the whole context and uses the last user
    message as the prompt size. Shared by Core-driven LLM call actions and
    Runtime-issued utility completions (the smart-approve classifier) so every
    provider call is counted the same way.
    """
    sink = config.request_sent_sink
    if sink is None:
        return
    nb_context_chars = 0
    nb_prompt_chars = 0
    for message in messages:
        chars = _text_length(message.content)
        nb_context_chars += chars
        if isinstance(message, RustUserMessage):
            nb_prompt_chars = chars
    sink(
        RequestSentTelemetry(
            model=route.model,
            purpose=purpose,
            iteration=iteration,
            nb_context_chars=nb_context_chars,
            nb_context_messages=len(messages),
            nb_prompt_chars=nb_prompt_chars,
            turn_id=turn_id,
            reasoning_effort=sent_reasoning(config, route),
        )
    )


def sent_reasoning(
    config: LocalRuntimeAdapterConfig, route: LocalModelRoute
) -> ReasoningSetting:
    """The reasoning setting the request sends, or off when it sends none.

    A configuration no adapter accepts sends nothing; its call fails on its own.
    """
    try:
        setting = route.reasoning_setting(adapter_capabilities(config).wire)
    except ProfileError:
        return REASONING_OFF
    return REASONING_OFF if setting is None else setting


def _emit_request_sent(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    config: LocalRuntimeAdapterConfig,
    route: LocalModelRoute,
) -> None:
    report_request_sent(
        messages,
        config,
        route,
        purpose=action.purpose,
        iteration=action.iteration,
        turn_id=action.turn_id,
    )


def _emit_model_request(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    config: LocalRuntimeAdapterConfig,
    *,
    refusal: str | None = None,
) -> None:
    """Report an agent call's model input to the Host's model request sink.

    Only agent calls are reported, and compaction calls the provider refused
    as too long: a compaction request carries a summary prompt, not the
    context the agent works in, but its refusal measures its model's window.
    """
    sink = config.model_request_sink
    reported = action.purpose == "agent" or (
        refusal is not None and action.purpose == "compaction"
    )
    if sink is None or not reported or action.turn_id is None:
        return
    sink(
        ModelRequest(
            turn_id=action.turn_id,
            messages=tuple(messages),
            tools=tuple(tools),
            refusal=refusal,
            purpose=action.purpose,
        )
    )


def _report_refusal(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    config: LocalRuntimeAdapterConfig,
    failed: RustCompletionFailedEvent,
) -> RustCompletionFailedEvent:
    """Report an agent or compaction call the provider refused as over the
    context window, then return its failure.

    Marked with the provider's answer: it pairs with no usage, so a Host
    measuring the context keeps its newest successful input. A sink error is
    logged, never raised: the refusal is what the Turn reads.
    """
    if failed.error.code != "context_overflow":
        return failed
    try:
        _emit_model_request(
            action, messages, tools, config, refusal=failed.error.message
        )
    except Exception:
        logger.warning("Could not report a refused model request", exc_info=True)
    return failed


def _report_malformed_tool_calls(
    action: RustLLMCallAction,
    config: LocalRuntimeAdapterConfig,
    route: LocalModelRoute,
    malformed: MalformedToolCalls,
    *,
    succeeded: bool,
) -> None:
    """Report the repairs one completion needed to the Host's telemetry sink.

    Runs once the completion has ended, so a sink error is logged rather than
    raised: it must not replace the completion's own result.
    """
    sink = config.malformed_tool_calls_sink
    if sink is None or not malformed:
        return
    try:
        sink(
            MalformedToolCallsTelemetry(
                model=route.model,
                backend=config.backend,
                api_style=config.api_style,
                purpose=action.purpose,
                iteration=action.iteration,
                reasons=tuple(sorted(malformed.reasons)),
                nb_unusable_attempts=malformed.unusable_attempts,
                nb_dropped_tool_calls=malformed.dropped_tool_calls,
                succeeded=succeeded,
                turn_id=action.turn_id,
            )
        )
    except Exception:
        logger.warning("Could not report malformed tool calls", exc_info=True)


def credential_rejection(
    failure: ProviderFailure, sent: ProviderCredentialSnapshot
) -> ProviderRejectionReason | None:
    """Why the provider refused the credential ``sent``, when the failure says
    it did.

    AWS answers expired or unknown keys with HTTP 403 rather than 401. For a
    request signed with AWS credentials, such a 403 counts as a 401, so the
    credential's owner can replace the keys; any other 403 stays one.
    """
    if failure.response is None:
        return None
    if sent.aws is not None and refuses_aws_credential(failure):
        return "http_unauthorized"
    return _REJECTION_REASONS.get(failure.response.status)


def _auth_required_event(
    action: RustLLMCallAction,
    credential: ProviderAuthRequired,
    *,
    details: JsonObject | None = None,
) -> RustCompletionFailedEvent:
    # A credential that could not be checked is not a bad one: nothing was
    # sent, and the same request may pass once the Host can answer.
    unavailable = credential.reason == "unavailable"
    auth_details: JsonObject = {
        "provider": credential.provider,
        "reason": credential.reason,
    }
    event_details = (
        auth_details
        if unavailable or details is None
        else (
            details
            | {
                "provider": credential.provider or details["provider"],
                "reason": credential.reason,
            }
        )
    )
    return RustCompletionFailedEvent(
        action_id=action.action_id,
        error=RustProtocolError(
            code=CREDENTIAL_UNAVAILABLE_CODE if unavailable else "model_unauthorized",
            message=credential.message,
            retryable=unavailable,
            details=event_details,
        ),
    )


def _refused_request_message(failure: ProviderFailure) -> str:
    """The sentence for a request the provider refused without blaming the key.

    HTTP 403 covers causes a retry without a new key can only repeat -- a
    subscription tier without the model, an org restricted from a feature --
    and the provider's own body says which. Without one, the failure's
    rendered message is whatever the transport felt like saying, so a fixed
    sentence keeps the refusal distinguishable from other errors.
    """
    if failure.explanation:
        return f"The model provider refused this request: {failure.explanation}"
    return "The model provider refused this request (HTTP 403)."


def _unauthorized_event(
    action: RustLLMCallAction,
    reason: ProviderRejectionReason,
    api_key_source: str | None,
    *,
    details: JsonObject,
    failure: ProviderFailure,
) -> RustCompletionFailedEvent:
    # Only a 401 says the credential itself was refused, so only its message
    # names or blames the key. A 403 is the provider refusing the account or
    # the request, and the provider's own explanation names the real cause.
    refused_key = api_key_source if reason == "http_unauthorized" else None
    return RustCompletionFailedEvent(
        action_id=action.action_id,
        error=RustProtocolError(
            code="model_unauthorized",
            message=(
                invalid_api_key_message(refused_key)
                if reason == "http_unauthorized"
                else _refused_request_message(failure)
            ),
            retryable=False,
            details=details | {"reason": reason},
        ),
    )


def _logged_failure(
    action: RustLLMCallAction,
    event: RustCompletionFailedEvent,
    *,
    cause: BaseException,
    elapsed_s: float | None,
) -> RustCompletionFailedEvent:
    """Record a failed model call in the Host log before the turn reports it.

    The failure event only reaches the session projection; without this record
    the process log shows a request going out and nothing after it. The record
    carries the traceback of ``cause``, since some transport errors have an
    empty message and their type alone does not say where they were raised.
    """
    error = event.error
    logger.warning(
        "Model call failed code=%s purpose=%s turn_id=%s action_id=%s "
        "elapsed_s=%s details=%s message=%s",
        error.code,
        action.purpose,
        action.turn_id,
        action.action_id,
        "n/a" if elapsed_s is None else f"{elapsed_s:.1f}",
        json.dumps(error.details, sort_keys=True),
        error.message,
        exc_info=cause,
    )
    return event


def _stream_failed_event(
    action: RustLLMCallAction,
    exc: BaseException,
    *,
    provider: str,
    route: LocalModelRoute,
) -> RustCompletionFailedEvent:
    failure = read_provider_failure(exc)
    code, message = _stream_failure(failure, route.model)
    details = _failure_details(action, provider, route, exc)
    if code == "model_billing_denied":
        details |= _payment_refusal_details(failure)
    return RustCompletionFailedEvent(
        action_id=action.action_id,
        error=RustProtocolError(
            code=code, message=message, retryable=False, details=details
        ),
    )


def _stream_failure(failure: ProviderFailure, model: str) -> tuple[str, str]:
    """The failure code, and the sentence the user reads."""
    # A prompt over the model's window fails the same way on every retry.
    if failure.context_overflow:
        return "context_overflow", failure.message
    # The model is configured to take images but its provider refuses them.
    # The image stays in history, so every later request fails the same way
    # until the user changes the model or its configuration.
    if _refuses_image_input(failure):
        return "images_not_supported", (
            f"Model `{model}` does not accept images. Switch with /model, or set "
            "supports_images = false for this model in your config."
        )
    # A refused payment holds until the account can pay again, so another
    # attempt fails the same way. The provider's own sentence says why and when
    # that changes; the status line and raw body around it would bury it.
    if (
        failure.response is not None
        and failure.response.status == HTTPStatus.PAYMENT_REQUIRED
    ):
        return "model_billing_denied", failure.explanation or failure.message
    return "model_stream_failed", failure.message


def _refuses_image_input(failure: ProviderFailure) -> bool:
    """Whether the provider refused the request because it carried an image.

    The provider's sentence decides, not its error code: Mistral answers code
    3051 for this refusal and for unrelated ones, such as a prompt over the
    context window or too many images.
    """
    return (
        failure.response is not None
        and failure.response.status == HTTPStatus.BAD_REQUEST
        and failure.explanation is not None
        and _IMAGE_INPUT_REFUSAL in failure.explanation.lower()
    )


# Mistral's sentence: "Image input is not enabled for this model".
_IMAGE_INPUT_REFUSAL = "image input is not enabled"


def _payment_refusal_details(failure: ProviderFailure) -> JsonObject:
    """What refused the payment, as ``reason``, and the provider's sentence.

    The reason tells a spent budget from a spending limit, which a client words
    differently: a spending limit's sentence says when it resets, which no
    generic wording can.
    Twin: mistralai.vibe.harness.runtime.completion.providers.mistral keeps the
    same keys for the same refusal.
    """
    details: JsonObject = {}
    if failure.error_type is not None:
        details["reason"] = failure.error_type
    if failure.explanation is not None:
        details["message"] = failure.explanation
    return details


def _refusal_event(
    action: RustLLMCallAction,
    refusal: ProviderRefusal,
    *,
    provider: str,
    route: LocalModelRoute,
) -> RustCompletionFailedEvent:
    """Fail the call rather than accept an answer the model declined to give.

    Accepting it would make the declined turn part of the conversation that
    every later request repeats.
    """
    details = _failure_details(action, provider, route, refusal)
    if refusal.category is not None:
        details["category"] = refusal.category
    if refusal.explanation is not None:
        details["explanation"] = refusal.explanation
    return RustCompletionFailedEvent(
        action_id=action.action_id,
        error=RustProtocolError(
            code="model_refused", message=str(refusal), retryable=False, details=details
        ),
    )


def _failure_details(
    action: RustLLMCallAction, provider: str, route: LocalModelRoute, exc: BaseException
) -> JsonObject:
    details: JsonObject = {
        "provider": provider,
        "model": route.model,
        "purpose": action.purpose,
        "exceptionType": type(exc).__name__,
    }
    failure = read_provider_failure(exc)
    response = failure.response
    if response is None:
        return details
    details["httpStatus"] = response.status
    if failure.error_code is not None:
        details["apiErrorCode"] = failure.error_code
    # Only the failed response identifies this request; a previous response's
    # correlation ID belongs to a different completion or retry attempt.
    if correlation_id := response.headers.get(CORRELATION_ID_HEADER):
        details["correlationId"] = correlation_id
    return details


__all__ = [
    "CREDENTIAL_UNAVAILABLE_CODE",
    "INVALID_API_KEY_MESSAGE",
    "CompactionReasoningLimitExceeded",
    "credential_rejection",
    "execute_completion",
    "invalid_api_key_message",
    "request_route",
]
