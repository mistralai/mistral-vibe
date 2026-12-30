"""Ephemeral target-runtime Session runner for one-shot utility completions."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import aclosing, suppress
from dataclasses import dataclass
import os
import time
from typing import TYPE_CHECKING, Any, Literal, cast

from mistralai.vibe.harness.app_server.session import SessionClient, SessionStartParams

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session import AgentConfig, BuiltinsConfig
else:
    try:
        from mistralai.vibe.harness.app_server.session import (
            AgentHarnessState as AgentConfig,
            BuiltinsHarnessState as BuiltinsConfig,
        )
    except ImportError:  # mistralai-vibe-harness < 0.2.0
        from mistralai.vibe.harness.app_server.session import (
            AgentConfig,
            BuiltinsConfig,
        )
from mistralai.vibe.harness.app_server.session.local import LocalSessionTransport
from mistralai.vibe.harness.app_server.session.local_manager import (
    LocalSessionBinding,
    LocalSessionManager,
)
from mistralai.vibe.harness.app_server.session.models import (
    ContentBlock,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    HistoryEntryPatchedEvent,
    HistoryImportEntry,
    HistoryImportMessage,
    ImageContentBlock,
    MessageHistoryEntry,
    SessionRetryUpdatedEvent,
    SessionTerminatedEvent,
    TextContentBlock,
)
from mistralai.vibe.harness.core.protocol import TextContentBlock as CoreTextBlock
from mistralai.vibe.harness.runtime.completion import CompletionRequestPolicy
from mistralai.vibe.harness.runtime.completion.budget import CompletionBudgetStop
from mistralai.vibe.harness.runtime.completion.credentials import (
    PerProviderCredentials,
    ProviderCredentialResult,
    ProviderCredentialSnapshot,
)
from mistralai.vibe.harness.runtime.completion.models import (
    PROVIDER_STATUS_KINDS,
    CompletionFailure,
)
from mistralai.vibe.harness.runtime.completion.policy import STREAM_IDLE_SECONDS
from mistralai.vibe.harness.runtime.completion.profile import find_known_model
from mistralai.vibe.harness.runtime.completion.route_catalogue import (
    no_completion_catalogue,
)
from mistralai.vibe.harness.runtime.genai import (
    ModelOperationCompleted,
    ModelOperationFailed,
    ModelOperationFinished,
    ModelOperationStarted,
)
from mistralai.vibe.harness.runtime.http_pool import HttpTransportPool
from mistralai.vibe.harness.runtime.session.turn_policy import TurnExecutionPolicy
from pydantic import ValidationError

from vibe.app_server._vertex_credentials import (
    GOOGLE_TOKEN_CREDENTIAL,
    GoogleTokenCredential,
    target_vertex_refusal,
)
from vibe.core.llm.completion import (
    CompletionBudgetDenied,
    ProviderRetry,
    UtilityCompletionError,
    UtilityCompletionRequest,
    UtilityReply,
    UtilityTokenUsage,
    _base64 as encode_image_base64,
)
from vibe.core.llm.completion_budget import CompletionSpendBudget, CompletionTokens
from vibe.core.llm.reasoning import lowest_first
from vibe.core.types import Backend, LLMMessage, Role
from vibe.observability.logging import logger
from vibe.utils.session_environment import credential_variables

if TYPE_CHECKING:
    from pydantic import JsonValue

    from vibe.core.config import ProviderConfig

_SUPPORTED_API_STYLES = frozenset({
    "openai",
    "openai-responses",
    "anthropic",
    "vertex-anthropic",
    "bedrock-anthropic",
})
_RESPONSES_SAMPLED_MODELS = ("gpt-4", "gpt-3.5")
_NO_BUILTINS = BuiltinsConfig.model_validate(
    dict.fromkeys(
        ("skills", "subagents", "programmatic_tool_calling", "background_processes"),
        False,
    )
)
_HISTORY_EVENTS = (
    HistoryEntryAddedEvent,
    HistoryEntryPatchedEvent,
    HistoryEntryCompletedEvent,
)
_REJECTION_REASONS_BY_STATUS: dict[
    int, Literal["http_unauthorized", "http_forbidden"]
] = {401: "http_unauthorized", 403: "http_forbidden"}
_SAMPLING_REFUSED_STATUS = 400
_SAMPLING_FIELDS = ("temperature", "top_p")
_SAMPLING_REFUSED_REASONS = frozenset({
    "invalid_request_message_error",
    "invalid_request_invalid_args",
})


def _provider_endpoint(provider: ProviderConfig) -> dict[str, JsonValue]:
    if provider.backend == Backend.MISTRAL or provider.api_style == "reasoning":
        endpoint_type: str | None = "mistral"
    elif provider.api_style in _SUPPORTED_API_STYLES:
        endpoint_type = provider.api_style.replace("-", "_")
    else:
        endpoint_type = None
    if endpoint_type is None:
        raise ValueError(
            f"The '{provider.api_style}' API style of provider '{provider.name}'"
            " is not supported on the target runtime."
        )
    if endpoint_type == "mistral":
        trimmed_base = provider.api_base.rstrip("/")
        if provider.backend != Backend.MISTRAL and not trimmed_base.endswith("/v1"):
            raise ValueError(
                f"An endpoint without /v1 for the '{provider.api_style}' API style"
                f" (provider '{provider.name}') is not supported on the target runtime."
            )
        endpoint: dict[str, JsonValue] = {"type": "mistral"}
        base_url = trimmed_base.removesuffix("/v1")
        if base_url:
            endpoint["base_url"] = base_url
        if provider.api_key_env_var:
            endpoint["api_key_env_var"] = provider.api_key_env_var
        return endpoint
    if endpoint_type == "vertex_anthropic":
        refusal = target_vertex_refusal(
            provider.project_id, provider.region, provider.name
        )
        if refusal is not None:
            raise ValueError(f"{refusal} is not supported on the target runtime.")
        # Vertex AI is called at its project's and region's endpoint, which
        # ``api_base`` does not name: the local runtime ignores it too.
        return {"type": endpoint_type}
    if provider.api_base:
        return {"type": endpoint_type, "base_url": provider.api_base}
    return {"type": endpoint_type}


def _is_sampling_refusal(
    provider: ProviderConfig, failure: CompletionFailure, status: int | None
) -> bool:
    if provider.backend != Backend.MISTRAL and provider.api_style != "reasoning":
        return False
    if status != _SAMPLING_REFUSED_STATUS:
        return False
    if isinstance(failure.details, dict):
        reason = failure.details.get("reason")
        if reason is not None and reason not in _SAMPLING_REFUSED_REASONS:
            return False
        code = failure.details.get("code")
        if code is not None and str(code).strip() != "3051":
            return False
    prefix = f"failed with HTTP status {status}:"
    _, sep, after = failure.message.partition(prefix)
    detail = (after if sep else failure.message).lower()
    return any(field in detail for field in _SAMPLING_FIELDS)


def _completion_error(
    message: str,
    status: int | None = None,
    rejection: Any = None,
    *,
    sampling_refused: bool = False,
) -> UtilityCompletionError:
    return UtilityCompletionError(
        message,
        status=status,
        rejection=rejection,
        explanation=message,
        sampling_refused=sampling_refused,
    )


def _to_token_usage(usage: Any) -> UtilityTokenUsage:
    cached_tokens = getattr(
        usage, "cache_read_tokens", getattr(usage, "cached_input_tokens", 0)
    )
    input_tokens = usage.input_tokens
    output_tokens = usage.output_tokens
    return UtilityTokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        cached_input_tokens=min(cached_tokens, input_tokens),
        cache_write_tokens=usage.cache_write_tokens,
        reasoning_tokens=usage.reasoning_tokens,
    )


def _resolve_reasoning(request: UtilityCompletionRequest) -> str:
    model = request.model
    request_thinking = request.request_thinking
    if request_thinking != "lowest":
        explicit_thinking = (
            request.thinking if request_thinking is None else request_thinking
        )
        if explicit_thinking is not None or model.thinking_is_set:
            return (
                model.thinking if explicit_thinking is None else str(explicit_thinking)
            )
    if request_thinking == "lowest" and request.reasoning != "model":
        levels = getattr(request.reasoning, "levels", ())
        return (
            "off"
            if getattr(request.reasoning, "can_turn_off", True) or not levels
            else levels[0]
        )
    if model.thinking_levels_curated:
        curated_levels = lowest_first(model.thinking_levels)
        return (
            "off"
            if "off" in model.thinking_levels or not curated_levels
            else curated_levels[0]
        )
    known_reasoning = getattr(find_known_model(model.name), "reasoning", None)
    if known_reasoning and not known_reasoning.can_turn_off and known_reasoning.levels:
        return known_reasoning.levels[0]
    return "off"


def _split_messages(
    messages: Sequence[LLMMessage],
) -> tuple[str, list[HistoryImportEntry], list[ContentBlock], bool]:
    system_parts: list[str] = []
    conversation: list[tuple[Literal["user", "assistant"], list[ContentBlock]]] = []
    has_image = False
    for message in messages:
        text = message.content or ""
        if message.role == Role.system and text:
            system_parts.append(text)
        elif message.role == Role.user:
            blocks: list[ContentBlock] = [TextContentBlock(text=text)] if text else []
            for image in message.images or ():
                has_image = True
                data_uri = f"data:{image.mime_type};base64,{encode_image_base64(image)}"
                blocks.append(
                    ImageContentBlock(uri=data_uri, media_type=image.mime_type)
                )
            if blocks:
                conversation.append(("user", blocks))
        elif message.role == Role.assistant and text:
            conversation.append(("assistant", [TextContentBlock(text=text)]))
    if not conversation or conversation[-1][0] != "user":
        raise _completion_error("Utility completion requires a user message.")
    history: list[HistoryImportEntry] = [
        HistoryImportMessage(role=role, content=content)
        for role, content in conversation[:-1]
    ]
    return "\n\n".join(system_parts), history, conversation[-1][1], has_image


def _assistant_text(state: Any, entry_id: str) -> str | None:
    history = getattr(state, "history", None)
    entries = reversed(history.items) if history is not None else ()
    for entry in entries:
        if (
            isinstance(entry, MessageHistoryEntry)
            and entry.role == "assistant"
            and not entry.outcome
            and entry.id == entry_id
        ):
            return "".join(
                block.text
                for block in entry.content
                if isinstance(block, TextContentBlock)
            )
    return None


def _verify_ambient_bedrock_aws(aws_credentials: Any, headers: dict[str, str]) -> None:
    env_credentials = (
        os.environ.get("AWS_ACCESS_KEY_ID"),
        os.environ.get("AWS_SECRET_ACCESS_KEY"),
        os.environ.get("AWS_SESSION_TOKEN") or "",
    )
    resolved_credentials = (
        aws_credentials.access_key_id,
        aws_credentials.secret_access_key,
        aws_credentials.session_token or "",
    )
    if resolved_credentials != env_credentials or headers:
        raise _completion_error(
            "Dynamic AWS credentials for Bedrock are not supported "
            "on the target runtime."
        )


async def _notify_retry(on_retry: Any, retrying: Any) -> None:
    if retrying is None:
        await on_retry(None)
        return
    now_ms = int(time.time() * 1000)
    delay_s = max(0.0, (retrying.retry_at - now_ms) / 1000.0)
    await on_retry(
        ProviderRetry(
            category=str(retrying.category),
            detail=retrying.detail,
            delay_s=delay_s,
            retry_attempt=retrying.retry_attempt,
        )
    )


class _TargetRunner:
    completed: ModelOperationCompleted | None = None
    failed: CompletionFailure | None = None
    denied_reason: str | None = None
    _credential_snapshot: ProviderCredentialSnapshot

    def __init__(
        self, request: UtilityCompletionRequest, *, http_transport_pool: object | None
    ) -> None:
        self.request = request
        self._http_transport_pool = http_transport_pool
        self._on_request = request.on_request

    async def resolve(self) -> ProviderCredentialResult:
        return self._credential_snapshot

    async def reject(self, *, observed_revision: str, reason: Any) -> None:
        return None

    def _budget(self) -> CompletionSpendBudget:
        budget = self.request.budget
        # A target Session's context builds Vibe's budget (``_runtime.py``).
        if not isinstance(budget, CompletionSpendBudget):
            raise TypeError("A target utility call without Vibe's completion budget")
        return budget

    async def admission(self, config: Any) -> CompletionBudgetStop | None:
        reason = await self._budget().admission_reason(self.request.pricing)
        if reason is None:
            return None
        self.denied_reason = reason
        ends_turn = "fail" if reason == "pricing_unavailable" else "interrupt"
        return CompletionBudgetStop(reason, ends_turn=ends_turn)

    async def record(self, usage: Any, config: Any) -> None:
        counted = _to_token_usage(usage)
        await self._budget().record(
            CompletionTokens(
                input_tokens=counted.input_tokens,
                output_tokens=counted.output_tokens,
                cached_input_tokens=counted.cached_input_tokens,
            ),
            self.request.pricing,
        )

    def emit(self, event: Any) -> None:
        if isinstance(event, ModelOperationStarted) and self._on_request:
            self._on_request(event.sampling.reasoning_level or "off")
            self._on_request = None
        elif isinstance(event, ModelOperationFinished):
            outcome = event.outcome
            if isinstance(outcome, ModelOperationCompleted):
                self.completed = outcome
                self.failed = None
            elif isinstance(outcome, ModelOperationFailed):
                self.failed = outcome.failure

    async def _emit_text(self, on_text: Any, text: str) -> None:
        try:
            await on_text(text)
        except Exception:
            logger.warning("Could not observe utility completion text", exc_info=True)

    def _build_credentials(
        self, endpoint_type: str
    ) -> tuple[PerProviderCredentials, str | None, str]:
        provider = self.request.provider
        resolved = self.request.resolved_credential
        token = (
            resolved.token if resolved is not None else self.request.resolved_token
        ) or ""
        revision = resolved.revision if resolved is not None else provider.name

        raw_extra_headers = self.request.extra_headers
        if raw_extra_headers is None:
            raw_extra_headers = provider.resolved_headers(
                credential_variables(self.request.credentials)
            )
        extra_headers = dict(raw_extra_headers)

        affinity_id: str | None = None
        if endpoint_type == "mistral":
            affinity_id = next(
                (
                    extra_headers.pop(key)
                    for key in list(extra_headers)
                    if key.lower() == "x-affinity"
                ),
                None,
            )

        overridden_names = {key.lower() for key in extra_headers}
        resolved_headers = resolved.headers if resolved is not None else {}
        headers = {
            key: value
            for key, value in resolved_headers.items()
            if key.lower() not in overridden_names
        } | extra_headers

        aws_credentials = getattr(resolved, "aws", None)
        use_ambient = False
        if endpoint_type == "bedrock_anthropic" and aws_credentials is not None:
            _verify_ambient_bedrock_aws(aws_credentials, headers)
            use_ambient = True
        elif not token and not headers:
            use_ambient = (
                endpoint_type == "bedrock_anthropic" and not provider.api_key_env_var
            )

        self._credential_snapshot = ProviderCredentialSnapshot(token, headers, revision)
        credential_source: Any = None if use_ambient else self
        if endpoint_type == "vertex_anthropic" and resolved is None:
            # The app server's Google token, which the Session's calls send
            # too, rather than the runtime's own: one token per process.
            credential_source = (
                GoogleTokenCredential(extra_headers=headers)
                if headers
                else GOOGLE_TOKEN_CREDENTIAL
            )
        credentials = PerProviderCredentials(
            for_completion=lambda _config: credential_source
        )
        return credentials, affinity_id, revision

    def _build_completion_config(
        self, endpoint: dict[str, Any], *, has_image: bool, affinity_id: str | None
    ) -> dict[str, Any]:
        provider = self.request.provider
        model = self.request.model
        transport = self.request.transport
        endpoint_type = cast(str, endpoint["type"])
        reasoning_level = _resolve_reasoning(self.request)

        if self.request.picks_own_sampling is True:
            effective_temperature = None
            top_p = None
        elif self.request.temperature is None:
            effective_temperature = model.temperature
            top_p = model.top_p
        else:
            effective_temperature = self.request.temperature
            top_p = 1.0 if self.request.temperature == 0 else None

        timeout_seconds = transport.timeout_s if transport.timeout_s > 0 else None
        config: dict[str, Any] = {
            **endpoint,
            "model": model.name,
            "max_tokens": self.request.max_tokens,
            "retry": {"max_attempts": 1},
            "max_output_tokens": (
                model.max_output_tokens
                if self.request.max_output_tokens == "model"
                else self.request.max_output_tokens
            ),
        }
        if transport.retry_budget_s > 0:
            config["retry"] = {
                "max_attempts": 5,
                "max_total_wait_seconds": transport.retry_budget_s,
            }
        if has_image:
            config["input_modalities"] = ["text", "image"]

        if endpoint_type == "mistral":
            if effective_temperature == 0 and top_p not in {None, 1}:
                top_p = 1.0
            config.update(
                affinity_id=affinity_id,
                api_timeout=timeout_seconds,
                reasoning_effort=reasoning_level,
                temperature=effective_temperature,
                top_p=top_p,
            )
        elif endpoint_type in {"openai", "openai_responses"}:
            supports_sampling = endpoint_type == "openai" or model.name.startswith(
                _RESPONSES_SAMPLED_MODELS
            )
            config.update(
                api_key_env_var=provider.api_key_env_var or None,
                timeout=timeout_seconds,
                reasoning_effort=reasoning_level,
                temperature=effective_temperature if supports_sampling else None,
                top_p=top_p if supports_sampling else None,
            )
            if endpoint_type == "openai" and provider.reasoning_field_name not in {
                None,
                "",
                "reasoning_content",
            }:
                config["reasoning_field"] = provider.reasoning_field_name
        else:
            config["thinking"] = reasoning_level
            if endpoint_type == "anthropic":
                config.update(
                    api_key_env_var=provider.api_key_env_var or None, top_p=top_p
                )
            elif endpoint_type == "vertex_anthropic":
                config.update(
                    project_id=provider.project_id,
                    region=provider.region,
                    access_token_env_var=provider.api_key_env_var or None,
                )
            else:
                config.update(
                    region=provider.region,
                    api_key_env_var=provider.api_key_env_var or None,
                )

        return {key: value for key, value in config.items() if value is not None}

    def _create_session_manager(
        self, credentials: PerProviderCredentials
    ) -> LocalSessionManager:
        transport = self.request.transport
        pool = (
            self._http_transport_pool
            if isinstance(self._http_transport_pool, HttpTransportPool)
            else None
        )
        idle_timeout = transport.stream_idle_timeout_s
        if not idle_timeout or idle_timeout <= 0:
            idle_timeout = transport.timeout_s if transport.timeout_s > 0 else None

        completion_metadata = {
            str(key): str(value) for key, value in self.request.metadata.items()
        } or None
        budget = self if self.request.budget is not None else None

        async def _bind_session(definition: Any, _root: Any) -> LocalSessionBinding:
            return LocalSessionBinding(
                definition=definition,
                catalogue_fetcher_factory=no_completion_catalogue,
                provider_credentials=credentials,
                completion_budget=budget,
                completion_metadata=completion_metadata,
            )

        return LocalSessionManager(
            binding_factory=_bind_session,
            turn_policy=TurnExecutionPolicy(max_iterations=1, output_limit_retries=0),
            completion_policy=CompletionRequestPolicy(
                stream_retries=0 if transport.retry_budget_s <= 0 else 2,
                max_time_with_sleep_seconds=0.0,
                stream_idle_timeout_seconds=(
                    STREAM_IDLE_SECONDS if idle_timeout is None else idle_timeout
                ),
            ),
            sink=self,
            http_transport_pool=pool,
        )

    async def _stream_turn(
        self, client: SessionClient, user_blocks: list[ContentBlock]
    ) -> None:
        on_text = self.request.on_text
        on_retry = self.request.on_retry
        emitted_text = ""
        async with aclosing(client.run_turn(user_blocks)) as events:
            async for event in events:
                payload = event.payload
                if isinstance(payload, SessionRetryUpdatedEvent):
                    if payload.retrying is not None:
                        emitted_text = ""
                    if on_retry is not None:
                        await _notify_retry(on_retry, payload.retrying)
                elif on_text is not None and isinstance(payload, _HISTORY_EVENTS):
                    entry_id = (
                        payload.entry_id
                        if isinstance(payload, HistoryEntryPatchedEvent)
                        else payload.entry.id
                    )
                    text = _assistant_text(client.state, entry_id)
                    if text and text != emitted_text:
                        emitted_text = text
                        await self._emit_text(on_text, text)
                elif isinstance(payload, SessionTerminatedEvent):
                    break

    async def _run_session(
        self,
        manager: LocalSessionManager,
        params: SessionStartParams,
        user_blocks: list[ContentBlock],
    ) -> None:
        try:
            async with SessionClient(LocalSessionTransport.attach(manager)) as client:
                await client.start_session(params)
                await self._stream_turn(client, user_blocks)
        except UtilityCompletionError:
            raise
        except Exception as exc:
            raise _completion_error(str(exc)) from exc

    async def _finalize(self, credential_revision: str) -> UtilityReply:
        if self.denied_reason is not None:
            denied = CompletionBudgetDenied(self.denied_reason)
            raise _completion_error(str(denied)) from denied

        if self.completed is not None:
            response = self.completed.response
            raw_text = "".join(
                part.text for part in response.parts if isinstance(part, CoreTextBlock)
            )
            usage = _to_token_usage(self.completed.usage or response.usage)
            text = raw_text if raw_text.strip() else ""
            return UtilityReply(
                text=text, usage=usage, finish_reason=cast(Any, response.finish_reason)
            )

        if self.failed is not None:
            failure = self.failed
            status = (
                failure.status_code if failure.kind in PROVIDER_STATUS_KINDS else None
            )
            rejection = (
                _REJECTION_REASONS_BY_STATUS.get(status) if status is not None else None
            )
            credentials = self.request.credentials
            if credentials is not None and rejection is not None:
                with suppress(Exception):
                    await credentials.reject(
                        observed_revision=credential_revision, reason=rejection
                    )
            error = _completion_error(
                failure.message,
                status,
                rejection,
                sampling_refused=_is_sampling_refusal(
                    self.request.provider, failure, status
                ),
            )
            if failure.kind == "timeout":
                raise error from TimeoutError(failure.message)
            raise error

        raise _completion_error("Utility completion ended without a model response.")

    async def execute(self) -> UtilityReply:
        system_instructions, history, user_blocks, has_image = _split_messages(
            self.request.messages
        )
        try:
            endpoint = _provider_endpoint(self.request.provider)
        except ValueError as exc:
            raise _completion_error(str(exc)) from exc

        credentials, affinity_id, credential_revision = self._build_credentials(
            cast(str, endpoint["type"])
        )
        manager: LocalSessionManager | None = None
        try:
            try:
                timeout_s = self.request.transport.timeout_s
                start_params = SessionStartParams(
                    agent_config=AgentConfig(
                        completion=self._build_completion_config(
                            endpoint, has_image=has_image, affinity_id=affinity_id
                        ),
                        instructions=system_instructions,
                        first_output_timeout_seconds=(
                            timeout_s if timeout_s > 0 else None
                        ),
                        builtins=_NO_BUILTINS,
                        sandbox_access="none",
                    ),
                    history=history,
                )
                manager = self._create_session_manager(credentials)
            except (ValidationError, ValueError) as exc:
                raise _completion_error(
                    f"Invalid utility completion configuration: {exc}"
                ) from exc
            await self._run_session(manager, start_params, user_blocks)
        finally:
            if manager is not None:
                with suppress(Exception):
                    await manager.close()
        return await self._finalize(credential_revision)


@dataclass(frozen=True, slots=True)
class TargetUtilityCompletionBackend:
    """Target-runtime utility completion backend bound to a target HTTP pool."""

    http_transport_pool: object | None = None

    async def complete_once(self, request: UtilityCompletionRequest) -> UtilityReply:
        return await _TargetRunner(
            request, http_transport_pool=self.http_transport_pool
        ).execute()


__all__ = ["TargetUtilityCompletionBackend"]
