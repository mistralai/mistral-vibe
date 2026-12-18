from __future__ import annotations

import enum
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

import httpx2

from vibe.core.config._self_hosted import is_public_mistral_api
from vibe.core.llm.model_probe import MODEL_AVAILABILITY, ModelAvailabilityCache
from vibe.core.model_catalog._constants import (
    MODEL_CATALOG_TIMEOUT_SECONDS,
    build_model_catalog_url,
)
from vibe.core.model_catalog.models import (
    ModelCatalogResponse,
    parse_model_catalog_response,
)
from vibe.core.model_catalog.served_default import with_served_default
from vibe.core.model_catalog.served_models import (
    build_served_models_url,
    catalog_from_served_models,
)
from vibe.core.platform_auth._http import PlatformCredentialUnavailable
from vibe.core.platform_auth._mistral import credential_request
from vibe.observability.logging import logger
from vibe.utils.http import VibeAsyncHTTPClient, build_ssl_context

if TYPE_CHECKING:
    from vibe.core.config import ProviderConfig
    from vibe.core.platform_auth import PlatformCredentialProvider


class _NotFound(enum.Enum):
    """A GET answered 404. From ``/model-catalog``: the server has no catalog."""

    MISSING = enum.auto()


NOT_FOUND: Final = _NotFound.MISSING


class ModelCatalogClient:
    """Thin hand-rolled client for the ``/model-catalog`` endpoint, and for
    the ``/v1/models`` list a server without it falls back to.

    The endpoint is excluded from the generated SDKs, so the client and its
    response types live here. Fail-open like the GrowthBook eval client: any
    error (network, HTTP, JSON, validation) returns None and the caller falls
    back to the cache or local config. When the constructed URL is empty, the
    fetch is a no-op that returns None without making a network call.
    """

    def __init__(self, *, url: str | None = None) -> None:
        self._url = url
        self._http: VibeAsyncHTTPClient | None = None

    @classmethod
    def from_provider(cls, provider: ProviderConfig) -> ModelCatalogClient:
        return cls(url=build_model_catalog_url(provider.api_base))

    @property
    def _client(self) -> VibeAsyncHTTPClient:
        if self._http is None:
            self._http = VibeAsyncHTTPClient(
                timeout=httpx2.Timeout(MODEL_CATALOG_TIMEOUT_SECONDS),
                verify=build_ssl_context(),
            )
        return self._http

    async def fetch(
        self, credentials: PlatformCredentialProvider
    ) -> ModelCatalogResponse | None:
        catalog = await self.fetch_or_missing(credentials)
        return None if catalog is NOT_FOUND else catalog

    async def fetch_or_missing(
        self, credentials: PlatformCredentialProvider
    ) -> ModelCatalogResponse | _NotFound | None:
        """``fetch``, telling a server without the endpoint (404) apart from
        another failure: ``NOT_FOUND``.
        """
        data = await self._get_json(self._url, credentials, "Model catalog")
        if data is None or data is NOT_FOUND:
            return data
        catalog = parse_model_catalog_response(data)
        if catalog is None:
            logger.warning("Model catalog payload is not a catalog: %.200s", data)
        return catalog

    async def fetch_served_models(
        self, url: str | None, credentials: PlatformCredentialProvider
    ) -> ModelCatalogResponse | None:
        """The catalog built from the model list at *url* (``/v1/models``);
        None when it failed, as for the catalog.
        """
        data = await self._get_json(url, credentials, "Served models")
        if data is None or data is NOT_FOUND:
            return None
        catalog = catalog_from_served_models(data)
        if catalog is None:
            logger.warning("Served models payload is not a model list: %.200s", data)
            return None
        logger.info(
            "Model list built from the served models: %d models", len(catalog.models)
        )
        return catalog

    async def _get_json(
        self, url: str | None, credentials: PlatformCredentialProvider, what: str
    ) -> Any:
        """The JSON body of a GET on *url*; ``NOT_FOUND`` on a 404, and
        None on any other failure, logged.
        """
        if url is None:
            return None
        try:
            response = await credential_request(
                credentials, "GET", url, client=self._client
            )
        except (httpx2.HTTPError, PlatformCredentialUnavailable) as exc:
            logger.warning("%s request failed: %s", what, exc)
            return None

        if response.status_code >= HTTPStatus.BAD_REQUEST:
            logger.warning(
                "%s returned status=%s body=%s",
                what,
                response.status_code,
                response.text[:200],
            )
            if response.status_code == HTTPStatus.NOT_FOUND:
                return NOT_FOUND
            return None

        try:
            return response.json()
        except ValueError as exc:
            logger.warning("%s returned non-JSON body: %s", what, exc)
            return None

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


async def fetch_model_catalog(
    api_base: str,
    credentials: PlatformCredentialProvider,
    *,
    availability: ModelAvailabilityCache = MODEL_AVAILABILITY,
) -> ModelCatalogResponse | None:
    """One request to the catalog of the provider at ``api_base``; ``None``
    when it failed.

    A server off Mistral's public API that has no catalog (404), such as a
    self-hosted one older than the endpoint, gets the catalog built from the
    models it lists instead: the built-in models are SaaS ones it refuses. Its
    default is the first listed model that answers (``with_served_default``).
    Mistral's public API always keeps its catalog's answer.
    """
    client = ModelCatalogClient(url=build_model_catalog_url(api_base))
    try:
        catalog = await client.fetch_or_missing(credentials)
        if catalog is not NOT_FOUND:
            return catalog
        if is_public_mistral_api(api_base):
            return None
        logger.info("No model catalog on %s: listing the models it serves", api_base)
        served = await client.fetch_served_models(
            build_served_models_url(api_base), credentials
        )
    finally:
        await client.aclose()
    if served is None:
        return None
    return await with_served_default(
        served, api_base=api_base, credentials=credentials, availability=availability
    )
