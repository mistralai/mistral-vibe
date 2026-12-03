"""Global, cross-session cache of the last successful GrowthBook eval response.

The GrowthBook remote eval (identity ``/users/me`` + eval POST) is on the
startup critical path.
Caching the last successful response per user lets a fresh session apply the
last-known variants *optimistically* from local disk — no network — while the
real eval runs in the background and hot-swaps the config once it resolves.

The cache is keyed by the hashed Mistral API key (GrowthBook's bucketing
attribute), TTL-bounded so very stale variants are never applied, and written
atomically.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vibe.core.config._self_hosted import experiments_allowed
from vibe.core.experiments._constants import EVAL_CACHE_TTL_SECONDS
from vibe.core.experiments.models import EvalResponse
from vibe.core.paths import EXPERIMENT_EVAL_CACHE_FILE, EXPERIMENT_HELD_EVAL_CACHE_FILE
from vibe.core.utils.keyed_json_cache import (
    load_all_keyed_records,
    load_keyed_entry,
    store_keyed_entry,
)
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema
    from vibe.core.platform_auth import PlatformCredentialFactory


def load_cached_eval_response(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> EvalResponse | None:
    key = _cache_key(config, credentials)
    if key is None:
        return None
    return load_keyed_entry(
        EXPERIMENT_EVAL_CACHE_FILE.path,
        key,
        ttl_seconds=EVAL_CACHE_TTL_SECONDS,
        parse=_parse_eval_payload,
    )


def store_cached_eval_response(
    config: VibeConfigSchema,
    response: EvalResponse,
    *,
    fetched_for: str | None = None,
    credentials: PlatformCredentialFactory | None = None,
) -> None:
    """Cache ``response`` for the user it was fetched for (see ``may_cache_under``)."""
    from vibe.core.platform_auth._mistral import may_cache_under

    key = _cache_key(config, credentials)
    if key is None or not may_cache_under(key, fetched_for=fetched_for):
        return
    store_keyed_entry(
        EXPERIMENT_EVAL_CACHE_FILE.path, key, response.model_dump(mode="json")
    )


def load_all_cached_eval_records() -> dict[str, tuple[EvalResponse, int]]:
    return load_all_keyed_records(
        EXPERIMENT_EVAL_CACHE_FILE.path, parse=_parse_eval_payload
    )


def is_eval_record_fresh(stored_at: int, *, now: float) -> bool:
    return stored_at > int(now) - EVAL_CACHE_TTL_SECONDS


def clear_cached_eval_responses() -> None:
    """Drop every eval Vibe keeps on disk: the variants session builds apply,
    and the evals the app server serves sessions from.
    """
    for path in (EXPERIMENT_EVAL_CACHE_FILE.path, EXPERIMENT_HELD_EVAL_CACHE_FILE.path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug(
                "Failed to delete experiment eval cache %s", path, exc_info=True
            )


def _parse_eval_payload(payload: Any) -> EvalResponse | None:
    if not isinstance(payload, dict):
        return None
    try:
        return EvalResponse.model_validate(payload)
    except Exception:
        return None


def _cache_key(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> str | None:
    # The eval cache is telemetry-gated: no telemetry, no bucketing.
    if not experiments_allowed(config):
        return None
    from vibe.core.telemetry.send import mistral_credential_cache_key

    return mistral_credential_cache_key(config, credentials)
