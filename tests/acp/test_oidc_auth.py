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
from vibe.acp.agent import VibeAcpAgent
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
    async def test_browser_auth_with_flag_off_still_stores_an_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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


class TestApiKeySignOutClearsAuthMechanism:
    @pytest.mark.asyncio
    async def test_api_key_sign_out_clears_auth_mechanism_and_relogin_uses_oidc(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    @pytest.mark.parametrize("flag_value", ["1", "0"])
    async def test_api_key_sign_out_clears_dormant_oidc_session_without_reviving_it(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, flag_value: str
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", flag_value)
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
        if flag_value == "1":
            assert oidc.started == ["attempt-1"]
            assert keys.saved == []
        else:
            assert keys.saved == ["minted-key"]
            assert oidc.started == []

    @pytest.mark.asyncio
    async def test_failed_dormant_oidc_clear_preserves_api_key_pin_without_reviving_oidc(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    @pytest.mark.parametrize("flag_value", ["1", "0"])
    async def test_api_key_sign_out_clears_dormant_oidc_through_real_app_server(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, flag_value: str
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
        from vibe.setup.auth._oidc_runtime import has_stored_oidc_session

        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", flag_value)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env(require_flag=False)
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
    @pytest.mark.parametrize("flag_value", ["1", "0"])
    async def test_unreadable_keyring_during_sign_out_fails_and_keeps_api_key_pin(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, flag_value: str
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", flag_value)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env(require_flag=False)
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
    @pytest.mark.parametrize("flag_value", ["1", "0"])
    async def test_api_key_sign_out_with_skip_keyring_sign_out_escapes_broken_keyring_and_clears_working_keyring(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path, flag_value: str
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
        from vibe.utils.keyring import (
            SKIP_KEYRING_SIGN_OUT_ENV_VAR,
            set_api_key_in_keyring,
        )

        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", flag_value)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

        config = OidcConfig.from_env(require_flag=False)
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
    @pytest.mark.parametrize("flag_value", ["1", "0"])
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
        flag_value: str,
        mismatch: dict[str, str],
    ) -> None:
        import time

        import keyring

        from tests.stubs.fake_keyring import FakeKeyring
        from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache

        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", flag_value)
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env(require_flag=False)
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

        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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

        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
        monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        config = OidcConfig.from_env(require_flag=False)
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    async def test_flag_off_sign_out_clears_mechanism_and_relogin_uses_api_key(
        self, monkeypatch: pytest.MonkeyPatch, config_dir: Path
    ) -> None:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n")
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)

        oidc = FakeOidcSetup()
        keys = RecordingKeyStore()
        agent = build_agent(
            oidc,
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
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

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    (config_dir / ".env").write_text("MISTRAL_API_KEY=legacy-key\n", encoding="utf-8")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    clear_oidc_token_cache()

    config = OidcConfig.from_env(require_flag=False)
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
    service = OidcService(oidc_client, store, require_flag=False)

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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setattr(OidcService, "from_env", lambda *, require_flag=True: service)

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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setattr(
        OidcService, "from_env", lambda *, require_flag=True: fake_service
    )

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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setattr(OidcService, "from_env", lambda *, require_flag=True: service)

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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "1")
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
    monkeypatch.setattr(
        OidcService, "from_env", lambda *, require_flag=True: fake_service
    )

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
