from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from acp.schema import AuthenticateResponse
import httpx
import keyring
import pytest

from vibe.acp.agent import VibeAcpAgent as VibeAcpAgentLoop
from vibe.acp.exceptions import InvalidRequestError
from vibe.core.config import ProviderConfig, VibeConfigSchema
from vibe.core.types import Backend
from vibe.setup.auth import BrowserSignInAttempt, BrowserSignInError
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
)
from vibe.setup.auth.onboarding_context import OnboardingContext


async def _noop_tenant_domain_resolver(
    provider: ProviderConfig,
    console_base_url: str,
    api_key: str,
    current_vibe_base_url: str,
) -> tuple[ProviderConfig, str]:
    """Tests skip tenant-domain discovery by default so ``_persist_credentials``
    doesn't try to reach real hosts.
    """
    return provider, current_vibe_base_url


def build_browser_sign_in_attempt(
    process_id: str = "process-123",
) -> BrowserSignInAttempt:
    return BrowserSignInAttempt(
        process_id=process_id,
        sign_in_url=f"https://console.mistral.ai/vibe/sign-in/{process_id}",
        poll_url=f"https://console.mistral.ai/api/vibe/sign-in/{process_id}",
        expires_at=datetime(2026, 4, 23, 12, 0, tzinfo=UTC),
        code_verifier="secret-code-verifier",
    )


def build_mistral_provider(
    *,
    api_key_env_var: str = "MISTRAL_API_KEY",
    browser_auth_base_url: str = "https://console.mistral.ai",
    browser_auth_api_base_url: str = "https://console.mistral.ai/api",
) -> ProviderConfig:
    return ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var=api_key_env_var,
        browser_auth_base_url=browser_auth_base_url,
        browser_auth_api_base_url=browser_auth_api_base_url,
        backend=Backend.MISTRAL,
    )


def build_unsupported_provider() -> ProviderConfig:
    return ProviderConfig(
        name="llamacpp",
        api_base="http://127.0.0.1:8080/v1",
        api_key_env_var="LLAMACPP_API_KEY",
        backend=Backend.GENERIC,
    )


class MutableOnboardingContextLoader:
    def __init__(
        self, provider: ProviderConfig, pinned_console_url: str | None = None
    ) -> None:
        self.provider = provider
        self.pinned_console_url = pinned_console_url

    async def __call__(self) -> OnboardingContext:
        return OnboardingContext(
            provider=self.provider, pinned_console_url=self.pinned_console_url
        )


class FakeBrowserSignInService:
    def __init__(
        self,
        *,
        attempt: BrowserSignInAttempt | None = None,
        api_key: str = "api-key",
        authenticate_error: BrowserSignInError | None = None,
        start_error: BrowserSignInError | None = None,
        complete_errors: list[BrowserSignInError] | None = None,
        complete_error: BrowserSignInError | None = None,
    ) -> None:
        self.attempt = attempt or build_browser_sign_in_attempt()
        self.api_key = api_key
        self.authenticate_error = authenticate_error
        self.start_error = start_error
        self.complete_errors = list(complete_errors or [])
        if complete_error is not None:
            self.complete_errors.append(complete_error)
        self.close_count = 0

    async def authenticate(self) -> str:
        if self.authenticate_error is not None:
            raise self.authenticate_error
        return self.api_key

    async def start_attempt(self) -> BrowserSignInAttempt:
        if self.start_error is not None:
            raise self.start_error
        return self.attempt

    async def complete_attempt(self, attempt: BrowserSignInAttempt) -> str:
        if self.complete_errors:
            raise self.complete_errors.pop(0)
        if attempt != self.attempt:
            raise AssertionError("Unexpected browser sign-in attempt.")
        return self.api_key

    async def aclose(self) -> None:
        self.close_count += 1


class InMemoryApiKeyPersister:
    def __init__(self, result: str = "completed") -> None:
        self.result = result
        self.saved: list[tuple[ProviderConfig, str]] = []
        self.custom_domain_flags: list[bool] = []

    def persist(
        self, provider: ProviderConfig, api_key: str, *, custom_domain: bool = False
    ) -> str:
        self.saved.append((provider, api_key))
        self.custom_domain_flags.append(custom_domain)
        return self.result


class InMemoryCredentialsPersister:
    def __init__(
        self,
        provider_result: bool = True,
        console_base_url_result: bool = True,
        vibe_base_url_result: bool = True,
    ) -> None:
        self.provider_result = provider_result
        self.console_base_url_result = console_base_url_result
        self.vibe_base_url_result = vibe_base_url_result
        self.saved: list[ProviderCredentialsPersistRequest] = []

    async def persist(
        self, request: ProviderCredentialsPersistRequest
    ) -> ProviderCredentialsPersistResult:
        self.saved.append(request)
        return ProviderCredentialsPersistResult(
            provider=self.provider_result,
            console_base_url=(
                self.console_base_url_result
                if request.console_base_url is not None
                else None
            ),
            vibe_base_url=(
                self.vibe_base_url_result if request.vibe_base_url is not None else None
            ),
        )


def build_acp_agent(
    *,
    provider: ProviderConfig | None = None,
    browser_sign_in: FakeBrowserSignInService | None = None,
    api_key_persister: InMemoryApiKeyPersister | None = None,
    pinned_console_url: str | None = None,
) -> tuple[VibeAcpAgentLoop, MutableOnboardingContextLoader, InMemoryApiKeyPersister]:
    agent, context_loader, key_persister, _ = (
        build_acp_agent_with_credentials_persister(
            provider=provider,
            browser_sign_in=browser_sign_in,
            api_key_persister=api_key_persister,
            pinned_console_url=pinned_console_url,
        )
    )
    return agent, context_loader, key_persister


def build_acp_agent_with_credentials_persister(
    *,
    provider: ProviderConfig | None = None,
    browser_sign_in: FakeBrowserSignInService | None = None,
    api_key_persister: InMemoryApiKeyPersister | None = None,
    credentials_persister: InMemoryCredentialsPersister | None = None,
    pinned_console_url: str | None = None,
) -> tuple[
    VibeAcpAgentLoop,
    MutableOnboardingContextLoader,
    InMemoryApiKeyPersister,
    InMemoryCredentialsPersister,
]:
    provider = provider or build_mistral_provider()
    browser_sign_in = browser_sign_in or FakeBrowserSignInService()
    api_key_persister = api_key_persister or InMemoryApiKeyPersister()
    credentials_persister = credentials_persister or InMemoryCredentialsPersister()
    context_loader = MutableOnboardingContextLoader(provider, pinned_console_url)

    return (
        VibeAcpAgentLoop(
            onboarding_context_loader=context_loader,
            browser_sign_in_service_factory=lambda _provider: browser_sign_in,
            api_key_persister=api_key_persister.persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_noop_tenant_domain_resolver,
        ),
        context_loader,
        api_key_persister,
        credentials_persister,
    )


def require_auth_meta(response: Any, method_id: str) -> dict[str, Any]:
    assert response is not None
    assert response.field_meta is not None
    meta = response.field_meta[method_id]
    assert isinstance(meta, dict)
    return meta


class TestACPAuthenticateCustomDomain:
    @pytest.fixture(autouse=True)
    def _signed_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # browser-auth signs in only when no key is available for the tenant.
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    @pytest.mark.asyncio
    async def test_start_uses_custom_domain_for_browser_auth_urls(self) -> None:
        captured: list[ProviderConfig] = []
        browser_sign_in = FakeBrowserSignInService()

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return browser_sign_in

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider()
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )

        assert captured[0].browser_auth_base_url == "https://console.acme.internal"
        assert (
            captured[0].browser_auth_api_base_url == "https://console.acme.internal/api"
        )
        assert captured[0].browser_auth_allow_origin_rewrite is False

    @pytest.mark.asyncio
    async def test_start_custom_api_base_enables_origin_rewrite(self) -> None:
        captured: list[ProviderConfig] = []
        browser_sign_in = FakeBrowserSignInService()

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return browser_sign_in

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider()
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.example.com",
            apiBaseUrl="https://connector.example:443/api",
        )

        assert captured[0].browser_auth_base_url == "https://console.example.com"
        assert (
            captured[0].browser_auth_api_base_url == "https://connector.example:443/api"
        )
        assert captured[0].browser_auth_allow_origin_rewrite is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "api_base_url", ["https://", "not a url", "ftp://example.com", 123, 0]
    )
    async def test_start_rejects_invalid_custom_api_base(
        self, api_base_url: Any
    ) -> None:
        acp_agent_loop, _, _ = build_acp_agent()

        with pytest.raises(
            InvalidRequestError, match="Invalid custom sign-in API base URL"
        ):
            await acp_agent_loop.authenticate(
                "browser-auth-delegated",
                action="start",
                signInTarget="custom",
                domain="console.acme.internal",
                apiBaseUrl=api_base_url,
            )

    @pytest.mark.asyncio
    async def test_start_empty_custom_api_base_derives_default(self) -> None:
        captured: list[ProviderConfig] = []
        browser_sign_in = FakeBrowserSignInService()

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return browser_sign_in

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider()
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
            apiBaseUrl="",
        )

        assert (
            captured[0].browser_auth_api_base_url == "https://console.acme.internal/api"
        )
        assert captured[0].browser_auth_allow_origin_rewrite is False

    @pytest.mark.asyncio
    async def test_start_without_sign_in_target_keeps_configured_urls(self) -> None:
        captured: list[ProviderConfig] = []
        provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://console.acme.internal/api",
        )

        def factory(started: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(started)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate("browser-auth-delegated")

        assert captured[0].browser_auth_base_url == "https://console.acme.internal"

    @pytest.mark.asyncio
    async def test_start_with_mistral_target_resets_configured_custom_domain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        captured: list[ProviderConfig] = []
        provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://connector.acme.internal/api",
        ).model_copy(update={"browser_auth_allow_origin_rewrite": True})

        def factory(started: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(started)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        assert captured[0].browser_auth_base_url == "https://console.mistral.ai"
        assert captured[0].browser_auth_api_base_url == "https://console.mistral.ai/api"
        assert captured[0].browser_auth_allow_origin_rewrite is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("domain", ["", "   ", "https://", "not a domain", None])
    async def test_start_rejects_invalid_custom_domain(self, domain: Any) -> None:
        acp_agent_loop, _, _ = build_acp_agent()

        with pytest.raises(InvalidRequestError, match="Invalid custom sign-in domain"):
            await acp_agent_loop.authenticate(
                "browser-auth-delegated",
                action="start",
                signInTarget="custom",
                domain=domain,
            )

    @pytest.mark.asyncio
    async def test_start_rejects_unknown_sign_in_target(self) -> None:
        acp_agent_loop, _, _ = build_acp_agent()

        with pytest.raises(InvalidRequestError, match="Unsupported sign-in target"):
            await acp_agent_loop.authenticate(
                "browser-auth-delegated", action="start", signInTarget="elsewhere"
            )

    @pytest.mark.asyncio
    async def test_completion_persists_provider_when_domain_was_overridden(
        self,
    ) -> None:
        (acp_agent_loop, _, api_key_persister, credentials_persister) = (
            build_acp_agent_with_credentials_persister()
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        assert require_auth_meta(response, "browser-auth-delegated") == {
            "attemptId": attempt_id,
            "persistResult": "completed",
            "persistProviderResult": "completed",
            "persistConsoleBaseUrlResult": "completed",
            "status": "completed",
        }
        assert len(credentials_persister.saved) == 1
        request = credentials_persister.saved[0]
        assert request.provider.browser_auth_base_url == "https://console.acme.internal"
        assert request.console_base_url == "https://console.acme.internal"
        assert request.vibe_base_url is None
        assert api_key_persister.custom_domain_flags == [True]

    @pytest.mark.asyncio
    async def test_completion_split_horizon_uses_connector_origin_for_account(
        self,
    ) -> None:
        provider = build_mistral_provider()
        credentials_persister = InMemoryCredentialsPersister()
        resolver_calls: list[str] = []

        async def _resolver(
            _provider: ProviderConfig, console: str, _key: str, current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            resolver_calls.append(console)
            return _provider, current_vibe

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
            apiBaseUrl="https://connector.acme.internal:443/api",
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        # /whoami tenant resolution must target the CLI-reachable connector origin.
        assert resolver_calls == ["https://connector.acme.internal:443"]
        request = credentials_persister.saved[0]
        assert request.provider.browser_auth_base_url == "https://console.acme.internal"
        assert (
            request.provider.browser_auth_api_base_url
            == "https://connector.acme.internal:443/api"
        )
        assert request.provider.browser_auth_allow_origin_rewrite is True
        # The persisted console URL uses the connector origin, not the console.
        assert request.console_base_url == "https://connector.acme.internal:443"

    @pytest.mark.asyncio
    async def test_completion_default_console_with_connector_routes_whoami_to_connector(
        self,
    ) -> None:
        # Edge case: browser_auth_base_url is the default Mistral console but
        # the API base points at a distinct connector. _account_base_of must
        # still return the connector origin (not None) so /whoami reaches the
        # CLI-reachable host. Uses signInTarget=custom to override the provider
        # (matching the real ACP flow) so the persist path runs.
        provider = build_mistral_provider()
        credentials_persister = InMemoryCredentialsPersister()
        resolver_calls: list[str] = []

        async def _resolver(
            _provider: ProviderConfig, console: str, _key: str, current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            resolver_calls.append(console)
            return _provider, current_vibe

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.mistral.ai",
            apiBaseUrl="https://connector.example:443/api",
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        # /whoami must target the connector, not the default console.
        assert resolver_calls == ["https://connector.example:443"]
        request = credentials_persister.saved[0]
        assert request.console_base_url == "https://connector.example:443"

    @pytest.mark.asyncio
    async def test_completion_does_not_persist_provider_without_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        (acp_agent_loop, _, api_key_persister, credentials_persister) = (
            build_acp_agent_with_credentials_persister()
        )
        start_response = await acp_agent_loop.authenticate("browser-auth-delegated")
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        assert "persistProviderResult" not in require_auth_meta(
            response, "browser-auth-delegated"
        )
        assert credentials_persister.saved == []
        assert api_key_persister.custom_domain_flags == [False]

    @pytest.mark.asyncio
    async def test_completion_persists_reset_to_mistral_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://console.acme.internal/api",
        )
        (acp_agent_loop, _, api_key_persister, credentials_persister) = (
            build_acp_agent_with_credentials_persister(provider=provider)
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        assert len(credentials_persister.saved) == 1
        assert (
            credentials_persister.saved[0].provider.browser_auth_base_url
            == "https://console.mistral.ai"
        )
        assert api_key_persister.custom_domain_flags == [False]

    @pytest.mark.asyncio
    async def test_completion_reports_failed_provider_persistence_without_failing(
        self,
    ) -> None:
        (acp_agent_loop, _, _, _) = build_acp_agent_with_credentials_persister(
            credentials_persister=InMemoryCredentialsPersister(provider_result=False)
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        meta = require_auth_meta(response, "browser-auth-delegated")
        assert meta["persistResult"] == "completed"
        assert meta["persistProviderResult"] == "failed"
        assert meta["status"] == "completed"

    @pytest.mark.asyncio
    async def test_completion_applies_tenant_domains_from_whoami(self) -> None:
        provider = build_mistral_provider()
        credentials_persister = InMemoryCredentialsPersister()

        async def _resolver(
            _provider: ProviderConfig, _console: str, _key: str, _current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            return (
                _provider.model_copy(
                    update={"api_base": "https://api.acme.internal/v1"}
                ),
                "https://chat.acme.internal",
            )

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        meta = require_auth_meta(response, "browser-auth-delegated")
        assert meta["persistProviderResult"] == "completed"
        assert meta["persistConsoleBaseUrlResult"] == "completed"
        assert meta["persistVibeBaseUrlResult"] == "completed"
        assert len(credentials_persister.saved) == 1
        request = credentials_persister.saved[0]
        assert request.provider.api_base == "https://api.acme.internal/v1"
        assert request.console_base_url == "https://console.acme.internal"
        assert request.vibe_base_url == "https://chat.acme.internal"

    @pytest.mark.asyncio
    async def test_completion_skips_tenant_resolver_for_public_console(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        provider = build_mistral_provider()
        credentials_persister = InMemoryCredentialsPersister()
        resolver_calls: list[str] = []

        async def _resolver(
            _provider: ProviderConfig, console: str, _key: str, current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            resolver_calls.append(console)
            return _provider, current_vibe

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        # No custom sign-in target → provider matches context, whole persist
        # branch is skipped.
        await acp_agent_loop.authenticate("browser-auth")

        assert resolver_calls == []
        assert credentials_persister.saved == []

    @pytest.mark.asyncio
    async def test_completion_aligns_console_url_for_split_horizon_without_override(
        self,
    ) -> None:
        # Regression: a split-horizon provider configured in config.toml (not
        # via signInTarget) must still align console_base_url to the connector
        # origin on sign-in, so /whoami and plan lookups reach the CLI-reachable
        # host instead of the stale browser-only console.
        provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://connector.acme.internal:443/api",
        ).model_copy(update={"browser_auth_allow_origin_rewrite": True})
        credentials_persister = InMemoryCredentialsPersister()
        resolver_calls: list[str] = []

        async def _resolver(
            _provider: ProviderConfig, console: str, _key: str, current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            resolver_calls.append(console)
            return _provider, current_vibe

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        # No signInTarget — the provider matches the context. Before the fix
        # the early return skipped console_base_url alignment entirely.
        await acp_agent_loop.authenticate("browser-auth")

        assert resolver_calls == ["https://connector.acme.internal:443"]
        assert len(credentials_persister.saved) == 1
        request = credentials_persister.saved[0]
        assert request.console_base_url == "https://connector.acme.internal:443"

    @pytest.mark.asyncio
    async def test_completion_aligns_console_url_for_default_console_with_origin_rewrite(
        self,
    ) -> None:
        # Regression: the default Mistral console with a distinct connector API
        # base and origin rewrite (case 4 in _account_base_of) must also align
        # console_base_url without a signInTarget override.
        provider = build_mistral_provider(
            browser_auth_base_url="https://console.mistral.ai",
            browser_auth_api_base_url="https://connector.example:443/api",
        ).model_copy(update={"browser_auth_allow_origin_rewrite": True})
        credentials_persister = InMemoryCredentialsPersister()
        resolver_calls: list[str] = []

        async def _resolver(
            _provider: ProviderConfig, console: str, _key: str, current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            resolver_calls.append(console)
            return _provider, current_vibe

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        await acp_agent_loop.authenticate("browser-auth")

        assert resolver_calls == ["https://connector.example:443"]
        assert len(credentials_persister.saved) == 1
        assert (
            credentials_persister.saved[0].console_base_url
            == "https://connector.example:443"
        )

    @pytest.mark.asyncio
    async def test_completion_split_horizon_adopts_whoami_tenant_domains(
        self, respx_mock
    ) -> None:
        # Contract: /whoami returns the tenant's own reachable hosts (see
        # dashboard/users/code/vibe_routes.py), even behind a split-horizon
        # connector. Adoption must run regardless of
        # browser_auth_allow_origin_rewrite — the flag only re-homes the
        # browser sign-in URL, not tenant resolution. Uses the REAL
        # resolve_tenant_domains so the adoption path is exercised end to end.
        provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://connector.acme.internal:443/api",
        ).model_copy(
            update={
                "api_base": "https://connector.acme.internal:443/v1",
                "browser_auth_allow_origin_rewrite": True,
            }
        )
        respx_mock.get("https://connector.acme.internal:443/api/vibe/whoami").mock(
            return_value=httpx.Response(
                200,
                json={
                    "plan_type": "API",
                    "plan_name": "FREE",
                    "api_base": "https://api.acme.internal",
                    "vibe_base": "https://chat.acme.internal",
                },
            )
        )
        credentials_persister = InMemoryCredentialsPersister()
        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(provider),
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
        )

        await acp_agent_loop.authenticate("browser-auth")

        assert len(credentials_persister.saved) == 1
        request = credentials_persister.saved[0]
        assert request.provider.api_base == "https://api.acme.internal/v1"
        assert request.console_base_url == "https://connector.acme.internal:443"
        assert request.vibe_base_url == "https://chat.acme.internal"


def build_acme_provider() -> ProviderConfig:
    return build_mistral_provider(
        browser_auth_base_url="https://console.acme.internal",
        browser_auth_api_base_url="https://console.acme.internal/api",
    )


class TestACPBrowserAuthWithExistingKey:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "arguments"),
        [
            pytest.param(build_mistral_provider(), {}, id="default-no-arguments"),
            pytest.param(
                build_mistral_provider(),
                {"signInTarget": "mistral"},
                id="default-mistral-target",
            ),
            pytest.param(
                build_acme_provider(),
                {"signInTarget": "custom", "domain": "console.acme.internal"},
                id="custom-same-domain",
            ),
            pytest.param(
                build_acme_provider(),
                {"signInTarget": "custom", "domain": "https://console.acme.internal/"},
                id="custom-same-domain-normalized",
            ),
            pytest.param(
                build_mistral_provider(
                    browser_auth_base_url="https://console.acme.internal/",
                    browser_auth_api_base_url="https://console.acme.internal/api/",
                ),
                {"signInTarget": "custom", "domain": "console.acme.internal"},
                id="hand-written-config-urls",
            ),
            pytest.param(
                build_acme_provider().model_copy(
                    update={"browser_auth_allow_origin_rewrite": True}
                ),
                {"signInTarget": "custom", "domain": "console.acme.internal"},
                id="configured-origin-rewrite-flag",
            ),
            pytest.param(
                build_acme_provider(),
                {"domain": "console.other.internal"},
                id="domain-without-target-is-ignored",
            ),
        ],
    )
    async def test_skips_sign_in_for_the_tenant_the_key_belongs_to(
        self, provider: ProviderConfig, arguments: dict[str, Any]
    ) -> None:
        acp_agent_loop, _, api_key_persister, credentials_persister = (
            build_acp_agent_with_credentials_persister(provider=provider)
        )

        response = await acp_agent_loop.authenticate("browser-auth", **arguments)

        assert response == AuthenticateResponse()
        assert api_key_persister.saved == []
        assert credentials_persister.saved == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "arguments", "expected_urls"),
        [
            pytest.param(
                build_acme_provider(),
                {"signInTarget": "custom", "domain": "console.other.internal"},
                (
                    "https://console.other.internal",
                    "https://console.other.internal/api",
                ),
                id="other-custom-domain",
            ),
            pytest.param(
                build_mistral_provider(),
                {"signInTarget": "custom", "domain": "console.acme.internal"},
                ("https://console.acme.internal", "https://console.acme.internal/api"),
                id="default-to-custom-domain",
            ),
            pytest.param(
                build_acme_provider(),
                {
                    "signInTarget": "custom",
                    "domain": "console.acme.internal",
                    "apiBaseUrl": "https://proxy.acme.internal/api",
                },
                ("https://console.acme.internal", "https://proxy.acme.internal/api"),
                id="same-domain-other-api-base",
            ),
        ],
    )
    async def test_signs_in_when_another_tenant_is_requested(
        self,
        provider: ProviderConfig,
        arguments: dict[str, Any],
        expected_urls: tuple[str, str],
    ) -> None:
        acp_agent_loop, _, api_key_persister = build_acp_agent(provider=provider)

        response = await acp_agent_loop.authenticate("browser-auth", **arguments)

        assert require_auth_meta(response, "browser-auth")["status"] == "completed"
        assert [
            (signed_in.browser_auth_base_url, signed_in.browser_auth_api_base_url)
            for signed_in, _ in api_key_persister.saved
        ] == [expected_urls]

    @pytest.mark.asyncio
    async def test_skips_sign_in_when_key_is_only_in_keyring(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setattr(
            keyring, "get_password", lambda service, username: "keyring-key"
        )
        acp_agent_loop, _, api_key_persister = build_acp_agent()

        response = await acp_agent_loop.authenticate("browser-auth")

        assert response == AuthenticateResponse()
        assert api_key_persister.saved == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "error"),
        [
            ({"signInTarget": "elsewhere"}, "Unsupported sign-in target"),
            (
                {"signInTarget": "custom", "domain": "not a domain"},
                "Invalid custom sign-in domain",
            ),
            (
                {
                    "signInTarget": "custom",
                    "domain": "console.acme.internal",
                    "apiBaseUrl": "not a url",
                },
                "Invalid custom sign-in API base URL",
            ),
        ],
    )
    async def test_still_rejects_invalid_arguments(
        self, arguments: dict[str, Any], error: str
    ) -> None:
        acp_agent_loop, _, _ = build_acp_agent(provider=build_acme_provider())

        with pytest.raises(InvalidRequestError, match=error):
            await acp_agent_loop.authenticate("browser-auth", **arguments)

    @pytest.mark.asyncio
    async def test_still_rejects_provider_without_browser_sign_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LLAMACPP_API_KEY", "llamacpp-key")
        acp_agent_loop, _, _ = build_acp_agent(provider=build_unsupported_provider())

        with pytest.raises(
            InvalidRequestError, match="Browser sign-in is not available"
        ):
            await acp_agent_loop.authenticate("browser-auth")

    @pytest.mark.asyncio
    async def test_delegated_sign_in_still_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://unregistered.example")
        monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
        acp_agent_loop, _, _ = build_acp_agent()

        response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="start"
        )

        assert "attemptId" in require_auth_meta(response, "browser-auth-delegated")


class TestACPAuthStatusCustomDomain:
    @pytest.mark.asyncio
    async def test_status_reports_no_custom_domain_for_default_urls(self) -> None:
        acp_agent_loop, _, _ = build_acp_agent()

        response = await acp_agent_loop.ext_method("auth/status", {})

        assert response["customDomain"] is None


class TestACPAuthenticateConfiguredConsole:
    @pytest.mark.asyncio
    async def test_start_without_target_signs_in_on_the_configured_console(
        self,
    ) -> None:
        captured: list[ProviderConfig] = []

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return FakeBrowserSignInService()

        async def context_loader() -> OnboardingContext:
            return OnboardingContext.from_config(
                VibeConfigSchema.model_construct(
                    console_base_url="https://console.acme.internal"
                )
            )

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=context_loader,
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate("browser-auth-delegated")
        status = await acp_agent_loop.ext_method("auth/status", {})

        assert captured[0].browser_auth_base_url == "https://console.acme.internal"
        assert captured[0].browser_auth_api_base_url == (
            "https://console.acme.internal/api"
        )
        assert status["customDomain"] == "https://console.acme.internal"

    @pytest.mark.asyncio
    async def test_completion_on_the_configured_console_resolves_the_tenant(
        self,
    ) -> None:
        credentials_persister = InMemoryCredentialsPersister()
        resolver_calls: list[str] = []

        async def context_loader() -> OnboardingContext:
            return OnboardingContext.from_config(
                VibeConfigSchema.model_construct(
                    console_base_url="https://console.acme.internal"
                )
            )

        async def _resolver(
            _provider: ProviderConfig, console: str, _key: str, _current_vibe: str
        ) -> tuple[ProviderConfig, str]:
            resolver_calls.append(console)
            return (
                _provider.model_copy(
                    update={"api_base": "https://api.acme.internal/v1"}
                ),
                "https://chat.acme.internal",
            )

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=context_loader,
            browser_sign_in_service_factory=lambda _: FakeBrowserSignInService(),
            api_key_persister=InMemoryApiKeyPersister().persist,
            credentials_persister=credentials_persister.persist,
            tenant_domain_resolver=_resolver,
        )
        start_response = await acp_agent_loop.authenticate("browser-auth-delegated")
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        assert resolver_calls == ["https://console.acme.internal"]
        request = credentials_persister.saved[0]
        assert request.provider.api_base == "https://api.acme.internal/v1"
        assert request.console_base_url is None
        assert request.vibe_base_url == "https://chat.acme.internal"


PINNED_CONSOLE_URL = "https://console.acme.internal"


class TestACPAuthenticatePinnedConsoleUrl:
    @pytest.mark.asyncio
    async def test_start_without_target_uses_pinned_console_url(self) -> None:
        captured: list[ProviderConfig] = []

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider(), PINNED_CONSOLE_URL
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate("browser-auth-delegated")

        assert captured[0].browser_auth_base_url == PINNED_CONSOLE_URL
        assert captured[0].browser_auth_api_base_url == f"{PINNED_CONSOLE_URL}/api"
        assert captured[0].browser_auth_allow_origin_rewrite is False

    @pytest.mark.asyncio
    async def test_start_with_pin_ignores_requested_mistral_target(self) -> None:
        captured: list[ProviderConfig] = []

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider(), PINNED_CONSOLE_URL
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        assert captured[0].browser_auth_base_url == PINNED_CONSOLE_URL
        assert captured[0].browser_auth_api_base_url == f"{PINNED_CONSOLE_URL}/api"

    @pytest.mark.asyncio
    async def test_start_with_pin_overrides_requested_custom_domain(self) -> None:
        captured: list[ProviderConfig] = []

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider(), PINNED_CONSOLE_URL
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.evil.example",
        )

        assert captured[0].browser_auth_base_url == PINNED_CONSOLE_URL
        assert captured[0].browser_auth_api_base_url == f"{PINNED_CONSOLE_URL}/api"

    @pytest.mark.asyncio
    async def test_start_with_pin_preserves_a_split_horizon_api_base(self) -> None:
        captured: list[ProviderConfig] = []

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider(
                    browser_auth_base_url=PINNED_CONSOLE_URL,
                    browser_auth_api_base_url="https://connector.acme.internal/api",
                ),
                PINNED_CONSOLE_URL,
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate("browser-auth-delegated")

        # The pin fixes the browser sign-in host; the configured split API
        # base of the same deployment survives.
        assert captured[0].browser_auth_base_url == PINNED_CONSOLE_URL
        assert (
            captured[0].browser_auth_api_base_url
            == "https://connector.acme.internal/api"
        )
        assert captured[0].browser_auth_allow_origin_rewrite is True

    @pytest.mark.asyncio
    async def test_start_with_pin_drops_a_split_api_base_of_another_deployment(
        self,
    ) -> None:
        captured: list[ProviderConfig] = []

        def factory(provider: ProviderConfig) -> FakeBrowserSignInService:
            captured.append(provider)
            return FakeBrowserSignInService()

        acp_agent_loop = VibeAcpAgentLoop(
            onboarding_context_loader=MutableOnboardingContextLoader(
                build_mistral_provider(
                    browser_auth_base_url="https://console.other.internal",
                    browser_auth_api_base_url="https://connector.other.internal/api",
                ),
                PINNED_CONSOLE_URL,
            ),
            browser_sign_in_service_factory=factory,
        )

        await acp_agent_loop.authenticate("browser-auth-delegated")

        assert captured[0].browser_auth_base_url == PINNED_CONSOLE_URL
        assert captured[0].browser_auth_api_base_url == f"{PINNED_CONSOLE_URL}/api"
        assert captured[0].browser_auth_allow_origin_rewrite is False

    @pytest.mark.asyncio
    async def test_completion_with_pin_persists_pinned_provider_and_console(
        self,
    ) -> None:
        (acp_agent_loop, _, api_key_persister, credentials_persister) = (
            build_acp_agent_with_credentials_persister(
                pinned_console_url=PINNED_CONSOLE_URL
            )
        )
        start_response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )
        attempt_id = require_auth_meta(start_response, "browser-auth-delegated")[
            "attemptId"
        ]

        response = await acp_agent_loop.authenticate(
            "browser-auth-delegated", action="complete", attemptId=attempt_id
        )

        assert require_auth_meta(response, "browser-auth-delegated") == {
            "attemptId": attempt_id,
            "persistResult": "completed",
            "persistProviderResult": "completed",
            "persistConsoleBaseUrlResult": "completed",
            "status": "completed",
        }
        assert len(credentials_persister.saved) == 1
        request = credentials_persister.saved[0]
        assert request.provider.browser_auth_base_url == PINNED_CONSOLE_URL
        assert request.console_base_url == PINNED_CONSOLE_URL
        assert api_key_persister.custom_domain_flags == [True]

    @pytest.mark.asyncio
    async def test_status_reports_pinned_console_url_as_locked(self) -> None:
        acp_agent_loop, _, _ = build_acp_agent(pinned_console_url=PINNED_CONSOLE_URL)

        response = await acp_agent_loop.ext_method("auth/status", {})

        assert response["customDomain"] == PINNED_CONSOLE_URL
        assert response["customDomainLocked"] is True

    @pytest.mark.asyncio
    async def test_status_reports_configured_domain_unlocked_without_pin(self) -> None:
        acp_agent_loop, _, _ = build_acp_agent(
            provider=build_mistral_provider(
                browser_auth_base_url="https://console.acme.internal",
                browser_auth_api_base_url="https://console.acme.internal/api",
            )
        )

        response = await acp_agent_loop.ext_method("auth/status", {})

        assert response["customDomain"] == "https://console.acme.internal"
        assert response["customDomainLocked"] is False
