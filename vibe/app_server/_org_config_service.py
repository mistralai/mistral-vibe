"""The org config, held and refreshed once per OS process.

A session is built from the copy the service holds and never waits for the
network, except with nothing held yet (first run, a new API key), and then for
at most ``MANAGED_CONFIG_FETCH_BUDGET``. The copy is refreshed in the
background once older than ``ORG_CONFIG_REFRESH_AFTER_S``, or
``ORG_CONFIG_OPEN_REFRESH_AFTER_S`` when a session opens or a client reads a
session's config. Each open session follows it (``followed``) and loads a
change as soon as no turn runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import time
import tomllib
from typing import Final

from vibe.app_server._admin_config import MANAGED_CONFIG_FETCH_BUDGET
from vibe.app_server._remote_value_service import KeyedDiskStore, RemoteValueService
from vibe.core.config import DEFAULT_VIBE_BASE_URL, VibeConfigSchema
from vibe.core.config._vibe_base_url import resolve_vibe_base_url
from vibe.core.config.admin_config import (
    AdminConfigApplyResult,
    AdminConfigOutcome,
    ManagedConfigResult,
    fetch_managed_config,
)
from vibe.core.config.managed_config_cache import (
    MANAGED_CONFIG_CACHE_TTL_SECONDS,
    load_cached_managed_config_record,
    store_cached_managed_config,
)
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.platform_auth import (
    PlatformCredentialFactory,
    PlatformCredentialProvider,
)
from vibe.core.platform_auth._mistral import (
    fetched_for_current_account,
    mistral_credentials,
)
from vibe.core.utils.remote_cache import (
    CacheStore,
    RefreshPolicy,
    RemoteFetchFailedError,
)

ORG_CONFIG_REFRESH_AFTER_S: Final = 10 * 60
# A session opening or a model picker read follows a user's action, the moment
# an admin's change is most likely to be looked for. Not shorter: sessions can
# open in bursts (a session starting others, scheduled loops).
ORG_CONFIG_OPEN_REFRESH_AFTER_S: Final = 60

ORG_CONFIG_POLICY: Final = RefreshPolicy(
    refresh_after_s=ORG_CONFIG_REFRESH_AFTER_S,
    max_age_s=MANAGED_CONFIG_CACHE_TTL_SECONDS,
    retry_after_s=30,
    max_retry_after_s=10 * 60,
    fetch_timeout_s=MANAGED_CONFIG_FETCH_BUDGET,
)

FetchManagedConfig = Callable[
    [str, PlatformCredentialProvider], Awaitable[ManagedConfigResult]
]


@dataclass(frozen=True, slots=True)
class OrgConfigKey:
    """One user's org config: the credential's principal it is cached under,
    on the endpoint it is fetched from.

    The endpoint is part of the key: account reconciliation can move it
    mid-process, and the policy held for the old one is not the new one's.
    The credential is carried for the fetch, never compared.
    """

    cache_key: str
    base_url: str
    credentials: PlatformCredentialProvider = field(compare=False, repr=False)

    @property
    def principal(self) -> str:
        return self.cache_key

    @property
    def disk_key(self) -> str:
        # The default endpoint keeps the bare key that existing caches hold.
        base_url = self.base_url.rstrip("/")
        if base_url == DEFAULT_VIBE_BASE_URL:
            return self.cache_key
        return f"{self.cache_key}@{base_url}"

    def is_current(self) -> bool:
        return fetched_for_current_account(self.credentials, self.cache_key)


class OrgConfigFetchError(Exception):
    def __init__(self, outcome: AdminConfigOutcome, error: str | None) -> None:
        super().__init__(error or outcome.value)
        self.outcome = outcome


class DiskOrgConfigStore(KeyedDiskStore[OrgConfigKey, str]):
    """The 7-day disk copy, shared with other Vibe processes."""

    def __init__(self) -> None:
        super().__init__(load_cached_managed_config_record, store_cached_managed_config)


class OrgConfigService(RemoteValueService[OrgConfigKey, ManagedConfigResult, str]):
    """``load`` answers ``""`` when the org enforces nothing, and ``None`` when
    no copy is held.
    """

    def __init__(
        self,
        *,
        fetch: FetchManagedConfig = fetch_managed_config,
        store: CacheStore[OrgConfigKey, str] | None = None,
        policy: RefreshPolicy = ORG_CONFIG_POLICY,
        first_wait_s: float = MANAGED_CONFIG_FETCH_BUDGET,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._fetch_managed_config = fetch
        super().__init__(
            "Org config",
            policy,
            store=store if store is not None else DiskOrgConfigStore(),
            clock=clock,
            first_wait_s=first_wait_s,
        )

    @staticmethod
    def key_for(
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
        credentials: PlatformCredentialFactory | None = None,
    ) -> OrgConfigKey | None:
        """The key this config's org config is held under.

        Read it before any org config applies: the org config can change the
        provider and endpoint it is made of.
        """
        return OrgConfigService.key_for_config(orchestrator.config, credentials)

    @staticmethod
    def key_for_config(
        config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
    ) -> OrgConfigKey | None:
        mistral = mistral_credentials(config, credentials)
        cache_key = mistral.cached_principal() if mistral is not None else None
        if mistral is None or cache_key is None:
            return None
        return OrgConfigKey(
            cache_key,
            base_url=resolve_vibe_base_url(config),
            credentials=mistral.credentials,
        )

    async def ensure(self, key: OrgConfigKey | None) -> AdminConfigApplyResult | None:
        """Make sure a copy is held before a session is built from it.

        Never waits when one is held, and refreshes it in the background once
        older than ``ORG_CONFIG_OPEN_REFRESH_AFTER_S``. With none, waits for the first answer
        within ``first_wait_s``, unless a fetch failed recently and is not
        retried yet. Returns why there is still none.
        """
        if key is None:
            return None
        try:
            entry = await self._first(key)
        except RemoteFetchFailedError as exc:
            return _fetch_failure(exc)
        if entry is None:
            return AdminConfigApplyResult(
                AdminConfigOutcome.FETCH_FAILED, error="timed out"
            )
        self._cache.check(key, refresh_after_s=ORG_CONFIG_OPEN_REFRESH_AFTER_S)
        return None

    async def check_on_open(self, key: OrgConfigKey | None) -> None:
        """Start a background fetch when no copy is held or the held one is
        older than ``ORG_CONFIG_OPEN_REFRESH_AFTER_S``, unless a failed fetch
        is still waiting for its retry; never waits. For a client reading the
        config (a model picker).
        """
        if key is None:
            return
        await self.load(key)
        self._cache.check(key, refresh_after_s=ORG_CONFIG_OPEN_REFRESH_AFTER_S)

    def failed_recently(self, key: OrgConfigKey) -> bool:
        return self._cache.failure(key) is not None

    async def refresh(self, key: OrgConfigKey | None) -> str | AdminConfigApplyResult:
        """Fetch now (``/reload``), whatever the copy's age, for every session.

        The TOML (``""`` when the org enforces nothing), or why there is none.
        """
        if key is None:
            return AdminConfigApplyResult(AdminConfigOutcome.NO_API_KEY)
        try:
            entry = await self._cache.refresh(key)
        except RemoteFetchFailedError as exc:
            return _fetch_failure(exc)
        return entry.value

    async def _request(self, key: OrgConfigKey) -> ManagedConfigResult:
        fetched = await self._fetch_managed_config(key.base_url, key.credentials)
        if fetched.error is not None:
            raise OrgConfigFetchError(AdminConfigOutcome.FETCH_FAILED, fetched.error)
        return fetched

    def _parse(self, fetched: ManagedConfigResult) -> str:
        """The TOML; ``""`` when the org enforces nothing."""
        managed = fetched.config
        if managed is None or not managed.is_enabled or managed.toml is None:
            return ""
        try:
            tomllib.loads(managed.toml)
        except tomllib.TOMLDecodeError as exc:
            # Not held: the copy already held stays in force.
            raise OrgConfigFetchError(
                AdminConfigOutcome.PARSE_FAILED, str(exc)
            ) from exc
        return managed.toml


def _fetch_failure(exc: RemoteFetchFailedError) -> AdminConfigApplyResult:
    cause = exc.cause
    if isinstance(cause, OrgConfigFetchError):
        return AdminConfigApplyResult(cause.outcome, error=str(cause))
    if isinstance(cause, TimeoutError):
        return AdminConfigApplyResult(
            AdminConfigOutcome.FETCH_FAILED, error="timed out"
        )
    return AdminConfigApplyResult(AdminConfigOutcome.FETCH_FAILED, error=str(cause))


__all__ = [
    "ORG_CONFIG_OPEN_REFRESH_AFTER_S",
    "ORG_CONFIG_POLICY",
    "ORG_CONFIG_REFRESH_AFTER_S",
    "DiskOrgConfigStore",
    "OrgConfigKey",
    "OrgConfigService",
]
