from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import errno
import os
import time
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2
from joserfc import jwt
from joserfc.jwk import RSAKey
import keyring
import pytest

from vibe.setup.auth import _oidc_service
from vibe.setup.auth._auth_mechanism import AuthMechanism, read_persisted_auth_mechanism
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcTokens,
    bump_oidc_slot_generation,
)
from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

_REAL_ASYNCIO_SLEEP = asyncio.sleep
ISSUER = "https://issuer.example"
CLIENT_ID = "vibe-public-cli"
AUDIENCE = "https://api.example"
SUBJECT = "device-subject-123"
ACCESS_TOKEN = "device-access-secret"
REFRESH_TOKEN = "device-refresh-secret"
DEVICE_CODE = "device-code-secret"
USER_CODE = "WDJB-MJHT"
VERIFICATION_URI = "https://issuer.example/device"
VERIFICATION_URI_COMPLETE = f"{VERIFICATION_URI}?user_code={USER_CODE}"


class FakeStore(OidcCredentialStore):
    def __init__(self, raw: str | None = None) -> None:
        self.raw = raw
        self.saved: list[OidcTokens] = []
        self.clears = 0

    def _load(self) -> OidcTokens | None:
        return (
            OidcTokens.model_validate_json(self.raw) if self.raw is not None else None
        )

    def _save(self, tokens: OidcTokens) -> None:
        self.raw = tokens.model_dump_json()
        self.saved.append(tokens)

    def _clear(
        self,
        *,
        leftovers: bool = True,
        keep_sealed: bool = False,
        keep_keyring: bool = False,
        keep_overflow: bool = False,
        keep_file_primary: bool = False,
    ) -> None:
        self.raw = None
        self.clears += 1


@dataclass
class FakeDeviceIssuer:
    key: RSAKey
    metadata: dict[str, Any] = field(
        default_factory=lambda: {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "device_authorization_endpoint": f"{ISSUER}/device_authorization",
            "jwks_uri": f"{ISSUER}/jwks",
            "userinfo_endpoint": f"{ISSUER}/userinfo",
            "revocation_endpoint": f"{ISSUER}/revoke",
            "id_token_signing_alg_values_supported": ["RS256"],
        }
    )
    device_status: int = 200
    device_raw_body: str | None = None
    device_response: dict[str, Any] = field(
        default_factory=lambda: {
            "device_code": DEVICE_CODE,
            "user_code": USER_CODE,
            "verification_uri": VERIFICATION_URI,
            "verification_uri_complete": VERIFICATION_URI_COMPLETE,
            "expires_in": 600,
            "interval": 5,
        }
    )
    authorization: dict[str, list[str]] = field(default_factory=dict)
    poll_responses: list[
        tuple[int, dict[str, Any]]
        | tuple[int, dict[str, Any], dict[str, str]]
        | Exception
    ] = field(default_factory=list)
    poll_hook: Callable[[int], None] | None = None
    refresh_response: dict[str, Any] = field(
        default_factory=lambda: {
            "access_token": "refreshed-device-access",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    requests: list[httpx2.Request] = field(default_factory=list)
    device_forms: list[dict[str, list[str]]] = field(default_factory=list)
    token_forms: list[dict[str, list[str]]] = field(default_factory=list)
    revocations: list[dict[str, list[str]]] = field(default_factory=list)

    def sign(self, **overrides: Any) -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": SUBJECT,
            "iat": now,
            "exp": now + 3600,
            **overrides,
        }
        return jwt.encode({"alg": "RS256", "kid": "issuer-key"}, claims, self.key)

    def token_response(self, **id_token_overrides: Any) -> dict[str, Any]:
        return {
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "id_token": self.sign(**id_token_overrides),
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    def reply(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        assert request.url.host == "issuer.example"
        assert "authorization" not in request.headers
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(200, json=self.metadata)
        if request.url.path == "/jwks":
            return httpx2.Response(200, json={"keys": [self.key.as_dict()]})
        if request.url.path == "/device_authorization":
            assert request.method == "POST"
            form = parse_qs(request.content.decode())
            self.device_forms.append(form)
            if self.device_raw_body is not None:
                return httpx2.Response(self.device_status, text=self.device_raw_body)
            return httpx2.Response(self.device_status, json=self.device_response)
        if request.url.path == "/token":
            assert request.method == "POST"
            form = parse_qs(request.content.decode())
            self.token_forms.append(form)
            if form["grant_type"] == ["authorization_code"]:
                nonce = self.authorization.get("nonce", [None])[0]
                overrides = {"nonce": nonce} if nonce is not None else {}
                return httpx2.Response(200, json=self.token_response(**overrides))
            if form["grant_type"] == ["urn:ietf:params:oauth:grant-type:device_code"]:
                assert form["client_id"] == [CLIENT_ID]
                assert form["device_code"] == [DEVICE_CODE]
                assert "client_secret" not in form
                if self.poll_hook is not None:
                    self.poll_hook(len(self.token_forms))
                if self.poll_responses:
                    item = self.poll_responses.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    if len(item) == 3:
                        status, payload, headers = item
                        return httpx2.Response(status, json=payload, headers=headers)
                    status, payload = item
                    return httpx2.Response(status, json=payload)
                return httpx2.Response(200, json=self.token_response())
            assert form["grant_type"] == ["refresh_token"]
            assert form["refresh_token"] == [REFRESH_TOKEN]
            payload = dict(self.refresh_response)
            payload.setdefault("id_token", self.sign())
            return httpx2.Response(200, json=payload)
        if request.url.path == "/revoke":
            assert request.method == "POST"
            self.revocations.append(parse_qs(request.content.decode()))
            return httpx2.Response(200)
        raise AssertionError(f"Unexpected endpoint: {request.url.path}")


@dataclass
class DeviceFlowHarness:
    issuer: FakeDeviceIssuer
    store: FakeStore
    service: OidcService
    sessions: list[httpx2.AsyncClient]
    sleeps: list[float]


@pytest.fixture(autouse=True)
def isolated_oidc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)

    def no_keyring(*args: object, **kwargs: object) -> None:
        pytest.fail("OIDC device flow tests must use FakeStore, not keyring")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, no_keyring)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> DeviceFlowHarness:
    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    issuer = FakeDeviceIssuer(key=key)
    client = OidcClient(OidcConfig.from_env())
    store = FakeStore()
    sessions: list[httpx2.AsyncClient] = []
    sleeps: list[float] = []

    def make_session() -> AsyncOAuth2Client:
        session = AsyncOAuth2Client(
            client_id=client.config.client_id,
            token_endpoint_auth_method="none",
            revocation_endpoint_auth_method="none",
            redirect_uri=client.config.redirect_uri,
            scope=client.config.scope,
            code_challenge_method="S256",
            transport=httpx2.MockTransport(issuer.reply),
            follow_redirects=False,
        )
        sessions.append(cast(httpx2.AsyncClient, session))
        return session

    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(client, "session", make_session)
    monkeypatch.setattr(_oidc_service.asyncio, "sleep", fast_sleep)
    service = OidcService(client, store)
    return DeviceFlowHarness(
        issuer=issuer, store=store, service=service, sessions=sessions, sleeps=sleeps
    )


async def _wait_done(attempt: OidcAttempt) -> None:
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)


@pytest.mark.asyncio
async def test_device_flow_pending_slow_down_then_completes_and_persists(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.poll_responses = [
        (400, {"error": "authorization_pending"}),
        (400, {"error": "slow_down"}),
        (400, {"error": "authorization_pending"}),
    ]
    changed = 0

    def on_changed() -> None:
        nonlocal changed
        changed += 1

    harness.service.on_credentials_changed = on_changed
    attempt = await harness.service.start()
    assert attempt.flow == "device"
    await _wait_done(attempt)

    assert attempt.status == "completed"
    assert attempt.detail is None
    assert attempt.authorization_url is None
    assert attempt.verification_uri == VERIFICATION_URI
    assert attempt.verification_uri_complete == VERIFICATION_URI_COMPLETE
    assert attempt.user_code == USER_CODE
    assert attempt.expires_in == 600
    assert harness.issuer.device_forms == [
        {
            "client_id": [CLIENT_ID],
            "scope": ["openid offline_access email profile"],
            "audience": [AUDIENCE],
        }
    ]
    # RFC 8628 section 3.5: slow_down increases polling interval by 5s for all subsequent polls.
    assert harness.sleeps == [5, 5, 10, 10]
    assert len(harness.store.saved) == 1
    saved = harness.store.saved[0]
    assert saved.issuer == ISSUER
    assert saved.client_id == CLIENT_ID
    assert saved.audience == AUDIENCE
    assert saved.subject == SUBJECT
    assert saved.access_token.get_secret_value() == ACCESS_TOKEN
    assert saved.refresh_token is not None
    assert saved.refresh_token.get_secret_value() == REFRESH_TOKEN
    assert saved.session_id
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    assert changed == 1
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
async def test_device_flow_omits_verification_uri_complete_when_absent(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.device_response.pop("verification_uri_complete")
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "completed"
    assert attempt.verification_uri == VERIFICATION_URI
    assert attempt.verification_uri_complete is None
    assert attempt.user_code == USER_CODE


@pytest.mark.asyncio
async def test_device_flow_missing_endpoint_fails_with_clear_message(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.metadata.pop("device_authorization_endpoint")
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert (
        attempt.detail == "OIDC issuer does not support the device authorization flow; "
        "set VIBE_CLI_OIDC_FLOW=browser to use browser sign-in"
    )
    assert harness.store.saved == []
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("oauth_error", "expected_message"),
    [
        ("access_denied", "OIDC sign-in was denied."),
        ("expired_token", "OIDC device code expired; retry sign-in"),
    ],
)
async def test_device_flow_terminal_oauth_errors(
    harness: DeviceFlowHarness, oauth_error: str, expected_message: str
) -> None:
    harness.issuer.poll_responses = [
        (400, {"error": "authorization_pending"}),
        (
            400,
            {"error": oauth_error, "error_description": f"secret-{DEVICE_CODE}-detail"},
        ),
    ]
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert attempt.detail == expected_message
    assert DEVICE_CODE not in (attempt.detail or "")
    assert harness.store.saved == []


@pytest.mark.asyncio
async def test_device_flow_expires_locally_when_deadline_elapses(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(_oidc_service, "_monotonic", lambda: now)

    async def advancing_sleep(delay: float) -> None:
        nonlocal now
        harness.sleeps.append(delay)
        now += delay
        await _REAL_ASYNCIO_SLEEP(0)

    monkeypatch.setattr(_oidc_service.asyncio, "sleep", advancing_sleep)
    harness.issuer.device_response["expires_in"] = 12
    harness.issuer.device_response["interval"] = 5
    harness.issuer.poll_responses = [(400, {"error": "authorization_pending"})] * 10

    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.detail == "OIDC device code expired; retry sign-in"
    # After 2 polls (10s elapsed), remaining (2s) <= interval (5s): fail immediately with no dead sleep.
    assert harness.sleeps == [5.0, 5.0]
    assert harness.store.saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_interval", "expected_sleep"), [(0.1, 1.0), (0, 5.0), (-3, 5.0), (None, 5.0)]
)
async def test_device_flow_interval_floor_and_default(
    harness: DeviceFlowHarness, raw_interval: Any, expected_sleep: float
) -> None:
    harness.issuer.device_response["interval"] = raw_interval
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "completed"
    assert harness.sleeps == [expected_sleep]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", [None, ""])
async def test_device_flow_empty_or_missing_endpoint_fails_clearly(
    harness: DeviceFlowHarness, endpoint: str | None
) -> None:
    if endpoint is None:
        harness.issuer.metadata.pop("device_authorization_endpoint")
    else:
        harness.issuer.metadata["device_authorization_endpoint"] = endpoint
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert (
        attempt.detail == "OIDC issuer does not support the device authorization flow; "
        "set VIBE_CLI_OIDC_FLOW=browser to use browser sign-in"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("patch", "expected_match"),
    [
        ({"user_code": "   "}, "invalid"),
        ({"user_code": "AB\x1b[31mCD"}, "invalid"),
        ({"user_code": "AB\nCD"}, "invalid"),
        ({"user_code": "A" * 65}, "invalid"),
        ({"expires_in": 0}, "invalid"),
        ({"expires_in": -10}, "invalid"),
        ({"verification_uri": "http://127.0.0.1:8080/device"}, "HTTPS"),
        ({"verification_uri": "https://issuer.example/dev\r\nice"}, "control"),
        (
            {"verification_uri_complete": "https://evil.example/device?user_code=X"},
            "origin",
        ),
        (
            {
                "verification_uri_complete": (
                    "https://issuer.example/device?user_code=AB CD"
                )
            },
            "whitespace",
        ),
    ],
)
async def test_device_flow_rejects_unsafe_or_malformed_authorization_response(
    harness: DeviceFlowHarness, patch: dict[str, Any], expected_match: str
) -> None:
    harness.issuer.device_response.update(patch)
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert expected_match.lower() in (attempt.detail or "").lower()
    assert harness.store.saved == []


@pytest.mark.asyncio
async def test_device_flow_rejects_unknown_400_oauth_error(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.poll_responses = [
        (400, {"error": "invalid_grant", "error_description": "secret-backend-detail"})
    ]
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert attempt.detail == "OIDC device sign-in failed; retry sign-in"
    assert "secret-backend-detail" not in (attempt.detail or "")


@pytest.mark.asyncio
async def test_device_flow_handles_http_429_with_retry_after(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.poll_responses = [
        (429, {"error": "rate_limited"}, {"Retry-After": "15"}),
        (400, {"error": "authorization_pending"}),
    ]
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "completed"
    # First poll at 5s -> 429 bumps interval to 10s and honors Retry-After=15s -> next poll at 10s.
    assert harness.sleeps == [5.0, 15.0, 10.0]


@pytest.mark.asyncio
async def test_device_flow_recovers_from_transient_5xx_and_transport_errors(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.poll_responses = [
        (503, {"error": "temporarily_unavailable"}),
        httpx2.ConnectError("transient network drop"),
        (502, {"error": "bad_gateway"}),
    ]
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "completed"
    assert len(harness.store.saved) == 1


@pytest.mark.asyncio
async def test_device_flow_fails_after_consecutive_transient_errors_exhausted(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.poll_responses = [(503, {"error": "down"})] * 4
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.detail == "OIDC device sign-in failed; retry sign-in"
    assert harness.store.saved == []


@pytest.mark.asyncio
async def test_device_flow_cancellation_stops_polling_and_closes_session(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    polled = asyncio.Event()
    gate = asyncio.Event()
    done_events: list[str] = []
    harness.service.on_attempt_done = lambda _attempt, status: done_events.append(
        status
    )

    async def blocking_sleep(delay: float) -> None:
        harness.sleeps.append(delay)
        polled.set()
        await gate.wait()

    monkeypatch.setattr(_oidc_service.asyncio, "sleep", blocking_sleep)

    attempt = await harness.service.start()
    await asyncio.wait_for(polled.wait(), 2)
    assert attempt.user_code == USER_CODE
    assert attempt.verification_uri == VERIFICATION_URI

    await harness.service.cancel(attempt.attempt_id)

    assert done_events == ["cancelled"]
    assert harness.store.saved == []
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
async def test_device_flow_session_supports_refresh_fencing_and_sign_out_revocation(
    harness: DeviceFlowHarness,
) -> None:
    attempt = await harness.service.start()
    await _wait_done(attempt)
    assert attempt.status == "completed"

    # Refresh works for a device-flow session (nonce=None, same issuer/client/audience).
    refreshed = await harness.service.access_tokens(force_refresh=True)
    assert refreshed.access_token.get_secret_value() == "refreshed-device-access"
    assert refreshed.subject == SUBJECT

    # Generation fencing invalidates stale in-flight refresh on logout.
    original_refresh = harness.store.raw
    assert original_refresh is not None
    bump_oidc_slot_generation()

    # Sign-out revokes the refresh token and clears persisted auth mechanism.
    await harness.service.clear()
    assert harness.store.raw is None
    assert read_persisted_auth_mechanism() is None
    assert harness.issuer.revocations == [
        {
            "token": [REFRESH_TOKEN],
            "token_type_hint": ["refresh_token"],
            "client_id": [CLIENT_ID],
        }
    ]


@pytest.mark.asyncio
async def test_device_flow_auto_selected_over_ssh_and_overridable_to_browser(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")

    attempt = await harness.service.start()
    assert attempt.flow == "device"
    await _wait_done(attempt)
    assert attempt.status == "completed"

    # Explicit flow="browser" overrides SSH auto-detection.
    loopback = await harness.service.start(flow="browser")
    assert loopback.flow == "browser"
    await harness.service.cancel(loopback.attempt_id)


class _FakeLoopbackCallback:
    def __init__(self, redirect_uri: str, state: str) -> None:
        self.redirect_uri = redirect_uri
        self.state = state
        self.result: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.closed = False

    async def __aenter__(self) -> _FakeLoopbackCallback:
        return self

    async def __aexit__(self, *args: object) -> None:
        self.closed = True
        if not self.result.done():
            self.result.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["missing_endpoint", "unauthorized_client"], ids=["no_endpoint", "400"]
)
async def test_device_flow_auto_falls_back_to_browser_when_unsupported(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")
    if reason == "missing_endpoint":
        harness.issuer.metadata.pop("device_authorization_endpoint")
    else:
        harness.issuer.device_status = 400
        harness.issuer.device_response = {
            "error": "unauthorized_client",
            "error_description": "device grant disabled for client",
        }

    callbacks: list[_FakeLoopbackCallback] = []
    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: (
            callbacks.append(c := _FakeLoopbackCallback(uri, state)) or c
        ),
    )
    done_events: list[tuple[str, str]] = []
    harness.service.on_attempt_done = lambda att, status: done_events.append((
        att.flow,
        status,
    ))

    attempt = await harness.service.start()
    assert attempt.flow == "device"
    async with asyncio.timeout(2):
        while attempt.authorization_url is None:
            await _REAL_ASYNCIO_SLEEP(0)

    assert attempt.flow == "browser"
    assert attempt.flow_fallback == "device_to_browser"
    assert attempt.flow_fallback_reason is None
    assert attempt.verification_uri is None
    assert attempt.user_code is None
    assert attempt.expires_in is None
    assert attempt.authorization_url.startswith(f"{ISSUER}/authorize?")
    harness.issuer.authorization = parse_qs(urlsplit(attempt.authorization_url).query)
    callback = callbacks[-1]
    callback.result.set_result(
        f"{callback.redirect_uri}?"
        + urlencode({"code": "fallback-auth-code", "state": callback.state})
    )
    await _wait_done(attempt)

    assert attempt.status == "completed"
    assert attempt.flow == "browser"
    assert done_events == [("browser", "success")]
    assert len(harness.store.saved) == 1
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["rpc", "env"])
@pytest.mark.parametrize(
    ("case", "expected_reason", "expected_prefix"),
    [
        (
            "missing_endpoint",
            "oidc_error",
            "OIDC issuer does not support the device authorization flow",
        ),
        (
            "unauthorized_client",
            "provider_error",
            "OIDC client is not allowed to use the device authorization flow",
        ),
    ],
)
async def test_device_flow_explicit_request_does_not_fall_back_and_hints_browser(
    harness: DeviceFlowHarness,
    monkeypatch: pytest.MonkeyPatch,
    via: str,
    case: str,
    expected_reason: str,
    expected_prefix: str,
) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")
    if via == "rpc":
        monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    else:
        monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")

    if case == "missing_endpoint":
        harness.issuer.metadata.pop("device_authorization_endpoint")
    else:
        harness.issuer.device_status = 400
        harness.issuer.device_response = {
            "error": "unauthorized_client",
            "error_description": "raw-idp-secret-detail",
        }

    attempt = (
        await harness.service.start(flow="device")
        if via == "rpc"
        else await harness.service.start()
    )
    await _wait_done(attempt)

    assert attempt.flow == "device"
    assert attempt.status == "failed"
    assert attempt.authorization_url is None
    assert attempt.error_type == "oidc_error"
    assert attempt.error_reason == expected_reason
    assert (
        attempt.detail
        == f"{expected_prefix}; set VIBE_CLI_OIDC_FLOW=browser to use browser sign-in"
    )
    assert "raw-idp-secret-detail" not in (attempt.detail or "")
    assert harness.store.saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "oauth_error", "expected_detail"),
    [
        (
            400,
            "unauthorized_client",
            "OIDC client is not allowed to use the device authorization flow; "
            "set VIBE_CLI_OIDC_FLOW=browser to use browser sign-in",
        ),
        (400, "invalid_client", "OIDC client registration was rejected by the issuer"),
        (401, "invalid_client", "OIDC client registration was rejected by the issuer"),
        (400, "invalid_scope", "OIDC requested scope was rejected by the issuer"),
        (
            400,
            "invalid_request",
            "OIDC device authorization request failed; retry sign-in",
        ),
    ],
)
async def test_device_authorization_oauth_errors_classified_as_provider_error(
    harness: DeviceFlowHarness, status_code: int, oauth_error: str, expected_detail: str
) -> None:
    harness.issuer.device_status = status_code
    harness.issuer.device_response = {
        "error": oauth_error,
        "error_description": "sensitive-backend-error",
    }
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert attempt.error_reason == "provider_error"
    assert attempt.detail == expected_detail
    assert "sensitive-backend-error" not in (attempt.detail or "")
    assert "KeyRing" not in (attempt.detail or "")
    assert harness.store.saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth_error", ["invalid_client", "invalid_scope"])
async def test_device_flow_auto_does_not_fall_back_on_invalid_client_or_scope(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch, oauth_error: str
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")
    harness.issuer.device_status = 400
    harness.issuer.device_response = {"error": oauth_error}

    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.flow == "device"
    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert attempt.error_reason == "provider_error"
    assert attempt.authorization_url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_body",
    ["not-valid-json", '{"device_code": "missing-required-fields"}', "[]"],
    ids=["invalid_json", "missing_fields", "non_object"],
)
async def test_device_authorization_malformed_body_classified_as_oidc_error(
    harness: DeviceFlowHarness, raw_body: str
) -> None:
    harness.issuer.device_raw_body = raw_body
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "failed"
    assert attempt.error_type == "oidc_error"
    assert attempt.error_reason == "oidc_error"
    assert attempt.detail == "OIDC device authorization response is invalid"
    assert harness.store.saved == []


@pytest.mark.asyncio
async def test_device_flow_backs_off_exponentially_on_consecutive_connect_timeouts(
    harness: DeviceFlowHarness,
) -> None:
    harness.issuer.poll_responses = [
        httpx2.ConnectTimeout("timeout 1"),
        httpx2.ConnectTimeout("timeout 2"),
        httpx2.ConnectTimeout("timeout 3"),
        (400, {"error": "authorization_pending"}),
    ]
    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.status == "completed"
    # RFC 8628 section 3.5: double polling interval across consecutive timeouts,
    # then reset back to base interval once a valid response arrives.
    assert harness.sleeps == [5.0, 10.0, 20.0, 40.0, 5.0]
    assert len(harness.store.saved) == 1


@pytest.mark.asyncio
async def test_device_flow_auto_fallback_survives_session_teardown_error(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")
    harness.issuer.metadata.pop("device_authorization_endpoint")

    original_session = harness.service.client.session
    created = 0

    def session_with_first_close_failure() -> AsyncOAuth2Client:
        nonlocal created
        session = original_session()
        created += 1
        if created == 1:

            async def failing_aclose() -> None:
                raise RuntimeError("transport teardown failed")

            monkeypatch.setattr(session, "aclose", failing_aclose)
        return session

    monkeypatch.setattr(
        harness.service.client, "session", session_with_first_close_failure
    )

    callbacks: list[_FakeLoopbackCallback] = []
    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: (
            callbacks.append(c := _FakeLoopbackCallback(uri, state)) or c
        ),
    )

    attempt = await harness.service.start()
    async with asyncio.timeout(2):
        while attempt.authorization_url is None:
            await _REAL_ASYNCIO_SLEEP(0)

    assert attempt.flow == "browser"
    harness.issuer.authorization = parse_qs(urlsplit(attempt.authorization_url).query)
    callback = callbacks[-1]
    callback.result.set_result(
        f"{callback.redirect_uri}?"
        + urlencode({"code": "fallback-after-close-error", "state": callback.state})
    )
    await _wait_done(attempt)

    assert attempt.status == "completed"
    assert len(harness.store.saved) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("err_no", "expected_detail"),
    [
        (
            errno.EADDRINUSE,
            "Port 8766 for the local sign-in callback is already in use; "
            "close the program using it and try again",
        ),
        (errno.EACCES, "Could not open the local sign-in callback on port 8766"),
    ],
)
async def test_device_flow_auto_fallback_bind_error_omits_device_hint(
    harness: DeviceFlowHarness,
    monkeypatch: pytest.MonkeyPatch,
    err_no: int,
    expected_detail: str,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")
    harness.issuer.metadata.pop("device_authorization_endpoint")

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(err_no, "secret-fallback-bind-detail")

    monkeypatch.setattr(_oidc_service, "OidcCallback", _FailingBindCallback)

    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.flow == "browser"
    assert attempt.status == "failed"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail is not None
    assert attempt.detail == expected_detail
    assert "VIBE_CLI_OIDC_FLOW=device" not in attempt.detail
    assert "secret-fallback-bind-detail" not in attempt.detail


def _use_auto_browser_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")


@pytest.mark.asyncio
@pytest.mark.parametrize("err_no", [errno.EADDRINUSE, errno.EPERM, errno.EACCES])
async def test_browser_auto_falls_back_to_device_flow_on_callback_bind_error(
    harness: DeviceFlowHarness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    err_no: int,
) -> None:
    _use_auto_browser_env(monkeypatch)
    callbacks: list[_FakeLoopbackCallback] = []

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(err_no, "secret-bind-os-detail")

    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: callbacks.append(c := _FailingBindCallback(uri, state)) or c,
    )

    done_events: list[tuple[str, str]] = []
    harness.service.on_attempt_done = lambda att, status: done_events.append((
        att.flow,
        status,
    ))
    harness.issuer.poll_responses = [(400, {"error": "authorization_pending"})]

    with caplog.at_level("WARNING", logger="vibe"):
        attempt = await harness.service.start()
        assert attempt.flow == "browser"
        await _wait_done(attempt)

    assert attempt.flow == "device"
    assert attempt.flow_fallback == "browser_to_device"
    assert attempt.flow_fallback_reason == "callback_bind_error"
    assert attempt.status == "completed"
    assert attempt.authorization_url is None
    assert attempt.verification_uri == VERIFICATION_URI
    assert attempt.verification_uri_complete == VERIFICATION_URI_COMPLETE
    assert attempt.user_code == USER_CODE
    assert attempt.expires_in == 600
    assert attempt.error_type is None
    assert attempt.error_reason is None
    assert len(harness.store.saved) == 1
    assert harness.store.saved[0].subject == SUBJECT
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    assert done_events == [("device", "success")]
    assert len(callbacks) == 1
    assert callbacks[0].closed
    assert all(session.is_closed for session in harness.sessions)
    # Reuses discovered metadata instead of issuing a second discovery request.
    discovery_count = sum(
        req.url.path == "/.well-known/openid-configuration"
        for req in harness.issuer.requests
    )
    assert discovery_count == 1
    assert any(
        "falling back to device sign-in" in rec.message for rec in caplog.records
    )
    assert all("secret-bind-os-detail" not in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_browser_auto_fallback_to_device_survives_session_teardown_error(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_auto_browser_env(monkeypatch)

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(errno.EADDRINUSE, "port busy")

    monkeypatch.setattr(_oidc_service, "OidcCallback", _FailingBindCallback)

    original_session = harness.service.client.session
    created = 0

    def session_with_first_close_failure() -> AsyncOAuth2Client:
        nonlocal created
        session = original_session()
        created += 1
        if created == 1:

            async def failing_aclose() -> None:
                raise RuntimeError("transport teardown failed")

            monkeypatch.setattr(session, "aclose", failing_aclose)
        return session

    monkeypatch.setattr(
        harness.service.client, "session", session_with_first_close_failure
    )

    attempt = await harness.service.start(flow="auto")
    await _wait_done(attempt)

    assert attempt.flow == "device"
    assert attempt.status == "completed"
    assert len(harness.store.saved) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("via_env", [False, True], ids=["param_browser", "env_browser"])
async def test_browser_explicit_mode_does_not_fall_back_to_device_on_bind_error(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch, via_env: bool
) -> None:
    callbacks: list[_FakeLoopbackCallback] = []

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(errno.EADDRINUSE, "secret-busy-detail")

    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: callbacks.append(c := _FailingBindCallback(uri, state)) or c,
    )

    if via_env:
        monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")
        attempt = await harness.service.start()
    else:
        monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
        attempt = await harness.service.start(flow="browser")
    await _wait_done(attempt)

    assert attempt.flow == "browser"
    assert attempt.flow_fallback is None
    assert attempt.flow_fallback_reason is None
    assert attempt.status == "failed"
    assert attempt.error_type == "unexpected_error"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail == (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert "secret-busy-detail" not in attempt.detail
    assert harness.issuer.device_forms == []
    assert harness.store.saved == []
    assert len(callbacks) == 1
    assert callbacks[0].closed
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["missing_endpoint", "unauthorized_client"], ids=["missing", "unauth"]
)
async def test_browser_auto_preserves_bind_error_when_device_flow_unsupported(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _use_auto_browser_env(monkeypatch)
    if mode == "missing_endpoint":
        harness.issuer.metadata.pop("device_authorization_endpoint")
    else:
        harness.issuer.device_status = 400
        harness.issuer.device_response = {"error": "unauthorized_client"}

    callbacks: list[_FakeLoopbackCallback] = []

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(errno.EADDRINUSE, "secret-bind-detail")

    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: callbacks.append(c := _FailingBindCallback(uri, state)) or c,
    )

    done_events: list[tuple[str, str, str | None]] = []
    harness.service.on_attempt_done = lambda att, status: done_events.append((
        att.flow,
        status,
        att.error_reason,
    ))

    attempt = await harness.service.start()
    await _wait_done(attempt)

    assert attempt.flow == "browser"
    assert attempt.flow_fallback == "skipped_unsupported"
    assert attempt.flow_fallback_reason is None
    assert attempt.status == "failed"
    assert attempt.error_type == "unexpected_error"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail == (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert "VIBE_CLI_OIDC_FLOW=device" not in attempt.detail
    assert "secret-bind-detail" not in attempt.detail
    assert done_events == [("browser", "error", "callback_bind_error")]
    if mode == "missing_endpoint":
        assert harness.issuer.device_forms == []
    else:
        assert len(harness.issuer.device_forms) == 1
    assert len(callbacks) == 1
    assert callbacks[0].closed
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
async def test_browser_auto_fallback_reason_not_exposed_while_device_request_in_flight(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``flow_fallback_reason`` stays ``None`` while ``/device_authorization`` is
    in flight so a concurrent poll never latches clients onto device chrome
    before an ``unauthorized_client`` rejection reverts the attempt to browser.
    """
    _use_auto_browser_env(monkeypatch)
    harness.issuer.device_status = 400
    harness.issuer.device_response = {"error": "unauthorized_client"}

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(errno.EADDRINUSE, "port busy")

    monkeypatch.setattr(_oidc_service, "OidcCallback", _FailingBindCallback)

    entered = asyncio.Event()
    release = asyncio.Event()
    original_request = harness.service.client.request_device_authorization

    async def delayed_device_request(session, metadata):
        entered.set()
        await release.wait()
        return await original_request(session, metadata)

    monkeypatch.setattr(
        harness.service.client, "request_device_authorization", delayed_device_request
    )

    attempt = await harness.service.start()
    await asyncio.wait_for(entered.wait(), 2)
    in_flight = harness.service.poll(attempt.attempt_id)
    assert in_flight.status == "waiting"
    assert in_flight.verification_uri is None
    assert in_flight.user_code is None
    assert in_flight.flow_fallback_reason is None

    release.set()
    await _wait_done(attempt)

    assert attempt.flow == "browser"
    assert attempt.flow_fallback == "skipped_unsupported"
    assert attempt.flow_fallback_reason is None
    assert attempt.status == "failed"
    assert attempt.error_reason == "callback_bind_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_kind", "expected_type", "expected_reason", "expected_device_detail"),
    [
        (
            "network",
            "unexpected_error",
            "network_error",
            "OIDC sign-in failed; check issuer, client registration, and token storage availability",
        ),
        (
            "invalid_client",
            "oidc_error",
            "provider_error",
            "OIDC client registration was rejected by the issuer",
        ),
        (
            "unsupported_grant_type",
            "oidc_error",
            "provider_error",
            "OIDC device authorization request failed; retry sign-in",
        ),
        (
            "plain_400",
            "oidc_error",
            "provider_error",
            "OIDC device authorization request failed; retry sign-in",
        ),
        (
            "provider",
            "oidc_error",
            "provider_error",
            "OIDC requested scope was rejected by the issuer",
        ),
        (
            "token_poll_error",
            "oidc_error",
            "oidc_error",
            "OIDC device sign-in failed; retry sign-in",
        ),
        ("denied", "oidc_error", "access_denied", "OIDC sign-in was denied."),
    ],
)
async def test_browser_auto_device_fallback_reports_device_errors_cleanly(
    harness: DeviceFlowHarness,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
    expected_type: str,
    expected_reason: str,
    expected_device_detail: str,
) -> None:
    _use_auto_browser_env(monkeypatch)
    callbacks: list[_FakeLoopbackCallback] = []

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(errno.EADDRINUSE, "secret-bind-detail")

    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: callbacks.append(c := _FailingBindCallback(uri, state)) or c,
    )

    if failure_kind == "network":
        original_reply = harness.issuer.reply

        def reply_with_device_connect_error(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/device_authorization":
                raise httpx2.ConnectError("secret-device-network-error")
            return original_reply(request)

        monkeypatch.setattr(harness.issuer, "reply", reply_with_device_connect_error)
    elif failure_kind == "invalid_client":
        harness.issuer.device_status = 400
        harness.issuer.device_response = {"error": "invalid_client"}
    elif failure_kind == "unsupported_grant_type":
        harness.issuer.device_status = 400
        harness.issuer.device_response = {"error": "unsupported_grant_type"}
    elif failure_kind == "plain_400":
        harness.issuer.device_status = 400
        harness.issuer.device_response = {}
    elif failure_kind == "provider":
        harness.issuer.device_status = 400
        harness.issuer.device_response = {"error": "invalid_scope"}
    elif failure_kind == "token_poll_error":
        harness.issuer.poll_responses = [(400, {"error": "unsupported_grant_type"})]
    else:
        harness.issuer.poll_responses = [(400, {"error": "access_denied"})]

    done_events: list[tuple[str, str, str | None]] = []
    harness.service.on_attempt_done = lambda att, status: done_events.append((
        att.flow,
        status,
        att.error_reason,
    ))

    attempt = await harness.service.start()
    await _wait_done(attempt)

    expected_bind_detail = (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert attempt.flow == "device"
    assert attempt.flow_fallback == "browser_to_device"
    assert attempt.flow_fallback_reason == "callback_bind_error"
    assert attempt.status == "failed"
    assert attempt.error_type == expected_type
    assert attempt.error_reason == expected_reason
    assert attempt.detail == (
        f"{expected_bind_detail}; device sign-in also failed: {expected_device_detail}"
    )
    assert attempt.detail is not None
    assert "secret-device-network-error" not in attempt.detail
    assert "secret-bind-detail" not in attempt.detail
    assert done_events == [("device", "error", expected_reason)]
    assert harness.store.saved == []
    assert len(callbacks) == 1
    assert callbacks[0].closed
    assert all(session.is_closed for session in harness.sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_kind", "expected_reason"),
    [
        ("state_mismatch", "unexpected_error"),
        ("access_denied", "access_denied"),
        ("token_error", "provider_error"),
        ("timeout", "browser_timeout"),
        ("cancel", None),
    ],
)
async def test_browser_auto_non_bind_failures_never_fall_back_to_device(
    harness: DeviceFlowHarness,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
    expected_reason: str | None,
) -> None:
    """In auto mode with ``device_authorization_endpoint`` advertised, only
    ``_CallbackBindError`` triggers device fallback; browser auth errors,
    timeouts, and cancellation stay on ``browser`` and never call
    ``/device_authorization``.
    """
    _use_auto_browser_env(monkeypatch)
    callbacks: list[_FakeLoopbackCallback] = []
    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: (
            callbacks.append(c := _FakeLoopbackCallback(uri, state)) or c
        ),
    )

    if failure_kind == "token_error":
        original_reply = harness.issuer.reply

        def reply_with_token_error(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/token":
                return httpx2.Response(400, json={"error": "invalid_grant"})
            return original_reply(request)

        monkeypatch.setattr(harness.issuer, "reply", reply_with_token_error)

    done_events: list[tuple[str, str, str | None]] = []
    harness.service.on_attempt_done = lambda att, status: done_events.append((
        att.flow,
        status,
        att.error_reason,
    ))

    attempt = await harness.service.start()
    async with asyncio.timeout(2):
        while attempt.authorization_url is None:
            await _REAL_ASYNCIO_SLEEP(0)

    callback = callbacks[-1]
    if failure_kind == "state_mismatch":
        callback.result.set_result(
            f"{callback.redirect_uri}?"
            + urlencode({"code": "auth-code", "state": "wrong-state"})
        )
        await _wait_done(attempt)
    elif failure_kind == "access_denied":
        callback.result.set_exception(
            OidcError("OIDC authorization was declined", reason="access_denied")
        )
        await _wait_done(attempt)
    elif failure_kind == "token_error":
        harness.issuer.authorization = parse_qs(
            urlsplit(attempt.authorization_url).query
        )
        callback.result.set_result(
            f"{callback.redirect_uri}?"
            + urlencode({"code": "auth-code", "state": callback.state})
        )
        await _wait_done(attempt)
    elif failure_kind == "timeout":
        callback.result.set_exception(TimeoutError())
        await _wait_done(attempt)
    else:
        await harness.service.cancel(attempt.attempt_id)

    assert attempt.flow == "browser"
    assert attempt.flow_fallback is None
    assert attempt.flow_fallback_reason is None
    assert attempt.verification_uri is None
    assert attempt.user_code is None
    assert harness.issuer.device_forms == []
    assert not any(
        req.url.path == "/device_authorization" for req in harness.issuer.requests
    )
    assert harness.store.saved == []
    assert len(callbacks) == 1
    assert callbacks[0].closed
    assert all(session.is_closed for session in harness.sessions)
    if failure_kind == "cancel":
        assert done_events == [("browser", "cancelled", None)]
    else:
        assert attempt.status == "failed"
        assert attempt.error_reason == expected_reason
        assert done_events == [("browser", "error", expected_reason)]


@pytest.mark.asyncio
async def test_shared_app_server_session_env_controls_browser_bind_fallback(
    harness: DeviceFlowHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a shared app server, each client's ``session_variables()`` controls
    ``VIBE_CLI_OIDC_FLOW`` independently of the server's own ``os.environ``.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    class _FailingBindCallback(_FakeLoopbackCallback):
        async def __aenter__(self) -> _FakeLoopbackCallback:
            raise OSError(errno.EADDRINUSE, "port busy")

    monkeypatch.setattr(_oidc_service, "OidcCallback", _FailingBindCallback)

    # Server process is in auto mode; client B pins VIBE_CLI_OIDC_FLOW=browser.
    _use_auto_browser_env(monkeypatch)
    with using_session_environment(
        SessionEnvironment.from_client({
            "VIBE_CLI_OIDC_ENABLED": "true",
            "VIBE_CLI_OIDC_FLOW": "browser",
            "DISPLAY": ":0",
        })
    ):
        pinned = await harness.service.start()
        await _wait_done(pinned)

    assert pinned.flow == "browser"
    assert pinned.status == "failed"
    assert pinned.error_reason == "callback_bind_error"
    assert pinned.flow_fallback is None
    assert harness.issuer.device_forms == []

    # Server process pins browser; client A leaves VIBE_CLI_OIDC_FLOW unset (auto).
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")
    with using_session_environment(
        SessionEnvironment.from_client({
            "VIBE_CLI_OIDC_ENABLED": "true",
            "DISPLAY": ":0",
        })
    ):
        auto_attempt = await harness.service.start()
        await _wait_done(auto_attempt)

    assert auto_attempt.flow == "device"
    assert auto_attempt.status == "completed"
    assert auto_attempt.flow_fallback == "browser_to_device"
    assert auto_attempt.flow_fallback_reason == "callback_bind_error"
    assert len(harness.issuer.device_forms) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_store", "over_ssh", "expected_detail"),
    [
        (
            None,
            False,
            "Could not save OIDC credentials to keyring: "
            "macOS Keychain is locked or unavailable (common over SSH); "
            "unlock it in Keychain Access or run 'security unlock-keychain' "
            "and retry (in the CLI, you can also set VIBE_TOKEN_STORE=file to "
            "store tokens in a 0600 file under $VIBE_HOME instead, or "
            "VIBE_TOKEN_STORE=memory for the current process)",
        ),
        (
            "keyring",
            True,
            "Could not save OIDC credentials to keyring: "
            "macOS Keychain is locked or unavailable "
            "(common over SSH; VIBE_TOKEN_STORE=keyring); "
            "unlock it in Keychain Access or run 'security unlock-keychain' "
            "and retry",
        ),
    ],
    ids=["local-gui-auto", "ssh-explicit-keyring"],
)
async def test_device_flow_surfaces_macos_keychain_guidance_in_attempt_detail(
    harness: DeviceFlowHarness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    token_store: str | None,
    over_ssh: bool,
    expected_detail: str,
) -> None:
    from keyring.errors import KeyringError

    from vibe.setup.auth import _oidc_credentials
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    for var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(var, raising=False)
    if over_ssh:
        monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    if token_store is None:
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, token_store)
    reset_token_store_state()
    _oidc_credentials.clear_oidc_token_cache()
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    def _fail_set(service: str, username: str, password: str) -> None:
        raise KeyringError(
            "raw-os-detail /Users/alice/Library/Keychains " + ACCESS_TOKEN
        )

    monkeypatch.setattr(keyring, "set_password", _fail_set)

    service = OidcService(harness.service.client, OidcCredentialStore())
    attempt = await service.start(flow="device")
    await _wait_done(attempt)

    assert attempt.flow == "device"
    assert attempt.status == "failed"
    assert attempt.error_type == "storage_error"
    assert attempt.error_reason == "storage_error"
    assert attempt.detail == expected_detail
    assert attempt.detail is not None
    assert "raw-os-detail" not in attempt.detail
    assert "/Users/alice" not in attempt.detail
    assert ACCESS_TOKEN not in attempt.detail
    assert REFRESH_TOKEN not in attempt.detail
    assert DEVICE_CODE not in attempt.detail
