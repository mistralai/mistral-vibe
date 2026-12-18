"""Wire-level tests for the session-less console browser sign-in surface.

The ACP suite covers the shared core's semantics (provider resolution,
persistence, tenant domains) through the agent's surface; these tests pin the
app-server wire the VS Code extension now speaks: params in, ProtocolModel
out, and invalid_params for refused requests.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._setup_browser_sign_in import (
    BrowserSignInStartResponse,
    SetupBrowserSignInHandler,
)
from vibe.core.config import ProviderConfig
from vibe.core.types import Backend
from vibe.setup.auth import (
    BrowserSignInAttempt,
    BrowserSignInError,
    BrowserSignInErrorCode,
)
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
)
from vibe.setup.auth.delegated_browser_sign_in import DelegatedBrowserSignInController
from vibe.setup.auth.onboarding_context import OnboardingContext


async def _noop_tenant_domain_resolver(
    provider: ProviderConfig,
    console_base_url: str,
    api_key: str,
    current_vibe_base_url: str,
) -> tuple[ProviderConfig, str]:
    return provider, current_vibe_base_url


def _build_attempt(process_id: str = "process-123") -> BrowserSignInAttempt:
    return BrowserSignInAttempt(
        process_id=process_id,
        sign_in_url=f"https://console.mistral.ai/vibe/sign-in/{process_id}",
        poll_url=f"https://console.mistral.ai/api/vibe/sign-in/{process_id}",
        expires_at=datetime(2026, 4, 23, 12, 0, tzinfo=UTC),
        code_verifier="secret-code-verifier",
    )


def _build_provider() -> ProviderConfig:
    return ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        browser_auth_base_url="https://console.mistral.ai",
        browser_auth_api_base_url="https://console.mistral.ai/api",
        backend=Backend.MISTRAL,
    )


class MutableContextLoader:
    def __init__(
        self, provider: ProviderConfig, pinned_console_url: str | None = None
    ) -> None:
        self.provider = provider
        self.pinned_console_url = pinned_console_url

    async def __call__(self) -> OnboardingContext:
        return OnboardingContext(
            provider=self.provider, pinned_console_url=self.pinned_console_url
        )


class FakeService:
    def __init__(
        self,
        attempt: BrowserSignInAttempt | None = None,
        start_error: BrowserSignInError | None = None,
    ) -> None:
        self.attempt = attempt or _build_attempt()
        self.start_error = start_error
        self.started_providers: list[ProviderConfig] = []
        self.completed_attempts: list[BrowserSignInAttempt] = []
        self.close_count = 0
        self.provider: ProviderConfig | None = None

    async def authenticate(self) -> str:
        return "api-key"

    async def start_attempt(self) -> BrowserSignInAttempt:
        if self.start_error is not None:
            raise self.start_error
        self.started_providers.append(self.provider)  # type: ignore[arg-type]
        return self.attempt

    async def complete_attempt(self, attempt: BrowserSignInAttempt) -> str:
        self.completed_attempts.append(attempt)
        if attempt != self.attempt:
            raise BrowserSignInError("Unexpected attempt.")
        return "api-key"

    async def aclose(self) -> None:
        self.close_count += 1


class InMemoryApiKeyPersister:
    def __init__(self) -> None:
        self.saved: list[tuple[ProviderConfig, str]] = []
        self.custom_domain_flags: list[bool] = []

    def persist(
        self, provider: ProviderConfig, api_key: str, *, custom_domain: bool = False
    ) -> str:
        self.saved.append((provider, api_key))
        self.custom_domain_flags.append(custom_domain)
        return "completed"


class InMemoryCredentialsPersister:
    def __init__(self) -> None:
        self.saved: list[ProviderCredentialsPersistRequest] = []

    async def persist(
        self, request: ProviderCredentialsPersistRequest
    ) -> ProviderCredentialsPersistResult:
        self.saved.append(request)
        return ProviderCredentialsPersistResult(
            provider=True,
            console_base_url=True if request.console_base_url is not None else None,
            vibe_base_url=True if request.vibe_base_url is not None else None,
        )


class Harness:
    def __init__(
        self,
        *,
        provider: ProviderConfig | None = None,
        pinned_console_url: str | None = None,
        service: FakeService | None = None,
    ) -> None:
        self.provider = provider or _build_provider()
        self.context_loader = MutableContextLoader(self.provider, pinned_console_url)
        self.service = service or FakeService()
        self.api_key_persister = InMemoryApiKeyPersister()
        self.credentials_persister = InMemoryCredentialsPersister()

        def service_factory(resolved: ProviderConfig) -> FakeService:
            self.service.provider = resolved
            return self.service

        self.handler = SetupBrowserSignInHandler(
            DelegatedBrowserSignInController(
                context_loader=self.context_loader,
                service_factory=service_factory,
                api_key_persister=self.api_key_persister.persist,
                credentials_persister=self.credentials_persister.persist,
                tenant_domain_resolver=_noop_tenant_domain_resolver,
            )
        )


class TestSetupBrowserSignInStart:
    @pytest.mark.asyncio
    async def test_custom_domain_builds_the_attempt_for_the_requested_console(
        self,
    ) -> None:
        harness = Harness()

        response = await harness.handler.dispatch(
            "setup/browser-sign-in-start",
            {"signInTarget": "custom", "domain": "https://console.acme.internal"},
        )
        assert isinstance(response, BrowserSignInStartResponse)

        assert response.attempt_id == "process-123"
        assert (
            response.sign_in_url
            == "https://console.mistral.ai/vibe/sign-in/process-123"
        )
        assert response.expires_at == "2026-04-23T12:00:00Z"
        resolved = harness.service.provider
        assert resolved is not None
        assert resolved.browser_auth_base_url == "https://console.acme.internal"
        assert resolved.browser_auth_api_base_url == "https://console.acme.internal/api"

    @pytest.mark.asyncio
    async def test_without_a_target_uses_the_configured_provider(self) -> None:
        harness = Harness()

        await harness.handler.dispatch("setup/browser-sign-in-start", {})

        assert harness.service.provider is harness.provider

    @pytest.mark.asyncio
    async def test_pinned_console_wins_over_a_requested_custom_domain(self) -> None:
        harness = Harness(pinned_console_url="https://console.pinned.internal")

        await harness.handler.dispatch(
            "setup/browser-sign-in-start",
            {"signInTarget": "custom", "domain": "https://console.acme.internal"},
        )

        resolved = harness.service.provider
        assert resolved is not None
        assert resolved.browser_auth_base_url == "https://console.pinned.internal"

    @pytest.mark.asyncio
    async def test_invalid_domain_is_rejected(self) -> None:
        harness = Harness()

        with pytest.raises(RequestFailure) as failure:
            await harness.handler.dispatch(
                "setup/browser-sign-in-start",
                {"signInTarget": "custom", "domain": "not a domain"},
            )

        assert "Invalid custom sign-in domain" in str(failure.value)

    @pytest.mark.asyncio
    async def test_unknown_target_is_rejected(self) -> None:
        harness = Harness()

        with pytest.raises(RequestFailure) as failure:
            await harness.handler.dispatch(
                "setup/browser-sign-in-start", {"signInTarget": "somewhere-else"}
            )

        assert "Unsupported sign-in target" in str(failure.value)

    @pytest.mark.asyncio
    async def test_provider_without_browser_sign_in_is_rejected(self) -> None:
        provider = ProviderConfig(
            name="llamacpp",
            api_base="http://127.0.0.1:8080/v1",
            api_key_env_var="LLAMACPP_API_KEY",
            backend=Backend.GENERIC,
        )
        harness = Harness(provider=provider)

        with pytest.raises(RequestFailure) as failure:
            await harness.handler.dispatch("setup/browser-sign-in-start", {})

        assert "not available for the configured provider" in str(failure.value)


class TestSetupBrowserSignInComplete:
    @pytest.mark.asyncio
    async def test_completion_persists_the_key_and_the_custom_domain(self) -> None:
        harness = Harness()
        await harness.handler.dispatch(
            "setup/browser-sign-in-start",
            {"signInTarget": "custom", "domain": "https://console.acme.internal"},
        )

        response = await harness.handler.dispatch(
            "setup/browser-sign-in-complete", {"attemptId": "process-123"}
        )

        assert response.model_dump() == {}
        assert harness.api_key_persister.saved == [
            (harness.service.provider, "api-key")
        ]
        assert harness.api_key_persister.custom_domain_flags == [True]
        # A custom domain re-points the console the CLI talks to.
        assert harness.credentials_persister.saved[0].console_base_url == (
            "https://console.acme.internal"
        )

    @pytest.mark.asyncio
    async def test_unknown_attempt_is_rejected(self) -> None:
        harness = Harness()

        with pytest.raises(RequestFailure) as failure:
            await harness.handler.dispatch(
                "setup/browser-sign-in-complete", {"attemptId": "never-started"}
            )

        assert "Unknown browser sign-in attempt" in str(failure.value)

    @pytest.mark.asyncio
    async def test_service_failure_is_a_rejected_request(self) -> None:
        harness = Harness(
            service=FakeService(
                start_error=BrowserSignInError(
                    "The console did not offer a sign-in.",
                    code=BrowserSignInErrorCode.START_FAILED,
                )
            )
        )

        with pytest.raises(RequestFailure) as failure:
            await harness.handler.dispatch(
                "setup/browser-sign-in-start",
                {"signInTarget": "custom", "domain": "https://console.acme.internal"},
            )

        assert "console did not offer a sign-in" in str(failure.value)


class TestSetupBrowserSignInDispatch:
    @pytest.mark.asyncio
    async def test_unknown_method_in_the_family_is_not_found(self) -> None:
        harness = Harness()

        with pytest.raises(RequestFailure) as failure:
            await harness.handler.dispatch("setup/browser-sign-in-restart", {})

        assert "not found" in str(failure.value).lower()
