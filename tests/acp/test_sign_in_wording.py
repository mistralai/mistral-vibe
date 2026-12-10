from __future__ import annotations

from pathlib import Path

from acp import PROTOCOL_VERSION
from acp.schema import ClientCapabilities
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.auth import AuthMechanismLoader
from vibe.acp.exceptions import UnauthenticatedError
from vibe.app_server.local import LocalHarnessOptions
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession
from vibe.core.config import ProviderConfig
from vibe.core.config._defaults import (
    DEFAULT_MISTRAL_API_BASE,
    DEFAULT_MISTRAL_API_ENV_KEY,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
)
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth.onboarding_context import OnboardingContext

OIDC = AuthMechanism.OIDC
API_KEY = AuthMechanism.API_KEY


def _mistral_provider(
    *,
    name: str = "mistral",
    api_base: str = DEFAULT_MISTRAL_API_BASE,
    api_key_env_var: str = DEFAULT_MISTRAL_API_ENV_KEY,
    browser_auth_base_url: str | None = DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    credential_command: list[str] | None = None,
) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        api_base=api_base,
        api_key_env_var=api_key_env_var,
        backend=Backend.MISTRAL,
        browser_auth_base_url=browser_auth_base_url,
        credential_command=credential_command or [],
    )


def _custom_provider(name: str = "custom") -> ProviderConfig:
    return ProviderConfig(
        name=name,
        api_base="https://provider.example/v1",
        api_key_env_var="PROVIDER_API_KEY",
        backend=Backend.GENERIC,
    )


def _agent(
    provider: ProviderConfig,
    *,
    mechanism: AuthMechanism | None = None,
    pinned_console_url: str | None = None,
) -> VibeAcpAgent:
    async def context_loader() -> OnboardingContext:
        return OnboardingContext(
            provider=provider, pinned_console_url=pinned_console_url
        )

    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        raise AppServerResponseError(
            ProtocolError(
                code=ProtocolErrorCode.UNAUTHORIZED,
                message="Unauthorized",
                data={"provider": provider.name},
            )
        )

    loader: AuthMechanismLoader | None = (
        (lambda: mechanism) if mechanism is not None else None
    )
    agent = VibeAcpAgent(
        session_starter=start_session,
        onboarding_context_loader=context_loader,
        auth_mechanism_loader=loader,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    return agent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mechanism", "provider", "pinned_console_url", "name", "description"),
    [
        (
            OIDC,
            _mistral_provider(),
            None,
            "Sign in to Mistral",
            "Sign in to Mistral in a terminal",
        ),
        (
            API_KEY,
            _mistral_provider(),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _custom_provider(),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _mistral_provider(
                api_base="https://api.onprem.example/v1",
                browser_auth_base_url="https://console.onprem.example",
            ),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _mistral_provider(),
            "https://console.onprem.example",
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _mistral_provider(credential_command=["print-token"]),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _mistral_provider(name="mistral-eu"),
            None,
            "Sign in to Mistral",
            "Sign in to Mistral in a terminal",
        ),
        (
            OIDC,
            _mistral_provider(
                browser_auth_base_url="https://console.onprem.example:badport"
            ),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _mistral_provider(api_key_env_var="CUSTOM_MISTRAL_API_KEY"),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
        (
            OIDC,
            _mistral_provider(api_base="https://api.eu.mistral.ai/v1"),
            None,
            "Sign in to Mistral",
            "Sign in to Mistral in a terminal",
        ),
        (
            OIDC,
            _mistral_provider(api_base="https://api.us.mistral.ai/v1"),
            None,
            "Sign in to Mistral",
            "Sign in to Mistral in a terminal",
        ),
        (
            OIDC,
            _mistral_provider(api_base="https://api.ap.mistral.ai/v1"),
            None,
            "Register your API Key",
            "Register your API Key inside Mistral Vibe",
        ),
    ],
)
async def test_terminal_auth_method_follows_the_sign_in_method(
    mechanism: AuthMechanism,
    provider: ProviderConfig,
    pinned_console_url: str | None,
    name: str,
    description: str,
) -> None:
    agent = _agent(provider, mechanism=mechanism, pinned_console_url=pinned_console_url)

    response = await agent.initialize(
        protocol_version=PROTOCOL_VERSION,
        client_capabilities=ClientCapabilities(field_meta={"terminal-auth": True}),
    )

    terminal = next(
        method for method in response.auth_methods or [] if method.id == "vibe-setup"
    )
    assert terminal.name == name
    assert terminal.description == description


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mechanism", "provider", "pinned_console_url", "message"),
    [
        (OIDC, _mistral_provider(), None, "Sign in to Mistral to continue."),
        (API_KEY, _mistral_provider(), None, "Missing API key for mistral provider."),
        (OIDC, _custom_provider(), None, "Missing API key for custom provider."),
        (
            OIDC,
            _mistral_provider(
                api_base="https://api.onprem.example/v1",
                browser_auth_base_url="https://console.onprem.example",
            ),
            None,
            "Missing API key for mistral provider.",
        ),
        (
            OIDC,
            _mistral_provider(),
            "https://console.onprem.example",
            "Missing API key for mistral provider.",
        ),
        (
            OIDC,
            _mistral_provider(name="mistral-eu"),
            None,
            "Sign in to Mistral to continue.",
        ),
        (
            OIDC,
            _mistral_provider(api_key_env_var="CUSTOM_MISTRAL_API_KEY"),
            None,
            "Missing API key for mistral provider.",
        ),
        (
            OIDC,
            _mistral_provider(api_base="https://api.eu.mistral.ai/v1"),
            None,
            "Sign in to Mistral to continue.",
        ),
        (
            OIDC,
            _mistral_provider(api_base="https://api.us.mistral.ai/v1"),
            None,
            "Sign in to Mistral to continue.",
        ),
        (
            OIDC,
            _mistral_provider(api_base="https://api.ap.mistral.ai/v1"),
            None,
            "Missing API key for mistral provider.",
        ),
    ],
)
async def test_missing_credential_message_follows_the_sign_in_method(
    mechanism: AuthMechanism,
    provider: ProviderConfig,
    pinned_console_url: str | None,
    message: str,
    tmp_path: Path,
) -> None:
    agent = _agent(provider, mechanism=mechanism, pinned_console_url=pinned_console_url)

    try:
        with pytest.raises(UnauthenticatedError) as exc_info:
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert str(exc_info.value) == message


@pytest.mark.asyncio
async def test_unauthorized_for_provider_other_than_passive_context_uses_api_key_wording(
    tmp_path: Path,
) -> None:
    # Session start reports UNAUTHORIZED for a provider other than the passive
    # host's Mistral OIDC provider: do not assume OIDC for the other provider.
    async def context_loader() -> OnboardingContext:
        return OnboardingContext(provider=_mistral_provider())

    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        raise AppServerResponseError(
            ProtocolError(
                code=ProtocolErrorCode.UNAUTHORIZED,
                message="Unauthorized",
                data={"provider": "other-provider"},
            )
        )

    agent = VibeAcpAgent(
        session_starter=start_session,
        onboarding_context_loader=context_loader,
        auth_mechanism_loader=lambda: OIDC,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)

    try:
        with pytest.raises(UnauthenticatedError) as exc_info:
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert str(exc_info.value) == "Missing API key for other-provider provider."


@pytest.mark.asyncio
async def test_explicit_shell_api_key_override_keeps_api_key_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An explicit editor/shell MISTRAL_API_KEY overrides persisted OIDC
    # (VIBE-6326), so terminal-auth wording follows API-key mode too.
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-api-key")

    agent = _agent(_mistral_provider())
    response = await agent.initialize(
        protocol_version=PROTOCOL_VERSION,
        client_capabilities=ClientCapabilities(field_meta={"terminal-auth": True}),
    )

    terminal = next(
        method for method in response.auth_methods or [] if method.id == "vibe-setup"
    )
    assert terminal.name == "Register your API Key"
    assert terminal.description == "Register your API Key inside Mistral Vibe"
