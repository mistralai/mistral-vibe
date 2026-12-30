from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from acp.schema import AuthenticateResponse, ClientCapabilities, Implementation
from keyring.errors import KeyringError, NoKeyringError
from pydantic import SecretStr
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import SessionStarter, VibeAcpAgent
from vibe.acp.exceptions import InternalError, InvalidRequestError
from vibe.acp.oidc_setup import OidcPoll, OidcSetupError
from vibe.core.config import ProviderConfig
from vibe.core.paths import AUTH_MECHANISM_FILE, OIDC_TOKENS_FILE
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
from vibe.setup.auth._oidc_client import DeviceAuthorization, OidcClient, OidcMetadata
from vibe.setup.auth._oidc_config import OidcConfig, OidcFlowPreference
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
from vibe.setup.auth._oidc_service import OidcService
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
)
from vibe.setup.auth.onboarding_context import OnboardingContext

AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?client_id=vibe-cli&state=s"
DEVICE_VERIFICATION_URI = "https://auth.mistral.ai/device"
DEVICE_USER_CODE = "ABCD-1234"
DEVICE_VERIFICATION_URI_COMPLETE = (
    f"{DEVICE_VERIFICATION_URI}?user_code={DEVICE_USER_CODE}"
)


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
        self.started_flows: list[OidcFlowPreference | None] = []
        self.started_delegated: list[bool] = []
        self.cancelled: list[str] = []
        self.cleared = 0

    async def start(
        self, *, flow: OidcFlowPreference | None = None, delegated: bool = False
    ) -> str:
        attempt_id = f"attempt-{len(self.started) + 1}"
        self.started.append(attempt_id)
        self.started_flows.append(flow)
        self.started_delegated.append(delegated)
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

    async def has_any_stored_session(self) -> bool:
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
    session_starter: SessionStarter | None = None,
    provider: ProviderConfig | None = None,
    pinned_console_url: str | None = None,
    keys: RecordingKeyStore | None = None,
    use_real_api_key_remover: bool = False,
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
        session_starter=session_starter,
        onboarding_context_loader=context_loader,
        browser_sign_in_service_factory=lambda _provider: service,
        api_key_persister=keys.persist,
        api_key_remover=None if use_real_api_key_remover else keys.remove,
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
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    write_persisted_auth_mechanism(AuthMechanism.OIDC)


@pytest.fixture
def api_key_mode(monkeypatch: pytest.MonkeyPatch) -> None:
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
        assert oidc.started_flows == ["browser"]
        assert oidc.started_delegated == [False]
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
        assert oidc.started_flows == ["auto"]
        assert oidc.started_delegated == [True]
        assert meta["attemptId"] == "attempt-1"
        assert meta["signInUrl"] == AUTHORIZATION_URL
        assert meta["flow"] == "browser"
        assert "userCode" not in meta
        assert "verificationUri" not in meta
        assert "verificationUriComplete" not in meta
        assert meta["expiresAt"].endswith("Z")
        assert browser.urls == []

    @pytest.mark.asyncio
    async def test_start_and_complete_device_flow_with_verification_uri_complete(
        self,
    ) -> None:
        oidc = FakeOidcSetup(
            polls=[
                OidcPoll(status="waiting"),
                OidcPoll(
                    status="waiting",
                    verification_uri=DEVICE_VERIFICATION_URI,
                    verification_uri_complete=DEVICE_VERIFICATION_URI_COMPLETE,
                    user_code=DEVICE_USER_CODE,
                    expires_in=900,
                ),
                OidcPoll(
                    status="completed",
                    verification_uri=DEVICE_VERIFICATION_URI,
                    verification_uri_complete=DEVICE_VERIFICATION_URI_COMPLETE,
                    user_code=DEVICE_USER_CODE,
                    expires_in=900,
                ),
            ]
        )
        browser = RecordingBrowser()
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys, browser=browser)

        before = datetime.now(UTC)
        start = await agent.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        assert start is not None and start.field_meta is not None
        meta = start.field_meta["browser-auth-delegated"]
        assert oidc.started_flows == ["auto"]
        assert oidc.started_delegated == [True]
        assert meta["attemptId"] == "attempt-1"
        assert meta["signInUrl"] == DEVICE_VERIFICATION_URI_COMPLETE
        assert meta["flow"] == "device"
        assert meta["userCode"] == DEVICE_USER_CODE
        assert meta["verificationUri"] == DEVICE_VERIFICATION_URI
        assert meta["verificationUriComplete"] == DEVICE_VERIFICATION_URI_COMPLETE
        expires_at = datetime.fromisoformat(meta["expiresAt"])
        assert expires_at >= before + timedelta(seconds=895)
        assert browser.urls == []

        complete = await agent.authenticate(
            "browser-auth-delegated", action="complete", attemptId="attempt-1"
        )
        assert complete is not None
        assert complete.field_meta == {
            "browser-auth-delegated": {"attemptId": "attempt-1", "status": "completed"}
        }
        assert keys.saved == []
        assert oidc.session

    @pytest.mark.asyncio
    async def test_start_device_flow_falls_back_to_verification_uri_when_complete_absent(
        self,
    ) -> None:
        oidc = FakeOidcSetup(
            polls=[
                OidcPoll(
                    status="waiting",
                    verification_uri=DEVICE_VERIFICATION_URI,
                    verification_uri_complete=None,
                    user_code=DEVICE_USER_CODE,
                    expires_in=600,
                )
            ]
        )
        agent = build_agent(oidc)

        start = await agent.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        assert start is not None and start.field_meta is not None
        meta = start.field_meta["browser-auth-delegated"]
        assert meta["signInUrl"] == DEVICE_VERIFICATION_URI
        assert meta["flow"] == "device"
        assert meta["userCode"] == DEVICE_USER_CODE
        assert meta["verificationUri"] == DEVICE_VERIFICATION_URI
        assert "verificationUriComplete" not in meta

    def test_oidc_poll_treats_empty_urls_as_missing(self) -> None:
        poll = OidcPoll(status="waiting", verification_uri="")
        assert poll.sign_in_url is None
        assert poll.flow is None

    @pytest.mark.asyncio
    async def test_start_device_flow_omits_empty_optional_fields(self) -> None:
        oidc = FakeOidcSetup(
            polls=[
                OidcPoll(
                    status="waiting",
                    verification_uri=DEVICE_VERIFICATION_URI,
                    verification_uri_complete="",
                    user_code="",
                    expires_in=600,
                )
            ]
        )
        agent = build_agent(oidc)

        start = await agent.authenticate("browser-auth-delegated", action="start")

        assert start is not None and start.field_meta is not None
        meta = start.field_meta["browser-auth-delegated"]
        assert meta["signInUrl"] == DEVICE_VERIFICATION_URI
        assert meta["flow"] == "device"
        assert meta["verificationUri"] == DEVICE_VERIFICATION_URI
        assert "userCode" not in meta
        assert "verificationUriComplete" not in meta

    @pytest.mark.asyncio
    async def test_delegated_forwards_auto_delegated_flag(self) -> None:
        oidc = FakeOidcSetup()
        agent = build_agent(oidc)
        await agent.authenticate(
            "browser-auth-delegated", action="start", signInTarget="mistral"
        )

        assert oidc.started_flows == ["auto"]
        assert oidc.started_delegated == [True]

    @pytest.mark.asyncio
    async def test_complete_surfaces_device_flow_expiry_and_cancels(self) -> None:
        oidc = FakeOidcSetup(
            polls=[
                OidcPoll(
                    status="waiting",
                    verification_uri=DEVICE_VERIFICATION_URI,
                    verification_uri_complete=DEVICE_VERIFICATION_URI_COMPLETE,
                    user_code=DEVICE_USER_CODE,
                    expires_in=900,
                ),
                OidcPoll(
                    status="failed", detail="OIDC device code expired; retry sign-in"
                ),
            ]
        )
        agent = build_agent(oidc)
        await agent.authenticate("browser-auth-delegated", action="start")

        with pytest.raises(
            InvalidRequestError, match="OIDC device code expired; retry sign-in"
        ):
            await agent.authenticate(
                "browser-auth-delegated", action="complete", attemptId="attempt-1"
            )
        assert oidc.cancelled == ["attempt-1"]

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
    async def test_status_reports_cli_oidc_when_client_opts_in(self) -> None:
        agent = build_agent(FakeOidcSetup(session=True))
        await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )

        response = await agent.ext_method("auth/status", {})

        assert response["authenticated"] is True
        assert response["authState"] == AuthStateKind.CLI_OIDC.value
        assert response["signOutAvailable"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "field_meta",
        [{}, {"auth-status-cli-oidc": False}, {"auth-status-cli-oidc": "true"}],
    )
    async def test_status_falls_back_to_os_keyring_for_older_clients(
        self, field_meta: dict[str, object]
    ) -> None:
        agent = build_agent(FakeOidcSetup(session=True))
        await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(field_meta=field_meta),
        )

        response = await agent.ext_method("auth/status", {})

        assert response["authenticated"] is True
        assert response["authState"] == AuthStateKind.OS_KEYRING.value
        assert response["signOutAvailable"] is True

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
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
        oidc = FakeOidcSetup(session=True)
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys)

        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["authState"] == AuthStateKind.OS_KEYRING.value
        assert status["signOutAvailable"] is True

        await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )
        opted_in_status = await agent.ext_method("auth/status", {})
        assert opted_in_status["authenticated"] is True
        assert opted_in_status["authState"] == AuthStateKind.CLI_OIDC.value
        assert opted_in_status["signOutAvailable"] is True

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
        await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )

        response = await agent.ext_method("auth/status", {})

        assert response["authState"] == AuthStateKind.SIGNED_OUT.value

    @pytest.mark.asyncio
    async def test_non_oidc_status_is_unchanged_when_cli_oidc_capability_opted_in(
        self, config_dir: Path
    ) -> None:
        (config_dir / ".env").write_text("MISTRAL_API_KEY=file-key\n")
        agent = build_agent(FakeOidcSetup(session=True))
        await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )

        response = await agent.ext_method("auth/status", {})

        assert response["authenticated"] is True
        assert response["authState"] == AuthStateKind.VIBE_HOME_ENV_FILE.value
        assert response["signOutAvailable"] is True

    @pytest.mark.asyncio
    async def test_browser_auth_migrates_signed_out_api_key_user_to_oidc(self) -> None:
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


class TestApiKeySignOutClearsAuthMechanism:
    @pytest.mark.asyncio
    async def test_api_key_sign_out_clears_auth_mechanism_and_relogin_uses_oidc(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(oidc, keys=keys, use_real_api_key_remover=True)
        try:
            await agent._host_resources()
            assert isinstance(
                agent._harness_host.process_credentials()("MISTRAL_API_KEY"),
                ApiKeyPlatformCredentialProvider,
            )

            initial_status = await agent.ext_method("auth/status", {})
            assert initial_status["authenticated"] is True
            assert initial_status["authState"] == AuthStateKind.VIBE_HOME_ENV_FILE.value
            assert await agent._auth.signs_in_with_oidc() is False

            await agent.ext_method("auth/signOut", {})

            assert oidc.cleared == 0
            assert not AUTH_MECHANISM_FILE.path.exists()
            assert read_persisted_auth_mechanism() is None
            assert await agent._auth.signs_in_with_oidc() is True
            assert isinstance(
                agent._harness_host.process_credentials()("MISTRAL_API_KEY"),
                CliOidcPlatformCredentialProvider,
            )
            status = await agent.ext_method("auth/status", {})
            assert status["authenticated"] is False
            assert status["authState"] == AuthStateKind.SIGNED_OUT.value

            init = await agent.initialize(
                protocol_version=1,
                client_capabilities=ClientCapabilities(
                    field_meta={"terminal-auth": True}
                ),
            )
            assert init.auth_methods is not None
            terminal = next(m for m in init.auth_methods if m.id == "vibe-setup")
            assert terminal.name == "Sign in to Mistral"

            response = await agent.authenticate("browser-auth")
            assert response is not None
            assert response.field_meta == {"browser-auth": {"status": "completed"}}
            assert oidc.started == ["attempt-1"]
            assert keys.saved == []
            assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
            signed_in = await agent.ext_method("auth/status", {})
            assert signed_in["authenticated"] is True
            assert signed_in["authState"] == AuthStateKind.OS_KEYRING.value
        finally:
            await agent.close()

    @pytest.mark.asyncio
    async def test_failed_key_removal_preserves_persisted_auth_mechanism(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        class FailingKeyStore(RecordingKeyStore):
            def remove(self, provider: ProviderConfig) -> None:
                del provider
                raise KeyringError("keyring delete failed")

        oidc = FakeOidcSetup(session=True)
        agent = build_agent(oidc, keys=FailingKeyStore())

        with pytest.raises(InternalError, match="Failed to sign out"):
            await agent.ext_method("auth/signOut", {})

        assert oidc.cleared == 0
        assert AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

    @pytest.mark.asyncio
    async def test_api_key_sign_out_clears_dormant_oidc_session_without_reviving_it(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup(session=True)
        keys = RecordingKeyStore()
        agent = build_agent(
            oidc,
            keys=keys,
            use_real_api_key_remover=True,
            browser_sign_in=MintingBrowserSignIn(),
        )

        await agent.ext_method("auth/signOut", {})

        assert oidc.cleared == 1
        assert oidc.session is False
        assert not AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is None
        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is False
        assert status["authState"] == AuthStateKind.SIGNED_OUT.value

        await agent.authenticate("browser-auth")
        assert oidc.started == ["attempt-1"]
        assert keys.saved == []

    @pytest.mark.asyncio
    async def test_failed_dormant_oidc_clear_preserves_api_key_pin_without_reviving_oidc(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        class FailingClearOidcSetup(FakeOidcSetup):
            async def clear(self) -> None:
                raise OidcSetupError("keyring locked")

        oidc = FailingClearOidcSetup(session=True)
        agent = build_agent(oidc, use_real_api_key_remover=True)

        with pytest.raises(InternalError, match="Failed to sign out"):
            await agent.ext_method("auth/signOut", {})

        assert AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
        # Because the api_key pin stayed intact, the uncleared dormant OIDC
        # session must not be revived as signed in.
        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is False
        assert status["authState"] == AuthStateKind.SIGNED_OUT.value

    @pytest.mark.asyncio
    async def test_api_key_sign_out_clears_dormant_oidc_through_real_app_server(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
        from vibe.setup.auth._oidc_runtime import has_stored_oidc_session

        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env()
        backend = FakeKeyring()
        backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="dormant-user",
            access_token=SecretStr("access"),
            refresh_token=None,
            id_token=SecretStr("id-token"),
            expires_at=time.time() + 3600,
        ).model_dump_json()
        keyring.set_keyring(backend)
        clear_oidc_token_cache()

        assert has_stored_oidc_session() is True

        agent = VibeAcpAgent(oidc_poll_interval=0)
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)
        try:
            await agent.ext_method("auth/signOut", {})

            assert has_stored_oidc_session() is False
            assert not AUTH_MECHANISM_FILE.path.exists()
            assert read_persisted_auth_mechanism() is None
            status = await agent.ext_method("auth/status", {})
            assert status["authenticated"] is False
            assert status["authState"] == AuthStateKind.SIGNED_OUT.value
        finally:
            await agent.close()

    @pytest.mark.asyncio
    async def test_unreadable_keyring_during_sign_out_fails_and_keeps_api_key_pin(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env()
        stored_bundle = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="dormant-user",
            access_token=SecretStr("access"),
            refresh_token=None,
            id_token=SecretStr("id-token"),
            expires_at=time.time() + 3600,
        ).model_dump_json()

        locked_backend = FakeKeyring(error=KeyringError("keychain locked"))
        locked_backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = (
            stored_bundle
        )
        keyring.set_keyring(locked_backend)
        clear_oidc_token_cache()

        agent = VibeAcpAgent(oidc_poll_interval=0)
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)
        try:
            with pytest.raises(InternalError, match="Failed to sign out"):
                await agent.ext_method("auth/signOut", {})

            assert AUTH_MECHANISM_FILE.path.exists()
            assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
            assert (
                "ai.mistral.vibe.oidc",
                "cli-oidc:v1:tokens",
            ) in locked_backend.store

            # Once the keyring unlocks, auth_mechanism.json keeps api_key pinned
            # so the uncleared dormant OIDC bundle does not silently revive.
            unlocked_backend = FakeKeyring()
            unlocked_backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = (
                stored_bundle
            )
            keyring.set_keyring(unlocked_backend)
            clear_oidc_token_cache()

            status = await agent.ext_method("auth/status", {})
            assert status["authenticated"] is False
            assert status["authState"] == AuthStateKind.SIGNED_OUT.value
        finally:
            await agent.close()

    @pytest.mark.asyncio
    async def test_api_key_sign_out_with_skip_keyring_sign_out_escapes_broken_keyring_and_clears_working_keyring(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
        from vibe.utils.keyring import (
            SKIP_KEYRING_SIGN_OUT_ENV_VAR,
            set_api_key_in_keyring,
        )

        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

        config = OidcConfig.from_env()
        stored_bundle = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="dormant-user",
            access_token=SecretStr("access"),
            refresh_token=None,
            id_token=SecretStr("id-token"),
            expires_at=time.time() + 3600,
        ).model_dump_json()

        # 1. Broken keyring: API-key sign-out clears .env and auth_mechanism.json.
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        broken_backend = FakeKeyring(error=KeyringError("keychain unavailable"))
        keyring.set_keyring(broken_backend)
        clear_oidc_token_cache()

        agent = VibeAcpAgent(oidc_poll_interval=0)
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)
        try:
            await agent.ext_method("auth/signOut", {})
            assert not AUTH_MECHANISM_FILE.path.exists()
            assert "MISTRAL_API_KEY" not in (config_dir / ".env").read_text()
        finally:
            await agent.close()

        # 2. Working keyring: VIBE_SKIP_KEYRING_SIGN_OUT=1 still deletes both
        #    the keyring API key and the dormant keyring OIDC bundle.
        working_backend = FakeKeyring()
        keyring.set_keyring(working_backend)
        set_api_key_in_keyring("MISTRAL_API_KEY", "sk-keyring")
        working_backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = (
            stored_bundle
        )
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        clear_oidc_token_cache()

        agent2 = VibeAcpAgent(oidc_poll_interval=0)
        client2 = FakeClient()
        agent2.on_connect(client2)
        client2.on_connect(agent2)
        try:
            await agent2.ext_method("auth/signOut", {})
            assert not AUTH_MECHANISM_FILE.path.exists()
            assert working_backend.store == {}
        finally:
            await agent2.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mismatch",
        [
            {"issuer": "https://other-issuer.example"},
            {"client_id": "other-client"},
            {"audience": "https://other-audience.example"},
        ],
        ids=["issuer", "client_id", "audience"],
    )
    async def test_api_key_sign_out_clears_dormant_oidc_for_other_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config_dir: Path,
        mismatch: dict[str, str],
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env()
        tokens = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="dormant-other-user",
            access_token=SecretStr("access"),
            refresh_token=None,
            id_token=SecretStr("id-token"),
            expires_at=time.time() + 3600,
        ).model_copy(update=mismatch)
        backend = FakeKeyring()
        backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = (
            tokens.model_dump_json()
        )
        keyring.set_keyring(backend)
        clear_oidc_token_cache()

        agent = VibeAcpAgent(oidc_poll_interval=0)
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)
        try:
            await agent.ext_method("auth/signOut", {})

            assert ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens") not in backend.store
            assert not AUTH_MECHANISM_FILE.path.exists()
            assert read_persisted_auth_mechanism() is None
            status = await agent.ext_method("auth/status", {})
            assert status["authenticated"] is False
            assert status["authState"] == AuthStateKind.SIGNED_OUT.value
        finally:
            await agent.close()

    @pytest.mark.asyncio
    async def test_api_key_sign_out_with_cleanly_empty_keyring_skips_oidc_clear(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.acp.oidc_setup import AppServerOidcSetup
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        backend = FakeKeyring()
        keyring.set_keyring(backend)
        clear_oidc_token_cache()

        clear_calls = 0

        async def _unexpected_clear(self: AppServerOidcSetup) -> None:
            nonlocal clear_calls
            clear_calls += 1

        monkeypatch.setattr(AppServerOidcSetup, "clear", _unexpected_clear)

        agent = VibeAcpAgent(oidc_poll_interval=0)
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)
        try:
            await agent.ext_method("auth/signOut", {})

            assert clear_calls == 0
            assert not AUTH_MECHANISM_FILE.path.exists()
            assert read_persisted_auth_mechanism() is None
        finally:
            await agent.close()

    @pytest.mark.asyncio
    async def test_invalid_oidc_config_with_dormant_bundle_fails_and_keeps_pin(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env()
        backend = FakeKeyring()
        backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="dormant-user",
            access_token=SecretStr("access"),
            refresh_token=None,
            id_token=SecretStr("id-token"),
            expires_at=time.time() + 3600,
        ).model_dump_json()
        keyring.set_keyring(backend)
        clear_oidc_token_cache()

        # Invalid issuer triggers OidcError when setup/oidc-clear runs.
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "http://insecure-issuer.example")

        agent = VibeAcpAgent(oidc_poll_interval=0)
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)
        try:
            with pytest.raises(InternalError, match="Failed to sign out"):
                await agent.ext_method("auth/signOut", {})

            assert AUTH_MECHANISM_FILE.path.exists()
            assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY
            assert ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens") in backend.store
        finally:
            await agent.close()

    @pytest.mark.asyncio
    async def test_failed_auth_mechanism_deletion_raises_internal_error(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        real_unlink = Path.unlink

        def _fail_mechanism_unlink(self: Path, *args: object, **kwargs: object) -> None:
            if self == AUTH_MECHANISM_FILE.path:
                raise PermissionError("read-only filesystem")
            real_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "unlink", _fail_mechanism_unlink)

        agent = build_agent(FakeOidcSetup(), use_real_api_key_remover=True)

        with pytest.raises(InternalError, match="Failed to sign out"):
            await agent.ext_method("auth/signOut", {})

        assert AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

    @pytest.mark.asyncio
    async def test_logout_rpc_clears_api_key_auth_mechanism(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        agent = build_agent(FakeOidcSetup(), use_real_api_key_remover=True)

        await agent.logout()

        assert not AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is None
        assert await agent._auth.signs_in_with_oidc() is True

    @pytest.mark.asyncio
    async def test_process_env_override_refuses_sign_out_and_keeps_auth_mechanism(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MISTRAL_API_KEY", "shell-override-key")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        agent = build_agent(
            FakeOidcSetup(),
            use_real_api_key_remover=True,
            environ_before_dotenv_load={"MISTRAL_API_KEY": "shell-override-key"},
        )

        with pytest.raises(InvalidRequestError, match=AuthStateKind.PROCESS_ENV.value):
            await agent.ext_method("auth/signOut", {})

        assert AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

    @pytest.mark.asyncio
    async def test_third_party_provider_sign_out_preserves_mistral_auth_mechanism(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        (config_dir / ".env").write_text("OPENAI_API_KEY=sk-openai\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        third_party = ProviderConfig(
            name="openai",
            api_base="https://api.openai.com/v1",
            api_key_env_var="OPENAI_API_KEY",
            backend=Backend.GENERIC,
        )
        agent = build_agent(
            FakeOidcSetup(), provider=third_party, use_real_api_key_remover=True
        )

        with pytest.raises(
            InvalidRequestError, match=AuthStateKind.UNSUPPORTED_PROVIDER.value
        ):
            await agent.ext_method("auth/signOut", {})

        assert AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mechanism", [AuthMechanism.API_KEY, AuthMechanism.OIDC])
    async def test_generic_provider_reusing_mistral_env_key_does_not_wipe_auth_mechanism(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config_dir: Path,
        mechanism: AuthMechanism,
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=proxy-key\n")
        write_persisted_auth_mechanism(mechanism)

        generic_proxy = ProviderConfig(
            name="custom-proxy",
            api_base="https://proxy.example/v1",
            api_key_env_var="MISTRAL_API_KEY",
            backend=Backend.GENERIC,
        )
        oidc = FakeOidcSetup(session=mechanism is AuthMechanism.OIDC)
        agent = build_agent(oidc, provider=generic_proxy, use_real_api_key_remover=True)

        await agent.ext_method("auth/signOut", {})

        assert oidc.cleared == 0
        assert AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is mechanism

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "provider",
        [
            pytest.param(
                build_mistral_provider(
                    browser_auth_base_url="https://console.acme.internal",
                    browser_auth_api_base_url="https://console.acme.internal/api",
                ).model_copy(update={"api_base": "https://api.acme.internal/v1"}),
                id="custom-domain",
            ),
            pytest.param(
                build_mistral_provider().model_copy(
                    update={"api_base": "https://api.ap.mistral.ai/v1"}
                ),
                id="unsupported-regional-mistral",
            ),
        ],
    )
    async def test_custom_and_unsupported_regional_providers_clear_mechanism_but_relogin_via_api_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config_dir: Path,
        provider: ProviderConfig,
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(
            oidc,
            provider=provider,
            keys=keys,
            use_real_api_key_remover=True,
            browser_sign_in=MintingBrowserSignIn(),
        )

        await agent.ext_method("auth/signOut", {})
        assert not AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is None

        await agent.authenticate("browser-auth")
        assert keys.saved == ["minted-key"]
        assert oidc.started == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "api_base", ["https://api.eu.mistral.ai/v1", "https://api.us.mistral.ai/v1"]
    )
    async def test_supported_regional_providers_clear_mechanism_and_relogin_via_oidc(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, api_base: str
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        provider = build_mistral_provider().model_copy(update={"api_base": api_base})
        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(
            oidc,
            provider=provider,
            keys=keys,
            use_real_api_key_remover=True,
            browser_sign_in=MintingBrowserSignIn(),
        )

        await agent.ext_method("auth/signOut", {})
        assert not AUTH_MECHANISM_FILE.path.exists()
        assert read_persisted_auth_mechanism() is None

        await agent.authenticate("browser-auth")
        assert keys.saved == []
        assert len(oidc.started) == 1

    @pytest.mark.asyncio
    async def test_oidc_sign_out_does_not_redundantly_clear_auth_mechanism(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        write_persisted_auth_mechanism(AuthMechanism.OIDC)

        clear_calls = 0

        def _spy_clear(**kwargs: object) -> None:
            nonlocal clear_calls
            clear_calls += 1
            clear_persisted_auth_mechanism(**kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr("vibe.acp.auth.clear_persisted_auth_mechanism", _spy_clear)
        oidc = FakeOidcSetup(session=True)
        agent = build_agent(oidc, use_real_api_key_remover=True)

        await agent.ext_method("auth/signOut", {})

        assert oidc.cleared == 1
        assert clear_calls == 0
        assert read_persisted_auth_mechanism() is None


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
    (config_dir / ".env").write_text("MISTRAL_API_KEY=initial-key\n", encoding="utf-8")
    stored_session = False

    attempt = SimpleNamespace(
        attempt_id="real-attempt-1",
        authorization_url=AUTHORIZATION_URL,
        status="completed",
        detail=None,
        storage_notice=None,
    )
    received_starts: list[tuple[str | None, bool]] = []

    async def _start(
        *, flow: str | None = None, delegated: bool = False
    ) -> SimpleNamespace:
        received_starts.append((flow, delegated))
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
    monkeypatch.setattr(OidcService, "from_env", lambda: fake_service)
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
        start_resp = await agent.authenticate("browser-auth-delegated", action="start")
        assert received_starts == [("auto", True)]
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
        monkeypatch.setenv("VIBE_AUTH_MECHANISM", "api_key")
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
@pytest.mark.parametrize(
    "domain",
    [
        "https://console.mistral.ai",
        "https://CONSOLE.MISTRAL.AI:443",
        "CONSOLE.MISTRAL.AI",
    ],
)
async def test_custom_target_with_default_mistral_console_switches_to_oidc_and_resets_api_base(
    monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    custom_provider = build_mistral_provider(
        browser_auth_base_url="https://console.acme.internal",
        browser_auth_api_base_url="https://console.acme.internal/api",
    ).model_copy(update={"api_base": "https://api.acme.internal/v1"})
    oidc = FakeOidcSetup()
    settings = RecordingSettings()
    agent = build_agent(oidc=oidc, provider=custom_provider, settings=settings)

    await agent.authenticate("browser-auth", signInTarget="custom", domain=domain)
    assert oidc.started == ["attempt-1"]
    assert settings.saved[-1].provider.api_base == "https://api.mistral.ai/v1"
    assert (
        settings.saved[-1].provider.browser_auth_base_url
        == "https://console.mistral.ai"
    )
    assert (
        settings.saved[-1].provider.browser_auth_api_base_url
        == "https://console.mistral.ai/api"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_base", "configured_api", "auth_kwargs", "expect_saved"),
    [
        (
            "https://console.mistral.ai",
            "https://console.mistral.ai/api",
            {"signInTarget": "mistral"},
            False,
        ),
        (
            "https://console.mistral.ai",
            "https://console.mistral.ai/api",
            {"signInTarget": "custom", "domain": "https://CONSOLE.MISTRAL.AI:443"},
            False,
        ),
        (
            "https://console.mistral.ai",
            "https://console.mistral.ai/api",
            {"signInTarget": "custom", "domain": "HTTPS://CONSOLE.MISTRAL.AI:443/"},
            False,
        ),
        (
            "https://console.mistral.ai",
            "https://console.mistral.ai/api",
            {"signInTarget": "custom", "domain": "CONSOLE.MISTRAL.AI"},
            False,
        ),
        (
            "https://CONSOLE.MISTRAL.AI:443/",
            "HTTPS://CONSOLE.MISTRAL.AI:443/api/",
            {"signInTarget": "mistral"},
            True,
        ),
    ],
)
async def test_mistral_target_preserves_custom_api_base_and_vibe_base_url_on_default_console(
    monkeypatch: pytest.MonkeyPatch,
    configured_base: str,
    configured_api: str,
    auth_kwargs: dict[str, str],
    expect_saved: bool,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    gateway_provider = build_mistral_provider(
        browser_auth_base_url=configured_base, browser_auth_api_base_url=configured_api
    ).model_copy(update={"api_base": "https://gateway.acme.internal/v1"})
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
    oidc = FakeOidcSetup()
    agent = VibeAcpAgent(
        onboarding_context_loader=context_loader,
        browser_sign_in_service_factory=lambda _provider: MintingBrowserSignIn(),
        api_key_persister=keys.persist,
        api_key_remover=keys.remove,
        credentials_persister=settings.persist,
        tenant_domain_resolver=_no_tenant_domains,
        oidc_setup=oidc,
        browser_opener=RecordingBrowser(),
        oidc_poll_interval=0,
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)

    await agent.authenticate("browser-auth", **auth_kwargs)

    assert oidc.started == []
    assert keys.saved == ["minted-key"]
    if expect_saved:
        assert len(settings.saved) == 1
        assert settings.saved[0].provider.api_base == "https://gateway.acme.internal/v1"
        assert (
            settings.saved[0].provider.browser_auth_base_url
            == "https://console.mistral.ai"
        )
        assert settings.saved[0].vibe_base_url is None
    else:
        assert settings.saved == []


@pytest.mark.asyncio
async def test_sign_out_clears_oidc_after_failed_provider_save_on_custom_console(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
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


@pytest.mark.asyncio
async def test_terminal_invalid_grant_clears_session_so_acp_status_and_authenticate_recover(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    """When refresh fails with terminal ``invalid_grant``, clearing the dead
    stored OIDC tokens (while keeping ``auth_mechanism.json = oidc``) makes
    ACP ``auth/status`` report signed out and ``authenticate`` launch a fresh
    OIDC sign-in instead of returning a no-op ``AuthenticateResponse()``.
    """
    import time

    from authlib.integrations.httpx_client import AsyncOAuth2Client
    import httpx2
    from pydantic import SecretStr

    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )
    from vibe.setup.auth._oidc_runtime import has_stored_oidc_session
    from vibe.setup.auth._oidc_service import OidcService

    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n", encoding="utf-8")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    clear_oidc_token_cache()

    config = OidcConfig.from_env()
    dead_tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="sub-expired",
        access_token=SecretStr("expired-access"),
        refresh_token=SecretStr("revoked-refresh"),
        id_token=SecretStr("expired-id"),
        expires_at=time.time() - 60,
        id_token_expires_at=time.time() - 60,
        session_id="sess-expired",
    )
    store = OidcCredentialStore()
    await store.save(dead_tokens)
    assert has_stored_oidc_session() is True

    def _reply(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": config.issuer,
                    "authorization_endpoint": f"{config.issuer}/authorize",
                    "token_endpoint": f"{config.issuer}/token",
                    "jwks_uri": f"{config.issuer}/jwks",
                },
            )
        if request.url.path == "/token":
            return httpx2.Response(
                400, json={"error": "invalid_grant", "error_description": "revoked"}
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    oidc_client = OidcClient(config)
    monkeypatch.setattr(
        oidc_client,
        "session",
        lambda: AsyncOAuth2Client(
            client_id=config.client_id,
            token_endpoint_auth_method="none",
            transport=httpx2.MockTransport(_reply),
        ),
    )
    service = OidcService(oidc_client, store)

    with pytest.raises(OidcError, match="re-login required: refresh token rejected"):
        await service.access_tokens()

    assert has_stored_oidc_session() is False
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    class _RuntimeSessionOidcSetup(FakeOidcSetup):
        async def has_session(self) -> bool:
            return has_stored_oidc_session()

    oidc = _RuntimeSessionOidcSetup()
    browser = RecordingBrowser()

    async def context_loader() -> OnboardingContext:
        return OnboardingContext(provider=build_mistral_provider())

    agent = VibeAcpAgent(
        onboarding_context_loader=context_loader,
        oidc_setup=oidc,
        browser_opener=browser,
        oidc_poll_interval=0,
    )
    acp_client = FakeClient()
    agent.on_connect(acp_client)
    acp_client.on_connect(agent)

    status = await agent.ext_method("auth/status", {})
    assert status["authenticated"] is False

    resp = await agent.authenticate("browser-auth")
    assert resp is not None and resp.field_meta is not None
    assert resp.field_meta["browser-auth"]["status"] == "completed"
    assert oidc.started == ["attempt-1"]
    assert browser.urls == [AUTHORIZATION_URL]


@pytest.mark.asyncio
async def test_delegated_device_flow_end_to_end_without_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remote-SSH delegated sign-in runs RFC 8628 device flow through the real
    ``AppServerOidcSetup`` + ``OidcService`` + keyring-less file token store,
    then reports signed-in status and signs out cleanly without an OS keyring.
    """
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 50000 10.0.0.2 22")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("VIBE_TOKEN_STORE", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)

    def _no_keyring(_env_key: str) -> None:
        raise NoKeyringError("no keyring")

    monkeypatch.setattr(
        "vibe.setup.auth.api_key_persistence.delete_api_key_from_keyring", _no_keyring
    )

    real_sleep = asyncio.sleep

    async def _fast_sleep(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("vibe.setup.auth._oidc_service.asyncio.sleep", _fast_sleep)

    config = OidcConfig.from_env()
    metadata = OidcMetadata(
        issuer=config.issuer,
        authorization_endpoint=f"{config.issuer}/authorize",
        token_endpoint=f"{config.issuer}/token",
        jwks_uri=f"{config.issuer}/jwks",
        device_authorization_endpoint=f"{config.issuer}/device_authorization",
    )
    now = datetime.now(UTC).timestamp()
    expected_tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="ssh-user-1",
        access_token=SecretStr("device-access-token"),
        id_token=SecretStr("device-id-token"),
        refresh_token=SecretStr("device-refresh-token"),
        expires_at=now + 3600,
        id_token_expires_at=now + 3600,
    )

    class StubDeviceClient(OidcClient):
        def session(self):  # type: ignore[override]
            return SimpleNamespace(aclose=AsyncMock())

        async def discover(self, session):  # type: ignore[override]
            del session
            return metadata

        async def request_device_authorization(self, session, metadata):  # type: ignore[override]
            del session, metadata
            return DeviceAuthorization(
                device_code=SecretStr("dev-code-1"),
                user_code=DEVICE_USER_CODE,
                verification_uri=DEVICE_VERIFICATION_URI,
                verification_uri_complete=DEVICE_VERIFICATION_URI_COMPLETE,
                expires_in=900,
                interval=5.0,
            )

        async def poll_device_token(self, session, metadata, device_code):  # type: ignore[override]
            del session, metadata, device_code
            return {
                "access_token": "device-access-token",
                "id_token": "device-id-token",
            }

        async def validated_tokens(  # type: ignore[override]
            self, session, metadata, raw, *, nonce=None, previous=None
        ):
            del session, metadata, raw, nonce, previous
            return expected_tokens

    service = OidcService(StubDeviceClient(config), OidcCredentialStore())
    monkeypatch.setattr(OidcService, "from_env", lambda: service)

    agent = VibeAcpAgent(oidc_poll_interval=0)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        before = datetime.now(UTC)
        start_resp = await agent.authenticate("browser-auth-delegated", action="start")
        assert start_resp is not None and start_resp.field_meta is not None
        meta = start_resp.field_meta["browser-auth-delegated"]
        assert meta["signInUrl"] == DEVICE_VERIFICATION_URI_COMPLETE
        assert meta["flow"] == "device"
        assert meta["userCode"] == DEVICE_USER_CODE
        assert meta["verificationUri"] == DEVICE_VERIFICATION_URI
        assert meta["verificationUriComplete"] == DEVICE_VERIFICATION_URI_COMPLETE
        assert datetime.fromisoformat(meta["expiresAt"]) >= before + timedelta(
            seconds=895
        )

        complete_resp = await agent.authenticate(
            "browser-auth-delegated", action="complete", attemptId=meta["attemptId"]
        )
        assert complete_resp is not None and complete_resp.field_meta is not None
        assert complete_resp.field_meta["browser-auth-delegated"] == {
            "attemptId": meta["attemptId"],
            "status": "completed",
        }
        assert OIDC_TOKENS_FILE.path.is_file()
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["signOutAvailable"] is True

        await agent.ext_method("auth/signOut", {})
        assert read_persisted_auth_mechanism() is None
        signed_out = await agent.ext_method("auth/status", {})
        assert signed_out["authenticated"] is False
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_delegated_auto_fallback_to_browser_and_non_delegated_browser_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``setup/oidc-start`` starts in device mode (``flow='auto'``) and
    falls back to browser on ``setup/oidc-poll``, delegated auth reports
    ``flow='browser'`` with no device-only fields; non-delegated
    ``browser-auth`` still explicitly requests ``flow='browser'`` even when
    ``VIBE_CLI_OIDC_FLOW=device`` is set.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    received_starts: list[tuple[str | None, bool]] = []
    attempt = SimpleNamespace(
        attempt_id="fallback-attempt-1",
        flow="device",
        authorization_url=None,
        verification_uri=None,
        verification_uri_complete=None,
        user_code=None,
        expires_in=None,
        status="waiting",
        detail=None,
        storage_notice=None,
    )
    poll_count = 0

    async def _start(
        *, flow: str | None = None, delegated: bool = False
    ) -> SimpleNamespace:
        nonlocal poll_count
        poll_count = 0
        received_starts.append((flow, delegated))
        attempt.flow = "device" if flow == "auto" else "browser"
        attempt.authorization_url = None
        attempt.status = "waiting"
        return attempt

    def _poll(attempt_id: str) -> SimpleNamespace:
        nonlocal poll_count
        assert attempt_id == "fallback-attempt-1"
        poll_count += 1
        if poll_count == 1:
            return attempt
        # Issuer lacked device_authorization_endpoint -> fell back to browser.
        attempt.flow = "browser"
        attempt.authorization_url = AUTHORIZATION_URL
        if poll_count >= 3:
            attempt.status = "completed"
        return attempt

    fake_service = SimpleNamespace(
        start=_start,
        poll=_poll,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(),
        on_attempt_started=None,
        on_attempt_done=None,
        on_credentials_changed=None,
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: fake_service)

    browser = RecordingBrowser()
    agent = VibeAcpAgent(browser_opener=browser, oidc_poll_interval=0)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        start_resp = await agent.authenticate("browser-auth-delegated", action="start")
        assert received_starts == [("auto", True)]
        assert start_resp is not None and start_resp.field_meta is not None
        meta = start_resp.field_meta["browser-auth-delegated"]
        assert meta["signInUrl"] == AUTHORIZATION_URL
        assert meta["flow"] == "browser"
        assert "userCode" not in meta
        assert "verificationUri" not in meta
        assert "verificationUriComplete" not in meta

        await agent.authenticate("browser-auth")
        assert received_starts == [("auto", True), ("browser", False)]
        assert browser.urls == [AUTHORIZATION_URL]
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_delegated_remote_with_display_falls_back_to_browser_when_device_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a remote session with a forwarded ``DISPLAY``, delegated sign-in
    selects ``device`` in auto mode so an issuer lacking
    ``device_authorization_endpoint`` still falls back to browser instead of
    hard-failing, whereas explicit ``VIBE_CLI_OIDC_FLOW=device`` disables
    browser fallback.
    """
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 50000 10.0.0.2 22")
    monkeypatch.setenv("DISPLAY", ":10")
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    config = OidcConfig.from_env()
    metadata = OidcMetadata(
        issuer=config.issuer,
        authorization_endpoint=f"{config.issuer}/authorize",
        token_endpoint=f"{config.issuer}/token",
        jwks_uri=f"{config.issuer}/jwks",
        device_authorization_endpoint=None,
    )
    callback_wait: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    class StubNoDeviceClient(OidcClient):
        def session(self):  # type: ignore[override]
            return SimpleNamespace(
                aclose=AsyncMock(),
                create_authorization_url=lambda *_args, **_kwargs: (
                    AUTHORIZATION_URL,
                    "state",
                ),
            )

        async def discover(self, session):  # type: ignore[override]
            del session
            return metadata

    class StubCallback:
        def __init__(self, redirect_uri: str, state: str) -> None:
            del redirect_uri
            self.state = state
            self.result = callback_wait

        async def __aenter__(self) -> StubCallback:
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

    monkeypatch.setattr("vibe.setup.auth._oidc_service.OidcCallback", StubCallback)
    service = OidcService(StubNoDeviceClient(config), OidcCredentialStore())
    monkeypatch.setattr(OidcService, "from_env", lambda: service)

    agent = VibeAcpAgent(oidc_poll_interval=0)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        start_resp = await agent.authenticate("browser-auth-delegated", action="start")
        assert start_resp is not None and start_resp.field_meta is not None
        meta = start_resp.field_meta["browser-auth-delegated"]
        assert meta["signInUrl"] == AUTHORIZATION_URL
        assert meta["flow"] == "browser"
        assert "userCode" not in meta

        # Explicit VIBE_CLI_OIDC_FLOW=device must disable browser fallback.
        monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
        with pytest.raises(InternalError, match="device authorization flow"):
            await agent.authenticate("browser-auth-delegated", action="start")
    finally:
        await agent.close()


@pytest.mark.asyncio
async def test_acp_status_and_sign_out_honor_ignore_shell_api_key_over_shell_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When explicit OIDC persists ``ignore_shell_api_key=True``:
    - ``auth/status`` reports ``cli_oidc`` (``signOutAvailable: True``), NOT
      ``process_env``, even while ``MISTRAL_API_KEY`` is exported in the shell.
    - ``auth/signOut`` signs out of OIDC cleanly, clears ``auth_mechanism.json``,
      and leaves shell ``MISTRAL_API_KEY`` untouched so ``auth/status`` reports
      ``process_env`` again immediately.
    - ``VIBE_AUTH_MECHANISM=api_key`` or ``CI=1`` overrides back to ``process_env``.
    """
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_AUTH_MECHANISM",
    ):
        monkeypatch.delenv(var, raising=False)

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")

    oidc = FakeOidcSetup(session=True)
    keys = RecordingKeyStore()
    agent = build_agent(
        oidc, keys=keys, environ_before_dotenv_load={"MISTRAL_API_KEY": "shell-key"}
    )
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            field_meta={"auth-status-cli-oidc": True}
        ),
    )

    status = await agent.ext_method("auth/status", {})
    assert status["authenticated"] is True
    assert status["authState"] == AuthStateKind.CLI_OIDC.value
    assert status["signOutAvailable"] is True

    # Explicit VIBE_AUTH_MECHANISM=api_key flips status back to process_env.
    with monkeypatch.context() as mp:
        mp.setenv("VIBE_AUTH_MECHANISM", "api_key")
        override_agent = build_agent(
            oidc,
            keys=keys,
            environ_before_dotenv_load={
                "MISTRAL_API_KEY": "shell-key",
                "VIBE_AUTH_MECHANISM": "api_key",
            },
        )
        await override_agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )
        override_status = await override_agent.ext_method("auth/status", {})
        assert override_status["authState"] == AuthStateKind.PROCESS_ENV.value
        assert override_status["signOutAvailable"] is False

    # Sign out clears OIDC and auth_mechanism.json while leaving shell MISTRAL_API_KEY untouched.
    import os

    await agent.ext_method("auth/signOut", {})
    assert oidc.cleared == 1
    assert read_persisted_auth_mechanism() is None
    assert "MISTRAL_API_KEY" in os.environ

    after = await agent.ext_method("auth/status", {})
    assert after["authenticated"] is True
    assert after["authState"] == AuthStateKind.PROCESS_ENV.value
    assert after["signOutAvailable"] is False


@pytest.mark.asyncio
async def test_acp_expired_oidc_with_ignore_shell_api_key_does_not_fall_back_to_shell_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``ignore_shell_api_key=True`` is persisted and OIDC tokens are
    missing/expired, ACP ``auth/status`` reports ``signed_out`` rather than
    silently falling back to the exported shell ``MISTRAL_API_KEY``.
    """
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_AUTH_MECHANISM",
    ):
        monkeypatch.delenv(var, raising=False)

    write_persisted_auth_mechanism(AuthMechanism.OIDC, ignore_shell_api_key=True)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")

    oidc = FakeOidcSetup(session=False)
    agent = build_agent(
        oidc,
        keys=RecordingKeyStore(),
        environ_before_dotenv_load={"MISTRAL_API_KEY": "shell-key"},
    )
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            field_meta={"auth-status-cli-oidc": True}
        ),
    )

    status = await agent.ext_method("auth/status", {})
    assert status["authenticated"] is False
    assert status["authState"] == AuthStateKind.SIGNED_OUT.value
    assert status["signOutAvailable"] is False


@pytest.mark.asyncio
async def test_delegated_browser_fallback_forwards_fallback_reason_in_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When browser sign-in falls back to device code on ``callback_bind_error``,
    ``browser-auth-delegated`` forwards ``fallbackReason='callback_bind_error'``.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    attempt = SimpleNamespace(
        attempt_id="fallback-bind-attempt",
        flow="device",
        flow_fallback="browser_to_device",
        flow_fallback_reason="callback_bind_error",
        authorization_url=None,
        verification_uri="https://auth.mistral.ai/device",
        verification_uri_complete="https://auth.mistral.ai/device?user_code=WDJB-MJHT",
        user_code="WDJB-MJHT",
        expires_in=600,
        status="waiting",
        detail=None,
    )

    async def _start(
        *, flow: str | None = None, delegated: bool = False
    ) -> SimpleNamespace:
        return attempt

    def _poll(attempt_id: str) -> SimpleNamespace:
        assert attempt_id == "fallback-bind-attempt"
        return attempt

    fake_service = SimpleNamespace(
        start=_start,
        poll=_poll,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(),
        on_attempt_started=None,
        on_attempt_done=None,
        on_credentials_changed=None,
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: fake_service)

    agent = VibeAcpAgent(browser_opener=RecordingBrowser(), oidc_poll_interval=0)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        start_resp = await agent.authenticate("browser-auth-delegated", action="start")
        assert start_resp is not None and start_resp.field_meta is not None
        meta = start_resp.field_meta["browser-auth-delegated"]
        assert meta["flow"] == "device"
        assert meta["userCode"] == "WDJB-MJHT"
        assert meta["verificationUri"] == "https://auth.mistral.ai/device"
        assert meta["fallbackReason"] == "callback_bind_error"
    finally:
        await agent.close()


class TestOidc401RecoveryAndDeadKeyCleanup:
    """Third-party ACP (T3 Code, JetBrains, Zed) 401 -> OIDC re-auth recovery
    and fail-closed dead legacy Vibe API-key cleanup (VIBE-7813).
    """

    @staticmethod
    def _attach_failing_session(
        agent: VibeAcpAgent, *, error: object | None = None
    ) -> str:
        from collections.abc import AsyncIterator
        from typing import Any, cast
        from unittest.mock import MagicMock

        from vibe.acp.session import AcpSession
        from vibe.app_server.events import AppServerEvent
        from vibe.app_server.models import AgentStatsSnapshot, PublicError
        from vibe.app_server.session import AppServerSession, AppServerTurnError

        app_server = MagicMock(spec=AppServerSession)
        app_server.turn_active = False
        app_server.unsolicited_events_pending = False
        app_server.resources = MagicMock()
        app_server.resources.runtime.stats = AgentStatsSnapshot()
        app_server.resources.feedback.should_show = AsyncMock(return_value=False)
        app_server.state.turns = []

        async def act(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
            if error is not None:
                assert isinstance(error, PublicError)
                raise AppServerTurnError(error)
            if False:
                yield

        app_server.act = act
        session = AcpSession(
            session_id="session-401",
            app_server=cast(AppServerSession, app_server),
            cwd=Path.cwd(),
            commands=MagicMock(),
        )
        agent.sessions[session.id] = session
        cast(Any, agent)._command_controller.execute = AsyncMock(return_value=None)
        cast(Any, agent)._record_skill_command = MagicMock()
        cast(Any, agent)._prepare_turn_input = AsyncMock(return_value=MagicMock())
        return session.id

    @staticmethod
    async def _trigger_turn_401(
        agent: VibeAcpAgent,
        *,
        code: str | None = None,
        provider: str = "mistral",
        message: str = "Invalid API key.",
    ) -> None:
        from acp import RequestError
        from acp.schema import TextContentBlock

        from vibe.acp.exceptions import UNAUTHENTICATED
        from vibe.app_server.models import PublicError, TurnErrorCode

        error_code = code or TurnErrorCode.INVALID_API_KEY
        session_id = TestOidc401RecoveryAndDeadKeyCleanup._attach_failing_session(
            agent,
            error=PublicError(
                code=error_code,
                message=message,
                details={"provider": provider, "httpStatus": 401},
            ),
        )
        with pytest.raises(RequestError) as exc_info:
            await agent.prompt(
                session_id, [TextContentBlock(type="text", text="hello")]
            )
        assert exc_info.value.code == UNAUTHENTICATED

    @staticmethod
    def _record_key_scope(
        api_key: str,
        *,
        plan_type: str = "chat",
        api_key_scope: str | None = "vibe",
        is_vibe_api_key: bool | None = True,
        organization_kind: str | None = None,
        customer_id: str | None = None,
        cache_whoami: bool = False,
    ) -> str:
        from vibe.app_server.models import AccountPlanKind
        from vibe.core.platform_auth._api_key import api_key_principal
        from vibe.setup.auth.whoami import (
            WhoAmIResult,
            store_api_key_scope,
            store_cached_whoami,
        )

        principal = api_key_principal(api_key)
        result = WhoAmIResult(
            plan_type=AccountPlanKind(plan_type),
            plan_name="Pro" if plan_type == "chat" else "API",
            api_key_scope=api_key_scope,
            is_vibe_api_key=is_vibe_api_key,
            organization_kind=organization_kind,
            customer_id=customer_id,
        )
        if cache_whoami:
            store_cached_whoami(principal, result)
        else:
            store_api_key_scope(principal, result)
        return principal

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_kwargs", [{}, {"signInTarget": "mistral"}])
    async def test_revoked_dotenv_legacy_vibe_key_401_recovers_via_oidc_and_cleans_up_dead_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config_dir: Path,
        auth_kwargs: dict[str, str],
    ) -> None:
        from vibe.setup.auth.whoami import load_api_key_scope

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        dead_key = "revoked-legacy-vibe-key"
        env_file.write_text(f"MISTRAL_API_KEY={dead_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        # Post-401 state: whoami_cache.json is empty (revoked 401 key cannot
        # answer /whoami), while api_key_scope.json confirms legacy Vibe scope.
        principal = self._record_key_scope(dead_key, cache_whoami=False)

        oidc = FakeOidcSetup()
        browser = RecordingBrowser()
        agent = build_agent(
            oidc,
            browser=browser,
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )

        await self._trigger_turn_401(agent)

        response = await agent.authenticate("browser-auth", **auth_kwargs)
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]
        assert browser.urls == [AUTHORIZATION_URL]
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        assert dead_key not in env_file.read_text(encoding="utf-8")
        assert load_api_key_scope(principal) is None
        assert agent._auth.reauth_required is False

        # Once recovered, a subsequent eager authenticate no-ops cleanly again.
        assert await agent.authenticate("browser-auth") == AuthenticateResponse()

        # Subsequent ACP restart uses OIDC cleanly.
        restarted = build_agent(
            FakeOidcSetup(session=True), environ_before_dotenv_load={}
        )
        await restarted.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )
        status = await restarted.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["authState"] == AuthStateKind.CLI_OIDC.value

    @pytest.mark.asyncio
    async def test_revoked_keyring_legacy_vibe_key_401_recovers_via_oidc_and_cleans_up_dead_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import keyring

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        dead_key = "revoked-keyring-vibe-key"
        stored: dict[str, str] = {"MISTRAL_API_KEY": dead_key}
        monkeypatch.setattr(
            keyring, "get_password", lambda _service, key: stored.get(key)
        )
        monkeypatch.setattr(
            keyring, "delete_password", lambda _service, key: stored.pop(key, None)
        )
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(dead_key, cache_whoami=False)

        oidc = FakeOidcSetup()
        browser = RecordingBrowser()
        agent = build_agent(
            oidc,
            browser=browser,
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]
        assert "MISTRAL_API_KEY" not in stored
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    @pytest.mark.asyncio
    async def test_dead_key_cleanup_failure_never_fails_oidc_sign_in_and_oidc_wins_on_restart(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import keyring

        from vibe.setup.auth.whoami import load_api_key_scope

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        dead_key = "unremovable-dead-vibe-key"
        stored: dict[str, str] = {"MISTRAL_API_KEY": dead_key}
        delete_attempts = 0

        def _failing_delete(_service: str, _key: str) -> None:
            nonlocal delete_attempts
            delete_attempts += 1
            raise KeyringError("keyring locked")

        monkeypatch.setattr(
            keyring, "get_password", lambda _service, key: stored.get(key)
        )
        monkeypatch.setattr(keyring, "delete_password", _failing_delete)
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        principal = self._record_key_scope(dead_key, cache_whoami=False)

        oidc = FakeOidcSetup()
        agent = build_agent(oidc, environ_before_dotenv_load={})

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert delete_attempts >= 1
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        # Key could not be deleted, so scope metadata stays intact.
        assert load_api_key_scope(principal) is not None

        # Even with the dead key still in keyring, OIDC takes precedence on restart.
        restarted = build_agent(
            FakeOidcSetup(session=True), environ_before_dotenv_load={}
        )
        await restarted.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )
        status = await restarted.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["authState"] == AuthStateKind.CLI_OIDC.value

    @pytest.mark.asyncio
    async def test_preserves_payg_workspace_key_after_401_oidc_recovery(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        payg_key = "payg-workspace-key"
        env_file.write_text(f"MISTRAL_API_KEY={payg_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(
            payg_key,
            plan_type="api",
            api_key_scope="workspace",
            is_vibe_api_key=False,
            cache_whoami=False,
        )

        oidc = FakeOidcSetup()
        agent = build_agent(
            oidc, use_real_api_key_remover=True, environ_before_dotenv_load={}
        )

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        # PAYG workspace key is strictly preserved while OIDC takes precedence.
        assert payg_key in env_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_preserves_unseen_unclassified_key_after_401_oidc_recovery(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        unseen_key = "unseen-key-never-called-whoami"
        env_file.write_text(f"MISTRAL_API_KEY={unseen_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup()
        agent = build_agent(
            oidc, use_real_api_key_remover=True, environ_before_dotenv_load={}
        )

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        # Fail closed: never delete an unclassified key that could be PAYG.
        assert unseen_key in env_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_preserves_shell_mistral_api_key_and_transitions_to_oidc_after_401(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import os

        for var in (
            "CI",
            "GITHUB_ACTIONS",
            "BUILDKITE",
            "GITLAB_CI",
            "JENKINS_URL",
            "CIRCLECI",
            "TF_BUILD",
            "VIBE_AUTH_MECHANISM",
        ):
            monkeypatch.delenv(var, raising=False)

        shell_key = "revoked-shell-key"
        monkeypatch.setenv("MISTRAL_API_KEY", shell_key)
        env_file = config_dir / ".env"
        env_file.write_text("MISTRAL_API_KEY=other-stored-key\n", encoding="utf-8")
        self._record_key_scope("other-stored-key", cache_whoami=False)

        class _RealBehaviorOidcSetup(FakeOidcSetup):
            async def poll(self, attempt_id: str) -> OidcPoll:
                poll = await super().poll(attempt_id)
                if poll.status == "completed":
                    write_persisted_auth_mechanism(
                        AuthMechanism.OIDC, ignore_shell_api_key=True
                    )
                return poll

        oidc = _RealBehaviorOidcSetup()
        agent = build_agent(
            oidc,
            use_real_api_key_remover=True,
            environ_before_dotenv_load={"MISTRAL_API_KEY": shell_key},
        )
        await agent.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                field_meta={"auth-status-cli-oidc": True}
            ),
        )

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert os.environ["MISTRAL_API_KEY"] == shell_key
        assert "other-stored-key" in env_file.read_text(encoding="utf-8")
        status = await agent.ext_method("auth/status", {})
        assert status["authenticated"] is True
        assert status["authState"] == AuthStateKind.CLI_OIDC.value

    @pytest.mark.asyncio
    async def test_preserves_custom_console_key_when_switching_to_mistral_oidc_and_reauths_custom_tenant(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        custom_key = "mais-custom-console-key"
        env_file.write_text(f"MISTRAL_API_KEY={custom_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(custom_key, cache_whoami=False)

        custom_provider = build_mistral_provider(
            browser_auth_base_url="https://console.acme.internal",
            browser_auth_api_base_url="https://console.acme.internal/api",
        )

        # (a) Switching from custom/MAIS console to Mistral SaaS after 401
        #     completes OIDC while preserving the custom console key.
        oidc = FakeOidcSetup()
        agent = build_agent(
            oidc,
            provider=custom_provider,
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )
        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth", signInTarget="mistral")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert custom_key in env_file.read_text(encoding="utf-8")

        # (b) Re-authenticating the same custom/MAIS console after 401 runs
        #     BrowserSignInService instead of short-circuiting or using OIDC.
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        keys = RecordingKeyStore()
        custom_agent = build_agent(
            FakeOidcSetup(),
            provider=custom_provider,
            keys=keys,
            browser_sign_in=MintingBrowserSignIn(),
            environ_before_dotenv_load={},
        )
        await self._trigger_turn_401(custom_agent)
        custom_resp = await custom_agent.authenticate("browser-auth")
        assert custom_resp is not None and custom_resp.field_meta is not None
        assert custom_resp.field_meta["browser-auth"]["status"] == "completed"
        assert keys.saved == ["minted-key"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("oidc_customer_id", "expect_removed"),
        [
            pytest.param("cust-a", True, id="matching-account-removes-key"),
            pytest.param("cust-b", False, id="different-account-preserves-key"),
            pytest.param(None, False, id="unverified-account-preserves-key"),
        ],
    )
    async def test_account_ownership_safety_when_cached_whoami_has_customer_id(
        self,
        monkeypatch: pytest.MonkeyPatch,
        config_dir: Path,
        oidc_customer_id: str | None,
        expect_removed: bool,
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        dead_key = "cached-whoami-legacy-key"
        env_file.write_text(f"MISTRAL_API_KEY={dead_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(dead_key, customer_id="cust-a", cache_whoami=True)

        async def _fetch_customer() -> str | None:
            return oidc_customer_id

        oidc = FakeOidcSetup()

        async def context_loader() -> OnboardingContext:
            return OnboardingContext(provider=build_mistral_provider())

        agent = VibeAcpAgent(
            onboarding_context_loader=context_loader,
            oidc_setup=oidc,
            browser_opener=RecordingBrowser(),
            environ_before_dotenv_load={},
            oidc_customer_id_fetcher=_fetch_customer,
            oidc_poll_interval=0,
        )
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        assert (dead_key not in env_file.read_text(encoding="utf-8")) is expect_removed

    @pytest.mark.asyncio
    async def test_swapped_key_during_inflight_oidc_sign_in_is_preserved(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        old_key = "old-revoked-vibe-key"
        new_key = "fresh-payg-key-written-mid-flight"
        env_file.write_text(f"MISTRAL_API_KEY={old_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(old_key, cache_whoami=False)

        class _SwapOnCompleteOidcSetup(FakeOidcSetup):
            async def poll(self, attempt_id: str) -> OidcPoll:
                poll = await super().poll(attempt_id)
                if poll.status == "completed":
                    env_file.write_text(
                        f"MISTRAL_API_KEY={new_key}\n", encoding="utf-8"
                    )
                return poll

        agent = build_agent(
            _SwapOnCompleteOidcSetup(),
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )
        await self._trigger_turn_401(agent)
        await agent.authenticate("browser-auth")

        assert new_key in env_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_expired_oidc_401_with_tokens_still_in_store_reauthenticates_instead_of_noop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibe.app_server.models import TurnErrorCode

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        write_persisted_auth_mechanism(AuthMechanism.OIDC)

        # Tokens are still stored (has_session() == True), as when the model API
        # rejects an access token with 401 without refresh returning invalid_grant.
        oidc = FakeOidcSetup(session=True)
        browser = RecordingBrowser()
        agent = build_agent(oidc, browser=browser, environ_before_dotenv_load={})

        # Before 401, eager authenticate no-ops cleanly.
        assert await agent.authenticate("browser-auth") == AuthenticateResponse()
        assert oidc.started == []

        await self._trigger_turn_401(
            agent,
            code=TurnErrorCode.SIGN_IN_EXPIRED,
            message="Your Mistral sign-in has expired or was revoked.",
        )

        response = await agent.authenticate("browser-auth")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]
        assert browser.urls == [AUTHORIZATION_URL]

        # After re-auth completes, eager authenticate no-ops again.
        assert await agent.authenticate("browser-auth") == AuthenticateResponse()
        assert oidc.started == ["attempt-1"]

    @pytest.mark.asyncio
    async def test_failed_reauth_keeps_reauth_required_and_successful_prompt_clears_it(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        from acp.schema import TextContentBlock

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=dead-key\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        failing_oidc = FakeOidcSetup(
            polls=[
                OidcPoll(status="waiting", authorization_url=AUTHORIZATION_URL),
                OidcPoll(status="failed", detail="browser closed"),
            ]
        )
        agent = build_agent(failing_oidc, environ_before_dotenv_load={})

        # Unrelated third-party provider 401 does not invalidate Mistral.
        await self._trigger_turn_401(agent, provider="openai")
        assert await agent.authenticate("browser-auth") == AuthenticateResponse()
        assert failing_oidc.started == []

        # Mistral 401 arms re-auth; a failed attempt keeps it armed for retry.
        await self._trigger_turn_401(agent, provider="mistral")
        with pytest.raises(InternalError, match="browser closed"):
            await agent.authenticate("browser-auth")
        assert agent._auth.reauth_required is True

        # A successful prompt on Mistral clears Mistral's re-auth without wiping
        # unrelated provider rejections ("openai" never recovered).
        session_id = self._attach_failing_session(agent, error=None)
        await agent.prompt(session_id, [TextContentBlock(type="text", text="ok")])
        assert await agent.authenticate("browser-auth") == AuthenticateResponse()
        assert await agent._auth.can_skip_initial_auth() is True
        assert agent._auth._reauth_required_providers == {"openai"}

    @pytest.mark.asyncio
    async def test_jetbrains_is_offered_auth_methods_after_401(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=dead-key\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        agent = build_agent(FakeOidcSetup(), environ_before_dotenv_load={})
        jetbrains = Implementation(name="JetBrains.IntelliJ", version="1")

        before = await agent.initialize(protocol_version=1, client_info=jetbrains)
        assert before.auth_methods == []

        # Unrelated provider 401 must not cause JetBrains to offer Mistral auth.
        await self._trigger_turn_401(agent, provider="openai")
        after_unrelated = await agent.initialize(
            protocol_version=1, client_info=jetbrains
        )
        assert after_unrelated.auth_methods == []

        await self._trigger_turn_401(agent, provider="mistral")

        after = await agent.initialize(protocol_version=1, client_info=jetbrains)
        assert after.auth_methods is not None
        assert [m.id for m in after.auth_methods] == ["browser-auth"]

    @pytest.mark.asyncio
    async def test_preserves_different_keyring_key_when_dotenv_holds_rejected_vibe_key(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        import keyring

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        dead_vibe_key = "revoked-dotenv-vibe-key"
        payg_keyring_key = "active-keyring-payg-workspace-key"
        env_file.write_text(f"MISTRAL_API_KEY={dead_vibe_key}\n", encoding="utf-8")
        stored: dict[str, str] = {"MISTRAL_API_KEY": payg_keyring_key}
        monkeypatch.setattr(
            keyring, "get_password", lambda _service, key: stored.get(key)
        )
        monkeypatch.setattr(
            keyring, "delete_password", lambda _service, key: stored.pop(key, None)
        )
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(dead_vibe_key, cache_whoami=False)

        oidc = FakeOidcSetup()
        agent = build_agent(
            oidc, use_real_api_key_remover=True, environ_before_dotenv_load={}
        )

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        # Per-store fingerprint matching: only the rejected .env key is removed;
        # the different PAYG key in the OS keyring survives untouched.
        assert stored.get("MISTRAL_API_KEY") == payg_keyring_key
        assert dead_vibe_key not in env_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_preserves_key_when_cached_whoami_present_without_customer_id(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        dead_key = "cached-whoami-no-customer-id"
        env_file.write_text(f"MISTRAL_API_KEY={dead_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(dead_key, customer_id=None, cache_whoami=True)

        oidc = FakeOidcSetup()
        agent = build_agent(
            oidc, use_real_api_key_remover=True, environ_before_dotenv_load={}
        )

        await self._trigger_turn_401(agent)
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        # Cached whoami is present without customer_id -> fail closed.
        assert dead_key in env_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_compact_401_arms_reauth_so_browser_auth_launches_oidc(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        from typing import cast
        from unittest.mock import MagicMock

        from acp import RequestError
        from acp.schema import TextContentBlock

        from vibe.acp.exceptions import UNAUTHENTICATED
        from vibe.acp.session import AcpSession
        from vibe.app_server.protocol import (
            AppServerResponseError,
            ProtocolError,
            ProtocolErrorCode,
        )
        from vibe.app_server.session import AppServerSession

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=dead-key\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup()
        browser = RecordingBrowser()
        agent = build_agent(oidc, browser=browser, environ_before_dotenv_load={})

        app_server = MagicMock(spec=AppServerSession)
        app_server.resources = MagicMock()
        app_server.history = [MagicMock()]
        app_server.compact = AsyncMock(
            side_effect=AppServerResponseError(
                ProtocolError(
                    code=ProtocolErrorCode.UNAUTHORIZED,
                    message="Invalid API key.",
                    data={"provider": "mistral"},
                )
            )
        )
        from vibe.acp.commands.registry import AcpCommandRegistry

        session = AcpSession(
            session_id="session-compact-401",
            app_server=cast(AppServerSession, app_server),
            cwd=Path.cwd(),
            commands=AcpCommandRegistry(),
        )
        agent.sessions[session.id] = session

        with pytest.raises(RequestError) as exc_info:
            await agent.prompt(
                session.id, [TextContentBlock(type="text", text="/compact")]
            )
        assert exc_info.value.code == UNAUTHENTICATED

        response = await agent.authenticate("browser-auth")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]
        assert browser.urls == [AUTHORIZATION_URL]

    @pytest.mark.asyncio
    async def test_prompt_success_on_overridden_model_or_after_newer_401_preserves_reauth(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        from collections.abc import AsyncIterator
        from typing import Any, cast
        from unittest.mock import MagicMock

        from acp.schema import TextContentBlock

        from vibe.acp.session import AcpSession
        from vibe.app_server.config import ConfigView, ModelConfigView
        from vibe.app_server.events import AppServerEvent
        from vibe.app_server.models import AgentStatsSnapshot
        from vibe.app_server.session import AppServerSession

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=dead-key\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup()
        agent = build_agent(oidc, environ_before_dotenv_load={})

        await self._trigger_turn_401(agent, provider="mistral")

        # (a) A session running a non-default overridden model (e.g. third-party)
        #     must not clear Mistral's re-auth requirement on success.
        override_model = ModelConfigView(
            name="gpt-4o",
            alias="gpt-4o",
            thinking="off",
            supports_images=True,
            display_name="GPT-4o",
        )
        config_view = ConfigView.model_construct(
            active_model=override_model, default_model_alias="devstral-2"
        )
        other_app_server = MagicMock(spec=AppServerSession)
        other_app_server.turn_active = False
        other_app_server.unsolicited_events_pending = False
        other_app_server.resources = MagicMock()
        other_app_server.resources.runtime.stats = AgentStatsSnapshot()
        other_app_server.resources.config.current = config_view
        other_app_server.resources.feedback.should_show = AsyncMock(return_value=False)
        other_app_server.state.turns = []

        async def ok_act(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
            if False:
                yield

        other_app_server.act = ok_act
        other_session = AcpSession(
            session_id="session-other-provider",
            app_server=cast(AppServerSession, other_app_server),
            cwd=Path.cwd(),
            commands=MagicMock(),
        )
        agent.sessions[other_session.id] = other_session

        await agent.prompt(
            other_session.id, [TextContentBlock(type="text", text="hello")]
        )
        assert "mistral" in agent._auth._reauth_required_providers

        # (b) A prompt that started before a concurrent newer 401 must not
        #     clear that newer rejection when it completes.
        racy_app_server = MagicMock(spec=AppServerSession)
        racy_app_server.turn_active = False
        racy_app_server.unsolicited_events_pending = False
        racy_app_server.resources = MagicMock()
        racy_app_server.resources.runtime.stats = AgentStatsSnapshot()
        racy_app_server.resources.feedback.should_show = AsyncMock(return_value=False)
        racy_app_server.state.turns = []

        async def racy_act(
            *_args: Any, **_kwargs: Any
        ) -> AsyncIterator[AppServerEvent]:
            agent._auth.note_auth_required("mistral")
            if False:
                yield

        racy_app_server.act = racy_act
        racy_session = AcpSession(
            session_id="session-racy",
            app_server=cast(AppServerSession, racy_app_server),
            cwd=Path.cwd(),
            commands=MagicMock(),
        )
        agent.sessions[racy_session.id] = racy_session

        await agent.prompt(racy_session.id, [TextContentBlock(type="text", text="hi")])
        assert "mistral" in agent._auth._reauth_required_providers

        # Auth still launches OIDC instead of no-oping.
        response = await agent.authenticate("browser-auth")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]

    @pytest.mark.asyncio
    async def test_unrelated_provider_retry_preserves_providerless_sign_in_requirement(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, tmp_path: Path
    ) -> None:
        from collections.abc import AsyncIterator
        from typing import Any, cast
        from unittest.mock import MagicMock

        from acp import RequestError
        from acp.schema import TextContentBlock

        from vibe.acp.exceptions import UNAUTHENTICATED
        from vibe.acp.session import AcpSession
        from vibe.app_server.config import ConfigView, ModelConfigView
        from vibe.app_server.events import AppServerEvent
        from vibe.app_server.models import (
            AgentStatsSnapshot,
            PublicError,
            TurnErrorCode,
        )
        from vibe.app_server.protocol import (
            AppServerResponseError,
            ProtocolError,
            ProtocolErrorCode,
        )
        from vibe.app_server.session import AppServerSession, AppServerTurnError

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=dead-key\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        async def fail_start(_options: Any) -> AppServerSession:
            raise AppServerResponseError(
                ProtocolError(
                    code=ProtocolErrorCode.UNAUTHORIZED,
                    message="Authentication expired.",
                )
            )

        oidc = FakeOidcSetup()
        browser = RecordingBrowser()
        agent = build_agent(
            oidc,
            session_starter=fail_start,
            browser=browser,
            environ_before_dotenv_load={},
        )
        cast(Any, agent)._command_controller.execute = AsyncMock(return_value=None)
        cast(Any, agent)._record_skill_command = MagicMock()
        cast(Any, agent)._prepare_turn_input = AsyncMock(return_value=MagicMock())

        # 1. Provider-less sign-in error during session startup arms re-auth.
        with pytest.raises(RequestError) as exc_info:
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        assert exc_info.value.code == UNAUTHENTICATED
        assert agent._auth._reauth_required_providers == {None}
        assert await agent._auth.can_skip_initial_auth() is False

        # 2. On the same connection, an OpenAI prompt fails and then succeeds
        #    on retry. Clearing OpenAI must not clear Mistral's provider-less
        #    sign-in requirement.
        openai_outcomes: list[PublicError | None] = [
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid OpenAI API key.",
                details={"provider": "openai", "httpStatus": 401},
            ),
            None,
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Authentication expired.",
                details={"httpStatus": 401},
            ),
            None,
        ]
        openai_model = ModelConfigView(
            name="gpt-4o",
            alias="gpt-4o",
            thinking="off",
            supports_images=True,
            display_name="GPT-4o",
        )
        openai_config = ConfigView.model_construct(
            active_model=openai_model, default_model_alias="devstral-2"
        )
        openai_app_server = MagicMock(spec=AppServerSession)
        openai_app_server.turn_active = False
        openai_app_server.unsolicited_events_pending = False
        openai_app_server.resources = MagicMock()
        openai_app_server.resources.runtime.stats = AgentStatsSnapshot()
        openai_app_server.resources.config.current = openai_config
        openai_app_server.resources.feedback.should_show = AsyncMock(return_value=False)
        openai_app_server.state.turns = []

        async def openai_act(
            *_args: Any, **_kwargs: Any
        ) -> AsyncIterator[AppServerEvent]:
            outcome = openai_outcomes.pop(0)
            if outcome is not None:
                raise AppServerTurnError(outcome)
            if False:
                yield

        openai_app_server.act = openai_act
        openai_session = AcpSession(
            session_id="session-openai",
            app_server=cast(AppServerSession, openai_app_server),
            cwd=tmp_path,
            commands=MagicMock(),
        )
        agent.sessions[openai_session.id] = openai_session

        with pytest.raises(RequestError) as openai_exc:
            await agent.prompt(
                openai_session.id, [TextContentBlock(type="text", text="first")]
            )
        assert openai_exc.value.code == UNAUTHENTICATED
        assert agent._auth._reauth_required_providers == {None, "openai"}

        await agent.prompt(
            openai_session.id, [TextContentBlock(type="text", text="retry")]
        )
        assert agent._auth._reauth_required_providers == {None}
        assert agent._auth.reauth_required is True
        assert await agent._auth.can_skip_initial_auth() is False

        # A provider-less failure + retry on an overridden non-default model
        # also must not clear the active provider's sign-in requirement.
        with pytest.raises(RequestError) as providerless_override_exc:
            await agent.prompt(
                openai_session.id, [TextContentBlock(type="text", text="third")]
            )
        assert providerless_override_exc.value.code == UNAUTHENTICATED
        await agent.prompt(
            openai_session.id, [TextContentBlock(type="text", text="fourth")]
        )
        assert agent._auth._reauth_required_providers == {None}
        assert await agent._auth.can_skip_initial_auth() is False

        # 3. Once a Mistral (active/default provider) prompt succeeds, the
        #    original sign-in requirement clears.
        mistral_model = ModelConfigView(
            name="devstral-2",
            alias="devstral-2",
            thinking="off",
            supports_images=True,
            display_name="Devstral 2",
        )
        mistral_config = ConfigView.model_construct(
            active_model=mistral_model, default_model_alias="devstral-2"
        )
        mistral_app_server = MagicMock(spec=AppServerSession)
        mistral_app_server.turn_active = False
        mistral_app_server.unsolicited_events_pending = False
        mistral_app_server.resources = MagicMock()
        mistral_app_server.resources.runtime.stats = AgentStatsSnapshot()
        mistral_app_server.resources.config.current = mistral_config
        mistral_app_server.resources.feedback.should_show = AsyncMock(
            return_value=False
        )
        mistral_app_server.state.turns = []

        async def mistral_act(
            *_args: Any, **_kwargs: Any
        ) -> AsyncIterator[AppServerEvent]:
            if False:
                yield

        mistral_app_server.act = mistral_act
        mistral_session = AcpSession(
            session_id="session-mistral",
            app_server=cast(AppServerSession, mistral_app_server),
            cwd=tmp_path,
            commands=MagicMock(),
        )
        agent.sessions[mistral_session.id] = mistral_session

        await agent.prompt(
            mistral_session.id, [TextContentBlock(type="text", text="hi mistral")]
        )
        assert agent._auth._reauth_required_providers == set()
        assert agent._auth.reauth_required is False
        assert await agent._auth.can_skip_initial_auth() is True
        assert await agent.authenticate("browser-auth") == AuthenticateResponse()
        assert oidc.started == []

        # 4. Re-triggering the startup error and retrying OpenAI still forces
        #    browser-auth to launch OIDC until Mistral itself re-authenticates.
        with pytest.raises(RequestError):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        openai_outcomes.extend([
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid OpenAI API key.",
                details={"provider": "openai", "httpStatus": 401},
            ),
            None,
        ])
        with pytest.raises(RequestError):
            await agent.prompt(
                openai_session.id, [TextContentBlock(type="text", text="fail")]
            )
        await agent.prompt(
            openai_session.id, [TextContentBlock(type="text", text="recover")]
        )
        assert agent._auth._reauth_required_providers == {None}

        response = await agent.authenticate("browser-auth")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]
        assert browser.urls == [AUTHORIZATION_URL]
        assert agent._auth._reauth_required_providers == set()

    @pytest.mark.asyncio
    async def test_providerless_sign_in_requirement_respects_non_mistral_active_provider(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from collections.abc import AsyncIterator
        from typing import Any, cast
        from unittest.mock import MagicMock

        from acp import RequestError
        from acp.schema import TextContentBlock

        from vibe.acp.exceptions import UNAUTHENTICATED
        from vibe.acp.session import AcpSession
        from vibe.app_server.config import ConfigView, ModelConfigView
        from vibe.app_server.events import AppServerEvent
        from vibe.app_server.models import (
            AgentStatsSnapshot,
            PublicError,
            TurnErrorCode,
        )
        from vibe.app_server.protocol import (
            AppServerResponseError,
            ProtocolError,
            ProtocolErrorCode,
        )
        from vibe.app_server.session import AppServerSession, AppServerTurnError

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")
        openai_provider = ProviderConfig(
            name="openai",
            api_base="https://api.openai.com/v1",
            api_key_env_var="OPENAI_API_KEY",
            backend=Backend.GENERIC,
        )

        async def fail_start(_options: Any) -> AppServerSession:
            raise AppServerResponseError(
                ProtocolError(
                    code=ProtocolErrorCode.UNAUTHORIZED,
                    message="Authentication expired.",
                )
            )

        agent = build_agent(
            FakeOidcSetup(),
            session_starter=fail_start,
            provider=openai_provider,
            environ_before_dotenv_load={"OPENAI_API_KEY": "sk-test-openai"},
        )
        cast(Any, agent)._command_controller.execute = AsyncMock(return_value=None)
        cast(Any, agent)._record_skill_command = MagicMock()
        cast(Any, agent)._prepare_turn_input = AsyncMock(return_value=MagicMock())

        with pytest.raises(RequestError) as exc_info:
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        assert exc_info.value.code == UNAUTHENTICATED
        assert agent._auth._reauth_required_providers == {None}

        # When OpenAI is the active provider, a Mistral failure + retry must
        # only clear Mistral and preserve the provider-less requirement.
        mistral_outcomes: list[PublicError | None] = [
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid Mistral API key.",
                details={"provider": "mistral", "httpStatus": 401},
            ),
            None,
        ]
        mistral_override = ConfigView.model_construct(
            active_model=ModelConfigView(
                name="devstral-2",
                alias="devstral-2",
                thinking="off",
                supports_images=True,
                display_name="Devstral 2",
            ),
            default_model_alias="gpt-4o",
        )
        mistral_app_server = MagicMock(spec=AppServerSession)
        mistral_app_server.turn_active = False
        mistral_app_server.unsolicited_events_pending = False
        mistral_app_server.resources = MagicMock()
        mistral_app_server.resources.runtime.stats = AgentStatsSnapshot()
        mistral_app_server.resources.config.current = mistral_override
        mistral_app_server.resources.feedback.should_show = AsyncMock(
            return_value=False
        )
        mistral_app_server.state.turns = []

        async def mistral_act(
            *_args: Any, **_kwargs: Any
        ) -> AsyncIterator[AppServerEvent]:
            outcome = mistral_outcomes.pop(0)
            if outcome is not None:
                raise AppServerTurnError(outcome)
            if False:
                yield

        mistral_app_server.act = mistral_act
        mistral_session = AcpSession(
            session_id="session-mistral-override",
            app_server=cast(AppServerSession, mistral_app_server),
            cwd=tmp_path,
            commands=MagicMock(),
        )
        agent.sessions[mistral_session.id] = mistral_session

        with pytest.raises(RequestError):
            await agent.prompt(
                mistral_session.id, [TextContentBlock(type="text", text="fail")]
            )
        await agent.prompt(
            mistral_session.id, [TextContentBlock(type="text", text="retry")]
        )
        assert agent._auth._reauth_required_providers == {None}
        assert await agent._auth.can_skip_initial_auth() is False

        # Recovering on the active OpenAI provider clears the provider-less entry.
        openai_outcomes: list[PublicError | None] = [
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Invalid OpenAI API key.",
                details={"provider": "openai", "httpStatus": 401},
            ),
            None,
        ]
        openai_override = ConfigView.model_construct(
            active_model=ModelConfigView(
                name="gpt-4.1",
                alias="gpt-4.1",
                thinking="off",
                supports_images=True,
                display_name="GPT-4.1",
            ),
            default_model_alias="gpt-4o",
        )
        openai_app_server = MagicMock(spec=AppServerSession)
        openai_app_server.turn_active = False
        openai_app_server.unsolicited_events_pending = False
        openai_app_server.resources = MagicMock()
        openai_app_server.resources.runtime.stats = AgentStatsSnapshot()
        openai_app_server.resources.config.current = openai_override
        openai_app_server.resources.feedback.should_show = AsyncMock(return_value=False)
        openai_app_server.state.turns = []

        async def openai_act(
            *_args: Any, **_kwargs: Any
        ) -> AsyncIterator[AppServerEvent]:
            outcome = openai_outcomes.pop(0)
            if outcome is not None:
                raise AppServerTurnError(outcome)
            if False:
                yield

        openai_app_server.act = openai_act
        openai_session = AcpSession(
            session_id="session-openai-active",
            app_server=cast(AppServerSession, openai_app_server),
            cwd=tmp_path,
            commands=MagicMock(),
        )
        agent.sessions[openai_session.id] = openai_session

        with pytest.raises(RequestError):
            await agent.prompt(
                openai_session.id, [TextContentBlock(type="text", text="fail")]
            )
        await agent.prompt(
            openai_session.id, [TextContentBlock(type="text", text="retry")]
        )
        assert agent._auth._reauth_required_providers == set()
        assert await agent._auth.can_skip_initial_auth() is True

    @pytest.mark.asyncio
    async def test_cancelled_retry_after_401_preserves_reauth_required(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        """Finding 1: a 401 followed by a retry cancelled before the model
        replies must NOT clear the sign-in requirement.
        """
        from acp.schema import TextContentBlock

        from vibe.app_server.models import PublicTurn, PublicTurnStatus

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        dead_key = "revoked-key-cancelled-retry"
        env_file.write_text(f"MISTRAL_API_KEY={dead_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(dead_key, cache_whoami=False)

        oidc = FakeOidcSetup()
        browser = RecordingBrowser()
        agent = build_agent(
            oidc,
            browser=browser,
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )

        # 1. Initial prompt fails with HTTP 401 -> arms re-auth.
        await self._trigger_turn_401(agent, provider="mistral")
        assert agent._auth.reauth_required is True

        # 2. Retry prompt is interrupted/cancelled before the model replies.
        retry_session_id = self._attach_failing_session(agent, error=None)
        retry_session = agent.sessions[retry_session_id]
        retry_session.app_server.state.turns = [
            PublicTurn(
                id="turn-cancelled",
                session_id=retry_session_id,
                status=PublicTurnStatus.INTERRUPTED,
                started_at=1,
                completed_at=2,
            )
        ]
        prompt_response = await agent.prompt(
            retry_session_id, [TextContentBlock(type="text", text="retry")]
        )
        assert prompt_response.stop_reason == "cancelled"
        assert agent._auth.reauth_required is True
        assert await agent._auth.can_skip_initial_auth() is False

        # 3. Also verify mid-turn cancel when no turn record was written yet.
        retry_session.app_server.state.turns = []

        async def _cancelled_act(*_args: object, **_kwargs: object):
            await retry_session.cancel_prompt()
            if False:
                yield

        retry_session.app_server.act = _cancelled_act
        await agent.prompt(
            retry_session_id, [TextContentBlock(type="text", text="retry-2")]
        )
        assert agent._auth.reauth_required is True

        # 4. Next browser-auth must still launch OIDC instead of skipping.
        auth_response = await agent.authenticate("browser-auth")
        assert auth_response is not None and auth_response.field_meta is not None
        assert auth_response.field_meta["browser-auth"]["status"] == "completed"
        assert oidc.started == ["attempt-1"]
        assert browser.urls == [AUTHORIZATION_URL]
        assert dead_key not in env_file.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["delegated", "browser"])
    async def test_oidc_sign_in_without_prior_401_preserves_working_key_even_when_customer_id_matches(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, method: str
    ) -> None:
        """Finding 2: delegated or browser OIDC sign-in with NO prior 401 must
        leave a working API key untouched even when cached customer_id matches.
        """
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        working_key = "working-legacy-vibe-key-no-401"
        env_file.write_text(f"MISTRAL_API_KEY={working_key}\n", encoding="utf-8")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(working_key, customer_id="cust-a", cache_whoami=True)

        customer_lookup_calls = 0

        async def _fetch_matching_customer() -> str | None:
            nonlocal customer_lookup_calls
            customer_lookup_calls += 1
            return "cust-a"

        oidc = FakeOidcSetup()

        async def context_loader() -> OnboardingContext:
            if method == "browser":
                # Different tenant forces browser-auth to run OIDC without a 401.
                return OnboardingContext(
                    provider=build_mistral_provider(
                        browser_auth_base_url="https://console.acme.internal",
                        browser_auth_api_base_url="https://console.acme.internal/api",
                    )
                )
            return OnboardingContext(provider=build_mistral_provider())

        agent = VibeAcpAgent(
            onboarding_context_loader=context_loader,
            oidc_setup=oidc,
            browser_opener=RecordingBrowser(),
            environ_before_dotenv_load={},
            oidc_customer_id_fetcher=_fetch_matching_customer,
            oidc_poll_interval=0,
        )
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)

        assert agent._auth.reauth_required is False
        if method == "delegated":
            started = await agent.authenticate(
                "browser-auth-delegated", action="start", signInTarget="mistral"
            )
            assert started is not None and started.field_meta is not None
            attempt_id = started.field_meta["browser-auth-delegated"]["attemptId"]
            completed = await agent.authenticate(
                "browser-auth-delegated", action="complete", attemptId=attempt_id
            )
            assert completed is not None and completed.field_meta is not None
            assert (
                completed.field_meta["browser-auth-delegated"]["status"] == "completed"
            )
        else:
            completed = await agent.authenticate("browser-auth", signInTarget="mistral")
            assert completed is not None and completed.field_meta is not None
            assert completed.field_meta["browser-auth"]["status"] == "completed"

        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        assert working_key in env_file.read_text(encoding="utf-8")
        assert customer_lookup_calls == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store", ["dotenv", "keyring"])
    async def test_replacement_key_saved_after_401_before_signin_starts_is_preserved(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, store: str
    ) -> None:
        """Finding 3 (Race 1): key A gets a 401, another client saves key B
        before sign-in starts -> sign-in must NOT snapshot or remove key B.
        """
        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.utils.keyring import (
            API_KEY_KEYRING_SERVICE,
            clear_api_key_keyring_cache,
            get_api_key_from_keyring,
        )

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        key_a = "rejected-key-a-before-signin"
        key_b = "replacement-key-b-before-signin"
        backend = FakeKeyring()
        if store == "dotenv":
            env_file.write_text(f"MISTRAL_API_KEY={key_a}\n", encoding="utf-8")
        else:
            monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
            backend.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = key_a
            keyring.set_keyring(backend)
            clear_api_key_keyring_cache()
            # Populate process cache with key A to verify fresh uncached reads.
            assert get_api_key_from_keyring("MISTRAL_API_KEY") == key_a

        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        # Even if both A and B have eligible legacy Vibe metadata with matching
        # customer_id, only A was rejected so B must never be deleted.
        self._record_key_scope(key_a, customer_id="cust-a", cache_whoami=True)
        self._record_key_scope(key_b, customer_id="cust-a", cache_whoami=True)

        async def _fetch_matching_customer() -> str | None:
            return "cust-a"

        async def context_loader() -> OnboardingContext:
            return OnboardingContext(provider=build_mistral_provider())

        agent = VibeAcpAgent(
            onboarding_context_loader=context_loader,
            oidc_setup=FakeOidcSetup(),
            browser_opener=RecordingBrowser(),
            environ_before_dotenv_load={},
            oidc_customer_id_fetcher=_fetch_matching_customer,
            oidc_poll_interval=0,
        )
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)

        # 1. Key A gets HTTP 401 -> captures fingerprint of A.
        await self._trigger_turn_401(agent, provider="mistral")

        # 2. Another client writes replacement key B before sign-in starts.
        if store == "dotenv":
            env_file.write_text(f"MISTRAL_API_KEY={key_b}\n", encoding="utf-8")
        else:
            backend.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = key_b

        # 3. OIDC sign-in completes -> key B survives intact.
        response = await agent.authenticate("browser-auth")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        if store == "dotenv":
            assert key_b in env_file.read_text(encoding="utf-8")
        else:
            assert (
                backend.store.get((API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")) == key_b
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store", ["dotenv", "keyring"])
    async def test_replacement_key_saved_during_async_account_lookup_is_preserved(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, store: str
    ) -> None:
        """Finding 3 (Race 2): key A gets a 401, sign-in snapshots A, and
        another client saves key B while waiting for the async account lookup
        -> fresh read after lookup must abort removal and keep key B intact.
        """
        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.utils.keyring import (
            API_KEY_KEYRING_SERVICE,
            clear_api_key_keyring_cache,
            get_api_key_from_keyring,
        )

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        env_file = config_dir / ".env"
        key_a = "rejected-key-a-during-lookup"
        key_b = "replacement-key-b-during-lookup"
        backend = FakeKeyring()
        if store == "dotenv":
            env_file.write_text(f"MISTRAL_API_KEY={key_a}\n", encoding="utf-8")
        else:
            monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
            backend.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = key_a
            keyring.set_keyring(backend)
            clear_api_key_keyring_cache()
            # Populate process cache with key A so stale cache reads would fail.
            assert get_api_key_from_keyring("MISTRAL_API_KEY") == key_a

        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(key_a, customer_id="cust-a", cache_whoami=True)

        async def _swap_during_account_lookup() -> str | None:
            if store == "dotenv":
                env_file.write_text(f"MISTRAL_API_KEY={key_b}\n", encoding="utf-8")
            else:
                backend.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = key_b
            return "cust-a"

        async def context_loader() -> OnboardingContext:
            return OnboardingContext(provider=build_mistral_provider())

        agent = VibeAcpAgent(
            onboarding_context_loader=context_loader,
            oidc_setup=FakeOidcSetup(),
            browser_opener=RecordingBrowser(),
            environ_before_dotenv_load={},
            oidc_customer_id_fetcher=_swap_during_account_lookup,
            oidc_poll_interval=0,
        )
        client = FakeClient()
        agent.on_connect(client)
        client.on_connect(agent)

        await self._trigger_turn_401(agent, provider="mistral")
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        if store == "dotenv":
            assert key_b in env_file.read_text(encoding="utf-8")
        else:
            assert (
                backend.store.get((API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")) == key_b
            )

    @pytest.mark.asyncio
    async def test_unidentifiable_rejected_key_at_401_leaves_storage_untouched(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        """Finding 3 (fail-closed): when the rejected key cannot be identified
        at 401 time (e.g. keyring was locked during the 401), storage is left
        alone even if an eligible key is readable when sign-in starts.
        """
        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.utils.keyring import (
            API_KEY_KEYRING_SERVICE,
            clear_api_key_keyring_cache,
        )

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        key_b = "key-readable-only-after-401"
        locked_backend = FakeKeyring(error=KeyringError("keychain locked"))
        keyring.set_keyring(locked_backend)
        clear_api_key_keyring_cache()
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(key_b, cache_whoami=False)

        agent = build_agent(
            FakeOidcSetup(),
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )

        # 401 occurs while keyring is locked -> rejected key cannot be identified.
        await self._trigger_turn_401(agent, provider="mistral")

        # Keyring unlocks before sign-in starts and holds key_b.
        unlocked_backend = FakeKeyring()
        unlocked_backend.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = key_b
        keyring.set_keyring(unlocked_backend)
        clear_api_key_keyring_cache()

        response = await agent.authenticate("browser-auth")
        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert (
            unlocked_backend.store.get((API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY"))
            == key_b
        )

    @pytest.mark.asyncio
    async def test_legacy_keyring_different_workspace_key_survives_current_service_cleanup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 4: when the current keyring service holds rejected key A and
        the legacy keyring service holds a different workspace key B, cleanup
        deletes ONLY key A and leaves key B intact.
        """
        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth.whoami import load_api_key_scope
        from vibe.utils.keyring import (
            API_KEY_KEYRING_SERVICE,
            LEGACY_API_KEY_KEYRING_SERVICES,
            clear_api_key_keyring_cache,
        )

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        legacy_service = LEGACY_API_KEY_KEYRING_SERVICES[0]
        rejected_key_a = "rejected-vibe-key-in-current-service"
        workspace_key_b = "different-workspace-key-in-legacy-service"

        backend = FakeKeyring()
        backend.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = rejected_key_a
        backend.store[(legacy_service, "MISTRAL_API_KEY")] = workspace_key_b
        keyring.set_keyring(backend)
        clear_api_key_keyring_cache()

        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        principal_a = self._record_key_scope(rejected_key_a, cache_whoami=False)

        agent = build_agent(
            FakeOidcSetup(),
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )

        await self._trigger_turn_401(agent, provider="mistral")
        response = await agent.authenticate("browser-auth")

        assert response is not None and response.field_meta is not None
        assert response.field_meta["browser-auth"]["status"] == "completed"
        assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
        # Only rejected key A in current service is removed; workspace key B in
        # legacy service survives untouched.
        assert (API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY") not in backend.store
        assert backend.store.get((legacy_service, "MISTRAL_API_KEY")) == workspace_key_b
        assert load_api_key_scope(principal_a) is None

    @pytest.mark.asyncio
    async def test_legacy_keyring_only_rejected_key_is_cleaned_up_without_affecting_current(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 4 complement: when only the legacy keyring service holds
        rejected key A, cleanup removes it; when the current service holds a
        different PAYG key B (higher precedence), neither entry is touched.
        """
        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.utils.keyring import (
            API_KEY_KEYRING_SERVICE,
            LEGACY_API_KEY_KEYRING_SERVICES,
            clear_api_key_keyring_cache,
        )

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        legacy_service = LEGACY_API_KEY_KEYRING_SERVICES[0]
        rejected_legacy_key = "rejected-vibe-key-in-legacy-service"

        # (a) Legacy service alone holds rejected key A -> deleted.
        backend = FakeKeyring()
        backend.store[(legacy_service, "MISTRAL_API_KEY")] = rejected_legacy_key
        keyring.set_keyring(backend)
        clear_api_key_keyring_cache()
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(rejected_legacy_key, cache_whoami=False)

        agent = build_agent(
            FakeOidcSetup(),
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )
        await self._trigger_turn_401(agent, provider="mistral")
        await agent.authenticate("browser-auth")
        assert (legacy_service, "MISTRAL_API_KEY") not in backend.store

        # (b) Current service holds PAYG key B (higher precedence) and legacy
        #     holds dead Vibe key A -> 401 rejected B (PAYG), so neither is deleted.
        payg_key_b = "active-payg-key-in-current-service"
        backend2 = FakeKeyring()
        backend2.store[(API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = payg_key_b
        backend2.store[(legacy_service, "MISTRAL_API_KEY")] = rejected_legacy_key
        keyring.set_keyring(backend2)
        clear_api_key_keyring_cache()
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
        self._record_key_scope(
            payg_key_b,
            plan_type="api",
            api_key_scope="workspace",
            is_vibe_api_key=False,
            cache_whoami=False,
        )

        agent2 = build_agent(
            FakeOidcSetup(),
            use_real_api_key_remover=True,
            environ_before_dotenv_load={},
        )
        await self._trigger_turn_401(agent2, provider="mistral")
        await agent2.authenticate("browser-auth")
        assert (
            backend2.store.get((API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY"))
            == payg_key_b
        )
        assert (
            backend2.store.get((legacy_service, "MISTRAL_API_KEY"))
            == rejected_legacy_key
        )
