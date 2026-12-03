"""The model catalog, held and refreshed once per OS process.

Every session used to fetch its own catalog when it opened, sharing only the
copy on disk. Now the process holds one catalog per account and endpoint, with
the copy on disk for the next process: a session is served the one held at
once, an old one is refreshed in the background, a failure backs off for every
session, and a session only waits, within its cap, for an account never
fetched on this machine (the fetch in flight, or the retry once the backoff is
over). Each open session follows the catalog held
(``followed``) and loads a change at its next turn boundary.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import math
import time
from typing import Final

from vibe.app_server._remote_value_service import KeyedDiskStore, RemoteValueService
from vibe.core.config import VibeConfigSchema
from vibe.core.config._defaults import DEFAULT_MISTRAL_API_BASE
from vibe.core.model_catalog._constants import (
    MODEL_CATALOG_CACHE_TTL_SECONDS,
    MODEL_CATALOG_TIMEOUT_SECONDS,
)
from vibe.core.model_catalog.cache import (
    load_cached_model_catalog,
    store_cached_model_catalog,
)
from vibe.core.model_catalog.client import fetch_model_catalog
from vibe.core.model_catalog.models import ModelCatalogResponse
from vibe.core.platform_auth import (
    PlatformCredentialFactory,
    PlatformCredentialProvider,
)
from vibe.core.platform_auth._mistral import (
    fetched_for_current_account,
    mistral_credentials,
    resolve_principal,
)
from vibe.core.utils.remote_cache import (
    CacheStore,
    RefreshPolicy,
    RemoteFetchFailedError,
)
from vibe.observability.logging import logger

# The HTTP timeout bounds each connection phase; this bounds the whole fetch,
# a token refresh included.
MODEL_CATALOG_FETCH_TIMEOUT_S: Final = 3 * MODEL_CATALOG_TIMEOUT_SECONDS

# A catalog goes out of date as soon as the user upgrades their plan. A check
# from a session running a model it locks, or from a model picker showing an
# upsell, refreshes it this much sooner. A session on a runnable model keeps
# the policy's interval, though every plan below the top one holds locked
# models.
LOCKED_MODEL_REFRESH_AFTER_S: Final = 30.0

MODEL_CATALOG_POLICY: Final = RefreshPolicy(
    refresh_after_s=10 * 60,
    max_age_s=MODEL_CATALOG_CACHE_TTL_SECONDS,
    retry_after_s=30,
    max_retry_after_s=10 * 60,
    fetch_timeout_s=MODEL_CATALOG_FETCH_TIMEOUT_S,
)

FetchModelCatalog = Callable[
    [str, PlatformCredentialProvider], Awaitable[ModelCatalogResponse | None]
]


@dataclass(frozen=True, slots=True)
class ModelCatalogKey:
    """One account's catalog, on the endpoint it is fetched from. The
    credential is carried for the fetch, never compared.
    """

    credential: str
    api_base: str
    credentials: PlatformCredentialProvider = field(compare=False, repr=False)

    @property
    def principal(self) -> str:
        return self.credential

    @property
    def disk_key(self) -> str:
        # The default endpoint keeps the bare key that existing caches hold.
        api_base = self.api_base.rstrip("/")
        if api_base == DEFAULT_MISTRAL_API_BASE:
            return self.credential
        return f"{self.credential}@{api_base}"

    def is_current(self) -> bool:
        return fetched_for_current_account(self.credentials, self.credential)

    @classmethod
    def current(
        cls, config: VibeConfigSchema, credentials: PlatformCredentialFactory | None
    ) -> ModelCatalogKey | None:
        """The key *config* reads its catalog under, without resolving the
        credential; ``None`` with the catalog off or no known account.
        """
        if not config.enable_model_catalog:
            return None
        mistral = mistral_credentials(config, credentials)
        if mistral is None or (principal := mistral.cached_principal()) is None:
            return None
        return cls(principal, mistral.provider.api_base, mistral.credentials)

    @classmethod
    async def of(
        cls, config: VibeConfigSchema, credentials: PlatformCredentialFactory | None
    ) -> ModelCatalogKey | None:
        """``current``, resolving the credential's principal when not known
        yet (a token refresh, a tenant discovery).
        """
        if not config.enable_model_catalog:
            return None
        mistral = mistral_credentials(config, credentials)
        if mistral is None or (principal := await resolve_principal(mistral)) is None:
            return None
        return cls(principal, mistral.provider.api_base, mistral.credentials)


class ModelCatalogFetchFailedError(Exception):
    pass


class DiskModelCatalogStore(KeyedDiskStore[ModelCatalogKey, ModelCatalogResponse]):
    def __init__(self) -> None:
        super().__init__(load_cached_model_catalog, store_cached_model_catalog)


class ModelCatalogService(
    RemoteValueService[ModelCatalogKey, ModelCatalogResponse, ModelCatalogResponse]
):
    def __init__(
        self,
        *,
        fetch: FetchModelCatalog = fetch_model_catalog,
        policy: RefreshPolicy = MODEL_CATALOG_POLICY,
        store: CacheStore[ModelCatalogKey, ModelCatalogResponse] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._fetch_catalog = fetch
        # ``ensure`` waits for the whole fetch: the fetch bounds itself, after
        # reading the disk copy, so a shorter wait would give up on one about to
        # answer.
        super().__init__(
            "Model catalog",
            policy,
            store=store if store is not None else DiskModelCatalogStore(),
            first_wait_s=math.inf,
            clock=clock,
        )

    async def check(
        self, key: ModelCatalogKey | None, *, model_locked: bool = False
    ) -> None:
        """Start a background refresh of a held catalog once it is old; never
        waits on the network, and never fetches a key holding nothing. A
        client's model-list read calls it: a plan upgrade unlocks models, and
        that read is how an idle client learns it. With ``model_locked`` (the
        caller runs a model the catalog locks), it is old after
        ``LOCKED_MODEL_REFRESH_AFTER_S``.
        """
        if key is None or await self.load(key) is None:
            return
        self._cache.check(
            key, refresh_after_s=LOCKED_MODEL_REFRESH_AFTER_S if model_locked else None
        )

    async def check_for_picker(self, key: ModelCatalogKey | None) -> None:
        """``check`` for a model picker: one that shows an upsell (the
        catalog locks a model) may show the model the user just paid for, so
        it is old after ``LOCKED_MODEL_REFRESH_AFTER_S``. That is every plan
        below the top one, but a picker read follows a user's action (opening
        it, returning to the app), not a timer or a turn: at most one fetch
        per 30 s per process, and only while the user is in the app.
        """
        catalog = await self.load(key)
        if catalog is None:
            return
        await self.check(
            key,
            model_locked=any(model.requires is not None for model in catalog.models),
        )

    async def refreshed_for_picker(self, key: ModelCatalogKey | None) -> None:
        """A model picker opening: fetch a catalog that locks a model now,
        whatever its age, and wait for the fetch, whatever its outcome. The
        user may have just upgraded their plan. A catalog that locks nothing
        takes ``check_for_picker``'s rule.
        """
        catalog = await self.load(key)
        if key is None or catalog is None:
            return
        if not any(model.requires is not None for model in catalog.models):
            await self.check(key)
            return
        await self.refresh(key)

    async def checked_for_locked_model(
        self, key: ModelCatalogKey, *, timeout_s: float
    ) -> None:
        """``check`` for a model the catalog locks, then wait at most
        ``timeout_s`` for the refresh in flight, whatever its outcome. The
        catalog held is ``load``'s.
        """
        await self.check(key, model_locked=True)
        await self._cache.settled(key, timeout_s=timeout_s)

    async def ensure(self, key: ModelCatalogKey) -> ModelCatalogResponse | None:
        """The catalog held for *key*, or the first one fetched for it;
        ``None`` when the fetch failed, or failed recently.
        """
        try:
            entry = await self._first(key)
        except RemoteFetchFailedError:
            return None
        return entry.value if entry is not None else None

    async def refresh(self, key: ModelCatalogKey) -> ModelCatalogResponse | None:
        try:
            entry = await self._cache.refresh(key)
        except RemoteFetchFailedError:
            return None
        return entry.value

    async def _request(self, key: ModelCatalogKey) -> ModelCatalogResponse:
        catalog = await self._fetch_catalog(key.api_base, key.credentials)
        if catalog is None:
            raise ModelCatalogFetchFailedError("Model catalog fetch failed")
        return catalog

    def _parse(self, fetched: ModelCatalogResponse) -> ModelCatalogResponse:
        logger.info(
            "Model catalog fetched: %d models, recommended=%s",
            len(fetched.models),
            next((entry.id for entry in fetched.models if entry.recommended), "none"),
        )
        return fetched


__all__ = [
    "LOCKED_MODEL_REFRESH_AFTER_S",
    "MODEL_CATALOG_POLICY",
    "ModelCatalogKey",
    "ModelCatalogService",
]
