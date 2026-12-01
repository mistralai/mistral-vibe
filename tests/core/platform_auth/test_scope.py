from __future__ import annotations

import pytest

from tests.stubs.fake_platform_credentials import FakePlatformCredentials
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    credential_scope,
)


@pytest.mark.asyncio
async def test_a_scope_keys_on_the_principal_and_pins_its_credential() -> None:
    credentials = FakePlatformCredentials("oidc:v1:a", switch_to="oidc:v1:b")

    scope = await credential_scope(credentials, "https://api.mistral.ai/v1")
    assert scope is not None
    # Account B signs in after the scope was taken.
    sent = await scope.credentials.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert scope.key.cache_key.endswith(":oidc:v1:a")
    assert scope.key.base_url == "https://api.mistral.ai/v1/"
    assert isinstance(sent, PlatformCredentialSnapshot)
    assert sent.headers["Authorization"] == "Bearer fake-id-token:oidc:v1:a"


@pytest.mark.asyncio
async def test_two_spellings_of_one_url_share_a_key() -> None:
    credentials = ApiKeyPlatformCredentialProvider.from_api_key("key")

    first = await credential_scope(credentials, "https://api.mistral.ai/v1")
    second = await credential_scope(credentials, "https://api.mistral.ai/v1/")

    assert first is not None and second is not None
    assert first.key == second.key


@pytest.mark.asyncio
async def test_no_scope_without_a_platform_url_or_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BENCH_MISSING_KEY", raising=False)

    assert await credential_scope(FakePlatformCredentials(), "not a url") is None
    assert (
        await credential_scope(
            ApiKeyPlatformCredentialProvider("BENCH_MISSING_KEY"),
            "https://api.mistral.ai/v1",
        )
        is None
    )


@pytest.mark.parametrize(
    ("target", "lent"),
    [
        (PlatformCredentialTarget("https://api.mistral.ai/v1/skills"), True),
        (PlatformCredentialTarget("https://api.mistral.ai/v1x"), False),
        (PlatformCredentialTarget("https://api.mistral.ai.evil/v1/skills"), False),
        (
            PlatformCredentialTarget("https://api.mistral.ai/v1", audience="other"),
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_pinned_credential_goes_only_under_its_url_and_audience(
    target: PlatformCredentialTarget, lent: bool
) -> None:
    credentials = ApiKeyPlatformCredentialProvider.from_api_key("key")
    scope = await credential_scope(credentials, "https://api.mistral.ai/v1")
    assert scope is not None

    sent = await scope.credentials.resolve(target)

    assert isinstance(sent, PlatformCredentialSnapshot) is lent
