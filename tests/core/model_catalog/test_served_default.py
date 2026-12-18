from __future__ import annotations

import asyncio
from collections.abc import Sequence
import logging
from typing import Any

import pytest

from vibe.core.config import ModelConfig
from vibe.core.llm.model_probe import ModelAvailabilityCache
from vibe.core.model_catalog.models import (
    ModelCatalogCapabilities,
    ModelCatalogEntry,
    ModelCatalogResponse,
)
from vibe.core.model_catalog.served_default import (
    _PlatformProviderCredentials,
    with_served_default,
)
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

_API_BASE = "https://api.example.com/v1"


class _ScriptedSource:
    """Answers as a server would: a verdict per model, in the order asked,
    until one is served.
    """

    def __init__(self, verdicts: dict[str, bool]) -> None:
        self.verdicts = verdicts
        self.asked: list[list[str]] = []

    async def check(
        self, *, models: Sequence[ModelConfig], **_: Any
    ) -> dict[str, bool]:
        self.asked.append([model.name for model in models])
        answered: dict[str, bool] = {}
        for model in models:
            if model.name not in self.verdicts:
                continue
            answered[model.name] = self.verdicts[model.name]
            if answered[model.name]:
                break
        return answered


def _entry(
    model_id: str, context: int | None, *, tools: bool = True
) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        id=model_id,
        label=model_id,
        max_context_length=context,
        capabilities=ModelCatalogCapabilities(
            completion_chat=True, function_calling=tools
        ),
    )


# As MAIS lists them: every enabled model, deployed or not.
_LISTED = ModelCatalogResponse(
    models=[
        _entry("ministral-3b-instruct-2512", 131072),
        _entry("mistral-large-4-0-8", 1048576),
        _entry("no-tools", 2_000_000, tools=False),
        _entry("mistral-small-2603", 262144),
        _entry("mistral-medium-3-5-0", 262144),
    ]
)


async def _default(
    source: _ScriptedSource, catalog: ModelCatalogResponse = _LISTED
) -> tuple[str | None, ModelCatalogResponse]:
    availability = ModelAvailabilityCache(source)
    result = await with_served_default(
        catalog,
        api_base=_API_BASE,
        credentials=ApiKeyPlatformCredentialProvider.from_api_key("test-key"),
        availability=availability,
    )
    recommended = [entry.id for entry in result.models if entry.recommended]
    assert len(recommended) <= 1
    return (recommended[0] if recommended else None), result


@pytest.mark.asyncio
async def test_the_default_is_the_first_tool_model_that_answers() -> None:
    source = _ScriptedSource({
        "mistral-large-4-0-8": False,
        "mistral-small-2603": False,
        "mistral-medium-3-5-0": False,
        "ministral-3b-instruct-2512": True,
    })

    default, result = await _default(source)

    assert default == "ministral-3b-instruct-2512"
    # Largest context first, the server's order on a tie, no model without tools.
    assert source.asked == [
        [
            "mistral-large-4-0-8",
            "mistral-small-2603",
            "mistral-medium-3-5-0",
            "ministral-3b-instruct-2512",
        ]
    ]
    # The picker still lists every model.
    assert [entry.id for entry in result.models] == [
        entry.id for entry in _LISTED.models
    ]


@pytest.mark.asyncio
async def test_the_probe_stops_at_the_largest_model_that_answers() -> None:
    source = _ScriptedSource({"mistral-large-4-0-8": True})

    default, _ = await _default(source)

    assert default == "mistral-large-4-0-8"
    assert source.asked == [
        [
            "mistral-large-4-0-8",
            "mistral-small-2603",
            "mistral-medium-3-5-0",
            "ministral-3b-instruct-2512",
        ]
    ]


@pytest.mark.asyncio
async def test_with_no_model_answering_the_largest_context_is_the_default(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = _ScriptedSource({})

    with caplog.at_level(logging.WARNING):
        default, _ = await _default(source)

    assert default == "mistral-large-4-0-8"
    assert "no listed model answered a completion" in caplog.text


@pytest.mark.asyncio
async def test_a_known_verdict_is_not_asked_again() -> None:
    source = _ScriptedSource({"mistral-large-4-0-8": False, "mistral-small-2603": True})
    availability = ModelAvailabilityCache(source)
    credentials = ApiKeyPlatformCredentialProvider.from_api_key("test-key")

    for _ in range(2):
        result = await with_served_default(
            _LISTED,
            api_base=_API_BASE,
            credentials=credentials,
            availability=availability,
        )
        assert [e.id for e in result.models if e.recommended] == ["mistral-small-2603"]

    assert len(source.asked) == 1


@pytest.mark.asyncio
async def test_a_catalog_without_a_tool_model_is_not_probed() -> None:
    source = _ScriptedSource({"no-tools": True})
    catalog = ModelCatalogResponse(models=[_entry("no-tools", 1, tools=False)])

    default, result = await _default(source, catalog)

    assert default is None
    assert result == catalog
    assert source.asked == []


@pytest.mark.asyncio
async def test_the_probe_sends_the_fetches_credential() -> None:
    credentials = _PlatformProviderCredentials(
        ApiKeyPlatformCredentialProvider.from_api_key("test-key"), _API_BASE
    )

    snapshot = await credentials.resolve()

    assert getattr(snapshot, "token", None) == "test-key"
    assert snapshot.headers["Authorization"] == "Bearer test-key"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_refused_model_never_becomes_the_default() -> None:
    # The largest is refused, the others did not answer in time.
    source = _ScriptedSource({"mistral-large-4-0-8": False})

    default, _ = await _default(source)

    assert default == "mistral-small-2603"


@pytest.mark.asyncio
async def test_with_every_model_refused_the_largest_is_the_default() -> None:
    source = _ScriptedSource({
        "mistral-large-4-0-8": False,
        "mistral-small-2603": False,
        "mistral-medium-3-5-0": False,
        "ministral-3b-instruct-2512": False,
    })

    default, _ = await _default(source)

    assert default == "mistral-large-4-0-8"


@pytest.mark.asyncio
async def test_a_probe_that_hangs_costs_the_default_never_the_list() -> None:
    class _Hanging:
        async def check(self, **_: Any) -> dict[str, bool]:
            await asyncio.sleep(60)
            return {}

    result = await with_served_default(
        _LISTED,
        api_base=_API_BASE,
        credentials=ApiKeyPlatformCredentialProvider.from_api_key("test-key"),
        availability=ModelAvailabilityCache(_Hanging()),
        timeout_seconds=0.05,
    )

    assert [entry.id for entry in result.models] == [e.id for e in _LISTED.models]
    assert [e.id for e in result.models if e.recommended] == ["mistral-large-4-0-8"]
