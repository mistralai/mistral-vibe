from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from acp.schema import AuthenticateResponse, Implementation
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import InternalError, InvalidRequestError
from vibe.acp.oidc_setup import OidcPoll
from vibe.core.config import ProviderConfig
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.types import Backend
from vibe.setup.auth import AuthStateKind, BrowserSignInAttempt
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_persisted_auth_mechanism,
    read_persisted_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_service import OidcService
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
)
from vibe.setup.auth.onboarding_context import OnboardingContext

AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?client_id=vibe-cli&state=s"


def build_mistral_provider(
    *,
    browser_auth_base_url: str = "https://console.mistral.ai",
    browser_auth_api_base_url: str = "https://console.mistral.ai/api",
) -> ProviderConfig:
    return ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        browser_auth_base_url=browser_auth_base_url,
        browser_auth_api_base_url=browser_auth_api_base_url,
        backend=Backend.MISTRAL,
    )


class FakeOidcSetup:
    def __init__(
        self, *, session: bool = False, polls: list[OidcPoll] | None = None
    ) -> None:
        self.session = session
        self.polls = polls or [
            OidcPoll(status="waiting"),
            OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
            OidcPoll(status="completed", authorization_url=AUTHORIZATION_URL),
        ]
        self.started: list[str] = []
        self.cancelled: list[str] = []
        self.cleared = 0

    async def start(self) -> str:
        attempt_id = f"attempt-{len(self.started) + 1}"
        self.started.append(attempt_id)
        return attempt_id

    async def poll(self, attempt_id: str) -> OidcPoll:
        assert attempt_id == self.started[-1]
        poll = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if poll.status == "completed":
            # The app server's OIDC service stores the session and selects OIDC.
            self.session = True
            write_persisted_auth_mechanism(AuthMechanism.OIDC)
        return poll

    async def cancel(self, attempt_id: str) -> None:
        self.cancelled.append(attempt_id)

    async def clear(self) -> None:
        self.cleared += 1
        self.session = False
        if read_persisted_auth_mechanism() is AuthMechanism.OIDC:
            clear_persisted_auth_mechanism()

    async def has_session(self) -> bool:
        return self.session

    async def close(self) -> None:
        pass


class UnusedBrowserSignInService:
    async def authenticate(self) -> str:
        raise AssertionError("OIDC sign-in must not mint an API key")

    async def start_attempt(self) -> BrowserSignInAttempt:
        raise AssertionError("OIDC sign-in must not mint an API key")

    async def complete_attempt(self, attempt: BrowserSignInAttempt) -> str:
        raise AssertionError("OIDC sign-in must not mint an API key")

    async def aclose(self) -> None:
        pass


class MintingBrowserSignIn(UnusedBrowserSignInService):
    async def authenticate(self) -> str:
        return "minted-key"

    async def start_attempt(self) -> BrowserSignInAttempt:
        return BrowserSignInAttempt(
            process_id="p",
            sign_in_url="https://console.acme.internal/vibe/sign-in/p",
            poll_url="https://console.acme.internal/api/vibe/sign-in/p",
            expires_at=datetime(2026, 4, 23, 12, 0, tzinfo=UTC),
            code_verifier="verifier",
        )


class RecordingKeyStore:
    def __init__(self) -> None:
        self.saved: list[str] = []
        self.removed = 0

    def persist(
        self, provider: ProviderConfig, api_key: str, *, custom_domain: bool = False
    ) -> str:
        self.saved.append(api_key)
        return "completed"

    def remove(self, provider: ProviderConfig) -> None:
        self.removed += 1


class RecordingBrowser:
    def __init__(self, *, opens: bool = True) -> None:
        self.opens = opens
        self.urls: list[str] = []

    def __call__(self, url: str) -> bool:
        self.urls.append(url)
        return self.opens


class RecordingSettings:
    def __init__(self) -> None:
        self.saved: list[ProviderCredentialsPersistRequest] = []

    async def persist(
        self, request: ProviderCredentialsPersistRequest
    ) -> ProviderCredentialsPersistResult:
        self.saved.append(request)
        return ProviderCredentialsPersistResult(provider=True)


async def _no_tenant_domains(
    provider: ProviderConfig, console_base_url: str, api_key: str, vibe_base_url: str
) -> tuple[ProviderConfig, str]:
    return provider, vibe_base_url


def build_agent(
    oidc: FakeOidcSetup,
    *,
    provider: ProviderConfig | None = None,
    pinned_console_url: str | None = None,
    keys: RecordingKeyStore | None = None,
    settings: RecordingSettings | None = None,
    browser: RecordingBrowser | None = None,
    browser_sign_in: UnusedBrowserSignInService | None = None,
    environ_before_dotenv_load: dict[str, str] | None = None,
) -> VibeAcpAgent:
    async def context_loader() -> OnboardingContext:
        return OnboardingContext(
            provider=provider or build_mistral_provider(),
            pinned_console_url=pinned_console_url,
        )

    keys = keys or RecordingKeyStore()
    settings = settings or RecordingSettings()
    service = browser_sign_in or UnusedBrowserSignInService()
    agent = VibeAcpAgent(
        onboarding_context_loader=context_loader,
        browser_sign_in_service_factory=lambda _provider: service,
        api_key_persister=keys.persist,
        api_key_remover=keys.remove,
        credentials_persister=settings.persist,
        tenant_domain_resolver=_no_tenant_domains,
        environ_before_dotenv_load=environ_before_dotenv_load,
        oidc_setup=oidc,
        browser_opener=browser or RecordingBrowser(),
        oidc_poll_interval=0,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    return agent


@pytest.fixture
def oidc_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)


@pytest.fixture
def api_key_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)


@pytest.mark.usefixtures("oidc_mode")
class TestOidcBrowserAuth:
    @pytest.mark.asyncio
    async def test_signs_in_through_oidc_without_storing_an_api_key(self) -> None:
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        settings = RecordingSettings()
        browser = RecordingBrowser()
        agent = build_agent(oidc, keys=keys, settings=settings, browser=browser)

        response = await agent.authenticate("browser-auth")

        assert response is not None
        assert response.field_meta == {"browser-auth": {"status": "completed"}}
        assert browser.urls == [AUTHORIZATION_URL]
        assert oidc.started == ["attempt-1"]
        assert keys.saved == []
        assert settings.saved == []
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    @pytest.mark.asyncio
    async def test_mistral_target_resets_a_configured_custom_domain(self) -> None:
        settings = RecordingSettings()
        agent = build_agent(
            FakeOidcSetup(),
            provider=build_mistral_provider(
                browser_auth_base_url="https://console.acme.internal",
                browser_auth_api_base_url="https://console.acme.internal/api",
            ),
            settings=settings,
        )

        await agent.authenticate("browser-auth", signInTarget="mistral")

        assert len(settings.saved) == 1
        saved = settings.saved[0].provider
        assert saved.browser_auth_base_url == "https://console.mistral.ai"

    @pytest.mark.asyncio
    async def test_skips_sign_in_when_an_oidc_session_exists(self) -> None:
        oidc = FakeOidcSetup(session=True)
        browser = RecordingBrowser()
        agent = build_agent(oidc, browser=browser)

        response = await agent.authenticate("browser-auth")

        assert response == AuthenticateResponse()
        assert oidc.started == []
        assert browser.urls == []

    @pytest.mark.asyncio
    async def test_skips_sign_in_for_mistral_target_when_an_oidc_session_exists(
        self,
    ) -> None:
        oidc = FakeOidcSetup(session=True)
        agent = build_agent(oidc)

        response = await agent.authenticate("browser-auth", signInTarget="mistral")

        assert response == AuthenticateResponse()
        assert oidc.started == []

    @pytest.mark.asyncio
    async def test_reports_a_failed_oidc_sign_in(self) -> None:
        oidc = FakeOidcSetup(
            polls=[
                OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
                OidcPoll(status="failed", detail="OIDC issuer rejected the code"),
            ]
        )
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys)

        with pytest.raises(InternalError, match="OIDC issuer rejected the code"):
            await agent.authenticate("browser-auth")

        assert keys.saved == []

    @pytest.mark.asyncio
    async def test_cancels_the_attempt_when_the_browser_does_not_open(self) -> None:
        oidc = FakeOidcSetup()
        agent = build_agent(oidc, browser=RecordingBrowser(opens=False))

        with pytest.raises(InternalError, match="browser"):
            await agent.authenticate("browser-auth")

        assert oidc.cancelled == ["attempt-1"]


@pytest.mark.usefixtures("oidc_mode")
class TestOidcDelegatedAuth:
    @pytest.mark.asyncio
    async def test_start_returns_the_oidc_authorization_url(self) -> None:
        oidc = FakeOidcSetup()
        browser = RecordingBrowser()
        agent = build_agent(oidc, browser=browser)

        response = await agent.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        assert response is not None
        assert response.field_meta is not None
        meta = response.field_meta["browser-auth-delegated"]
        assert meta["attemptId"] == "attempt-1"
        assert meta["signInUrl"] == AUTHORIZATION_URL
        assert meta["expiresAt"].endswith("Z")
        assert browser.urls == []

    @pytest.mark.asyncio
    async def test_complete_finishes_the_oidc_sign_in(self) -> None:
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys)
        await agent.authenticate("browser-auth-delegated", action="start")

        response = await agent.authenticate(
            "browser-auth-delegated", action="complete", attemptId="attempt-1"
        )

        assert response is not None
        assert response.field_meta == {
            "browser-auth-delegated": {"attemptId": "attempt-1", "status": "completed"}
        }
        assert keys.saved == []
        assert oidc.session

    @pytest.mark.asyncio
    async def test_complete_reports_a_failed_oidc_sign_in(self) -> None:
        oidc = FakeOidcSetup(
            polls=[
                OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
                OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
                OidcPoll(status="failed", detail="OIDC sign-in timed out"),
            ]
        )
        agent = build_agent(oidc)
        await agent.authenticate("browser-auth-delegated", action="start")

        with pytest.raises(InvalidRequestError, match="OIDC sign-in timed out"):
            await agent.authenticate(
                "browser-auth-delegated", action="complete", attemptId="attempt-1"
            )
        assert oidc.cancelled == ["attempt-1"]

    @pytest.mark.asyncio
    async def test_complete_cancels_attempt_when_request_is_cancelled(self) -> None:
        waiting = asyncio.Event()

        class BlockingOidcSetup(FakeOidcSetup):
            async def poll(self, attempt_id: str) -> OidcPoll:
                if len(self.polls) > 1:
                    return await super().poll(attempt_id)
                waiting.set()
                await asyncio.Event().wait()
                return OidcPoll(status="waiting")

        oidc = BlockingOidcSetup(
            polls=[
                OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
                OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
            ]
        )
        agent = build_agent(oidc)
        await agent.authenticate("browser-auth-delegated", action="start")

        task = asyncio.create_task(
            agent.authenticate(
                "browser-auth-delegated", action="complete", attemptId="attempt-1"
            )
        )
        await asyncio.wait_for(waiting.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert oidc.cancelled == ["attempt-1"]

    @pytest.mark.asyncio
    async def test_complete_rejects_an_unknown_attempt(self) -> None:
        agent = build_agent(FakeOidcSetup())

        with pytest.raises(InvalidRequestError, match="Unknown browser sign-in"):
            await agent.authenticate(
                "browser-auth-delegated", action="complete", attemptId="other"
            )

    @pytest.mark.asyncio
    async def test_switching_to_custom_domain_cancels_pending_oidc_attempt(
        self,
    ) -> None:
        oidc = FakeOidcSetup()
        agent = build_agent(oidc, browser_sign_in=MintingBrowserSignIn())
        await agent.authenticate("browser-auth-delegated", action="start")

        await agent.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )

        assert oidc.cancelled == ["attempt-1"]

    @pytest.mark.asyncio
    async def test_switching_to_oidc_drops_pending_api_key_attempt(self) -> None:
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys, browser_sign_in=MintingBrowserSignIn())
        start = await agent.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )
        assert start is not None and start.field_meta is not None
        stale_attempt_id = start.field_meta["browser-auth-delegated"]["attemptId"]

        await agent.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        with pytest.raises(InvalidRequestError, match="Unknown browser sign-in"):
            await agent.authenticate(
                "browser-auth-delegated", action="complete", attemptId=stale_attempt_id
            )
        assert keys.saved == []

    @pytest.mark.asyncio
    async def test_oidc_sign_in_still_rebinds_when_settings_persist_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def failing_persist(
            request: ProviderCredentialsPersistRequest,
        ) -> ProviderCredentialsPersistResult:
            del request
            raise RuntimeError("config write failed")

        oidc = FakeOidcSetup()
        agent = VibeAcpAgent(
            onboarding_context_loader=lambda: asyncio.sleep(
                0,
                result=OnboardingContext(
                    provider=build_mistral_provider(
                        browser_auth_base_url="https://console.acme.internal",
                        browser_auth_api_base_url="https://console.acme.internal/api",
                    )
                ),
            ),
            credentials_persister=failing_persist,
            oidc_setup=oidc,
            browser_opener=RecordingBrowser(),
            oidc_poll_interval=0,
        )
        rebound = 0

        def _track_rebind(_resolved: object = None) -> None:
            nonlocal rebound
            rebound += 1

        monkeypatch.setattr(agent._harness_host, "rebind_credentials", _track_rebind)

        with pytest.raises(RuntimeError, match="config write failed"):
            await agent.authenticate("browser-auth", signInTarget="mistral")

        assert rebound == 1


@pytest.mark.usefixtures("oidc_mode")
class TestOidcStatusAndSignOut:
    @pytest.mark.asyncio
    async def test_status_reports_an_oidc_session_as_signed_in(self) -> None:
        agent = build_agent(FakeOidcSetup(session=True))

        response = await agent.ext_method("auth/status", {})

        assert response["authenticated"] is True
        assert response["authState"] == AuthStateKind.OS_KEYRING.value
        assert response["signOutAvailable"] is True

    @pytest.mark.asyncio
    async def test_status_ignores_an_api_key_the_oidc_mode_never_reads(
        self, config_dir: Path
    ) -> None:
        (config_dir / ".env").write_text("MISTRAL_API_KEY=stale-key\n")
        agent = build_agent(FakeOidcSetup())

        response = await agent.ext_method("auth/status", {})

        assert response["authenticated"] is False
        assert response["authState"] == AuthStateKind.SIGNED_OUT.value

    @pytest.mark.asyncio
    async def test_jetbrains_is_not_offered_sign_in_with_an_oidc_session(self) -> None:
        agent = build_agent(FakeOidcSetup(session=True))

        response = await agent.initialize(
            protocol_version=1,
            client_info=Implementation(name="JetBrains.IntelliJ", version="1"),
        )

        assert response.auth_methods == []

    @pytest.mark.asyncio
    async def test_sign_out_clears_the_oidc_session(self) -> None:
        oidc = FakeOidcSetup(session=True)
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys)

        await agent.ext_method("auth/signOut", {})
        status = await agent.ext_method("auth/status", {})

        assert oidc.cleared == 1
        assert keys.removed == 1
        assert status["authenticated"] is False

    @pytest.mark.asyncio
    async def test_sign_out_drops_leftover_dotenv_api_key_without_reviving_api_key_mode(
        self, config_dir: Path
    ) -> None:
        env_file = config_dir / ".env"
        env_file.write_text("MISTRAL_API_KEY=stale-vibe-key\n")
        oidc = FakeOidcSetup(session=True)
        agent = VibeAcpAgent(
            onboarding_context_loader=lambda: asyncio.sleep(
                0, result=OnboardingContext(provider=build_mistral_provider())
            ),
            oidc_setup=oidc,
            browser_opener=RecordingBrowser(),
            oidc_poll_interval=0,
        )

        await agent.ext_method("auth/signOut", {})
        status = await agent.ext_method("auth/status", {})

        assert oidc.cleared == 1
        assert status["authenticated"] is False
        assert status["authState"] == AuthStateKind.SIGNED_OUT.value
        assert read_persisted_auth_mechanism() is None


class TestPersistedOidcWithFlagOff:
    @pytest.mark.asyncio
    async def test_status_and_sign_out_recognize_persisted_oidc_when_flag_is_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        oidc = FakeOidcSetup(session=True)
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys)

        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["authState"] == AuthStateKind.OS_KEYRING.value
        assert status["signOutAvailable"] is True

        await agent.ext_method("auth/signOut", {})
        assert oidc.cleared == 1
        assert keys.removed == 1
        assert read_persisted_auth_mechanism() is None


class TestExplicitEnvApiKeyOverrideWithPersistedOidc:
    @pytest.mark.asyncio
    async def test_explicit_editor_api_key_overrides_persisted_oidc_ephemerally(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An explicit ``MISTRAL_API_KEY`` in the editor's ACP environment
        overrides persisted OIDC ephemerally (VIBE-6326): status reports
        ``process_env`` with sign-out unavailable, sign-out refuses without
        clearing OIDC, ``browser-auth`` no-ops, and ``browser-auth-delegated``
        still uses OIDC rather than minting a Vibe key.
        """
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
        monkeypatch.setenv("MISTRAL_API_KEY", "editor-override-key")
        oidc = FakeOidcSetup(session=True)
        keys = RecordingKeyStore()
        agent = build_agent(
            oidc,
            keys=keys,
            environ_before_dotenv_load={"MISTRAL_API_KEY": "editor-override-key"},
        )

        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["authState"] == AuthStateKind.PROCESS_ENV.value
        assert status["signOutAvailable"] is False

        with pytest.raises(InvalidRequestError, match=AuthStateKind.PROCESS_ENV.value):
            await agent.ext_method("auth/signOut", {})
        assert oidc.cleared == 0
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

        browser_response = await agent.authenticate("browser-auth")
        assert browser_response == AuthenticateResponse()
        assert keys.saved == []

        delegated = await agent.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )
        assert delegated is not None
        assert delegated.field_meta is not None
        assert (
            delegated.field_meta["browser-auth-delegated"]["signInUrl"]
            == AUTHORIZATION_URL
        )
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC


@pytest.mark.usefixtures("api_key_mode")
class TestApiKeyModeAndMigration:
    @pytest.mark.asyncio
    async def test_status_ignores_an_oidc_session(self) -> None:
        agent = build_agent(FakeOidcSetup(session=True))

        response = await agent.ext_method("auth/status", {})

        assert response["authState"] == AuthStateKind.SIGNED_OUT.value

    @pytest.mark.asyncio
    async def test_browser_auth_with_flag_off_still_stores_an_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys, browser_sign_in=MintingBrowserSignIn())

        await agent.authenticate("browser-auth")

        assert keys.saved == ["minted-key"]
        assert oidc.started == []

    @pytest.mark.asyncio
    async def test_browser_auth_with_flag_on_migrates_signed_out_api_key_user_to_oidc(
        self,
    ) -> None:
        """Matches ``vibe --setup``: when OIDC is enabled and unpinned, explicit
        Mistral browser sign-in uses OIDC even if ``auth_mechanism.json`` was
        previously ``api_key`` (e.g. legacy user or returning from custom domain).
        """
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys)

        response = await agent.authenticate("browser-auth", signInTarget="mistral")

        assert response is not None
        assert response.field_meta == {"browser-auth": {"status": "completed"}}
        assert oidc.started == ["attempt-1"]
        assert keys.saved == []
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    @pytest.mark.asyncio
    async def test_returning_from_custom_domain_uses_oidc_when_flag_is_on(self) -> None:
        oidc = FakeOidcSetup()
        settings = RecordingSettings()
        custom_provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://console.acme.internal/api",
        ).model_copy(update={"api_base": "https://api.acme.internal/v1"})
        agent = build_agent(oidc, provider=custom_provider, settings=settings)

        await agent.authenticate("browser-auth", signInTarget="mistral")

        assert oidc.started == ["attempt-1"]
        assert len(settings.saved) == 1
        saved = settings.saved[0].provider
        assert saved.browser_auth_base_url == "https://console.mistral.ai"
        assert saved.api_base == "https://api.mistral.ai/v1"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC


@pytest.mark.usefixtures("oidc_mode")
class TestCustomTenantKeepsApiKeySignIn:
    @pytest.mark.asyncio
    async def test_custom_domain_status_does_not_report_mistral_oidc_session(
        self,
    ) -> None:
        agent = build_agent(
            FakeOidcSetup(session=True),
            provider=build_mistral_provider(
                browser_auth_base_url="https://console.acme.internal",
                browser_auth_api_base_url="https://console.acme.internal/api",
            ),
        )

        response = await agent.ext_method("auth/status", {})

        assert response["authenticated"] is False
        assert response["authState"] == AuthStateKind.SIGNED_OUT.value

    @pytest.mark.asyncio
    async def test_pinned_console_status_does_not_report_mistral_oidc_session(
        self,
    ) -> None:
        oidc = FakeOidcSetup(session=True)
        agent = build_agent(
            oidc,
            pinned_console_url="https://console.acme.internal",
            browser_sign_in=MintingBrowserSignIn(),
        )

        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is False
        assert status["authState"] == AuthStateKind.SIGNED_OUT.value

        init = await agent.initialize(
            protocol_version=1,
            client_info=Implementation(name="JetBrains.IntelliJ", version="1"),
        )
        assert init.auth_methods != []

    @pytest.mark.asyncio
    async def test_custom_domain_signs_in_with_an_api_key(self) -> None:
        oidc = FakeOidcSetup()
        agent = build_agent(oidc, browser_sign_in=MintingBrowserSignIn())

        response = await agent.authenticate(
            "browser-auth-delegated",
            action="start",
            signInTarget="custom",
            domain="console.acme.internal",
        )

        assert response is not None
        assert response.field_meta is not None
        meta = response.field_meta["browser-auth-delegated"]
        assert meta["signInUrl"] == "https://console.acme.internal/vibe/sign-in/p"
        assert oidc.started == []

    @pytest.mark.asyncio
    async def test_pinned_console_signs_in_with_an_api_key(self) -> None:
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(
            oidc,
            keys=keys,
            pinned_console_url="https://console.acme.internal",
            browser_sign_in=MintingBrowserSignIn(),
        )

        await agent.authenticate("browser-auth")

        assert keys.saved == ["minted-key"]
        assert oidc.started == []


@pytest.mark.asyncio
async def test_sign_in_and_sign_out_rebind_credentials_in_place_through_app_server(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, tmp_path: Path
) -> None:
    """Exercise the real ``AppServerOidcSetup`` over ``VibeAcpAgent``'s passive
    app-server host and an already-open ACP session: sign-in switches both the
    passive host and the open session server to CLI OIDC without tearing down
    the passive host connection, and sign-out switches both back.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    (config_dir / ".env").write_text("MISTRAL_API_KEY=initial-key\n", encoding="utf-8")
    stored_session = False

    attempt = SimpleNamespace(
        attempt_id="real-attempt-1",
        authorization_url=AUTHORIZATION_URL,
        status="completed",
        detail=None,
    )
    received_flows: list[str | None] = []

    async def _start(*, flow: str | None = None) -> SimpleNamespace:
        received_flows.append(flow)
        return attempt

    def _poll(attempt_id: str) -> SimpleNamespace:
        nonlocal stored_session
        assert attempt_id == "real-attempt-1"
        stored_session = True
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        return attempt

    async def _clear() -> None:
        nonlocal stored_session
        stored_session = False
        clear_persisted_auth_mechanism()

    fake_service = SimpleNamespace(
        start=_start,
        poll=_poll,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=_clear,
        on_attempt_started=None,
        on_attempt_done=None,
        on_credentials_changed=None,
    )
    monkeypatch.setattr(
        OidcService, "from_env", lambda *, require_flag=True: fake_service
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.has_stored_oidc_session", lambda: stored_session
    )

    agent = VibeAcpAgent(oidc_poll_interval=0)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        # Initial status loads .env and creates the passive host in API-key mode.
        initial_status = await agent.ext_method("auth/status", {})
        assert initial_status["authenticated"] is True
        original_host = agent._passive_host
        assert original_host is not None

        # Open a real ACP session before signing in with OIDC so two live
        # app-server connections exist on the shared LocalHarnessHost.
        created = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        assert created.session_id in agent.sessions
        servers = list(agent._harness_host._servers)
        assert len(servers) == 2
        credentials = agent._harness_host.process_credentials()
        assert all(
            isinstance(
                server.platform_credentials("MISTRAL_API_KEY"),
                ApiKeyPlatformCredentialProvider,
            )
            for server in servers
        )

        # Turn the rollout flag on and sign in through the real app-server OIDC path.
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
        start_resp = await agent.authenticate("browser-auth-delegated", action="start")
        assert received_flows == ["browser"]
        assert start_resp is not None and start_resp.field_meta is not None
        assert (
            start_resp.field_meta["browser-auth-delegated"]["attemptId"]
            == "real-attempt-1"
        )
        assert (
            start_resp.field_meta["browser-auth-delegated"]["signInUrl"]
            == AUTHORIZATION_URL
        )

        complete_resp = await agent.authenticate(
            "browser-auth-delegated", action="complete", attemptId="real-attempt-1"
        )
        assert complete_resp is not None and complete_resp.field_meta is not None
        assert complete_resp.field_meta["browser-auth-delegated"] == {
            "attemptId": "real-attempt-1",
            "status": "completed",
        }

        # Credentials rebound in place across BOTH the passive host and the
        # already-open session server without replacing/closing the passive host.
        assert agent._passive_host is original_host
        assert isinstance(
            credentials("MISTRAL_API_KEY"), CliOidcPlatformCredentialProvider
        )
        assert all(
            isinstance(
                server.platform_credentials("MISTRAL_API_KEY"),
                CliOidcPlatformCredentialProvider,
            )
            for server in servers
        )

        signed_in_status = await agent.ext_method("auth/status", {})
        assert signed_in_status["authenticated"] is True
        assert signed_in_status["authState"] == AuthStateKind.OS_KEYRING.value
        assert signed_in_status["signOutAvailable"] is True

        # Sign out even after the rollout flag turns off: clears persisted OIDC
        # and the leftover .env key, and rebinds both live servers in place,
        # resolving the CLI auth mechanism once off the event loop and
        # invalidating the shared tenant cache once across all live servers.
        import vibe.setup.auth._auth_mechanism as auth_mechanism_module

        real_resolve = auth_mechanism_module.resolve_cli_auth_mechanism
        rebind_resolve_calls = 0
        in_rebind = False

        def _counting_resolve(*args: object, **kwargs: object):
            nonlocal rebind_resolve_calls
            if in_rebind:
                rebind_resolve_calls += 1
            return real_resolve(*args, **kwargs)  # type: ignore[arg-type]

        real_rebind = agent._rebind_credentials

        async def _tracking_rebind() -> None:
            nonlocal in_rebind
            in_rebind = True
            try:
                await real_rebind()
            finally:
                in_rebind = False

        real_invalidate = agent._harness_host.services.oidc_tenants.invalidate
        invalidate_calls = 0

        def _counting_invalidate() -> None:
            nonlocal invalidate_calls
            invalidate_calls += 1
            real_invalidate()

        monkeypatch.setattr(
            auth_mechanism_module, "resolve_cli_auth_mechanism", _counting_resolve
        )
        monkeypatch.setattr(agent._auth, "_on_credentials_changed", _tracking_rebind)
        monkeypatch.setattr(
            agent._harness_host.services.oidc_tenants,
            "invalidate",
            _counting_invalidate,
        )
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
        await agent.ext_method("auth/signOut", {})
        assert rebind_resolve_calls == 1
        assert invalidate_calls == 1
        assert agent._passive_host is original_host
        assert isinstance(
            credentials("MISTRAL_API_KEY"), ApiKeyPlatformCredentialProvider
        )
        assert all(
            isinstance(
                server.platform_credentials("MISTRAL_API_KEY"),
                ApiKeyPlatformCredentialProvider,
            )
            for server in servers
        )
        assert read_persisted_auth_mechanism() is None
        assert (await agent.ext_method("auth/status", {}))["authenticated"] is False
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_sign_out_cancels_in_flight_non_delegated_browser_oidc_attempt(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n", encoding="utf-8")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)

    browser_opened = asyncio.Event()
    signed_out = asyncio.Event()

    class BlockingOidcSetup(FakeOidcSetup):
        async def poll(self, attempt_id: str) -> OidcPoll:
            if not browser_opened.is_set():
                return OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL)
            await signed_out.wait()
            return OidcPoll(status="completed", authorization_url=AUTHORIZATION_URL)

    oidc = BlockingOidcSetup()
    settings = RecordingSettings()

    class EventBrowser(RecordingBrowser):
        def __call__(self, url: str) -> bool:
            browser_opened.set()
            return super().__call__(url)

    provider = build_mistral_provider(
        browser_auth_base_url="https://console.acme.internal",
        browser_auth_api_base_url="https://console.acme.internal/api",
    ).model_copy(update={"api_base": "https://api.acme.internal/v1"})
    agent = build_agent(
        oidc=oidc, provider=provider, settings=settings, browser=EventBrowser()
    )

    auth_task = asyncio.create_task(
        agent.authenticate("browser-auth", signInTarget="mistral")
    )
    await browser_opened.wait()

    await agent.ext_method("auth/signOut", {})
    assert oidc.cancelled == ["attempt-1"]
    signed_out.set()

    with pytest.raises(InternalError, match="cancelled"):
        await auth_task
    assert settings.saved == []


@pytest.mark.asyncio
async def test_malformed_api_base_does_not_crash_status_or_mistral_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    bad_provider = build_mistral_provider(
        browser_auth_base_url="https://console.acme.internal",
        browser_auth_api_base_url="https://console.acme.internal/api",
    ).model_copy(update={"api_base": "https://api.acme.internal:badport/v1"})
    oidc = FakeOidcSetup()
    settings = RecordingSettings()
    agent = build_agent(oidc=oidc, provider=bad_provider, settings=settings)

    status = await agent.ext_method("auth/status", {})
    assert status["authenticated"] is False

    await agent.authenticate("browser-auth", signInTarget="mistral")
    assert oidc.started == ["attempt-1"]
    assert settings.saved[-1].provider.api_base == "https://api.mistral.ai/v1"


@pytest.mark.asyncio
async def test_mistral_target_preserves_custom_api_base_and_vibe_base_url_on_default_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    gateway_provider = build_mistral_provider().model_copy(
        update={"api_base": "https://gateway.acme.internal/v1"}
    )
    settings = RecordingSettings()

    async def context_loader() -> OnboardingContext:
        return OnboardingContext(
            provider=gateway_provider, vibe_base_url="https://chat.acme.internal"
        )

    class MintingBrowserSignIn:
        async def authenticate(self) -> str:
            return "minted-key"

        async def start_attempt(self) -> BrowserSignInAttempt:
            raise AssertionError("not called")

        async def complete_attempt(self, attempt: BrowserSignInAttempt) -> str:
            raise AssertionError("not called")

        async def aclose(self) -> None:
            pass

    keys = RecordingKeyStore()
    agent = VibeAcpAgent(
        onboarding_context_loader=context_loader,
        browser_sign_in_service_factory=lambda _provider: MintingBrowserSignIn(),
        api_key_persister=keys.persist,
        api_key_remover=keys.remove,
        credentials_persister=settings.persist,
        tenant_domain_resolver=_no_tenant_domains,
        oidc_setup=FakeOidcSetup(),
        browser_opener=RecordingBrowser(),
        oidc_poll_interval=0,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)

    await agent.authenticate("browser-auth", signInTarget="mistral")

    assert keys.saved == ["minted-key"]
    assert settings.saved == []


@pytest.mark.asyncio
async def test_sign_out_clears_oidc_after_failed_provider_save_on_custom_console(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    (config_dir / ".env").write_text("MISTRAL_API_KEY=custom-key\n", encoding="utf-8")

    custom_provider = build_mistral_provider(
        browser_auth_base_url="https://console.acme.internal",
        browser_auth_api_base_url="https://console.acme.internal/api",
    ).model_copy(update={"api_base": "https://api.acme.internal/v1"})
    oidc = FakeOidcSetup()

    async def failed_persist(
        _request: ProviderCredentialsPersistRequest,
    ) -> ProviderCredentialsPersistResult:
        return ProviderCredentialsPersistResult(provider=False)

    async def context_loader() -> OnboardingContext:
        return OnboardingContext(provider=custom_provider)

    agent = VibeAcpAgent(
        onboarding_context_loader=context_loader,
        credentials_persister=failed_persist,
        tenant_domain_resolver=_no_tenant_domains,
        oidc_setup=oidc,
        browser_opener=RecordingBrowser(),
        oidc_poll_interval=0,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)

    resp = await agent.authenticate("browser-auth", signInTarget="mistral")
    assert resp is not None and resp.field_meta is not None
    assert resp.field_meta["browser-auth"]["persistProviderResult"] == "failed"
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    await agent.ext_method("auth/signOut", {})

    assert oidc.cleared == 1
    assert read_persisted_auth_mechanism() is None
    assert (await agent.ext_method("auth/status", {}))["authenticated"] is False


@pytest.mark.asyncio
async def test_sign_out_clears_oidc_when_pinned_console_appears_after_oidc_sign_in(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n", encoding="utf-8")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    oidc = FakeOidcSetup(session=True)

    async def context_loader() -> OnboardingContext:
        return OnboardingContext(
            provider=build_mistral_provider(),
            pinned_console_url="https://console.acme.internal",
        )

    agent = VibeAcpAgent(
        onboarding_context_loader=context_loader,
        oidc_setup=oidc,
        browser_opener=RecordingBrowser(),
        oidc_poll_interval=0,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)

    await agent.ext_method("auth/signOut", {})

    assert oidc.cleared == 1
    assert read_persisted_auth_mechanism() is None
    assert (await agent.ext_method("auth/status", {}))["authenticated"] is False
