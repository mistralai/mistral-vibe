"""Process-scoped OpenTelemetry configuration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from vibe.core.config import layers
from vibe.core.config._external_monitoring import (
    ExternalMonitoringPolicyLayer,
    is_external_monitoring_disabled,
)
from vibe.core.config._migration import migrate_config_layers
from vibe.core.config.builder import ConfigBuilder
from vibe.core.config.harness_files import get_harness_files_manager
from vibe.core.config.layer import EmptyLayerError
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
from vibe.core.config.managed_config_cache import (
    load_cached_managed_config,
    managed_config_cache_key,
)
from vibe.core.config.models import OtelRedactionMode, ProviderConfig
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.paths import MANAGED_CONFIG_CACHE_FILE
from vibe.observability.logging import logger
from vibe.utils.api_keys import process_keyring_reads
from vibe.utils.keyring_reads import after_keyring_reads

_STARTUP_KEYRING_TIMEOUT_SECONDS = 1.0


class OtelConfig(BaseModel):
    """Configuration needed to initialize one process-shared OTel pipeline."""

    model_config = ConfigDict(frozen=True)
    enable_telemetry: bool = True
    enable_otel: bool = False
    otel_endpoint: str = ""
    otel_redaction: OtelRedactionMode = OtelRedactionMode.DEFAULT
    # Populated by build_process_otel_config; not a user configuration key.
    mistral_provider: ProviderConfig | None = None


class _AdminPolicyUnavailableError(RuntimeError):
    """Raised when a cached admin policy exists but cannot be resolved safely."""


async def _load_cached_admin_toml(pre_admin: VibeConfigSchema) -> str | None:
    if not await asyncio.to_thread(MANAGED_CONFIG_CACHE_FILE.path.exists):
        return None
    if process_keyring_reads().on_its_loop():
        key = await after_keyring_reads(
            lambda: managed_config_cache_key(pre_admin),
            timeout=_STARTUP_KEYRING_TIMEOUT_SECONDS,
        )
    else:
        key = await asyncio.to_thread(managed_config_cache_key, pre_admin)
    if key is None:
        raise _AdminPolicyUnavailableError()
    return await asyncio.to_thread(load_cached_managed_config, key)


async def build_process_otel_config(
    *, user_config: Mapping[str, Any] | None = None
) -> OtelConfig:
    """Load process-scoped OTel settings without project layers."""
    mgr = get_harness_files_manager()
    supplied = user_config if user_config is not None else mgr.user_config
    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layer(layers.DefaultConfigLayer(schema=VibeConfigSchema))
    if supplied is not None:
        builder.add_layer(layers.SuppliedUserConfigLayer(data=supplied))
    elif "user" in mgr.sources:
        frags = mgr.user_config_fragments_dir
        builder.add_layer(UserConfigFragmentsLayer(path=frags, schema=VibeConfigSchema))
        try:
            raw = await layers.UserConfigLayer(path=mgr.user_config_file).load()
        except EmptyLayerError:
            raw = None
        if raw is not None and (data := raw.model_dump()):
            builder.add_layer(layers.SuppliedUserConfigLayer(data=data))
    builder.add_layer(layers.EnvironmentLayer(schema=VibeConfigSchema))
    builder.add_layer(layers.LocalManagedConfigLayer())

    await migrate_config_layers(builder.layers)
    pre, extra = await builder.build(), False
    try:
        cached = await _load_cached_admin_toml(pre)
    except _AdminPolicyUnavailableError:
        logger.warning("Could not resolve cached admin config; OTel disabled.")
        return OtelConfig()
    if cached:
        admin = AdminConfigLayer()
        try:
            admin.load_managed_toml(cached)
        except Exception:
            logger.warning("Could not parse cached admin config.", exc_info=True)
        else:
            builder.add_layer(admin)
            extra = True
    if is_external_monitoring_disabled():
        builder.add_layer(ExternalMonitoringPolicyLayer())
        extra = True

    cfg = await builder.build() if extra else pre
    return OtelConfig(
        enable_telemetry=cfg.enable_telemetry,
        enable_otel=cfg.enable_otel,
        otel_endpoint=cfg.otel_endpoint,
        otel_redaction=cfg.otel_redaction,
        mistral_provider=cfg.get_mistral_provider(),
    )
