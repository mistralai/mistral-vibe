"""Holding a session's start for a catalog fetch.

With no catalog loaded, a session whose model is unpinned or missing may be
about to get it from the catalog: its readiness and first turn wait for the
fetch the session opened with, for at most ``MODEL_CATALOG_WAIT_CAP_SECONDS``
from when that fetch started. A pick of a model the config does not offer yet
waits for that fetch too, whatever the session's model; ``/reload`` waits for
it or starts one. Each waits until that fetch's cap.

A failed fetch, or one still running at the cap, is handled as described in
``vibe.core.utils.fetch_wait``.
"""

from __future__ import annotations

from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from vibe.core.config.layers.model_catalog import ModelCatalogLayer
from vibe.core.model_catalog._constants import MODEL_CATALOG_WAIT_CAP_SECONDS
from vibe.core.utils.fetch_wait import BackgroundFetch

if TYPE_CHECKING:
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.core.platform_auth import PlatformCredentialFactory


def model_catalog_wait_needed(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    credentials: PlatformCredentialFactory | None = None,
) -> bool:
    """Whether a session opening on *orchestrator* must wait for its catalog
    fetch.

    ``active_model`` is empty both when nothing is pinned and when the pin
    names a model no layer defines (the fallback normalizes it), and both may
    resolve to a catalog model once the fetch lands. Without a Mistral
    credential the fetch is skipped, so there is nothing to wait for.
    """
    if orchestrator.config.active_model:
        return False
    return model_catalog_pending(orchestrator, credentials)


def model_catalog_pending(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    credentials: PlatformCredentialFactory | None = None,
) -> bool:
    """Whether a catalog fetch may still bring models to *orchestrator*: the
    catalog is on, none is loaded, and a fetch can run.
    """
    config = orchestrator.config
    if not config.enable_model_catalog:
        return False
    # Imported here, as in the fetch: it keeps the HTTP stack off this
    # module's import path.
    from vibe.core.platform_auth._mistral import mistral_credentials

    if mistral_credentials(config, credentials) is None:
        return False
    try:
        layer = orchestrator.get_layer(ModelCatalogLayer.NAME)
    except KeyError:
        # A config stack without the catalog layer (test doubles) can never
        # receive a catalog.
        return False
    return isinstance(layer, ModelCatalogLayer) and layer.catalog is None


def model_catalog_fetch(
    fetch: Coroutine[Any, Any, None],
    *,
    holds_start: bool,
    cap_seconds: float | None = None,
) -> BackgroundFetch:
    return BackgroundFetch(
        fetch,
        name="Model catalog",
        # Read at call time, so a test that patches the cap patches every fetch.
        cap_seconds=(
            MODEL_CATALOG_WAIT_CAP_SECONDS if cap_seconds is None else cap_seconds
        ),
        holds_start=holds_start,
    )
