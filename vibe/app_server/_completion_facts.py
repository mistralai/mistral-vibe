"""The model facts of a session's completion routes, compiled from Vibe config.

A model's own settings are the explicit layer of the local Runtime's completion
profile, and the provider's model catalogue is the next one; the provider's
backend picks the adapter that cuts them to what it can send. Each derivation
compiles its routes once: the agent's facts go to Core, and the compaction
route's only steer how images reach it.

The catalogue is asked once per process and endpoint, from the derivation's
worker thread; a derivation on the event loop only reads what is cached, so it
never waits on the network. A session saves the agent model's catalogue
answer, so a reopen reuses it; only its image limit is read again from the card.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import inspect
import json
import ssl
from typing import TYPE_CHECKING, Any, Literal

import httpx2

from mistralai_vibe_local_harness.vibe import (
    ImageLimitRefusal,
    LocalRuntimeAdapterConfig,
    adapter_capabilities,
    is_public_mistral_api,
)
from mistralai_vibe_local_harness.vibe._ssl import (
    build_ssl_context as harness_ssl_context,
)
from mistralai_vibe_local_harness.vibe.completion_profile import (
    CATALOGUE_TIMEOUT_SECONDS,
    PROCESS_CATALOGUE_CACHE,
    AnthropicCatalogueFetcher,
    CatalogueEntry,
    CatalogueFetcher,
    CatalogueLookup,
    CompiledProfile,
    CompletionWarning,
    ExplicitFacts,
    InputModality,
    MistralCatalogueFetcher,
    ModelFacts,
    NoCatalogueFetcher,
    ProfileError,
    ReasoningControl,
    ReasoningSupport,
    catalogue_endpoint,
    compile_profile,
    credential_fingerprint,
    lookup_catalogue,
    threshold_bounds,
)
from mistralai_vibe_local_harness.vibe.completion_profile.bounds import (
    MAXIMUM_IMAGE_LIMIT,
)
from vibe.app_server._agent_socket import OUTCOME_ERROR_FIELD
from vibe.app_server._context_limits import (
    PROCESS_CONTEXT_LIMITS,
    ContextLimitKey,
    effective_context_window,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.app_server.run_export import RunOutcome
from vibe.config_values import THINKING_LEVELS, ThinkingLevel
from vibe.core.config import ModelConfig, ProviderConfig
from vibe.core.llm.reasoning import (
    lowest_first,
    profile_thinking,
    written_reasoning_levels,
)
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    CachedPrincipal,
    PlatformCredentialFactory,
    PlatformCredentialIdentity,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.platform_auth._mistral import (
    credential_request,
    default_platform_credentials,
    platform_target,
    resolve_snapshot,
)
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.utils.api_keys import resolve_api_key
from vibe.utils.http import (
    VibeAsyncHTTPClient,
    client_certificate,
    harness_client_certificate,
    system_trust_store_enabled,
    with_user_agent,
)
from vibe.utils.session_environment import session_variables

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema

type CatalogueFetcherFactory = Callable[..., CatalogueFetcher]


def _mistral_platform_credentials(
    provider: ProviderConfig, credentials: PlatformCredentialFactory | None
) -> PlatformCredentialProvider | None:
    if provider.backend != Backend.MISTRAL:
        return None
    return (credentials or default_platform_credentials)(provider.api_key_env_var)


def _api_key_for(
    provider: ProviderConfig, selected: PlatformCredentialProvider | None
) -> str | None:
    if isinstance(selected, ApiKeyPlatformCredentialProvider):
        return selected.current_api_key()
    if selected is not None:
        return None
    return resolve_api_key(provider.api_key_env_var)


def _is_loop_bound_provider(provider: PlatformCredentialProvider) -> bool:
    """Whether ``provider`` is bound to the app-server event loop and cannot
    safely resolve from a worker thread's fresh ``asyncio.run`` loop.
    """
    from vibe.app_server._platform_credential_lenders import (
        AccountPlatformCredentialProvider,
    )
    from vibe.app_server._platform_credentials import (
        ConnectionPlatformCredentialProvider,
    )

    return isinstance(
        provider,
        (ConnectionPlatformCredentialProvider, AccountPlatformCredentialProvider),
    )


@dataclass(frozen=True, slots=True)
class _PreResolvedCatalogueCredential:
    """Loop-agnostic wrapper around a snapshot resolved on the server loop."""

    target: PlatformCredentialTarget
    snapshot: PlatformCredentialSnapshot
    source: PlatformCredentialProvider
    loop: asyncio.AbstractEventLoop | None = None

    def has_credential(self) -> bool:
        return True

    def cached_principal(self) -> str | None:
        return self.snapshot.principal

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        if target.audience != self.target.audience or not target.base_url.startswith(
            self.target.base_url
        ):
            return PlatformCredentialRequired(reason="invalid")
        return self.snapshot

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        del target
        if self.loop is not None:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not self.loop:
                if not self.loop.is_running():
                    return PlatformCredentialRequired(
                        reason="rejected", observed_revision=observed.revision
                    )
                future = asyncio.run_coroutine_threadsafe(
                    self.source.reject(self.target, observed=observed, reason=reason),
                    self.loop,
                )
                try:
                    return await asyncio.wait_for(
                        asyncio.wrap_future(future), timeout=CATALOGUE_TIMEOUT_SECONDS
                    )
                except Exception:
                    return PlatformCredentialRequired(
                        reason="rejected", observed_revision=observed.revision
                    )
        return await self.source.reject(self.target, observed=observed, reason=reason)


@dataclass(frozen=True, slots=True)
class _SkipFetchCatalogueCredential:
    """Marker for a provider whose main-loop pre-resolve timed out or failed."""

    source: PlatformCredentialProvider

    def has_credential(self) -> bool:
        return (
            self.source.has_credential()
            if isinstance(self.source, CachedPrincipal)
            else False
        )

    def cached_principal(self) -> str | None:
        return (
            self.source.cached_principal()
            if isinstance(self.source, CachedPrincipal)
            else None
        )

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        del target
        return PlatformCredentialRequired(reason="transient")

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        del target, reason
        return PlatformCredentialRequired(
            reason="rejected", observed_revision=observed.revision
        )


async def resolve_catalogue_credentials(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory
) -> PlatformCredentialFactory:
    """Pre-resolve non-API-key Mistral credentials on the server event loop.

    ``derive_config`` runs inside ``asyncio.to_thread``, where ``_fetch`` runs
    on a fresh worker-thread event loop. Resolving Desktop and CLI OIDC
    credentials here avoids cross-loop deadlocks on ``AppServer`` futures and
    bounds credential resolution to ``CATALOGUE_TIMEOUT_SECONDS``.
    """
    if catalogue_fetcher_factory is None:
        return credentials
    active_models: set[tuple[str, str]] = set()
    for getter in (config.get_active_model, config.get_compaction_model):
        try:
            model = getter()
            active_models.add((model.provider, model.name))
        except ValueError:
            pass
    loop = asyncio.get_running_loop()
    resolved_by_env: dict[str, PlatformCredentialProvider] = {}
    seen_env_vars: set[str] = set()
    for provider in config.providers:
        if provider.backend != Backend.MISTRAL:
            continue
        env_var = provider.api_key_env_var
        if env_var in seen_env_vars:
            continue
        seen_env_vars.add(env_var)
        selected = credentials(env_var)
        if isinstance(
            selected,
            (
                ApiKeyPlatformCredentialProvider,
                _PreResolvedCatalogueCredential,
                _SkipFetchCatalogueCredential,
            ),
        ):
            continue
        if isinstance(selected, CachedPrincipal) and not selected.has_credential():
            continue
        principal = (
            selected.cached_principal()
            if isinstance(selected, CachedPrincipal)
            else None
        )
        if principal is not None:
            endpoint = catalogue_endpoint(provider.api_base)
            cred_key = credential_fingerprint(
                principal, provider.resolved_headers(session_variables())
            )
            needed = [name for prov, name in active_models if prov == provider.name]
            if needed and all(
                PROCESS_CATALOGUE_CACHE.peek(endpoint, name, cred_key) is not None
                for name in needed
            ):
                continue
        target = platform_target(provider.api_base)
        if target is None:
            resolved_by_env[env_var] = _SkipFetchCatalogueCredential(selected)
            continue
        try:
            async with asyncio.timeout(CATALOGUE_TIMEOUT_SECONDS):
                resolved = await resolve_snapshot(selected, provider.api_base)
        except (TimeoutError, Exception):
            resolved_by_env[env_var] = _SkipFetchCatalogueCredential(selected)
            continue
        if isinstance(resolved, PlatformCredentialRequired):
            resolved_by_env[env_var] = _SkipFetchCatalogueCredential(selected)
            continue
        resolved_by_env[env_var] = _PreResolvedCatalogueCredential(
            target=target, snapshot=resolved, source=selected, loop=loop
        )
    if not resolved_by_env:
        return credentials

    def _for_env(env_var: str) -> PlatformCredentialProvider:
        if env_var in resolved_by_env:
            return resolved_by_env[env_var]
        return credentials(env_var)

    return _for_env


class _CredentialHttpClient:
    """``HttpClient`` adapter sending catalogue GETs through ``credential_request``."""

    def __init__(
        self, client: httpx2.AsyncClient, credentials: PlatformCredentialProvider
    ) -> None:
        self._client = client
        self._credentials = credentials

    async def get(self, url: str, *, headers: dict[str, str]) -> httpx2.Response:
        return await credential_request(
            self._credentials, "GET", url, headers=headers, client=self._client
        )


@dataclass(frozen=True, slots=True)
class _CredentialCatalogueFetcher:
    """Mistral catalogue fetcher authenticated through ``credential_request``."""

    _fetcher: MistralCatalogueFetcher
    _credential: str

    @property
    def endpoint(self) -> str:
        return self._fetcher.endpoint

    @property
    def credential(self) -> str:
        return self._credential

    async def fetch(self, model: str) -> CatalogueEntry | None:
        return await self._fetcher.fetch(model)


def provider_catalogue_fetcher(
    provider: ProviderConfig,
    client: httpx2.AsyncClient,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> CatalogueFetcher:
    """The catalogue fetcher for ``provider``, with the credential its completions use."""
    selected = _mistral_platform_credentials(provider, credentials)
    resolved_headers = provider.resolved_headers(session_variables())
    headers = with_user_agent(resolved_headers, provider.backend)
    if selected is not None and not isinstance(
        selected, ApiKeyPlatformCredentialProvider
    ):
        identity = (
            selected.cached_principal()
            if isinstance(selected, CachedPrincipal)
            else None
        )
        if identity is None and isinstance(selected, _PreResolvedCatalogueCredential):
            identity = selected.snapshot.revision
        credential_key = (
            credential_fingerprint(identity, resolved_headers)
            if identity is not None
            else ""
        )
        return _CredentialCatalogueFetcher(
            _fetcher=MistralCatalogueFetcher(
                _CredentialHttpClient(client, selected),
                provider.api_base,
                api_key=None,
                headers=headers,
            ),
            _credential=credential_key,
        )
    key = _api_key_for(provider, selected)
    if provider.backend == Backend.MISTRAL:
        return MistralCatalogueFetcher(
            client, provider.api_base, api_key=key, headers=headers
        )
    if provider.api_style == "anthropic":
        return AnthropicCatalogueFetcher(
            client, provider.api_base, api_key=key, headers=headers
        )
    return NoCatalogueFetcher()


def _build_fetcher(
    factory: CatalogueFetcherFactory,
    provider: ProviderConfig,
    client: httpx2.AsyncClient,
    credentials: PlatformCredentialFactory | None,
) -> CatalogueFetcher:
    params = inspect.signature(factory).parameters
    if "credentials" in params:
        return factory(provider, client, credentials=credentials)
    return factory(provider, client)


# ``None`` asks no catalogue; tests set it so no session reaches the network.
catalogue_fetcher_factory: CatalogueFetcherFactory | None = provider_catalogue_fetcher


class ModelFactsError(SessionBackendError):
    """A model's settings no completion profile can hold on its provider.

    At session open it is the open error naming ``config_error``; a config
    write that would cause it is refused with this reason as ``invalid_params``.
    """

    def __init__(self, message: str) -> None:
        super().__init__(
            ProtocolErrorCode.INTERNAL_ERROR,
            message,
            {OUTCOME_ERROR_FIELD: RunOutcome.CONFIG_ERROR.value},
            expected=True,
        )


@dataclass(frozen=True, slots=True)
class CatalogueSnapshot:
    """The catalogue's answer for one model at one endpoint, as a session saves it."""

    endpoint: str
    model: str
    entry: CatalogueEntry

    def to_pin(self) -> str:
        """The snapshot as the JSON the session stores."""
        reasoning = self.entry.reasoning
        return json.dumps(
            {
                "endpoint": self.endpoint,
                "model": self.model,
                "name": self.entry.name,
                "context_window": self.entry.context_window,
                "max_output_tokens": self.entry.max_output_tokens,
                "input_modalities": None
                if self.entry.input_modalities is None
                else list(self.entry.input_modalities),
                "reasoning": None
                if reasoning is None
                else {
                    "levels": list(reasoning.levels),
                    "can_turn_off": reasoning.can_turn_off,
                    "control": reasoning.control.value,
                },
            },
            sort_keys=True,
        )

    @classmethod
    def from_pin(cls, value: str) -> CatalogueSnapshot | None:
        """The snapshot ``to_pin`` wrote, or ``None`` when ``value`` is not one."""
        try:
            data = json.loads(value)
            return cls(
                endpoint=_text(data["endpoint"]),
                model=_text(data["model"]),
                entry=CatalogueEntry(
                    context_window=_count(data.get("context_window")),
                    max_output_tokens=_count(data.get("max_output_tokens")),
                    input_modalities=_modalities(data.get("input_modalities")),
                    reasoning=_reasoning(data.get("reasoning")),
                    name=_optional_text(data.get("name")),
                ),
            )
        except (ValueError, TypeError, KeyError, AttributeError, ProfileError):
            return None


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("not a non-empty string")
    return value


def _optional_text(value: Any) -> str | None:
    return None if value is None else _text(value)


def _count(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("not a positive count")
    return value


def _flag(value: Any) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError("not a boolean")


def _modalities(value: Any) -> tuple[InputModality, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("not a list of input modalities")
    return tuple(InputModality(modality) for modality in value)


def _reasoning(value: Any) -> ReasoningSupport | None:
    if value is None:
        return None
    levels = value["levels"]
    if not isinstance(levels, list) or not all(
        isinstance(level, str) for level in levels
    ):
        raise ValueError("not a list of reasoning levels")
    return ReasoningSupport(
        lowest_first(levels),
        can_turn_off=_flag(value["can_turn_off"]) is True,
        control=ReasoningControl(value["control"]),
    )


def refused_image_limit_to_pin(refusal: ImageLimitRefusal) -> str:
    """The refused image limit as the JSON the session stores: the route's
    ``endpoint`` (its base URL), ``model`` and ``limit``.
    """
    return json.dumps(
        {"endpoint": refusal.base_url, "model": refusal.model, "limit": refusal.limit},
        sort_keys=True,
    )


def refused_image_limit_from_pin(value: str) -> ImageLimitRefusal | None:
    """The refused image limit ``refused_image_limit_to_pin`` wrote, or ``None``
    when ``value`` is not one. Keys a later version adds are ignored.
    """
    try:
        data = json.loads(value)
        limit = _count(data["limit"])
        if limit is None or limit > MAXIMUM_IMAGE_LIMIT:
            return None
        return ImageLimitRefusal(
            base_url=_text(data["endpoint"]), model=_text(data["model"]), limit=limit
        )
    except (ValueError, TypeError, KeyError):
        return None


@dataclass(slots=True)
class SavedCompletionFacts:
    """The catalogue answer a session saved, set when the session reopens, and
    the image limit its route named when it refused a request for holding more
    images, set when that happens or when the session reopens.
    """

    snapshot: CatalogueSnapshot | None = field(default=None)
    refused_image_limit: ImageLimitRefusal | None = field(default=None)

    def record_refused_image_limit(self, refusal: ImageLimitRefusal) -> bool:
        """Hold the session's route to ``refusal``'s limit; whether that changed it.

        A refusal of the same route only lowers the limit. One of another route,
        after a model switch, replaces it: the session keeps one route's limit.
        """
        held = self.refused_image_limit
        if (
            held is not None
            and (held.base_url, held.model) == (refusal.base_url, refusal.model)
            and held.limit <= refusal.limit
        ):
            return False
        self.refused_image_limit = refusal
        return True


@dataclass(frozen=True, slots=True)
class SessionModelFacts:
    """The facts of the agent and compaction routes, and the agent route's warnings.

    The compaction route's warnings are dropped: of its facts only image support,
    max output and reasoning levels are read, so a guessed window or a moved
    threshold there changes nothing.
    """

    agent: ModelFacts
    compaction: ModelFacts
    warnings: tuple[CompletionWarning, ...]
    # Each route's reasoning levels; None when nobody knows them.
    agent_reasoning: ReasoningSupport | None = None
    compaction_reasoning: ReasoningSupport | None = None
    agent_instruction_bundle: str | None = None
    compaction_instruction_bundle: str | None = None
    # Whether each route's model picks its own temperature and top_p.
    agent_picks_own_sampling: bool = False
    compaction_picks_own_sampling: bool = False
    # Whether each route's Mistral-wire model accepts signed thinking blocks.
    agent_signed_thinking_blocks: bool = False
    compaction_signed_thinking_blocks: bool = False
    # Each route's thinking level: the config's, else the narrowed set's
    # default, else the model's lowest.
    agent_thinking: ThinkingLevel = "off"
    compaction_thinking: ThinkingLevel = "off"
    # The agent model's catalogue answer for the session to save; None when the
    # catalogue gave none.
    catalogue: CatalogueSnapshot | None = None
    # Where a window learned from the agent model's refusals is kept; None when
    # the credential is not known yet.
    context_limit_key: ContextLimitKey | None = None
    # The same for the compaction model, which a refused summary measures.
    compaction_limit_key: ContextLimitKey | None = None


def compile_session_model_facts(
    provider: ProviderConfig,
    agent: ModelConfig,
    compaction: ModelConfig,
    *,
    saved: CatalogueSnapshot | None = None,
    agent_max_tokens: int | None = None,
    credentials: PlatformCredentialFactory | None = None,
    refused: ImageLimitRefusal | None = None,
) -> SessionModelFacts:
    """Compile both routes on ``provider``, which serves them both.

    ``saved`` is the answer a reopened session saved: it stands in for the
    catalogue when it is for the agent model at this provider's endpoint, so the
    reopen keeps its facts and does not warn. The image limit is the exception:
    the reopen reads it from the card again, as a session start does. Raises
    ``ModelFactsError`` for settings no profile can hold, such as a context
    window too small to compact in.

    ``refused`` is the image limit the session's route named when it refused a
    request for holding more images. When it is the agent model's route, it holds
    that model's image limit, and the compaction model's when it is the same
    model, over the card and the ``max_images`` setting: neither raises it.
    """
    # Each route's model once.
    models = tuple(dict.fromkeys((agent.name, compaction.name)))
    catalogue = _catalogue_lookups(
        provider, models, fetch=True, credentials=credentials
    )
    reused = _saved_lookup(
        provider, agent, saved, catalogue.get(agent.name), credentials=credentials
    )
    if reused is not None:
        catalogue = {**catalogue, agent.name: reused}
    agent_catalogue = catalogue.get(agent.name)
    agent_limit_key = context_limit_key(provider, agent, credentials=credentials)
    agent_profile, _ = _compile(
        provider,
        agent,
        threshold=agent.auto_compact_threshold,
        catalogue=agent_catalogue,
        max_tokens=agent_max_tokens,
        learned_window=_learned_window(agent_limit_key),
    )
    compaction_limit_key = context_limit_key(
        provider, compaction, credentials=credentials
    )
    compaction_profile, _ = _compile(
        provider,
        compaction,
        threshold=None,
        catalogue=catalogue.get(compaction.name),
        learned_window=_learned_window(compaction_limit_key),
    )
    agent_reasoning = agent_profile.profile.format.reasoning
    compaction_reasoning = compaction_profile.profile.format.reasoning
    held = (
        refused.limit
        if refused is not None
        and (refused.base_url, refused.model) == (provider.api_base, agent.name)
        else None
    )
    return SessionModelFacts(
        agent=_held_to_image_limit(agent_profile.profile.facts, held),
        agent_instruction_bundle=agent_profile.profile.instruction_bundle,
        compaction_instruction_bundle=compaction_profile.profile.instruction_bundle,
        compaction=_held_to_image_limit(
            compaction_profile.profile.facts,
            held if compaction.name == agent.name else None,
        ),
        warnings=(
            *(agent_catalogue.warnings if agent_catalogue is not None else ()),
            *agent_profile.warnings,
        ),
        agent_reasoning=agent_reasoning,
        compaction_reasoning=compaction_reasoning,
        agent_picks_own_sampling=agent_profile.profile.format.picks_own_sampling,
        compaction_picks_own_sampling=(
            compaction_profile.profile.format.picks_own_sampling
        ),
        agent_signed_thinking_blocks=(
            agent_profile.profile.format.signed_thinking_blocks
        ),
        compaction_signed_thinking_blocks=(
            compaction_profile.profile.format.signed_thinking_blocks
        ),
        agent_thinking=profile_thinking(agent_profile),
        compaction_thinking=profile_thinking(compaction_profile),
        catalogue=None
        if agent_catalogue is None or agent_catalogue.entry is None
        else CatalogueSnapshot(
            agent_catalogue.endpoint, agent_catalogue.model, agent_catalogue.entry
        ),
        context_limit_key=agent_limit_key,
        compaction_limit_key=compaction_limit_key,
    )


def _held_to_image_limit(facts: ModelFacts, limit: int | None) -> ModelFacts:
    """``facts`` with an image limit no higher than ``limit``, when one is held."""
    if limit is None or (facts.max_images is not None and facts.max_images <= limit):
        return facts
    return replace(facts, max_images=limit)


def context_limit_key(
    provider: ProviderConfig,
    model: ModelConfig,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> ContextLimitKey | None:
    """Where a window learned for ``model`` on ``provider`` is kept.

    Keyed as the catalogue is, by the fingerprint of what a request sends, so
    another account or key on the same server learns its own. ``None`` while
    that credential is not known.
    """
    credential = _catalogue_credential(provider, credentials=credentials)
    if credential is None:
        return None
    return ContextLimitKey(provider.api_base.rstrip("/"), model.name, credential)


def _learned_window(key: ContextLimitKey | None) -> int | None:
    return None if key is None else PROCESS_CONTEXT_LIMITS.get(key)


def _saved_lookup(
    provider: ProviderConfig,
    agent: ModelConfig,
    saved: CatalogueSnapshot | None,
    current: CatalogueLookup | None,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> CatalogueLookup | None:
    """``saved`` as a lookup, when it is for ``agent`` at this provider, with the
    image limit of ``current``, the card's answer now.

    A limit the server lowered after the session saved its answer would refuse
    every turn; with no answer now, the limit falls to the next layer, as at a
    session start.
    """
    if saved is None or saved.model != agent.name:
        return None
    if catalogue_fetcher_factory is None:
        return None
    if saved.endpoint != _catalogue_endpoint(provider, credentials=credentials):
        return None
    max_images = None
    if current is not None and current.entry is not None:
        max_images = current.entry.max_images
    return CatalogueLookup(
        saved.endpoint, saved.model, replace(saved.entry, max_images=max_images)
    )


@dataclass(frozen=True, slots=True)
class AgentRouteFacts:
    """What a client shows about a model's agent route: where it compacts, the
    thinking level it runs, and the thinking levels it can be set to.
    """

    compaction_threshold: int
    thinking: ThinkingLevel
    thinking_levels: tuple[ThinkingLevel, ...]
    # Set when the configured threshold did not fit the window and was moved.
    threshold_warning: str | None = None


def compile_agent_route_facts(
    provider: ProviderConfig,
    agent: ModelConfig,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> AgentRouteFacts:
    """The agent route's facts, as far as the catalogue already answered.

    Reads only what the catalogue already answered: this never waits on it.
    """
    catalogue = _catalogue_lookups(
        provider, (agent.name,), fetch=False, credentials=credentials
    )
    compiled, threshold_warning = _compile(
        provider,
        agent,
        threshold=agent.auto_compact_threshold,
        catalogue=catalogue.get(agent.name),
        learned_window=_learned_window(
            context_limit_key(provider, agent, credentials=credentials)
        ),
    )
    return AgentRouteFacts(
        compiled.profile.facts.compaction_threshold,
        profile_thinking(compiled),
        offered_thinking_levels(agent, compiled.profile.format.reasoning),
        threshold_warning,
    )


def compile_agent_compaction_threshold(
    provider: ProviderConfig,
    agent: ModelConfig,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> int:
    """The token count at which the agent route compacts."""
    return compile_agent_route_facts(
        provider, agent, credentials=credentials
    ).compaction_threshold


def offered_thinking_levels(
    model: ModelConfig, support: ReasoningSupport | None
) -> tuple[ThinkingLevel, ...]:
    """The levels a picker offers.

    The levels the config lists, else the model's known levels, or the default
    set for a model nobody describes, plus the level the config sets when it is
    not among them: the provider, not Vibe, says whether the model takes it.
    """
    if _lists_thinking_levels(model) or support is None:
        offered: tuple[ThinkingLevel, ...] = tuple(model.thinking_levels)
    elif support.can_turn_off or not support.levels:
        offered = ("off", *support.levels)
    else:
        offered = support.levels
    if model.thinking_is_set and model.thinking not in offered:
        offered = _with_level(offered, model.thinking)
    return offered


def _with_level(
    levels: tuple[ThinkingLevel, ...], level: ThinkingLevel
) -> tuple[ThinkingLevel, ...]:
    """``levels`` with ``level`` in its standard place, or last when it has none.

    Every level keeps its place: one outside the standard set has no rank to
    sort by.
    """
    if level not in THINKING_LEVELS:
        return (*levels, level)
    rank = THINKING_LEVELS.index(level)
    at = next(
        (
            index
            for index, offered in enumerate(levels)
            if offered in THINKING_LEVELS and THINKING_LEVELS.index(offered) > rank
        ),
        len(levels),
    )
    return (*levels[:at], level, *levels[at:])


def _lists_thinking_levels(model: ModelConfig) -> bool:
    # Every config layer fills the field, so only a set other than the default
    # five says which levels the model takes.
    return model.thinking_levels_curated


def _catalogue_lookups(
    provider: ProviderConfig,
    models: tuple[str, ...],
    *,
    fetch: bool,
    credentials: PlatformCredentialFactory | None = None,
) -> dict[str, CatalogueLookup]:
    """The catalogue's answer for each model, fetching what is missing if allowed.

    A fetch runs only off the event loop (derivations run in a worker thread), so
    a derivation on the loop reads the cache and never blocks it.
    """
    factory = catalogue_fetcher_factory
    endpoint = _catalogue_endpoint(provider, credentials=credentials)
    if factory is None or endpoint is None:
        return {}
    credential = _catalogue_credential(provider, credentials=credentials)
    found = (
        {
            model: cached
            for model in models
            if (cached := PROCESS_CATALOGUE_CACHE.peek(endpoint, model, credential))
            is not None
        }
        if credential is not None
        else {}
    )
    missing = tuple(dict.fromkeys(model for model in models if model not in found))
    if not missing or not fetch or _on_event_loop():
        return found
    return found | asyncio.run(
        _fetch(provider, factory, missing, credentials=credentials)
    )


async def _resolve_fetch_credentials(
    provider: ProviderConfig, credentials: PlatformCredentialFactory | None
) -> tuple[bool, PlatformCredentialFactory | None]:
    """Prepare ``credentials`` for an off-loop catalogue fetch.

    Returns ``(False, None)`` when fetching must be skipped (missing/timed-out
    credential or a loop-bound Desktop provider that was not pre-resolved).
    """
    selected = _mistral_platform_credentials(provider, credentials)
    if selected is None or isinstance(
        selected, (ApiKeyPlatformCredentialProvider, _PreResolvedCatalogueCredential)
    ):
        return True, credentials
    if isinstance(selected, _SkipFetchCatalogueCredential) or _is_loop_bound_provider(
        selected
    ):
        return False, None
    target = platform_target(provider.api_base)
    if target is None:
        return False, None
    try:
        async with asyncio.timeout(CATALOGUE_TIMEOUT_SECONDS):
            resolved = await resolve_snapshot(selected, provider.api_base)
    except TimeoutError:
        return False, None
    if isinstance(resolved, PlatformCredentialRequired):
        return False, None
    pinned = _PreResolvedCatalogueCredential(
        target=target, snapshot=resolved, source=selected
    )
    return True, lambda _env_var, _pinned=pinned: _pinned


async def _fetch(
    provider: ProviderConfig,
    factory: CatalogueFetcherFactory,
    models: tuple[str, ...],
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> dict[str, CatalogueLookup]:
    ok, fetch_credentials = await _resolve_fetch_credentials(provider, credentials)
    if not ok:
        return {}
    try:
        client = VibeAsyncHTTPClient(verify=_provider_ssl_context())
    except Exception as error:
        # The client builds its proxy transports from the environment's
        # settings, so it can fail before any request: a proxy it cannot
        # transport costs the catalogue, never the session — the compile
        # degrades as for a fetch that never answered.
        logger.warning("Model catalogue client could not be built: %s", error)
        return {}
    async with client:
        fetcher = _build_fetcher(factory, provider, client, fetch_credentials)
        # One bounded lookup per model, all at once: a slow catalogue costs the
        # session one timeout, not one per model.
        lookups = await asyncio.gather(
            *(lookup_catalogue(fetcher, model) for model in models)
        )
        return dict(zip(models, lookups, strict=True))


def _provider_ssl_context() -> ssl.SSLContext:
    """The TLS context the Harness Runtime's completions use for the provider.

    The catalogue is on the provider's server, so it trusts what completions
    trust: with the system trust store off, Vibe's own context keeps only
    certifi and strict RFC 5280 checks (ADR 0015), and a server that
    completions reach could then fail the lookup and lose its context window.
    """
    return harness_ssl_context(
        use_system_trust_store=system_trust_store_enabled(),
        client_certificate=harness_client_certificate(client_certificate()),
    )


def _catalogue_endpoint(
    provider: ProviderConfig, *, credentials: PlatformCredentialFactory | None = None
) -> str | None:
    """The provider's catalogue URL, or ``None`` when it has none or no credential."""
    has_catalogue = (
        provider.backend == Backend.MISTRAL or provider.api_style == "anthropic"
    )
    if not has_catalogue:
        return None
    selected = _mistral_platform_credentials(provider, credentials)
    if selected is not None:
        if isinstance(selected, CachedPrincipal) and not selected.has_credential():
            return None
        return catalogue_endpoint(provider.api_base)
    if not resolve_api_key(provider.api_key_env_var):
        return None
    return catalogue_endpoint(provider.api_base)


def _catalogue_credential(
    provider: ProviderConfig, *, credentials: PlatformCredentialFactory | None = None
) -> str | None:
    """The fingerprint of what ``provider_catalogue_fetcher`` sends: its cache key."""
    selected = _mistral_platform_credentials(provider, credentials)
    if selected is not None and not isinstance(
        selected, ApiKeyPlatformCredentialProvider
    ):
        principal = (
            selected.cached_principal()
            if isinstance(selected, CachedPrincipal)
            else None
        )
        if principal is None:
            return None
        return credential_fingerprint(
            principal, provider.resolved_headers(session_variables())
        )
    return credential_fingerprint(
        _api_key_for(provider, selected), provider.resolved_headers(session_variables())
    )


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _compile(
    provider: ProviderConfig,
    model: ModelConfig,
    *,
    threshold: int | None,
    catalogue: CatalogueLookup | None,
    max_tokens: int | None = None,
    learned_window: int | None = None,
) -> tuple[CompiledProfile, str | None]:
    """The profile, and a warning when the threshold was fitted into the window.

    ``learned_window`` is the window the provider's refusals showed it serves
    (``_context_limits``): it lowers the configured and the catalogue's.
    """

    def compile_with(value: int | None) -> CompiledProfile:
        return _compile_profile(
            provider,
            model,
            threshold=value,
            catalogue=catalogue,
            max_tokens=max_tokens,
            learned_window=learned_window,
        )

    try:
        try:
            return compile_with(threshold), None
        except ProfileError:
            if threshold is None:
                raise
            # The threshold and the window can come from different config
            # layers (a GrowthBook threshold over a user's window): fit the
            # threshold rather than refuse the model.
            window = compile_with(None).profile.facts.context_window
            bounds = threshold_bounds(window)
            fitted = max(bounds.minimum, min(threshold, bounds.maximum))
            if fitted == threshold:
                raise
            too, moved = ("high", "capped") if fitted < threshold else ("low", "raised")
            window_label = (
                f"max_context_length {window}"
                if model.max_context_length is not None
                else f"its {window}-token context window"
            )
            warning = (
                f"Model '{model.alias}': auto_compact_threshold {threshold} is too "
                f"{too} for {window_label} (allowed: {bounds.minimum} to "
                f"{bounds.maximum}), so it was {moved} automatically to {fitted}. "
                "Set auto_compact_threshold within that range or remove it."
            )
            return compile_with(fitted), warning
    except ProfileError as error:
        raise ModelFactsError(
            f"Model '{model.alias}' cannot be used with provider "
            f"'{provider.name}': {error}."
        ) from error


def _compile_profile(
    provider: ProviderConfig,
    model: ModelConfig,
    *,
    threshold: int | None,
    catalogue: CatalogueLookup | None,
    max_tokens: int | None,
    learned_window: int | None = None,
) -> CompiledProfile:
    adapter = LocalRuntimeAdapterConfig(
        backend=str(provider.backend),
        api_style=provider.api_style,
        emits_finish_reason=provider.emits_finish_reason,
    )
    return compile_profile(
        model.name,
        adapter_capabilities(adapter),
        ExplicitFacts(
            # Nothing learned leaves the window to the config, then the
            # catalogue and the known-model table, as the profile ranks them.
            context_window=model.max_context_length
            if learned_window is None
            else effective_context_window(
                _advertised_window(model, catalogue), learned_window
            ),
            max_output_tokens=model.max_output_tokens,
            max_images=model.max_images,
            # Unset (None) leaves the input modalities to the catalogue and the
            # known-model table. Vibe still only offers images (attachments,
            # the describer) to a model whose config says so.
            input_modalities=_supports_images_modalities(model.supports_images),
            compaction_threshold=threshold,
            reasoning=model.route_thinking,
            reasoning_levels=written_reasoning_levels(model),
            # Read only to warn when the cap leaves no room for reasoning;
            # the Runtime sets each request's max_tokens itself.
            max_tokens=max_tokens,
        ),
        catalogue.entry if catalogue is not None else None,
        # The Mistral API's per-model image counts hold on its public servers only.
        mistral_public_api=(
            provider.backend == Backend.MISTRAL
            and is_public_mistral_api(provider.api_base)
        ),
    )


def _advertised_window(
    model: ModelConfig, catalogue: CatalogueLookup | None
) -> int | None:
    """The window the config or, without one, the catalogue gives ``model``."""
    if model.max_context_length is not None:
        return model.max_context_length
    if catalogue is None or catalogue.entry is None:
        return None
    return catalogue.entry.context_window


def _supports_images_modalities(
    supports_images: bool | None,
) -> tuple[InputModality, ...] | None:
    """The input modalities a model's ``supports_images`` states; unset states none."""
    if supports_images is None:
        return None
    if supports_images:
        return (InputModality.TEXT, InputModality.IMAGE)
    return (InputModality.TEXT,)
