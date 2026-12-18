from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
import pytest
import respx

from vibe.core.config import ModelConfig
from vibe.core.llm.model_probe import ModelAvailabilityCache
from vibe.core.model_catalog._constants import build_model_catalog_url
from vibe.core.model_catalog.client import ModelCatalogClient, fetch_model_catalog
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

_TEST_API_BASE = "https://api.mistral.ai/v1"
_TEST_URL = build_model_catalog_url(_TEST_API_BASE)
assert _TEST_URL is not None


def _key() -> ApiKeyPlatformCredentialProvider:
    # Fresh per call: a provider remembers the credential a 401 rejected.
    return ApiKeyPlatformCredentialProvider.from_api_key("test-key")


_CATALOG_PAYLOAD = {
    "models": [
        {
            "id": "mistral-medium-3.5",
            "label": "Mistral Medium 3.5",
            "aliases": ["mistral-medium-2505"],
            "recommended": True,
            "max_context_length": 262144,
            "parameters": {"temperature": 0.3, "reasoning": ["off", "high"]},
            "capabilities": {
                "completion_chat": True,
                "function_calling": True,
                "vision": True,
            },
        }
    ]
}


def _make_client() -> ModelCatalogClient:
    return ModelCatalogClient(url=_TEST_URL)


@pytest.mark.asyncio
@respx.mock
async def test_fetch_happy_path_sends_bearer_token() -> None:
    route = respx.get(_TEST_URL).mock(
        return_value=httpx.Response(200, json=_CATALOG_PAYLOAD)
    )
    client = _make_client()
    response = await client.fetch(_key())
    await client.aclose()

    assert route.called
    assert route.calls.last.request.headers["Authorization"] == "Bearer test-key"
    assert response is not None
    assert response.models[0].id == "mistral-medium-3.5"


@pytest.mark.asyncio
@respx.mock
async def test_fetch_empty_catalog_is_a_success() -> None:
    respx.get(_TEST_URL).mock(return_value=httpx.Response(200, json={"models": []}))
    client = _make_client()
    response = await client.fetch(_key())
    await client.aclose()

    assert response is not None
    assert response.models == []


@pytest.mark.asyncio
@respx.mock
async def test_fetch_http_error_returns_none() -> None:
    respx.get(_TEST_URL).mock(return_value=httpx.Response(503, text="unavailable"))
    client = _make_client()
    response = await client.fetch(_key())
    await client.aclose()

    assert response is None


@pytest.mark.asyncio
@respx.mock
async def test_fetch_network_error_returns_none() -> None:
    respx.get(_TEST_URL).mock(side_effect=httpx.ConnectError("offline"))
    client = _make_client()
    response = await client.fetch(_key())
    await client.aclose()

    assert response is None


@pytest.mark.asyncio
@respx.mock
async def test_fetch_non_json_body_returns_none() -> None:
    respx.get(_TEST_URL).mock(return_value=httpx.Response(200, text="<html>"))
    client = _make_client()
    response = await client.fetch(_key())
    await client.aclose()

    assert response is None


@pytest.mark.asyncio
@respx.mock
async def test_fetch_non_catalog_payload_returns_none() -> None:
    respx.get(_TEST_URL).mock(return_value=httpx.Response(200, json={"error": True}))
    client = _make_client()
    response = await client.fetch(_key())
    await client.aclose()

    assert response is None


@pytest.mark.asyncio
async def test_fetch_without_url_makes_no_request() -> None:
    client = ModelCatalogClient(url=build_model_catalog_url(""))

    assert client._url is None
    response = await client.fetch(_key())
    await client.aclose()

    assert response is None


class _Served:
    """A server serving *served* among the models it lists."""

    def __init__(self, served: set[str]) -> None:
        self.served = served

    async def check(self, *, models: Sequence[ModelConfig], **_: Any) -> dict:
        return {model.name: model.name in self.served for model in models}


_SELF_HOSTED_API_BASE = "https://api.example.com/v1"
_SELF_HOSTED_CATALOG_URL = build_model_catalog_url(_SELF_HOSTED_API_BASE)
assert _SELF_HOSTED_CATALOG_URL is not None
_SERVED_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "ministral-3b-instruct-2512",
            "max_context_length": 32768,
            "capabilities": {"completion_chat": True, "function_calling": True},
        },
        {
            "id": "mistral-medium-3-5-0",
            "max_context_length": 262144,
            "capabilities": {"completion_chat": True, "function_calling": True},
        },
    ],
}


@pytest.mark.asyncio
@respx.mock
async def test_a_self_hosted_server_without_a_catalog_lists_its_served_models() -> None:
    respx.get(_SELF_HOSTED_CATALOG_URL).mock(
        return_value=httpx.Response(404, text="404 page not found")
    )
    models = respx.get("https://api.example.com/v1/models").mock(
        return_value=httpx.Response(200, json=_SERVED_MODELS)
    )

    catalog = await fetch_model_catalog(
        _SELF_HOSTED_API_BASE,
        _key(),
        availability=ModelAvailabilityCache(_Served({"ministral-3b-instruct-2512"})),
    )

    assert models.calls.last.request.headers["Authorization"] == "Bearer test-key"
    assert catalog is not None
    # The larger model is listed but not served: the default is the one served.
    assert [(entry.id, entry.recommended) for entry in catalog.models] == [
        ("ministral-3b-instruct-2512", True),
        ("mistral-medium-3-5-0", False),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_a_self_hosted_server_with_a_catalog_keeps_it() -> None:
    respx.get(_SELF_HOSTED_CATALOG_URL).mock(
        return_value=httpx.Response(200, json=_CATALOG_PAYLOAD)
    )
    models = respx.get("https://api.example.com/v1/models")

    catalog = await fetch_model_catalog(_SELF_HOSTED_API_BASE, _key())

    assert not models.called
    assert catalog is not None
    assert [entry.id for entry in catalog.models] == ["mistral-medium-3.5"]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("status", [401, 500, 503])
async def test_a_self_hosted_catalog_that_fails_otherwise_is_a_failure(
    status: int,
) -> None:
    respx.get(_SELF_HOSTED_CATALOG_URL).mock(return_value=httpx.Response(status))
    models = respx.get("https://api.example.com/v1/models")

    assert await fetch_model_catalog(_SELF_HOSTED_API_BASE, _key()) is None
    assert not models.called


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "api_base",
    [_TEST_API_BASE, "https://api.eu.mistral.ai/v1", "https://api.us.mistral.ai/v1"],
)
async def test_mistrals_public_api_never_falls_back_to_its_model_list(
    api_base: str,
) -> None:
    catalog_url = build_model_catalog_url(api_base)
    assert catalog_url is not None
    respx.get(catalog_url).mock(return_value=httpx.Response(404))
    models = respx.get(f"{api_base}/models")

    assert await fetch_model_catalog(api_base, _key()) is None
    assert not models.called


@pytest.mark.asyncio
@respx.mock
async def test_a_failed_model_list_is_a_failure() -> None:
    respx.get(_SELF_HOSTED_CATALOG_URL).mock(return_value=httpx.Response(404))
    respx.get("https://api.example.com/v1/models").mock(
        return_value=httpx.Response(200, json={"error": "nope"})
    )

    assert await fetch_model_catalog(_SELF_HOSTED_API_BASE, _key()) is None
