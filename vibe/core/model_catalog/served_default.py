"""The default of a catalog built from a server's ``/v1/models``: the first
model, in preference order, that the server answers a completion with.

A self-hosted server lists every model its install enables, deployed or not
(MAIS's ``/v1/models`` is quota's route list), and nothing in the list says
which ones run. So the tool models are probed, largest context first, with
the fast-model probe (``ModelAvailabilityCache``): one-token completions whose
verdicts are cached on disk per endpoint, model and account. The first that
answers is the recommended model. The picker still lists every model.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from vibe.core.config._defaults import DEFAULT_MISTRAL_API_ENV_KEY
from vibe.core.config.models import ModelConfig, ProviderConfig
from vibe.core.llm.model_probe import MODEL_AVAILABILITY, ModelAvailabilityCache
from vibe.core.llm.utility_credentials import UtilityCredentials
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
)
from vibe.core.platform_auth._mistral import platform_target, resolve_snapshot
from vibe.core.types import Backend
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import (
        ProviderCredentialResult,
        ProviderRejectionReason,
    )
    from vibe.core.model_catalog.models import ModelCatalogEntry, ModelCatalogResponse
    from vibe.core.platform_auth import PlatformCredentialProvider

# The whole probe, every candidate included. Kept short: it runs inside the
# catalog fetch, which a new session waits on for MODEL_CATALOG_WAIT_CAP_SECONDS
# and the catalog service cuts off at its fetch timeout, discarding the list.
SERVED_DEFAULT_PROBE_TIMEOUT_SECONDS: Final = 3.0

# The catalog's models always land on the Mistral provider.
_PROVIDER_NAME: Final = "mistral"


async def with_served_default(
    catalog: ModelCatalogResponse,
    *,
    api_base: str,
    credentials: PlatformCredentialProvider,
    availability: ModelAvailabilityCache = MODEL_AVAILABILITY,
    timeout_seconds: float = SERVED_DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> ModelCatalogResponse:
    """*catalog* recommending the first tool model, largest context first,
    that the server answers. When none answers, the largest not refused, or
    the largest when every one was.
    """
    candidates = _candidates(catalog.models)
    if not candidates:
        return catalog
    provider = ProviderConfig(
        name=_PROVIDER_NAME,
        api_base=api_base,
        api_key_env_var=DEFAULT_MISTRAL_API_ENV_KEY,
        backend=Backend.MISTRAL,
    )
    models = [
        ModelConfig(name=entry.id, provider=_PROVIDER_NAME, alias=entry.id)
        for entry in candidates
    ]
    probe_credentials = _probe_credentials(credentials, api_base)
    try:
        # Caps a probe that overruns its budget (credential resolution
        # included): a slow probe costs the default, never the list.
        async with asyncio.timeout(timeout_seconds * 2):
            await availability.ensure_first_available(
                provider=provider,
                models=models,
                timeout_seconds=timeout_seconds,
                credentials=probe_credentials,
            )
    except Exception:
        logger.warning("Served models: the availability probe failed", exc_info=True)
    verdicts = {
        model.name: availability.peek(
            provider=provider, model=model, credentials=probe_credentials
        )
        for model in models
    }
    served = next((model.name for model in models if verdicts[model.name]), None)
    if served is None:
        # Nothing answered in time: the largest model not refused, so a model
        # the server turned down never comes back as the default.
        served = next(
            (model.name for model in models if verdicts[model.name] is None),
            candidates[0].id,
        )
        logger.warning(
            "Served models: no listed model answered a completion on %s "
            "(verdicts %s); the default is %s, the largest not refused",
            api_base,
            verdicts,
            served,
        )
    else:
        logger.info(
            "Served models: default %s, the first that answered on %s (verdicts %s)",
            served,
            api_base,
            verdicts,
        )
    return catalog.model_copy(
        update={
            "models": [
                entry.model_copy(update={"recommended": entry.id == served})
                for entry in catalog.models
            ]
        }
    )


def _candidates(models: list[ModelCatalogEntry]) -> list[ModelCatalogEntry]:
    """The tool models, largest context first; stable, so the server's order
    breaks a tie, and an unknown context counts as the smallest.
    """
    return sorted(
        (entry for entry in models if entry.capabilities.function_calling),
        key=lambda entry: -(entry.max_context_length or 0),
    )


def _probe_credentials(
    credentials: PlatformCredentialProvider, api_base: str
) -> UtilityCredentials:
    """The catalog fetch's credential, as the probe sends it: the sign-in
    the fetch used, or its API key.
    """
    run_keys = None
    if isinstance(credentials, ApiKeyPlatformCredentialProvider) and (
        key := credentials.current_api_key()
    ):
        run_keys = {DEFAULT_MISTRAL_API_ENV_KEY: key}
    provider_credentials = _PlatformProviderCredentials(credentials, api_base)
    return UtilityCredentials(
        platform=lambda _env_var: credentials,
        for_provider=lambda _provider: provider_credentials,
        run_keys=run_keys,
    )


@dataclass
class _PlatformProviderCredentials:
    """A platform credential as the Harness's provider credential port: what
    a completion to *api_base* sends, and where its 401 is reported.
    """

    platform: PlatformCredentialProvider
    api_base: str
    _issued: dict[str, PlatformCredentialIdentity] = field(default_factory=dict)

    async def resolve(self) -> ProviderCredentialResult:
        from mistralai_vibe_local_harness.vibe import (
            ProviderAuthRequired,
            ProviderCredentialSnapshot,
        )

        resolved = await resolve_snapshot(self.platform, self.api_base)
        if isinstance(resolved, PlatformCredentialRequired):
            return ProviderAuthRequired(
                reason="rejected" if resolved.reason == "rejected" else "missing",
                provider=_PROVIDER_NAME,
                message=f"No credential for {self.api_base}: {resolved.reason}",
            )
        self._issued[resolved.revision] = resolved.identity
        bearer = resolved.headers.get("Authorization", "").removeprefix("Bearer ")
        return ProviderCredentialSnapshot(
            token=bearer or None,
            headers=resolved.headers,
            revision=resolved.revision,
            api_key_source=resolved.source,
            follow_redirects=resolved.follows_redirects,
        )

    async def reject(
        self, *, observed_revision: str, reason: ProviderRejectionReason
    ) -> None:
        if reason != "http_unauthorized":
            return
        identity = self._issued.get(observed_revision)
        target = platform_target(self.api_base)
        if identity is None or target is None:
            return
        await self.platform.reject(
            target, observed=identity, reason="http_unauthorized"
        )
