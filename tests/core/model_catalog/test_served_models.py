from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from vibe.core.config import build_default_orchestrator
from vibe.core.config.layers.model_catalog import apply_model_catalog
from vibe.core.config.vibe_schema import DEFAULT_ACTIVE_MODEL_CONFIG
from vibe.core.model_catalog.served_default import with_served_default
from vibe.core.model_catalog.served_models import (
    build_served_models_url,
    catalog_from_served_models,
)
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

_SMALL = "ministral-3b-instruct-2512"
_LARGE = "mistral-medium-3-5-0"


def _model(model_id: str, *, context: int | None = 32768, **fields: Any) -> dict:
    capabilities = {"completion_chat": True, "function_calling": True}
    capabilities.update(fields.pop("capabilities", {}))
    return {
        "id": model_id,
        "object": "model",
        "name": model_id,
        "max_context_length": context,
        "capabilities": capabilities,
        **fields,
    }


def _payload(*models: object) -> dict:
    return {"object": "list", "data": list(models)}


def test_the_url_is_the_providers_models_endpoint() -> None:
    assert (
        build_served_models_url("https://api.example.com/v1/")
        == "https://api.example.com/v1/models"
    )
    assert build_served_models_url("  ") is None


@pytest.mark.parametrize("data", [None, [], {"models": []}, {"data": "x"}])
def test_a_payload_that_is_no_model_list_is_a_failure(data: Any) -> None:
    assert catalog_from_served_models(data) is None


def test_chat_models_are_listed_in_the_servers_order() -> None:
    catalog = catalog_from_served_models(
        _payload(
            _model(
                _SMALL, default_model_temperature=0.3, capabilities={"vision": True}
            ),
            _model("mistral-embed", capabilities={"completion_chat": False}),
            {"id": "moderation", "name": "moderation", "capabilities": {}},
            {"id": "", "capabilities": {"completion_chat": True}},
            "not a model",
            _model(_LARGE, context=None),
        )
    )

    assert catalog is not None
    assert [entry.id for entry in catalog.models] == [_SMALL, _LARGE]
    assert not any(entry.recommended for entry in catalog.models)
    small = catalog.models[0]
    assert small.label == _SMALL
    assert small.max_context_length == 32768
    assert small.parameters.temperature == 0.3
    assert small.capabilities.vision is True
    assert catalog.models[1].max_context_length is None


def test_an_alias_entry_and_a_repeated_id_are_listed_once() -> None:
    catalog = catalog_from_served_models(
        _payload(
            _model(_LARGE, aliases=["medium-old", _SMALL]),
            _model("mistral-medium-latest", name=_LARGE),
            _model(_LARGE, context=1),
            _model(_SMALL),
        )
    )

    assert catalog is not None
    assert [entry.id for entry in catalog.models] == [_LARGE, _SMALL]
    large = catalog.models[0]
    assert large.max_context_length == 32768
    # A listed model's id is never an alias of another.
    assert large.aliases == ["medium-old", "mistral-medium-latest"]


def test_an_alias_of_a_left_out_model_is_listed_on_its_own() -> None:
    catalog = catalog_from_served_models(
        _payload(
            _model(_LARGE, archived=True), _model("mistral-medium-latest", name=_LARGE)
        )
    )

    assert catalog is not None
    assert [entry.id for entry in catalog.models] == ["mistral-medium-latest"]


def _write_user_config(config_dir: Path, **fields: Any) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(fields)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
async def test_the_served_models_replace_the_built_in_ones(config_dir: Path) -> None:
    _write_user_config(config_dir, active_model="", models=[])
    listed = catalog_from_served_models(
        _payload(_model(_SMALL, context=32768), _model(_LARGE, context=262144))
    )
    assert listed is not None
    # No probe verdict (see conftest): the largest context is the default.
    catalog = await with_served_default(
        listed,
        api_base="https://api.example.com/v1",
        credentials=ApiKeyPlatformCredentialProvider.from_api_key("test-key"),
    )
    orchestrator = await build_default_orchestrator()

    await apply_model_catalog(orchestrator, catalog)

    config = orchestrator.config
    assert set(config.models) == {_SMALL, _LARGE}
    assert DEFAULT_ACTIVE_MODEL_CONFIG.alias not in config.models
    assert config.get_active_model().name == _LARGE

    # A model the user pinned still wins over the recommendation.
    _write_user_config(config_dir, active_model=_SMALL)
    await orchestrator.reload()

    assert orchestrator.config.get_active_model().name == _SMALL


def test_archived_and_past_deprecated_models_are_left_out() -> None:
    catalog = catalog_from_served_models(
        _payload(
            _model("ft:archived", context=1_000_000, archived=True),
            _model("retired", context=1_000_000, deprecation="2020-01-01T00:00:00Z"),
            _model("retiring", deprecation="2999-01-01T00:00:00Z"),
            _model("odd-date", deprecation="soon"),
            _model(_SMALL, archived=False, deprecation=None),
        )
    )

    assert catalog is not None
    assert [entry.id for entry in catalog.models] == ["retiring", "odd-date", _SMALL]
