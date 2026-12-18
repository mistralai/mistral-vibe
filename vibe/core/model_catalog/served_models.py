"""A model catalog built from the models a server lists (``/v1/models``).

A self-hosted server older than the ``/model-catalog`` endpoint answers it
404, which would leave the built-in models: SaaS models such a server
refuses. Its ``/v1/models`` lists the models it offers, so the catalog is
built from that list instead. ``served_default`` picks its recommended model.

Parsed tolerantly like the catalog (ADR 0014): a malformed entry is skipped,
and only a payload that is not a model list at all is a failure.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

from vibe.core.model_catalog.models import (
    ModelCatalogCapabilities,
    ModelCatalogEntry,
    ModelCatalogParameters,
    ModelCatalogResponse,
)

SERVED_MODELS_PATH: Final = "/models"


def build_served_models_url(api_base: str) -> str | None:
    """The model list URL of a Mistral provider's ``api_base``; None when it
    is empty, as for the catalog URL.
    """
    api_base = api_base.strip().rstrip("/")
    if not api_base:
        return None
    return f"{api_base}{SERVED_MODELS_PATH}"


def catalog_from_served_models(data: Any) -> ModelCatalogResponse | None:
    """The catalog a ``/v1/models`` payload gives: its chat models, in the
    server's order, none recommended yet. None when *data* is not a model
    list.

    An entry that repeats a listed model under an alias (its ``name`` is
    that model's ``id``) becomes an alias of it, as do the card's own
    ``aliases``. A repeated id, an archived model and one past its
    deprecation date are left out.
    """
    if not isinstance(data, dict) or not isinstance(
        raw_models := data.get("data"), list
    ):
        return None
    now = datetime.now(UTC)
    entries: dict[str, ModelCatalogEntry] = {}
    alias_rows: dict[str, str] = {}
    for raw in raw_models:
        if not isinstance(raw, dict) or (model_id := _text(raw.get("id"))) is None:
            continue
        if model_id in entries or not _usable(raw, now):
            continue
        capabilities = raw["capabilities"]
        name = _text(raw.get("name"))
        if name is not None and name != model_id:
            alias_rows[model_id] = name
        entries[model_id] = ModelCatalogEntry(
            id=model_id,
            label=model_id,
            aliases=[
                alias
                for alias in raw.get("aliases") or []
                if _text(alias) is not None and alias != model_id
            ]
            if isinstance(raw.get("aliases"), list)
            else [],
            max_context_length=_positive_int(raw.get("max_context_length")),
            parameters=ModelCatalogParameters(
                temperature=_temperature(raw.get("default_model_temperature"))
            ),
            capabilities=ModelCatalogCapabilities(
                completion_chat=True,
                function_calling=capabilities.get("function_calling") is True,
                vision=capabilities.get("vision") is True,
            ),
        )
    # A row that repeats a kept model under an alias becomes that alias, once
    # its target survived the filters.
    for alias, target in alias_rows.items():
        if target not in entries or alias_rows.get(target) is not None:
            continue
        entries.pop(alias)
        model = entries[target]
        if alias not in model.aliases:
            entries[target] = model.model_copy(
                update={"aliases": [*model.aliases, alias]}
            )
    # An alias naming a listed model would capture it.
    return ModelCatalogResponse(
        models=[
            entry.model_copy(
                update={
                    "aliases": [
                        alias for alias in entry.aliases if alias not in entries
                    ]
                }
            )
            for entry in entries.values()
        ]
    )


def _usable(raw: dict[str, Any], now: datetime) -> bool:
    """A chat model that is neither archived nor past its deprecation date."""
    capabilities = raw.get("capabilities")
    return (
        isinstance(capabilities, dict)
        and capabilities.get("completion_chat") is True
        and raw.get("archived") is not True
        and not _deprecated(raw.get("deprecation"), now)
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _temperature(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if value >= 0 else None


def _deprecated(value: Any, now: datetime) -> bool:
    """Whether a ``deprecation`` date has passed; an unreadable one has not."""
    if not isinstance(value, str):
        return False
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when <= now
