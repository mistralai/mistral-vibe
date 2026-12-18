from __future__ import annotations

import base64
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from vibe.core.config.models import MissingAPIKeyError
from vibe.core.llm.reasoning import profile_thinking, written_reasoning_levels
from vibe.core.types import FileImageSource, InlineImageSource, LLMMessage, Role
from vibe.utils.api_keys import resolve_api_key
from vibe.utils.http import harness_client_certificate
from vibe.utils.keyring_reads import traced_after_keyring_reads
from vibe.utils.session_environment import credential_variables

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from mistralai_vibe_local_harness.protocol import RustContentBlock, RustMessage
    from mistralai_vibe_local_harness.vibe import (
        CompletionPricing,
        LocalRuntimeAdapterConfig,
        ProviderCredentialProvider,
        ProviderRetry,
        ProviderRetryObserver,
        ProviderStreamDelta,
        SharedCompletionBudget,
        UtilityReply,
    )
    from mistralai_vibe_local_harness.vibe.completion_profile import (
        CompiledProfile,
        ReasoningSupport,
        RequestReasoning,
    )
    from vibe.config_values import ThinkingLevel
    from vibe.core.config import ModelConfig, ProviderConfig, VibeConfigSchema
    from vibe.core.types import ImageAttachment
    from vibe.utils.http import ClientCertificate

__all__ = ["CompletionTransport", "ImageReadError", "complete_once"]

_IMAGE_CACHE_MAX = 32


class ImageReadError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class CompletionTransport:
    """How long a side call may take, which certificate roots it trusts, and
    which client certificate it presents.
    """

    timeout_s: float
    retry_budget_s: float
    stream_idle_timeout_s: float | None
    enable_system_trust_store: bool
    client_certificate: ClientCertificate | None = None
    http_transport_pool: object | None = None

    @classmethod
    def from_config(
        cls, config: VibeConfigSchema, *, http_transport_pool: object | None = None
    ) -> CompletionTransport:
        """The limits the session's own completions run with."""
        return cls(
            timeout_s=config.api_timeout,
            retry_budget_s=config.api_retry_max_elapsed_time,
            stream_idle_timeout_s=config.api_stream_idle_timeout or None,
            enable_system_trust_store=config.enable_system_trust_store,
            client_certificate=config.tls_client_certificate(),
            http_transport_pool=http_transport_pool,
        )


async def complete_once(  # noqa: PLR0913 - one request knob each, all keyword-only
    *,
    provider: ProviderConfig,
    model: ModelConfig,
    messages: Sequence[LLMMessage],
    max_tokens: int | None,
    metadata: Mapping[str, str],
    transport: CompletionTransport,
    temperature: float | None = None,
    request_thinking: RequestReasoning | None = None,
    credentials: ProviderCredentialProvider | None = None,
    on_request: Callable[[str], None] | None = None,
    thinking: ThinkingLevel | None = None,
    max_output_tokens: int | None | Literal["model"] = "model",
    extra_headers: Mapping[str, str] | None = None,
    on_retry: ProviderRetryObserver | None = None,
    pricing: CompletionPricing | None = None,
    reasoning: ReasoningSupport | None | Literal["model"] = "model",
    budget: SharedCompletionBudget | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
) -> UtilityReply:
    """One completion outside a turn, on the Harness provider adapters.

    ``credentials`` is the session's credential for ``provider`` (the
    connection's sign-in for a Mistral provider); without it, the provider's
    API key. Raises ``UtilityCompletionError`` when the provider call fails,
    or when ``credentials`` has no credential to send. ``on_request`` gets the
    reasoning setting the request sends just before the provider call.

    ``thinking`` replaces the model's compiled level; ``max_output_tokens``
    replaces the model's output cap (``None`` sends none); ``extra_headers``
    replaces the provider's headers; ``on_retry`` sees each provider retry;
    ``pricing`` is the model's price, which a budget charges the call at;
    ``reasoning`` replaces the reasoning levels compiled for the model;
    ``budget`` admits the call before it is sent and is charged its usage, a
    refusal raising ``UtilityCompletionError`` from ``CompletionBudgetDenied``.
    ``on_text`` gets the whole reply written so far each time it grows, from
    the start again after a provider retry.
    """
    # Imported here: the Harness pulls the provider SDKs, which stay off the
    # CLI startup path.
    from mistralai_vibe_local_harness.vibe import (
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
        ProviderAuthRequired,
        ProviderCredentialSnapshot,
        UtilityCompletionError,
        execute_utility_completion,
        sent_reasoning,
    )

    if credentials is None:
        # Sends the key: a keyring read the event loop left to a thread is
        # awaited, never taken for a missing key. A keyring read of this call's
        # that failed, or is still running after the wait, fails the call
        # rather than send it without its key.
        env_var = provider.api_key_env_var
        token: str | None = None
        if env_var:
            token, wait = await traced_after_keyring_reads(
                lambda: resolve_api_key(env_var)
            )
            if token is None and (problem := wait.problem(env_var)) is not None:
                unread = str(
                    MissingAPIKeyError(env_var, provider.name, keyring_error=problem)
                )
                raise UtilityCompletionError(
                    unread, status=None, rejection=None, explanation=unread
                )
        credential = ProviderCredentialSnapshot(
            token=token, headers={}, revision=provider.name
        )
    else:
        resolved = await credentials.resolve()
        if isinstance(resolved, ProviderAuthRequired):
            raise UtilityCompletionError(resolved.message, status=None, rejection=None)
        credential = resolved
    config = LocalRuntimeAdapterConfig(
        provider=provider.name,
        backend=str(provider.backend),
        api_style=provider.api_style,
        base_url=provider.api_base,
        max_tokens=max_tokens,
        reasoning_field_name=provider.reasoning_field_name,
        emits_finish_reason=provider.emits_finish_reason,
        tool_result_images=provider.sends_tool_result_images,
        extra_headers=dict(
            provider.resolved_headers(credential_variables(credentials))
            if extra_headers is None
            else extra_headers
        ),
        project_id=provider.project_id,
        region=provider.region,
        timeout_s=transport.timeout_s,
        stream_idle_timeout_s=transport.stream_idle_timeout_s,
        retry_max_elapsed_time_s=transport.retry_budget_s,
        enable_system_trust_store=transport.enable_system_trust_store,
        completion_budget=budget,
        client_certificate=harness_client_certificate(transport.client_certificate),
        http_transport_pool=cast(Any, transport.http_transport_pool),
    )
    compiled = _compile_reasoning(model, config)
    route = LocalModelRoute(
        model=model.name,
        # top_p belongs to the model's own temperature, not to an override. A greedy
        # override sends top_p 1: Mistral refuses any other top_p with greedy sampling
        # (HTTP 400, code 3054), and some models default below 1 when it is omitted
        # (mistral-large-4 with reasoning).
        temperature=model.temperature if temperature is None else temperature,
        top_p=model.top_p
        if temperature is None
        else (1.0 if temperature == 0 else None),
        thinking=profile_thinking(compiled) if thinking is None else thinking,
        reasoning=(
            compiled.profile.format.reasoning if reasoning == "model" else reasoning
        ),
        picks_own_sampling=compiled.profile.format.picks_own_sampling,
        request_thinking=request_thinking,
        max_output_tokens=(
            model.max_output_tokens
            if max_output_tokens == "model"
            else max_output_tokens
        ),
        pricing=pricing,
    )
    if on_request is not None:
        on_request(sent_reasoning(config, route))
    streamed = None if on_text is None else _StreamedText(on_text, on_retry)
    try:
        return await execute_utility_completion(
            _harness_messages(messages),
            config=config,
            credential=credential,
            route=route,
            metadata=metadata,
            on_retry=on_retry if streamed is None else streamed.on_retry,
            on_delta=None if streamed is None else streamed.on_delta,
        )
    except UtilityCompletionError as exc:
        if credentials is not None and exc.rejection is not None:
            # Told so the same refused material is not sent again; bookkeeping
            # must not hide the provider's own failure.
            refused = credential.revision
            with suppress(Exception):
                await credentials.reject(
                    observed_revision=refused, reason=exc.rejection
                )
        raise


class _StreamedText:
    """The reply written so far, told to ``on_text`` as it grows; a retry starts it over."""

    def __init__(
        self,
        on_text: Callable[[str], Awaitable[None]],
        on_retry: ProviderRetryObserver | None,
    ) -> None:
        self._on_text = on_text
        self._on_retry = on_retry
        self._text = ""

    async def on_delta(self, delta: ProviderStreamDelta) -> None:
        if not delta.text:
            return
        self._text += delta.text
        await self._on_text(self._text)

    async def on_retry(self, retry: ProviderRetry | None) -> None:
        if retry is not None:
            self._text = ""
        if self._on_retry is not None:
            await self._on_retry(retry)


def _compile_reasoning(
    model: ModelConfig, config: LocalRuntimeAdapterConfig
) -> CompiledProfile:
    """The model's reasoning, compiled as the session compiles a turn's."""
    from mistralai_vibe_local_harness.vibe import adapter_capabilities
    from mistralai_vibe_local_harness.vibe.completion_profile import (
        ExplicitFacts,
        compile_profile,
    )

    return compile_profile(
        model.name,
        adapter_capabilities(config),
        ExplicitFacts(
            reasoning=model.thinking if model.thinking_is_set else None,
            reasoning_levels=written_reasoning_levels(model),
        ),
    )


def _harness_messages(messages: Sequence[LLMMessage]) -> list[RustMessage]:
    from mistralai_vibe_local_harness.protocol import (
        RustAssistantMessage,
        RustImageContentBlock,
        RustSystemMessage,
        RustTextContentBlock,
        RustUserMessage,
    )

    converted: list[RustMessage] = []
    for message in messages:
        text = message.content or ""
        match message.role:
            case Role.system if text:
                converted.append(
                    RustSystemMessage(content=[RustTextContentBlock(text=text)])
                )
            case Role.user:
                blocks: list[RustContentBlock] = [
                    RustImageContentBlock(
                        data=_base64(image), mime_type=image.mime_type
                    )
                    for image in message.images or []
                ]
                if text:
                    blocks.insert(0, RustTextContentBlock(text=text))
                if blocks:
                    converted.append(RustUserMessage(content=blocks))
            case Role.assistant if text:
                converted.append(
                    RustAssistantMessage(content=[RustTextContentBlock(text=text)])
                )
            case _:
                pass
    return converted


def _base64(image: ImageAttachment) -> str:
    match image.source:
        case InlineImageSource(data=data):
            return data
        case FileImageSource(path=path):
            try:
                stat = path.stat()
            except OSError as e:
                raise ImageReadError(f"Failed to stat image {path}: {e}") from e
            return _encode_file(str(path), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=_IMAGE_CACHE_MAX)
def _encode_file(path: str, mtime_ns: int, size: int) -> str:
    try:
        return base64.b64encode(Path(path).read_bytes()).decode("ascii")
    except OSError as e:
        raise ImageReadError(f"Failed to read image {path}: {e}") from e
