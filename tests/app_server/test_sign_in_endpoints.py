from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from vibe.app_server._sign_in_endpoints import (
    SignInEndpoints,
    build_session_orchestrator,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config._vibe_base_url import resolve_vibe_base_url
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.platform_auth import (
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialTarget,
)

_AUDIENCE = "https://api.acme.example"


class _SignedIn:
    """A credential whose sign-in names a server, as a Desktop connection's."""

    def __init__(self, audience: str | None) -> None:
        self._endpoints = SignInEndpoints.from_audience(audience)

    def sign_in_endpoints(self) -> SignInEndpoints | None:
        return self._endpoints

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        del target
        return PlatformCredentialRequired(reason="missing")


def _credentials(audience: str | None) -> Any:
    signed_in = _SignedIn(audience)
    return lambda _env_var: signed_in


def _edit_user_config(config_dir: Path, **settings: Any) -> bytes:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return config_file.read_bytes()


def _files() -> HarnessFilesManager:
    return HarnessFilesManager(sources=("user",))


async def _build(audience: str | None) -> ConfigOrchestrator[VibeConfigSchema]:
    return await build_session_orchestrator(
        harness_files=_files(), credentials=_credentials(audience)
    )


_CHAT = "https://chat.acme.example"


@pytest.mark.parametrize(
    ("audience", "expected"),
    [
        (_AUDIENCE, (_AUDIENCE, f"{_AUDIENCE}/v1", _CHAT)),
        # Desktop lends the token for its exact string: the slash stays.
        (f"{_AUDIENCE}/", (f"{_AUDIENCE}/", f"{_AUDIENCE}/v1", _CHAT)),
        # A host with no chat counterpart keeps the chat URL as configured.
        (
            "https://llm.acme.example",
            ("https://llm.acme.example", "https://llm.acme.example/v1", None),
        ),
    ],
)
def test_the_audience_names_the_api_and_its_chat_host(
    audience: str, expected: tuple[str, str, str | None]
) -> None:
    endpoints = SignInEndpoints.from_audience(audience)

    assert endpoints is not None
    assert (endpoints.audience, endpoints.api_base, endpoints.vibe_base_url) == expected


@pytest.mark.parametrize(
    "audience",
    [
        None,
        "http://api.acme.example",
        "https://api.acme.example/v1",
        "https://api.acme.example?x=1",
        "https://user@api.acme.example",
        "api.acme.example",
    ],
)
def test_an_audience_that_is_not_an_https_origin_names_nothing(
    audience: str | None,
) -> None:
    assert SignInEndpoints.from_audience(audience) is None


@pytest.mark.asyncio
async def test_a_session_calls_the_signed_in_server_without_touching_config_toml(
    config_dir: Path,
) -> None:
    before = (config_dir / "config.toml").read_bytes()

    orchestrator = await _build(_AUDIENCE)

    config = orchestrator.config
    provider = config.get_mistral_provider()
    assert provider is not None
    assert provider.api_base == f"{_AUDIENCE}/v1"
    assert resolve_vibe_base_url(config) == "https://chat.acme.example"
    # Readers of the raw field, such as remote plugins, follow too.
    assert config.vibe_base_url == "https://chat.acme.example"
    # The rest of the provider is the user's.
    assert provider.browser_auth_base_url == "https://console.mistral.ai"
    assert (config_dir / "config.toml").read_bytes() == before


@pytest.mark.asyncio
async def test_a_session_without_a_sign_in_server_keeps_the_config() -> None:
    orchestrator = await _build(None)

    provider = orchestrator.config.get_mistral_provider()
    assert provider is not None
    assert provider.api_base == "https://api.mistral.ai/v1"
    assert resolve_vibe_base_url(orchestrator.config) == "https://chat.mistral.ai"


@pytest.mark.asyncio
async def test_a_chat_url_left_on_mistral_follows_the_sign_in(config_dir: Path) -> None:
    before = _edit_user_config(config_dir, vibe_base_url="https://chat.mistral.ai")

    orchestrator = await _build(_AUDIENCE)

    assert orchestrator.config.vibe_base_url == "https://chat.acme.example"
    assert (config_dir / "config.toml").read_bytes() == before


@pytest.mark.asyncio
async def test_endpoints_the_user_chose_stay(config_dir: Path) -> None:
    _edit_user_config(
        config_dir,
        vibe_base_url="https://chat.proxy.example",
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "MISTRAL_API_KEY",
                "backend": "mistral",
                "preserve_api_base": True,
            },
            {
                "name": "gateway",
                "api_base": "https://gateway.acme.example/v1",
                "backend": "mistral",
            },
            {
                "name": "local",
                "api_base": "https://api.mistral.ai/v1",
                "backend": "generic",
            },
        ],
    )

    orchestrator = await _build(_AUDIENCE)

    config = orchestrator.config
    api_bases = {provider.name: provider.api_base for provider in config.providers}
    assert {name: api_bases[name] for name in ("mistral", "gateway", "local")} == {
        "mistral": "https://api.mistral.ai/v1",
        "gateway": "https://gateway.acme.example/v1",
        "local": "https://api.mistral.ai/v1",
    }
    assert config.vibe_base_url == "https://chat.proxy.example"


@pytest.mark.asyncio
async def test_a_sign_in_on_mistral_changes_nothing() -> None:
    orchestrator = await _build("https://api.mistral.ai")

    provider = orchestrator.config.get_mistral_provider()
    assert provider is not None
    assert provider.api_base == "https://api.mistral.ai/v1"
    assert orchestrator.config.origin_of("providers") != "overrides"


@pytest.mark.parametrize(
    ("audience", "url", "expected"),
    [
        (_AUDIENCE, f"{_AUDIENCE}/v1", _AUDIENCE),
        (_AUDIENCE, f"{_CHAT}/api/vibe/x", _AUDIENCE),
        (_AUDIENCE, "https://console.acme.example/x", None),
        # Connected Private Cloud: tenant API & chat map to the tenant
        # audience; console.mistral.ai stays on its registered alias.
        (
            "https://api.te-compute.dc.mistral.ai",
            "https://api.te-compute.dc.mistral.ai/v1/chat/completions",
            "https://api.te-compute.dc.mistral.ai",
        ),
        (
            "https://api.te-compute.dc.mistral.ai",
            "https://chat.te-compute.dc.mistral.ai/api/v1/code/managed-config",
            "https://api.te-compute.dc.mistral.ai",
        ),
        (
            "https://api.te-compute.dc.mistral.ai",
            "https://console.mistral.ai/api/vibe/whoami",
            None,
        ),
        (
            "https://api.te-compute.dc.mistral.ai",
            "https://api.other.dc.mistral.ai/v1",
            None,
        ),
        # Mistral's regional API is a registered alias: its own rule, and its
        # issuer check, apply on every channel, so the sign-in leaves it.
        ("https://api.eu.mistral.ai", "https://api.eu.mistral.ai/v1", None),
    ],
)
def test_the_sign_in_names_the_audience_of_its_own_hosts_only(
    audience: str, url: str, expected: str | None
) -> None:
    endpoints = SignInEndpoints.from_audience(audience)

    assert endpoints is not None
    assert endpoints.audience_for(PlatformCredentialTarget(url)) == expected


@pytest.mark.asyncio
async def test_a_connected_private_cloud_session_routes_to_tenant_endpoints(
    config_dir: Path,
) -> None:
    before = (config_dir / "config.toml").read_bytes()

    orchestrator = await _build("https://api.te-compute.dc.mistral.ai")

    config = orchestrator.config
    provider = config.get_mistral_provider()
    assert provider is not None
    assert provider.api_base == "https://api.te-compute.dc.mistral.ai/v1"
    assert resolve_vibe_base_url(config) == "https://chat.te-compute.dc.mistral.ai"
    assert config.vibe_base_url == "https://chat.te-compute.dc.mistral.ai"
    assert provider.browser_auth_base_url == "https://console.mistral.ai"
    assert (config_dir / "config.toml").read_bytes() == before
