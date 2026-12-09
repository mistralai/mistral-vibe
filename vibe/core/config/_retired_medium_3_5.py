"""The notice for a config that still runs Mistral Medium 3.5.

Mistral's API refuses the model to Vibe keys up to tier t3 (Free and Pro). A
config file that defines the model itself keeps running it, so nothing else
tells its user. Delete this module once the model is retired for every plan.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from vibe.core.config._model_aliases import CATALOG_LAYER
from vibe.core.config._self_hosted import is_mistral_host

if TYPE_CHECKING:
    from vibe.core.config.vibe_schema import VibeConfigSchema

# The names Mistral's API routes to the model: each is refused alike, not only
# the one the former built-in used. `mistral-medium-latest` will later name a newer
# model: delete this module before then.
_NAMES: Final = frozenset({
    "mistral-medium",
    "mistral-medium-3",
    "mistral-medium-3.5",
    "mistral-medium-3-5",
    "mistral-medium-2604",
    "mistral-medium-latest",
    "magistral-medium-latest",
    "mistral-vibe-cli-latest",
    "mistral-vibe-cli-with-tools",
})
# The catalog lists what the user's plan runs, so a catalog without the model
# says the plan lacks it; with the catalog off the plan is unknown.
NOT_ON_YOUR_PLAN: Final = (
    "Mistral Medium 3.5 is not available on your plan."
    " Pick another model to keep working."
)
NOT_ON_FREE_AND_PRO: Final = (
    "Mistral Medium 3.5 is no longer included in Free and Pro plans."
    " If your requests to it fail, pick another model."
)


def medium_3_5_notice(config: VibeConfigSchema) -> str | None:
    """The notice when the active model is Medium 3.5 on Mistral's servers and
    the catalog does not let the user run it; None otherwise.
    """
    try:
        active = config.get_active_model()
        provider = config.get_provider_for_model(active)
    except ValueError:
        return None
    # A self-hosted deployment serves the model on its own terms.
    if active.name not in _NAMES or not is_mistral_host(provider.api_base):
        return None
    defined = config.defined_entries_by_layer("models")
    # The catalog's own entry shows its lock in /model; this notice is for a
    # model a config file defines.
    if not any(
        active.alias in ids for layer, ids in defined.items() if layer != CATALOG_LAYER
    ):
        return None
    catalog_ids = defined.get(CATALOG_LAYER, ())
    if not catalog_ids:
        # With the catalog on, it is still on its way or failed to load: its
        # answer decides, rather than a guess at the plan shown before it.
        return None if config.enable_model_catalog else NOT_ON_FREE_AND_PRO
    runnable = config.runnable_models()
    # The entry's own name only: the catalog also publishes a retired model's
    # names as aliases of the model replacing it.
    if any(
        runnable[model_id].name in _NAMES
        for model_id in catalog_ids
        if model_id in runnable
    ):
        return None
    return NOT_ON_YOUR_PLAN
