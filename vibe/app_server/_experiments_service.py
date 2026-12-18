"""The GrowthBook eval, held and refreshed once per OS process.

Every session of an account and client used to send its own identity,
``/whoami`` and eval requests. Now the process holds one eval per account and
client, with a copy on disk for the next process: a session is served the one
held at once, an old one is refreshed in the background, and a session only
waits, within the eval's cap, for an account and client never evaluated on
this machine. Each session keeps the eval it opened with for its whole life:
a variant never moves under a running conversation, so a refresh only
reaches sessions opened after it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
import math
import time
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from vibe.app_server._remote_value_service import KeyedDiskStore, RemoteValueService
from vibe.core.config._self_hosted import experiments_allowed
from vibe.core.experiments._constants import (
    EVAL_CACHE_TTL_SECONDS,
    EVAL_REQUEST_TIMEOUT_SECONDS,
    build_eval_url,
)
from vibe.core.experiments.active import ExperimentSurface
from vibe.core.experiments.cache import (
    is_eval_record_fresh,
    load_all_cached_eval_records,
    store_cached_eval_response,
)
from vibe.core.experiments.client import RemoteEvalClient
from vibe.core.experiments.manager import ExperimentManager
from vibe.core.experiments.models import EvalResponse
from vibe.core.experiments.session import (
    EXPERIMENT_IDENTITY_TIMEOUT_S,
    initialize_experiments,
    uses_custom_system_prompt,
)
from vibe.core.identity_cache import IdentityCache
from vibe.core.paths import EXPERIMENT_EVAL_CACHE_FILE, EXPERIMENT_HELD_EVAL_CACHE_FILE
from vibe.core.telemetry.send import (
    credential_cache_key_is_current,
    mistral_credential_cache_key,
    resolve_credential_cache_key,
)
from vibe.core.utils.keyed_json_cache import load_keyed_record, store_keyed_entry
from vibe.core.utils.remote_cache import (
    CacheStore,
    RefreshPolicy,
    RemoteFetchFailedError,
)
from vibe.observability.logging import logger
from vibe.setup.auth.whoami import SharedAccountGateway, WhoAmIResult
from vibe.utils.io import file_signature

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema
    from vibe.core.experiments.models import ExperimentAttributes
    from vibe.core.platform_auth import PlatformCredentialFactory
    from vibe.core.telemetry.types import LaunchContext

_UNSET = object()

# Identity and /whoami run side by side, then the eval.
EXPERIMENTS_FETCH_TIMEOUT_S: Final = (
    EXPERIMENT_IDENTITY_TIMEOUT_S + EVAL_REQUEST_TIMEOUT_SECONDS
)

EXPERIMENTS_POLICY: Final = RefreshPolicy(
    refresh_after_s=10 * 60,
    max_age_s=EVAL_CACHE_TTL_SECONDS,
    retry_after_s=30,
    max_retry_after_s=10 * 60,
    fetch_timeout_s=EXPERIMENTS_FETCH_TIMEOUT_S,
)

EvalClientFactory = Callable[[str | None], RemoteEvalClient]


@dataclass(frozen=True, slots=True)
class HeldEval:
    """The eval, with what telemetry segments it by."""

    response: EvalResponse
    attributes: ExperimentAttributes | None
    user_plan: str | None
    from_cache: bool = field(default=False, compare=False)


class ExperimentsEvalFailedError(Exception):
    """No eval: the attributes and plan resolved still segment telemetry."""

    def __init__(
        self,
        message: str = "GrowthBook eval failed",
        *,
        attributes: ExperimentAttributes | None = None,
        user_plan: str | None = None,
    ) -> None:
        super().__init__(message)
        self.attributes = attributes
        self.user_plan = user_plan


@dataclass(frozen=True, slots=True)
class ExperimentsKey:
    """One account's eval, for one client.

    Compared on what the eval's answer depends on. ``config`` is what the
    fetch reads them from: a copy, so no session's live config is held by the
    process.
    """

    credential: str
    eval_url: str | None
    api_base: str
    console_base_url: str
    client: tuple[str | None, ...]
    custom_system_prompt: bool
    config: VibeConfigSchema = field(compare=False, repr=False)
    launch_context: LaunchContext = field(compare=False, repr=False)
    experiment_system_prompt_id: str | None = field(compare=False, default=None)
    credentials: PlatformCredentialFactory | None = field(
        compare=False, default=None, repr=False
    )

    @property
    def principal(self) -> str:
        return self.credential

    @property
    def disk_key(self) -> str:
        """Everything the key is compared on, hashed: the credential is already
        anonymous, the rest says which client and endpoints it is for.
        """
        parts = [
            self.credential,
            self.eval_url,
            self.api_base,
            self.console_base_url,
            *(str(part) if part is not None else None for part in self.client),
            self.custom_system_prompt,
        ]
        digest = hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()
        return digest[:32]

    def is_current(self) -> bool:
        return credential_cache_key_is_current(
            self.credential, self.config, self.credentials
        )

    @classmethod
    async def of(
        cls,
        config: VibeConfigSchema,
        launch_context: LaunchContext,
        *,
        experiment_system_prompt_id: str | None = None,
        credentials: PlatformCredentialFactory | None = None,
    ) -> ExperimentsKey | None:
        """The key *config* evaluates under; ``None`` without a credential
        that names an account (a CLI OIDC tenant still unknown).
        """
        await resolve_credential_cache_key(config, credentials)
        credential = mistral_credential_cache_key(config, credentials)
        provider = config.get_mistral_provider()
        if credential is None or provider is None:
            return None
        return cls(
            credential=credential,
            eval_url=build_eval_url(
                config.experiments.api_host, config.experiments.client_key
            ),
            api_base=provider.api_base,
            console_base_url=config.console_base_url,
            client=(
                launch_context.agent_entrypoint,
                launch_context.agent_version,
                launch_context.client_name,
                launch_context.client_version,
                launch_context.terminal_emulator,
            ),
            custom_system_prompt=uses_custom_system_prompt(
                config, experiment_system_prompt_id
            ),
            config=config.model_copy(deep=True),
            launch_context=launch_context,
            experiment_system_prompt_id=experiment_system_prompt_id,
            credentials=credentials,
        )


class DiskHeldEvalStore(KeyedDiskStore[ExperimentsKey, HeldEval]):
    """The evals the process serves, on disk for the next process: an app
    server that restarts serves its sessions at once instead of asking
    GrowthBook again. Kept apart from the variants-only eval cache session
    builds and the launcher read, since it also carries what telemetry
    segments the eval by.
    """

    def __init__(self) -> None:
        super().__init__(_load_held_eval, _store_held_eval)


def _load_held_eval(disk_key: str) -> tuple[HeldEval, int] | None:
    return load_keyed_record(
        EXPERIMENT_HELD_EVAL_CACHE_FILE.path,
        disk_key,
        ttl_seconds=EVAL_CACHE_TTL_SECONDS,
        parse=_parse_held_eval,
    )


def _store_held_eval(disk_key: str, held: HeldEval, *, stored_at: int) -> None:
    store_keyed_entry(
        EXPERIMENT_HELD_EVAL_CACHE_FILE.path,
        disk_key,
        {
            "response": held.response.model_dump(mode="json"),
            "attributes": (
                held.attributes.model_dump(mode="json")
                if held.attributes is not None
                else None
            ),
            "user_plan": held.user_plan,
        },
        stored_at=stored_at,
    )


def _parse_held_eval(payload: Any) -> HeldEval | None:
    from vibe.core.experiments.models import EvalResponse, ExperimentAttributes

    if not isinstance(payload, dict):
        return None
    try:
        attributes = payload.get("attributes")
        user_plan = payload.get("user_plan")
        return HeldEval(
            response=EvalResponse.model_validate(payload["response"]),
            attributes=(
                ExperimentAttributes.model_validate(attributes)
                if attributes is not None
                else None
            ),
            user_plan=user_plan if isinstance(user_plan, str) else None,
            from_cache=True,
        )
    except (KeyError, ValidationError):
        return None


class ExperimentsService(RemoteValueService[ExperimentsKey, HeldEval, HeldEval]):
    def __init__(
        self,
        *,
        identity: IdentityCache,
        account_reads: SharedAccountGateway,
        client_factory: EvalClientFactory | None = None,
        policy: RefreshPolicy = EXPERIMENTS_POLICY,
        store: CacheStore[ExperimentsKey, HeldEval] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client_factory = client_factory or (lambda url: RemoteEvalClient(url=url))
        self._policy = policy
        self._clock = clock
        self._identity = identity
        self._account_reads = account_reads
        self._eval_file_sig: object = _UNSET
        self._eval_file_entries: dict[str, tuple[EvalResponse, int]] = {}
        self._invalidation_seq = 0
        self._invalidated_all_seq = 0
        self._principal_invalidation_seq: dict[str, int] = {}
        self._held_evicted_at: dict[str, float] = {}
        self._held_evicted_all_at: float | None = None
        self._held_refreshed_disk_keys: dict[str, set[str]] = {}
        self._eval_file_evicted_at: dict[str, float] = {}
        self._eval_file_evicted_all_at: float | None = None
        self._eval_file_refreshed_since_all: set[str] = set()
        # ``evaluate`` waits for the whole fetch: the fetch bounds itself, after
        # reading the disk copy, so a shorter wait would give up on one about to
        # answer.
        super().__init__(
            "Experiments eval",
            policy,
            store=store if store is not None else DiskHeldEvalStore(),
            first_wait_s=math.inf,
            clock=clock,
            notify_on_cold_load=True,
            accept_stored=self._accept_stored_eval,
        )

    def _was_invalidated(self, principal: str, started_seq: int) -> bool:
        if self._invalidated_all_seq > started_seq:
            return True
        return self._principal_invalidation_seq.get(principal, 0) > started_seq

    def _eval_file_eviction_cutoff_for(self, principal: str) -> float | None:
        evicted_all = (
            None
            if principal in self._eval_file_refreshed_since_all
            else self._eval_file_evicted_all_at
        )
        return _eviction_cutoff(evicted_all, self._eval_file_evicted_at.get(principal))

    def _accept_stored_eval(self, key: ExperimentsKey, entry: Any) -> bool:
        if key.disk_key in self._held_refreshed_disk_keys.get(key.principal, ()):
            return True
        cutoff = _eviction_cutoff(
            self._held_evicted_all_at, self._held_evicted_at.get(key.principal)
        )
        return cutoff is None or entry.stored_at > int(cutoff)

    def populate_whoami(
        self, *, base_url: str, principal: str, result: WhoAmIResult
    ) -> None:
        """Keep the shared whoami cache aligned with a live account read."""
        self._account_reads.populate(
            base_url=base_url, principal=principal, result=result
        )

    def invalidate_principal(self, principal: str | None) -> None:
        super().invalidate_principal(principal)
        self._invalidation_seq += 1
        now = self._clock()
        if principal is None:
            self._invalidated_all_seq = self._invalidation_seq
            self._held_evicted_all_at = now
            self._held_refreshed_disk_keys.clear()
            self._eval_file_evicted_all_at = now
            self._eval_file_refreshed_since_all.clear()
            self._eval_file_entries.clear()
            return
        self._principal_invalidation_seq[principal] = self._invalidation_seq
        self._held_evicted_at[principal] = now
        self._held_refreshed_disk_keys.pop(principal, None)
        self._eval_file_evicted_at[principal] = now
        self._eval_file_refreshed_since_all.discard(principal)
        self._eval_file_entries.pop(principal, None)

    def _cached_held_eval(
        self, config: VibeConfigSchema, principal: str
    ) -> EvalResponse | None:
        provider = config.get_mistral_provider()
        if provider is None:
            return None
        eval_url = build_eval_url(
            config.experiments.api_host, config.experiments.client_key
        )
        for key, entry in self._cache.cached_items():
            if (
                key.credential == principal
                and key.eval_url == eval_url
                and key.api_base == provider.api_base
            ):
                return entry.value.response
        return None

    def cached_eval_response(
        self,
        config: VibeConfigSchema,
        credentials: PlatformCredentialFactory | None = None,
    ) -> EvalResponse | None:
        if not experiments_allowed(config):
            return None
        principal = mistral_credential_cache_key(config, credentials)
        if principal is None:
            return None
        if (held := self._cached_held_eval(config, principal)) is not None:
            return held
        sig = file_signature(EXPERIMENT_EVAL_CACHE_FILE.path)
        if sig != self._eval_file_sig:
            self._eval_file_sig = sig
            self._eval_file_entries = (
                {} if sig is None else load_all_cached_eval_records()
            )
        record = self._eval_file_entries.get(principal)
        if record is None:
            return None
        response, stored_at = record
        if not is_eval_record_fresh(stored_at, now=self._clock()):
            self._eval_file_entries.pop(principal, None)
            return None
        cutoff = self._eval_file_eviction_cutoff_for(principal)
        return None if cutoff is not None and stored_at <= int(cutoff) else response

    async def evaluate(self, key: ExperimentsKey) -> HeldEval:
        """The eval held for *key*, or the first one fetched for it.

        Raises ``ExperimentsEvalFailedError`` when there is none: the fetch
        failed, failed recently, or outlasted its timeout.
        """
        try:
            entry = await self._first(key)
        except RemoteFetchFailedError as exc:
            cause = exc.cause
            if isinstance(cause, ExperimentsEvalFailedError):
                raise cause from None
            raise ExperimentsEvalFailedError(
                str(cause) or type(cause).__name__
            ) from None
        if entry is None:
            raise ExperimentsEvalFailedError("GrowthBook eval timed out")
        return entry.value

    async def confirm_live(
        self, key: ExperimentsKey, *, timeout_s: float = EXPERIMENTS_FETCH_TIMEOUT_S
    ) -> HeldEval | None:
        """Return a live (non-disk-cached) eval for *key*, refreshing once when
        only a disk copy is held so live-only gates like forced OIDC migration
        activate promptly without lagging behind a stale cache.
        """
        deadline = time.monotonic() + timeout_s
        waited = await self._cache.settled(key, timeout_s=timeout_s)
        entry = self._cache.cached(key)
        if entry is not None and not entry.value.from_cache:
            return entry.value
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (waited and self._cache.failure(key) is not None):
            return None
        try:
            refreshed = await asyncio.wait_for(
                self._cache.refresh(key), timeout=remaining
            )
        except (TimeoutError, RemoteFetchFailedError):
            return None
        return refreshed.value if not refreshed.value.from_cache else None

    def persist_cached_eval(
        self,
        config: VibeConfigSchema,
        key: ExperimentsKey,
        response: EvalResponse,
        *,
        credentials: PlatformCredentialFactory | None = None,
    ) -> None:
        if self._cache.cached(key) is None:
            return
        store_cached_eval_response(
            config, response, fetched_for=key.credential, credentials=credentials
        )

    async def _request(self, key: ExperimentsKey) -> HeldEval:
        started_seq = self._invalidation_seq
        manager = ExperimentManager(client=self._client_factory(key.eval_url))
        try:
            _, user_plan = await initialize_experiments(
                config=key.config,
                manager=manager,
                launch_context=key.launch_context,
                harness=ExperimentSurface.UNIFIED,
                resolve_identity=self._identity.resolve,
                resolve_whoami=self._account_reads.resolve_cached,
                experiment_system_prompt_id=key.experiment_system_prompt_id,
                credentials=key.credentials,
                persist_cache=False,
            )
        finally:
            await manager.aclose()
        if self._was_invalidated(key.principal, started_seq):
            raise ExperimentsEvalFailedError("Experiments eval invalidated")
        response = manager.export_state()
        attributes = manager.attributes()
        if response is None or attributes is None or attributes.userId is None:
            # Without the hash attribute the eval assigns nothing: not held,
            # so a later session retries once the backoff lets it.
            raise ExperimentsEvalFailedError(attributes=attributes, user_plan=user_plan)
        if key.is_current():
            try:
                store_cached_eval_response(
                    key.config,
                    response,
                    fetched_for=key.credential,
                    credentials=key.credentials,
                )
            except Exception:
                logger.exception("Failed to cache experiment eval response")
            self._held_refreshed_disk_keys.setdefault(key.principal, set()).add(
                key.disk_key
            )
            self._eval_file_evicted_at.pop(key.principal, None)
            if self._eval_file_evicted_all_at is not None:
                self._eval_file_refreshed_since_all.add(key.principal)
        return HeldEval(response, attributes, user_plan)

    def _parse(self, fetched: HeldEval) -> HeldEval:
        return fetched


def _eviction_cutoff(
    evicted_all_at: float | None, evicted_principal_at: float | None
) -> float | None:
    if evicted_all_at is None:
        return evicted_principal_at
    if evicted_principal_at is None:
        return evicted_all_at
    return max(evicted_all_at, evicted_principal_at)


__all__ = [
    "EXPERIMENTS_POLICY",
    "ExperimentsEvalFailedError",
    "ExperimentsKey",
    "ExperimentsService",
    "HeldEval",
]
