"""The auth OnboardingContext served from the config this process holds.

ACP auth surfaces must resolve the active provider the way the sessions in
the same process do — over the held org config, the cached growthbook and
model-catalog layers (``apply_cached_layers``) and the process's credential
selection, which the org config and caches are keyed by — or a status read
can report a provider the running sessions do not use.
``SessionConfigCache`` rebuilds only when the files it reads change, so
status polls do not run config migrations or TLS reconfiguration per call.
"""

from __future__ import annotations

from dataclasses import replace

from vibe.app_server._cached_layers import apply_cached_layers
from vibe.app_server._experiments_service import ExperimentsService
from vibe.app_server._model_catalog_service import ModelCatalogService
from vibe.app_server._org_config_service import OrgConfigService
from vibe.app_server._session_config_cache import (
    BuiltSessionConfig,
    SessionConfigCache,
    SessionConfigKey,
)
from vibe.app_server._sign_in_endpoints import build_session_orchestrator
from vibe.core.config import VibeConfigSchema
from vibe.core.config.harness_files import (
    HarnessFilesManager,
    get_harness_files_manager,
)
from vibe.core.platform_auth import PlatformCredentialFactory
from vibe.core.platform_auth._mistral import default_platform_credentials
from vibe.observability.logging import logger
from vibe.setup.auth.onboarding_context import (
    CONFIG_ERROR_MODEL_INVALID,
    OnboardingContext,
)
from vibe.utils.session_environment import fallback_cwd


class OnboardingContextReader:
    """Loads the ACP auth context from a config built like a session's."""

    def __init__(
        self,
        *,
        org_config: OrgConfigService | None,
        session_configs: SessionConfigCache,
        model_catalog: ModelCatalogService | None = None,
        experiments: ExperimentsService | None = None,
        harness_files: HarnessFilesManager | None = None,
        credentials: PlatformCredentialFactory | None = None,
    ) -> None:
        self._org_config = org_config
        self._model_catalog = model_catalog
        self._experiments = experiments
        self._harness_files = harness_files or get_harness_files_manager()
        self._credentials = credentials or default_platform_credentials
        self._configs = session_configs

    async def load(self) -> OnboardingContext:
        try:
            config = await self._config()
        except Exception:
            # A config that cannot be built must not block ACP auth: status,
            # sign-in and sign-out still answer over the default provider,
            # with a reason protocol surfaces report.
            logger.warning(
                "Auth config could not be read; using the default config.",
                exc_info=True,
            )
            return replace(
                OnboardingContext.from_config(VibeConfigSchema.model_construct()),
                config_error=CONFIG_ERROR_MODEL_INVALID,
            )
        return OnboardingContext.from_config(config)

    async def _config(self) -> VibeConfigSchema:
        # Read at each load: on a shared server, the folder of the client that
        # asks, which it sends at initialize, after this reader is made. The
        # process folder may be gone (FileNotFoundError): load answers with
        # the default config. The folder is expanded and resolved like the
        # session folders in _host and _missing_layers.
        cwd = (self._harness_files.cwd or fallback_cwd()).expanduser().resolve()
        files = self._harness_files.for_session(cwd)
        key = SessionConfigKey.of(
            cwd,
            {},
            org_config=self._org_config is not None,
            harness_files=files,
            credentials=self._credentials,
        )

        async def build() -> BuiltSessionConfig:
            orchestrator = await build_session_orchestrator(
                harness_files=files, credentials=self._credentials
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

        return await self._configs.config(
            key,
            files,
            self._org_config,
            build,
            self._credentials,
            experiments=self._experiments,
            model_catalog=self._model_catalog,
        )


__all__ = ["OnboardingContextReader"]
