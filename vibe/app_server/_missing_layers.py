"""Fetching the remote config the new-session picker finds no cache for.

A session start fetches the org config, the GrowthBook eval and the model
catalog itself. The picker reads models and modes outside a session
(``config/read``, ``agents/list``), which only apply what earlier fetches
cached, so with nothing cached for the current API key -- first launch, a key
change, an expired entry -- it would answer from local config alone. These
reads fetch what is missing, wait for it within each fetch's limit, and answer
from the caches the fetches wrote. They also refresh, in the background, an org
config held longer than ``ORG_CONFIG_OPEN_REFRESH_AFTER_S``, as a session
opening does.

The org config, the GrowthBook eval and the model catalog are the process's
``OrgConfigService``, ``ExperimentsService`` and ``ModelCatalogService``,
shared with every session. After a failure, a read within the retry delay
answers at once from the cache; a later read waits for the retry, within the
fetch's limit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from vibe.app_server._cached_layers import apply_cached_layers
from vibe.app_server._experiments_service import (
    ExperimentsEvalFailedError,
    ExperimentsKey,
)
from vibe.app_server._launch_context import client_launch_context
from vibe.app_server._model_catalog_service import ModelCatalogKey
from vibe.app_server._session_config_cache import (
    BuiltSessionConfig,
    SessionConfigCache,
    SessionConfigKey,
)
from vibe.app_server._sign_in_endpoints import build_session_orchestrator
from vibe.core.experiments import wait as experiments_wait
from vibe.core.experiments.wait import experiments_eval_runs
from vibe.core.model_catalog import wait as model_catalog_wait
from vibe.core.telemetry.send import credential_cache_key_is_current
from vibe.observability.logging import logger
from vibe.utils.session_environment import fallback_cwd

if TYPE_CHECKING:
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._experiments_service import ExperimentsService
    from vibe.app_server._model_catalog_service import ModelCatalogService
    from vibe.app_server._org_config_service import OrgConfigKey, OrgConfigService
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.harness_files import HarnessFilesManager
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.core.platform_auth import PlatformCredentialFactory


class MissingLayerFetches:
    """The picker's config reads, and the fetches they share."""

    def __init__(
        self,
        org_config: OrgConfigService,
        experiments: ExperimentsService,
        model_catalog: ModelCatalogService,
        credentials: PlatformCredentialFactory | None = None,
        *,
        session_configs: SessionConfigCache,
    ) -> None:
        self._org_config = org_config
        self._experiments = experiments
        self._model_catalog = model_catalog
        self._credentials = credentials
        self._session_configs = session_configs
        # Holds each task so it is not collected mid-flight, and lets a
        # concurrent read for the same credential wait on it, not refetch.
        self._tasks: dict[tuple[str, str], asyncio.Task[Any]] = {}

    async def _load_built(
        self, harness_files: HarnessFilesManager
    ) -> BuiltSessionConfig:
        async def build() -> BuiltSessionConfig:
            orchestrator = await build_session_orchestrator(
                harness_files=harness_files, credentials=self._credentials
            )
            pre_org_config = orchestrator.config
            org_key, tried, failure = await apply_cached_layers(
                orchestrator,
                self._org_config,
                self._credentials,
                model_catalog=self._model_catalog,
                experiments=self._experiments,
            )
            return BuiltSessionConfig(
                orchestrator,
                pre_org_config=pre_org_config,
                org_config_key=org_key,
                org_config_tried=tried,
                org_config_failure=failure,
            )

        cwd = (harness_files.cwd or fallback_cwd()).expanduser().resolve()
        return await self._session_configs.get(
            SessionConfigKey.of(
                cwd,
                {},
                org_config=True,
                harness_files=harness_files,
                credentials=self._credentials,
            ),
            harness_files,
            self._org_config,
            build,
            self._credentials,
            experiments=self._experiments,
            model_catalog=self._model_catalog,
        )

    async def load(
        self, harness_files: HarnessFilesManager, client_info: ClientInfo
    ) -> ConfigOrchestrator[VibeConfigSchema]:
        """The config a session started now would be built from, fetching
        what nothing is cached for.
        """
        built = await self._load_built(harness_files)
        fetched = await self._fetch_missing(
            built.config_orchestrator.config,
            built.org_config_key,
            harness_files,
            client_info,
        )
        # No session refreshes the org config for the new-session picker, so
        # this read does. When the refresh lands, `config/changed` makes the
        # client read again.
        await self._org_config.check_on_open(built.org_config_key)
        if not fetched:
            return built.config_orchestrator
        # Rebuilt rather than re-applied: the org config's cache key is read
        # from the config before the org config applies.
        return (await self._load_built(harness_files)).config_orchestrator

    async def _fetch_missing(
        self,
        config: VibeConfigSchema,
        org_key: OrgConfigKey | None,
        harness_files: HarnessFilesManager,
        client_info: ClientInfo,
    ) -> bool:
        """Fetch what *config* has no cache for, and wait for it. Returns
        whether anything was fetched.
        """
        if org_key is None:
            # No Mistral credential: none of the three can be fetched.
            return False
        cache_key = org_key.cache_key
        org = None
        if (
            not self._org_config.failed_recently(org_key)
            and await self._org_config.load(org_key) is None
        ):
            org = self._task(
                "org_config",
                cache_key,
                lambda: _fetch_org_config(
                    harness_files,
                    self._org_config,
                    self._experiments,
                    self._credentials,
                ),
            )

        async def with_org_config() -> VibeConfigSchema:
            # Like a session start: GrowthBook and the catalog run on the org
            # config, which can turn telemetry or the experiments off. Shielded:
            # the org task is shared, and is not this caller's to cancel.
            return config if org is None else await asyncio.shield(org)

        launch_context = client_launch_context(client_info)

        credentials = self._credentials

        async def fetch_experiments() -> None:
            fetch_config = await with_org_config()
            # The org config applied was the fetching account's: a sign-in
            # since then makes it another account's, so skip this read.
            if not credential_cache_key_is_current(
                cache_key, fetch_config, credentials
            ):
                return
            if not self._experiments_missing(fetch_config):
                return
            key = await ExperimentsKey.of(
                fetch_config, launch_context, credentials=credentials
            )
            if key is None:
                return
            try:
                held = await self._experiments.evaluate(key)
            except ExperimentsEvalFailedError:
                return
            if not credential_cache_key_is_current(
                cache_key, fetch_config, credentials
            ):
                return
            # The read answers from the disk cache; an eval held from before
            # the cache was cleared is not written there by a fetch.
            self._experiments.persist_cached_eval(
                fetch_config, key, held.response, credentials=credentials
            )

        async def fetch_model_catalog() -> None:
            fetch_config = await with_org_config()
            # The org config applied was the fetching account's: a sign-in
            # since then makes it another account's, so skip this read.
            if not credential_cache_key_is_current(
                cache_key, fetch_config, credentials
            ):
                return
            if not await self._model_catalog_missing(fetch_config):
                return
            key = await ModelCatalogKey.of(fetch_config, credentials)
            if key is not None:
                await self._model_catalog.ensure(key)

        # Decided on the read's config, then again in the task on the org
        # config, which can turn either source on or off.
        fetches: list[tuple[asyncio.Task[None], float]] = []
        if org is not None or self._experiments_missing(config):
            task = self._task("experiments", cache_key, fetch_experiments)
            fetches.append((task, experiments_wait.EVAL_WAIT_CAP_SECONDS))
        if org is not None or await self._model_catalog_missing(config):
            task = self._task("model_catalog", cache_key, fetch_model_catalog)
            fetches.append((task, model_catalog_wait.MODEL_CATALOG_WAIT_CAP_SECONDS))
        if not fetches:
            return False
        # The read stops waiting at each source's limit counted from its own
        # start; the fetch itself goes on in the background.
        await asyncio.gather(
            *(asyncio.wait({task}, timeout=limit) for task, limit in fetches)
        )
        return True

    def _experiments_missing(self, config: VibeConfigSchema) -> bool:
        return (
            experiments_eval_runs(config, self._credentials)
            and self._experiments.cached_eval_response(config, self._credentials)
            is None
        )

    async def _model_catalog_missing(self, config: VibeConfigSchema) -> bool:
        key = ModelCatalogKey.current(config, self._credentials)
        return key is not None and await self._model_catalog.load(key) is None

    def _task[T](
        self, source: str, cache_key: str, start: Callable[[], Coroutine[Any, Any, T]]
    ) -> asyncio.Task[T]:
        key = (source, cache_key)
        if (task := self._tasks.get(key)) is not None and not task.done():
            return task
        task = asyncio.create_task(start(), name=f"vibe-host-{source}-fetch")
        self._tasks[key] = task
        task.add_done_callback(lambda done: self._forget(key, done))
        return task

    def _forget(self, key: tuple[str, str], task: asyncio.Task[Any]) -> None:
        if self._tasks.get(key) is task:
            del self._tasks[key]


async def _fetch_org_config(
    harness_files: HarnessFilesManager,
    org_config: OrgConfigService,
    experiments: ExperimentsService,
    credentials: PlatformCredentialFactory | None,
) -> VibeConfigSchema:
    """Fill the process's org config; returns the config it applies to."""
    orchestrator = await build_session_orchestrator(
        harness_files=harness_files, credentials=credentials
    )
    org_key, _, _ = await apply_cached_layers(
        orchestrator, None, credentials, model_catalog=None, experiments=experiments
    )
    failure = await org_config.ensure(org_key)
    if failure is not None:
        logger.info(
            "Org config not fetched for a read outside a session outcome=%s",
            failure.outcome.value,
        )
        return orchestrator.config
    await apply_cached_layers(
        orchestrator,
        org_config,
        credentials,
        model_catalog=None,
        experiments=experiments,
    )
    return orchestrator.config


__all__ = ["MissingLayerFetches"]
