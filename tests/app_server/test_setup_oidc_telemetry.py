from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import cast
from urllib.parse import parse_qs, urlsplit

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2
from joserfc import jwt
from joserfc.jwk import RSAKey
import pytest

from tests.conftest import build_test_vibe_config
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._setup_oidc import OidcStartResponse, SetupOidcHandler
from vibe.app_server.protocol import ClientInfo
from vibe.core.telemetry.send import TelemetryClient
from vibe.setup.auth import _oidc_client, _oidc_service
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils.http import VibeAsyncHTTPClient

_SEND_EVENT = TelemetryClient.send_telemetry_event
_REAL_STORE_LOAD = OidcCredentialStore._load
_ISSUER = "https://auth.mistral.ai"


class FakeStore(OidcCredentialStore):
    def __init__(self) -> None:
        self.tokens: OidcTokens | None = None

    async def load(self) -> OidcTokens | None:
        return self.tokens

    async def save(
        self, tokens: OidcTokens, *, complete_on_cancel: bool = False
    ) -> None:
        self.tokens = tokens

    async def clear(self) -> None:
        self.tokens = None


class FakeCallback:
    def __init__(self, redirect_uri: str, state: str) -> None:
        self.redirect_uri = redirect_uri
        self.state = state
        self.result = asyncio.get_running_loop().create_future()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if not self.result.done():
            self.result.cancel()


@pytest.fixture
def oidc_analytics(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "synthetic-org")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", _ISSUER)
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(TelemetryClient, "send_telemetry_event", _SEND_EVENT)
    config = OidcConfig.from_env()
    key = RSAKey.generate_key(2048, parameters={"kid": "analytics"})
    callbacks: list[FakeCallback] = []
    requests: list[httpx2.Request] = []
    sessions: list[httpx2.AsyncClient] = []
    nonce = ""

    enable_device_flow = {"enabled": False}

    def issuer_response(request):
        assert request.url.host == "auth.mistral.ai"
        match request.url.path:
            case "/.well-known/openid-configuration":
                metadata = {
                    "issuer": _ISSUER,
                    "authorization_endpoint": _ISSUER + "/authorize",
                    "token_endpoint": _ISSUER + "/token",
                    "jwks_uri": _ISSUER + "/jwks",
                }
                if enable_device_flow["enabled"]:
                    metadata["device_authorization_endpoint"] = (
                        _ISSUER + "/device_authorization"
                    )
                return httpx2.Response(200, json=metadata)
            case "/device_authorization":
                return httpx2.Response(
                    200,
                    json={
                        "device_code": "synthetic-device-code",
                        "user_code": "WDJB-MJHT",
                        "verification_uri": _ISSUER + "/device",
                        "verification_uri_complete": _ISSUER
                        + "/device?user_code=WDJB-MJHT",
                        "expires_in": 600,
                        "interval": 5,
                    },
                )
            case "/jwks":
                return httpx2.Response(200, json={"keys": [key.as_dict(private=False)]})
            case "/token":
                now = int(time.time())
                form = parse_qs(request.content.decode())
                claims: dict[str, object] = {
                    "iss": _ISSUER,
                    "aud": config.client_id,
                    "sub": "synthetic-user",
                    "iat": now,
                    "exp": now + 3600,
                    "sid": "synthetic-session",
                    "email": "synthetic@example.invalid",
                }
                if form.get("grant_type") != [
                    "urn:ietf:params:oauth:grant-type:device_code"
                ]:
                    claims["nonce"] = nonce
                token = jwt.encode({"alg": "RS256", "kid": "analytics"}, claims, key)
                return httpx2.Response(
                    200,
                    json={
                        "access_token": "synthetic-access",
                        "refresh_token": "synthetic-refresh",
                        "id_token": token,
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        raise AssertionError(request.url)

    def session(**kwargs):
        kwargs.pop("transport", None)
        value = AsyncOAuth2Client(
            transport=httpx2.MockTransport(issuer_response), **kwargs
        )
        sessions.append(cast(httpx2.AsyncClient, value))
        return value

    def callback(redirect_uri, state):
        value = FakeCallback(redirect_uri, state)
        callbacks.append(value)
        return value

    allow_api_key_auth = {"enabled": False}

    def analytics_response(request):
        # Producer: albe/services/auth/grants/oidc_id_token.py requires tenant
        # context; services/oidc_id_token.py requires sub/sid/email/exp claims.
        auth = request.headers.get("Authorization", "")
        if allow_api_key_auth["enabled"] and auth == "Bearer synthetic-api-key":
            requests.append(request)
            return httpx2.Response(201)
        assert auth != "Bearer synthetic-api-key"
        assert request.headers["x-external-organization-id"] == "synthetic-org"
        token = auth.removeprefix("Bearer ")
        claims = jwt.decode(token, key, algorithms=["RS256"]).claims
        assert claims["iss"] == _ISSUER
        assert claims["aud"] == config.client_id
        assert all(claim in claims for claim in ["sub", "sid", "email", "exp"])
        requests.append(request)
        return httpx2.Response(201)

    original_http_init = VibeAsyncHTTPClient.__init__

    def http_init(self, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(analytics_response)
        original_http_init(self, **kwargs)

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", http_init)
    monkeypatch.setattr(_oidc_client, "AsyncOAuth2Client", session)
    monkeypatch.setattr(_oidc_service, "OidcCallback", callback)
    store = FakeStore()
    # Runtime credential lookups read the same slot the sign-in writes.
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: store.tokens)
    service = OidcService(OidcClient(config), store)
    monkeypatch.setattr(OidcService, "from_env", classmethod(lambda cls: service))

    def set_nonce(url):
        nonlocal nonce
        nonce = parse_qs(urlsplit(url).query)["nonce"][0]

    set_nonce.allow_api_key_auth = allow_api_key_auth  # type: ignore[attr-defined]
    set_nonce.enable_device_flow = enable_device_flow  # type: ignore[attr-defined]
    return service, store, callbacks, requests, sessions, set_nonce


async def ready(service, callbacks, set_nonce):
    async with asyncio.timeout(2):
        while service._attempt.authorization_url is None:
            await asyncio.sleep(0)
    set_nonce(service._attempt.authorization_url)
    return callbacks[-1]


def sign_in_events(requests):
    payloads = [json.loads(request.content) for request in requests]
    assert sorted(p["event"] for p in payloads) == [
        "vibe.onboarding_sign_in.done",
        "vibe.onboarding_sign_in.started",
    ]
    done = next(p for p in payloads if p["event"] == "vibe.onboarding_sign_in.done")
    return payloads, done


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["success", "error", "declined", "cancelled", "disconnect", "early_cancel"],
)
@pytest.mark.parametrize("has_api_key", [False, True])
async def test_onboarding_events_follow_real_service_without_polling(
    oidc_analytics, monkeypatch, outcome, has_api_key
):
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin

    service, store, callbacks, requests, sessions, set_nonce = oidc_analytics
    if has_api_key:
        monkeypatch.setenv("MISTRAL_API_KEY", "synthetic-api-key")
        record_env_value_origin(
            "MISTRAL_API_KEY", "synthetic-api-key", EnvValueOrigin.VIBE_HOME_ENV_FILE
        )
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        if outcome == "early_cancel":
            await handler.dispatch(
                "setup/oidc-cancel", {"attemptId": result.attempt_id}
            )
            await handler.close()
            payloads = [json.loads(request.content) for request in requests]
            # Runtime OIDC mode ignores stored API keys even before login.
            assert payloads == []
            return
        callback = await ready(service, callbacks, set_nonce)
        attempt = service._attempt
        if outcome == "success":
            callback.result.set_result(
                callback.redirect_uri
                + "?state="
                + callback.state
                + "&code=synthetic-code"
            )
            await asyncio.wait_for(attempt.task, 2)
        elif outcome in {"error", "declined"}:
            callback.result.set_exception(
                OidcError("OIDC authorization was declined")
                if outcome == "declined"
                else RuntimeError("sensitive-issuer-error")
            )
            await asyncio.wait_for(attempt.task, 2)
        elif outcome == "cancelled":
            await handler.dispatch(
                "setup/oidc-cancel", {"attemptId": result.attempt_id}
            )
        await handler.close()
        if outcome != "success":
            assert requests == []
            return
        payloads, done = sign_in_events(requests)
        assert all(p["properties"]["attempt_id"] == result.attempt_id for p in payloads)
        assert done["properties"]["status"] == (
            "cancelled"
            if outcome == "disconnect"
            else "error"
            if outcome == "declined"
            else outcome
        )
        assert isinstance(done["properties"]["duration_ms"], int)
        for request, payload in zip(requests, payloads, strict=True):
            properties = payload["properties"]
            assert properties["auth_method"] == "oidc"
            assert properties["oidc_flow"] == "browser"
            assert properties["credential_source"] == "cli_oidc"
            assert properties["auth_mechanism"] == "oidc"
            assert properties["client_name"] == "vibe-rs"
            assert properties["call_source"] == "vibe_code"
            assert properties["is_main_call"] is False
            assert properties["metadata"] == {}
            assert "call_type" not in properties
            if payload["event"].endswith(".done") and outcome != "success":
                assert properties["error_type"] == (
                    "unexpected_error"
                    if outcome == "error"
                    else "oidc_error"
                    if outcome == "declined"
                    else "cancelled"
                )
            else:
                assert "error_type" not in properties
                assert "error_reason" not in properties
            assert request.url.path == "/v1/datalake/events"
            # OIDC mode ignores a stored API key: the regular client sent the
            # marker and the HTTP boundary swapped in the session's ID token.
            assert request.url.host == "api.mistral.ai"
            assert (
                request.headers["Authorization"]
                == "Bearer " + store.tokens.id_token.get_secret_value()
            )
            assert request.extensions.get("follow_redirects") is not True
            serialized = json.dumps(payload)
            for secret in [
                "synthetic-access",
                "synthetic-refresh",
                "synthetic-api-key",
                "synthetic-code",
                "sensitive-issuer-error",
                "synthetic-user",
                "synthetic-session",
                "synthetic@example.invalid",
                "synthetic-org",
            ]:
                assert secret not in serialized
            assert "authorization_url" not in properties
        assert all(session.is_closed for session in sessions)
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")
        await handler.close()


@pytest.mark.asyncio
async def test_disabled_telemetry_never_delivers_even_after_success(oidc_analytics):
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=False)

    async def factory(info):
        return TelemetryClient(config_getter=lambda: config)

    handler = SetupOidcHandler(factory)
    await handler.dispatch(
        "setup/oidc-start", {}, client_info=ClientInfo(name="vibe-rs", version="test")
    )
    callback = await ready(service, callbacks, set_nonce)
    callback.result.set_result(
        callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
    )
    await service._attempt.task
    await handler.close()
    assert requests == []


@pytest.mark.asyncio
async def test_host_telemetry_uses_initialize_identity(monkeypatch, process_services):
    from vibe.core.config.harness_files import HarnessFilesManager

    config = build_test_vibe_config(enable_telemetry=False)
    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )
    monkeypatch.setattr(
        handler, "_load_config", lambda cwd: asyncio.sleep(0, result=config)
    )
    client = await handler.setup_telemetry(ClientInfo(name="vibe-rs", version="test"))
    assert client.build_client_event_metadata()["client_name"] == "vibe-rs"
    assert not client.is_active()
    await client.aclose()


@pytest.mark.asyncio
async def test_server_routes_initialize_identity_and_drains_telemetry(
    oidc_analytics, monkeypatch, process_services
):
    from tests.app_server._helpers import setup_client

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=True)
    monkeypatch.setattr(
        HostRequestHandler,
        "_load_config",
        lambda self, cwd: asyncio.sleep(0, result=config),
    )
    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        result = await client.request("setup/oidc-start", {})
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        await client.close()
        payloads, _ = sign_in_events(requests)
        assert all(
            p["properties"]["attempt_id"] == result["attemptId"] for p in payloads
        )
        assert all(p["properties"]["client_name"] == "setup-test" for p in payloads)
        assert all(p["properties"]["agent_entrypoint"] == "cli" for p in payloads)
        assert all(p["properties"]["oidc_flow"] == "browser" for p in payloads)
        assert all(p["properties"]["credential_source"] == "cli_oidc" for p in payloads)
        assert all(p["properties"]["auth_mechanism"] == "oidc" for p in payloads)
        assert all(
            p["properties"]["auth_mechanism_source"] == "explicit" for p in payloads
        )
    finally:
        await client.close()
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_broken_telemetry_setup_does_not_prevent_login(oidc_analytics):
    service, _, callbacks, requests, _, set_nonce = oidc_analytics

    async def factory(*args):
        raise RuntimeError("analytics unavailable")

    handler = SetupOidcHandler(factory)
    try:
        await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        assert service._attempt.status == "completed"
        assert requests == []
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_retry_keeps_events_on_their_own_attempt(oidc_analytics):
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        first = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(first, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_exception(
            OidcError("OIDC authorization was declined", reason="access_denied")
        )
        await service._attempt.task
        # No credential yet: the failed attempt is deferred until a retry
        # succeeds so fresh-onboarding failures still reach the lake without
        # ever using an ambient API key.
        await asyncio.sleep(0)
        assert requests == []

        second = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(second, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        await handler.close()

        payloads = [json.loads(request.content) for request in requests]
        by_attempt: dict[str, dict[str, dict[str, object]]] = {}
        for payload in payloads:
            attempt_id = payload["properties"]["attempt_id"]
            by_attempt.setdefault(attempt_id, {})[payload["event"]] = payload[
                "properties"
            ]
        assert set(by_attempt) == {first.attempt_id, second.attempt_id}
        assert first.attempt_id != second.attempt_id

        first_events = by_attempt[first.attempt_id]
        assert set(first_events) == {
            "vibe.onboarding_sign_in.started",
            "vibe.onboarding_sign_in.done",
        }
        assert first_events["vibe.onboarding_sign_in.done"]["status"] == "error"
        assert (
            first_events["vibe.onboarding_sign_in.done"]["error_type"] == "oidc_error"
        )
        assert (
            first_events["vibe.onboarding_sign_in.done"]["error_reason"]
            == "access_denied"
        )
        assert first_events["vibe.onboarding_sign_in.done"]["oidc_flow"] == "browser"
        assert (
            first_events["vibe.onboarding_sign_in.done"]["credential_source"]
            == "cli_oidc"
        )

        second_events = by_attempt[second.attempt_id]
        assert set(second_events) == {
            "vibe.onboarding_sign_in.started",
            "vibe.onboarding_sign_in.done",
        }
        assert second_events["vibe.onboarding_sign_in.done"]["status"] == "success"
        assert "error_type" not in second_events["vibe.onboarding_sign_in.done"]
        assert "error_reason" not in second_events["vibe.onboarding_sign_in.done"]
    finally:
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_type", "expected_reason"),
    [
        (
            OidcError("OIDC authorization was declined", reason="access_denied"),
            "oidc_error",
            "access_denied",
        ),
        (
            OidcError("OIDC authorization was declined", reason="provider_error"),
            "oidc_error",
            "provider_error",
        ),
        (
            OidcError("OIDC response did not include an ID token"),
            "oidc_error",
            "oidc_error",
        ),
        (TimeoutError(), "unexpected_error", "browser_timeout"),
        (httpx2.ReadTimeout("sensitive-timeout-url"), "unexpected_error", "timeout"),
        (
            httpx2.ConnectError("sensitive-proxy-url"),
            "unexpected_error",
            "network_error",
        ),
        (OSError("non-bind-disk-error"), "unexpected_error", "unexpected_error"),
    ],
)
async def test_relogin_failure_emits_granular_error_reason_immediately(
    oidc_analytics, exc, expected_type, expected_reason
):
    """When an OIDC session already exists (re-login), a failed attempt emits
    ``started`` and ``done`` immediately with closed-vocabulary ``error_reason``
    and no raw exception text.
    """
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        # First complete a sign-in so an OIDC session is stored.
        initial = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(initial, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        async with asyncio.timeout(2):
            while len(requests) < 2:
                await asyncio.sleep(0)
        requests.clear()

        # Re-login fails: delivered immediately under the existing OIDC session.
        failed = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(failed, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_exception(exc)
        await service._attempt.task
        await handler.close()

        payloads, done = sign_in_events(requests)
        assert all(p["properties"]["attempt_id"] == failed.attempt_id for p in payloads)
        assert done["properties"]["status"] == "error"
        assert done["properties"]["error_type"] == expected_type
        assert done["properties"]["error_reason"] == expected_reason
        assert done["properties"]["oidc_flow"] == "browser"
        assert done["properties"]["credential_source"] == "cli_oidc"
        serialized = json.dumps(payloads)
        assert "sensitive-proxy-url" not in serialized
        assert "sensitive-timeout-url" not in serialized
        assert "non-bind-disk-error" not in serialized
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_callback_bind_failure_emits_callback_bind_error_reason(
    oidc_analytics, monkeypatch
):
    """An ``OSError`` while binding the loopback callback listener classifies as
    ``callback_bind_error`` without leaking the OS error message.
    """
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        initial = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(initial, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        async with asyncio.timeout(2):
            while len(requests) < 2:
                await asyncio.sleep(0)
        requests.clear()

        class FailingBindCallback(FakeCallback):
            async def __aenter__(self):
                raise OSError("address already in use")

        monkeypatch.setattr(_oidc_service, "OidcCallback", FailingBindCallback)
        failed = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(failed, OidcStartResponse)
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        payloads, done = sign_in_events(requests)
        assert all(p["properties"]["attempt_id"] == failed.attempt_id for p in payloads)
        assert done["properties"]["status"] == "error"
        assert done["properties"]["error_type"] == "unexpected_error"
        assert done["properties"]["error_reason"] == "callback_bind_error"
        assert "address already in use" not in json.dumps(payloads)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_callback_bind_fallback_to_device_emits_device_done_telemetry(
    oidc_analytics, monkeypatch
):
    """Automatic browser-to-device fallback on ``callback_bind_error`` emits
    ``started`` with ``browser`` and ``done`` with ``device`` and ``success``.
    """
    import errno

    service, _, _, requests, _, set_nonce = oidc_analytics
    set_nonce.enable_device_flow["enabled"] = True
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    class FailingBindCallback(FakeCallback):
        async def __aenter__(self):
            raise OSError(errno.EADDRINUSE, "port already in use")

    monkeypatch.setattr(_oidc_service, "OidcCallback", FailingBindCallback)

    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(_oidc_service.asyncio, "sleep", fast_sleep)

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        started = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(started, OidcStartResponse)
        assert started.flow is None
        assert service._attempt is not None
        assert service._attempt.task is not None
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        payloads, done = sign_in_events(requests)
        by_event = {p["event"]: p["properties"] for p in payloads}
        assert by_event["vibe.onboarding_sign_in.started"]["oidc_flow"] == "browser"
        assert "flow_fallback" not in by_event["vibe.onboarding_sign_in.started"]
        assert done["properties"]["attempt_id"] == started.attempt_id
        assert done["properties"]["oidc_flow"] == "device"
        assert done["properties"]["flow_fallback"] == "browser_to_device"
        assert done["properties"]["status"] == "success"
        assert "error_type" not in done["properties"]
        assert "error_reason" not in done["properties"]
    finally:
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_flow_fallback"),
    [
        ("missing_endpoint", "skipped_unsupported"),
        ("unauthorized_client", "skipped_unsupported"),
        ("explicit_browser", None),
    ],
)
async def test_callback_bind_skipped_vs_explicit_flow_fallback_telemetry(
    oidc_analytics, monkeypatch, mode: str, expected_flow_fallback: str | None
):
    """Auto-mode bind errors whose device fallback is unsupported record
    ``flow_fallback='skipped_unsupported'`` on ``done``, whereas an explicit
    ``VIBE_CLI_OIDC_FLOW=browser`` pin omits ``flow_fallback``.
    """
    import errno

    service, _, _, requests, _, set_nonce = oidc_analytics
    set_nonce.allow_api_key_auth["enabled"] = True
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic-api-key")
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    if mode == "explicit_browser":
        set_nonce.enable_device_flow["enabled"] = True
        monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")
    elif mode == "missing_endpoint":
        set_nonce.enable_device_flow["enabled"] = False
        monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    else:
        set_nonce.enable_device_flow["enabled"] = True
        monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
        from vibe.setup.auth._oidc_client import DeviceFlowUnsupportedError

        async def reject_device_auth(*_args, **_kwargs):
            raise DeviceFlowUnsupportedError(
                "OIDC client is not allowed to use the device authorization flow",
                reason="provider_error",
            )

        monkeypatch.setattr(
            service.client, "request_device_authorization", reject_device_auth
        )

    class FailingBindCallback(FakeCallback):
        async def __aenter__(self):
            raise OSError(errno.EADDRINUSE, "port already in use")

    monkeypatch.setattr(_oidc_service, "OidcCallback", FailingBindCallback)

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        started = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(started, OidcStartResponse)
        assert service._attempt is not None
        assert service._attempt.task is not None
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        payloads, done = sign_in_events(requests)
        by_event = {p["event"]: p["properties"] for p in payloads}
        assert "flow_fallback" not in by_event["vibe.onboarding_sign_in.started"]
        assert done["properties"]["oidc_flow"] == "browser"
        assert done["properties"]["status"] == "error"
        assert done["properties"]["error_reason"] == "callback_bind_error"
        assert done["properties"].get("flow_fallback") == expected_flow_fallback
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_device_to_browser_fallback_emits_flow_fallback_telemetry(
    oidc_analytics, monkeypatch
):
    """Auto-mode device-to-browser fallback emits ``flow_fallback='device_to_browser'``."""
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    set_nonce.enable_device_flow["enabled"] = False
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 1234 10.0.0.2 22")

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        started = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(started, OidcStartResponse)
        assert started.flow == "device"
        assert service._attempt is not None
        assert service._attempt.task is not None
        async with asyncio.timeout(2):
            while service._attempt.authorization_url is None:
                await asyncio.sleep(0)
        set_nonce(service._attempt.authorization_url)
        callback = callbacks[-1]
        callback.result.set_result(
            f"{callback.redirect_uri}?code=test-code&state={callback.state}"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        payloads, done = sign_in_events(requests)
        by_event = {p["event"]: p["properties"] for p in payloads}
        assert by_event["vibe.onboarding_sign_in.started"]["oidc_flow"] == "device"
        assert "flow_fallback" not in by_event["vibe.onboarding_sign_in.started"]
        assert done["properties"]["oidc_flow"] == "browser"
        assert done["properties"]["flow_fallback"] == "device_to_browser"
        assert done["properties"]["status"] == "success"
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_oidc_clear_drops_deferred_failed_attempts(oidc_analytics):
    """Clearing OIDC credentials drops any deferred failed attempts from before
    sign-out so a later sign-in does not flush stale failures.
    """
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        first = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(first, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_exception(
            OidcError("OIDC authorization was declined", reason="access_denied")
        )
        await service._attempt.task
        assert requests == []

        await handler.dispatch("setup/oidc-clear", {})

        second = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(second, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        await handler.close()

        payloads, done = sign_in_events(requests)
        assert all(p["properties"]["attempt_id"] == second.attempt_id for p in payloads)
        assert done["properties"]["status"] == "success"
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_success_never_falls_back_to_ambient_api_key_when_oidc_unavailable(
    oidc_analytics, monkeypatch
):
    """Even on ``status == 'success'``, if telemetry does not resolve an OIDC
    credential (e.g. an API-key-bound or read-only-home fallback with an
    ambient ``MISTRAL_API_KEY``), onboarding events are not emitted over the
    ambient API key.
    """
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic-api-key")
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config,
            launch_context=_launch_context(info),
            credentials=lambda env_var: ApiKeyPlatformCredentialProvider(
                env_var, bypass_oidc=True
            ),
        )

    handler = SetupOidcHandler(factory)
    try:
        attempt = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(attempt, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        await handler.close()
        assert requests == []
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_failure_from_api_key_connection_emits_immediately_and_preserves_auth_mechanism(
    oidc_analytics, monkeypatch
):
    """When an API-key-bound CLI user (e.g. during OIDC migration or `/login`)
    tries OIDC and fails, ``vibe.onboarding_sign_in.started`` and ``.done``
    emit immediately over the existing API key credential — retaining
    ``api_key`` / ``inferred`` — rather than being deferred and dropped on exit.
    A subsequent successful retry emits over the new OIDC credential.
    """
    from vibe.app_server._credential_selection import ConnectionCredentialSelection
    from vibe.setup.auth._auth_mechanism import AuthMechanism, AuthMechanismSource
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    set_nonce.allow_api_key_auth["enabled"] = True
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic-api-key")
    config = build_test_vibe_config(enable_telemetry=True)
    selection = ConnectionCredentialSelection(
        client=ClientInfo(name="vibe-rs", version="test", entrypoint="cli"),
        connection=None,
        tenants=OidcTenantResolver(),
        cli_mechanism=AuthMechanism.API_KEY,
        cli_mechanism_source=AuthMechanismSource.INFERRED,
    )

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config,
            launch_context=_launch_context(info),
            credentials=selection,
        )

    handler = SetupOidcHandler(
        factory, on_auth_mechanism_selected=selection.select_mechanism
    )
    try:
        first = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test", entrypoint="cli"),
        )
        assert isinstance(first, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_exception(
            OidcError("OIDC authorization was declined", reason="access_denied")
        )
        await service._attempt.task
        async with asyncio.timeout(2):
            while len(requests) < 2:
                await asyncio.sleep(0)
        assert len(requests) == 2
        assert all(
            r.headers.get("Authorization") == "Bearer synthetic-api-key"
            for r in requests
        )

        second = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test", entrypoint="cli"),
        )
        assert isinstance(second, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        await handler.close()

        payloads = [json.loads(request.content) for request in requests]
        by_attempt: dict[str, list[dict[str, object]]] = {}
        for payload in payloads:
            by_attempt.setdefault(payload["properties"]["attempt_id"], []).append(
                payload["properties"]
            )
        assert set(by_attempt) == {first.attempt_id, second.attempt_id}
        assert len(by_attempt[first.attempt_id]) == 2
        for props in by_attempt[first.attempt_id]:
            assert props["auth_mechanism"] == "api_key"
            assert props["auth_mechanism_source"] == "inferred"
            assert props["credential_source"] == "cli_oidc"
        for props in by_attempt[second.attempt_id]:
            assert props["auth_mechanism"] == "oidc"
            assert props["auth_mechanism_source"] == "explicit"
            assert props["credential_source"] == "cli_oidc"
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_deferred_onboarding_failure_flushes_when_user_falls_back_to_api_key(
    oidc_analytics, monkeypatch, process_services, tmp_path
):
    """When fresh unauthenticated OIDC onboarding fails and the user falls back
    to storing a Mistral API key via ``setup/store-credential``, the deferred
    ``vibe.onboarding_sign_in.started`` and ``.done`` error events flush over
    the newly stored API key without duplicates.
    """
    from tests.app_server._helpers import setup_client

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    set_nonce.allow_api_key_auth["enabled"] = True
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "fallback-home"))
    config = build_test_vibe_config(enable_telemetry=True)
    monkeypatch.setattr(
        HostRequestHandler,
        "_load_config",
        lambda self, cwd: asyncio.sleep(0, result=config),
    )
    client, client_transport, server_transport = await setup_client(
        entrypoint="cli", process_services=process_services
    )
    try:
        started = await client.request("setup/oidc-start", {})
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_exception(
            OidcError("OIDC authorization was declined", reason="access_denied")
        )
        await service._attempt.task
        poll = await client.request(
            "setup/oidc-poll", {"attemptId": started["attemptId"]}
        )
        assert poll["status"] == "failed"
        assert poll["errorType"] == "oidc_error"
        assert poll["errorReason"] == "access_denied"
        # Unauthenticated: nothing sent yet.
        await asyncio.sleep(0)
        assert requests == []

        # User falls back to adding an API key (e.g. custom domain fallback).
        stored = await client.request(
            "setup/store-credential",
            {
                "provider": "mistral",
                "apiKey": "synthetic-api-key",
                "customDomain": True,
            },
        )
        assert stored["outcome"] == "completed"
        await client.close()

        sign_in_payloads = [
            json.loads(r.content)
            for r in requests
            if json.loads(r.content)["event"].startswith("vibe.onboarding_sign_in.")
        ]
        assert sorted(p["event"] for p in sign_in_payloads) == [
            "vibe.onboarding_sign_in.done",
            "vibe.onboarding_sign_in.started",
        ]
        done = next(
            p for p in sign_in_payloads if p["event"] == "vibe.onboarding_sign_in.done"
        )
        assert done["properties"]["attempt_id"] == started["attemptId"]
        assert done["properties"]["status"] == "error"
        assert done["properties"]["error_type"] == "oidc_error"
        assert done["properties"]["error_reason"] == "access_denied"
        assert done["properties"]["auth_mechanism"] == "api_key"
        assert done["properties"]["credential_source"] == "cli_oidc"
    finally:
        await client.close()
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_deferred_failed_attempts_are_bounded_without_splitting_pairs(
    oidc_analytics,
):
    """At most 5 prior failed attempts are retained before a retry succeeds, and
    each flushed attempt keeps both its ``started`` and ``done`` events.
    """
    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        failed_ids: list[str] = []
        for _ in range(7):
            attempt = await handler.dispatch(
                "setup/oidc-start",
                {},
                client_info=ClientInfo(name="vibe-rs", version="test"),
            )
            assert isinstance(attempt, OidcStartResponse)
            failed_ids.append(attempt.attempt_id)
            callback = await ready(service, callbacks, set_nonce)
            callback.result.set_exception(
                OidcError("OIDC authorization was declined", reason="access_denied")
            )
            await service._attempt.task
        assert requests == []

        final = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(final, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await service._attempt.task
        await handler.close()

        payloads = [json.loads(request.content) for request in requests]
        by_attempt: dict[str, set[str]] = {}
        for payload in payloads:
            by_attempt.setdefault(payload["properties"]["attempt_id"], set()).add(
                payload["event"]
            )
        # Only the 5 most recent failed attempts plus the final success flush.
        assert set(by_attempt) == {*failed_ids[-5:], final.attempt_id}
        assert all(
            events
            == {"vibe.onboarding_sign_in.started", "vibe.onboarding_sign_in.done"}
            for events in by_attempt.values()
        )
    finally:
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_store"),
    [(None, "keyring"), ("file", "file"), ("memory", "memory")],
)
async def test_onboarding_done_records_token_store_without_fallback_reason(
    oidc_analytics, monkeypatch, tmp_path, mode, expected_store
):
    import keyring

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"telemetry-store-{expected_store}"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    if mode is None:
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, mode)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)
    keyring.set_keyring(FakeKeyring())
    reset_token_store_state()
    clear_oidc_token_cache()
    service.store = OidcCredentialStore()

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        payloads, done = sign_in_events(requests)
        started = next(
            p for p in payloads if p["event"] == "vibe.onboarding_sign_in.started"
        )
        assert "token_store" not in started["properties"]
        assert "fallback_reason" not in started["properties"]
        assert done["properties"]["status"] == "success"
        assert done["properties"]["token_store"] == expected_store
        assert "fallback_reason" not in done["properties"]
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_kind", "expected_reason"),
    [
        ("secret_service", "secret_service"),
        ("dbus", "dbus"),
        ("os_error", "os_error"),
        ("keyring_error", "keyring_error"),
    ],
)
async def test_onboarding_done_records_linux_file_fallback_and_closed_reason(
    oidc_analytics, monkeypatch, tmp_path, error_kind, expected_reason
):
    import sys
    import types

    import keyring
    from keyring.errors import InitError

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    vibe_home = tmp_path / f"telemetry-fallback-{error_kind}"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    if error_kind == "secret_service":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)
    elif error_kind == "dbus":
        fake_jeepney = types.ModuleType("jeepney.wrappers")
        fake_jeepney.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney)

    class _BrokenWriteKeyring(FakeKeyring):
        def set_password(self, service_name: str, username: str, password: str) -> None:
            if error_kind == "secret_service":
                raise _FakeItemNotFoundError("sensitive-secret-service-detail")
            if error_kind == "dbus":
                raise _FakeDBusError("sensitive-dbus-detail")
            if error_kind == "os_error":
                raise OSError("sensitive-os-path-detail")
            raise InitError("sensitive-init-error-detail")

    keyring.set_keyring(_BrokenWriteKeyring())
    reset_token_store_state()
    clear_oidc_token_cache()
    service.store = OidcCredentialStore()

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        payloads, done = sign_in_events(requests)
        assert done["properties"]["status"] == "success"
        assert done["properties"]["token_store"] == "linux_file_fallback"
        assert done["properties"]["fallback_reason"] == expected_reason
        assert done["properties"]["metadata"] == {}
        serialized = json.dumps(payloads)
        for forbidden in (
            "sensitive-secret-service-detail",
            "sensitive-dbus-detail",
            "sensitive-os-path-detail",
            "sensitive-init-error-detail",
            str(vibe_home),
            "oidc_tokens.json",
        ):
            assert forbidden not in serialized
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()
        await handler.close()


@pytest.mark.asyncio
async def test_onboarding_done_linux_locked_keyring_emits_storage_error_without_fallback(
    oidc_analytics, monkeypatch, tmp_path
):
    import keyring
    from keyring.errors import KeyringLocked

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.app_server._credential_selection import ConnectionCredentialSelection
    from vibe.core.paths import OIDC_TOKENS_FILE
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._auth_mechanism import AuthMechanism, AuthMechanismSource
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    set_nonce.allow_api_key_auth["enabled"] = True
    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-locked-linux"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    for ssh_var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(ssh_var, raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    class _LockedKeyring(FakeKeyring):
        def set_password(self, service_name: str, username: str, password: str) -> None:
            raise KeyringLocked("Failed to unlock the collection!")

    keyring.set_keyring(_LockedKeyring())
    reset_token_store_state()
    clear_oidc_token_cache()
    service.store = OidcCredentialStore()

    config = build_test_vibe_config(enable_telemetry=True)
    selection = ConnectionCredentialSelection(
        client=ClientInfo(name="vibe-rs", version="test", entrypoint="cli"),
        connection=None,
        tenants=OidcTenantResolver(),
        cli_mechanism=AuthMechanism.API_KEY,
        cli_mechanism_source=AuthMechanismSource.INFERRED,
    )

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config,
            launch_context=_launch_context(info),
            credentials=selection,
        )

    handler = SetupOidcHandler(
        factory, on_auth_mechanism_selected=selection.select_mechanism
    )
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test", entrypoint="cli"),
        )
        assert isinstance(result, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        assert not OIDC_TOKENS_FILE.path.exists()
        _, done = sign_in_events(requests)
        assert done["properties"]["status"] == "error"
        assert done["properties"]["error_type"] == "storage_error"
        assert done["properties"]["error_reason"] == "storage_error"
        assert "token_store" not in done["properties"]
        assert "fallback_reason" not in done["properties"]
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_vars", "locked_source", "expected_reason"),
    [
        ({}, "keyring_locked", "keyring_error"),
        (
            {"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"},
            "secretstorage_locked",
            "secret_service",
        ),
    ],
    ids=["headless-keyring-locked", "ssh-secretstorage-locked"],
)
async def test_onboarding_done_linux_headless_ssh_locked_keyring_records_fallback(
    oidc_analytics, monkeypatch, tmp_path, env_vars, locked_source, expected_reason
):
    import sys
    import types

    import keyring
    from keyring.errors import KeyringLocked

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.core.paths import OIDC_TOKENS_FILE
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    vibe_home = tmp_path / f"telemetry-headless-locked-{locked_source}"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    for var in (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "SSH_CONNECTION",
        "SSH_TTY",
        "SSH_CLIENT",
    ):
        monkeypatch.delenv(var, raising=False)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeLockedError(_FakeSecretStorageError):
        pass

    if locked_source == "secretstorage_locked":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.LockedException = _FakeLockedError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)

    class _LockedKeyring(FakeKeyring):
        def set_password(self, service_name: str, username: str, password: str) -> None:
            if locked_source == "secretstorage_locked":
                raise _FakeLockedError("sensitive-locked-collection-detail")
            raise KeyringLocked("sensitive-locked-keyring-detail")

    keyring.set_keyring(_LockedKeyring())
    reset_token_store_state()
    clear_oidc_token_cache()
    service.store = OidcCredentialStore()

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {"flow": "browser"},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        from vibe.app_server._setup_oidc import OidcPollResponse

        poll_result = await handler.dispatch(
            "setup/oidc-poll",
            {"attemptId": result.attempt_id},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(poll_result, OidcPollResponse)
        assert poll_result.status == "completed"
        assert poll_result.storage_notice is not None
        assert (
            "Linux keyring is locked in this headless/SSH session"
            in poll_result.storage_notice
        )
        await handler.close()

        assert OIDC_TOKENS_FILE.path.is_file()
        payloads, done = sign_in_events(requests)
        assert done["properties"]["status"] == "success"
        assert done["properties"]["token_store"] == "linux_file_fallback"
        assert done["properties"]["fallback_reason"] == expected_reason
        serialized = json.dumps(payloads)
        for forbidden in (
            "sensitive-locked-collection-detail",
            "sensitive-locked-keyring-detail",
            str(vibe_home),
            "oidc_tokens.json",
        ):
            assert forbidden not in serialized
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()
        await handler.close()


@pytest.mark.asyncio
async def test_onboarding_done_records_windows_sealed_file_token_store(
    oidc_analytics, monkeypatch, tmp_path
):
    import keyring

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-windows-sealed"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: True)
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)
    keyring.set_keyring(FakeKeyring())
    reset_token_store_state()
    clear_oidc_token_cache()
    service.store = OidcCredentialStore()

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        _, done = sign_in_events(requests)
        assert done["properties"]["status"] == "success"
        assert done["properties"]["token_store"] == "sealed_file"
        assert "fallback_reason" not in done["properties"]
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_kind", "expected_reason"),
    [("secret_service", "secret_service"), ("dbus", "dbus"), ("keyring_ok", None)],
)
async def test_refresh_linux_file_fallback_emits_telemetry_and_keyring_refresh_does_not(
    oidc_analytics, monkeypatch, tmp_path, error_kind, expected_reason
):
    import sys
    import types

    import keyring
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.core.config import default_orchestrator
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, requests, _, _ = oidc_analytics
    vibe_home = tmp_path / f"telemetry-refresh-{error_kind}"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    if error_kind == "secret_service":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)
    elif error_kind == "dbus":
        fake_jeepney = types.ModuleType("jeepney.wrappers")
        fake_jeepney.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    # Seed an initial keyring session as if the user signed in before Secret Service broke.
    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-1",
    )
    await store.save(initial)

    if error_kind != "keyring_ok":

        def _broken_set_password(
            service_name: str, username: str, password: str
        ) -> None:
            if error_kind == "secret_service":
                raise _FakeItemNotFoundError("sensitive-refresh-secret-service")
            raise _FakeDBusError("sensitive-refresh-dbus-detail")

        monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

    config = build_test_vibe_config(enable_telemetry=True)

    class _FakeOrchestrator:
        def __init__(self) -> None:
            self.config = config

    async def _fake_orchestrator(*_args, **_kwargs):
        return _FakeOrchestrator()

    monkeypatch.setattr(
        default_orchestrator, "build_default_orchestrator", _fake_orchestrator
    )

    try:
        refreshed = await service.access_tokens(force_refresh=True)
        assert refreshed.access_token.get_secret_value() == "synthetic-access"
        await asyncio.wait_for(
            _oidc_service.flush_refresh_fallback_telemetry(), timeout=5.0
        )

        payloads = [json.loads(request.content) for request in requests]
        fallback_events = [
            p for p in payloads if p["event"] == "vibe.oidc_token_store.fallback"
        ]
        if expected_reason is None:
            assert fallback_events == []
        else:
            assert len(fallback_events) == 1
            props = fallback_events[0]["properties"]
            assert props["token_store"] == "linux_file_fallback"
            assert props["fallback_reason"] == expected_reason
            assert props["trigger"] == "refresh"
            assert props["metadata"] == {}
            serialized = json.dumps(fallback_events)
            for forbidden in (
                "sensitive-refresh-secret-service",
                "sensitive-refresh-dbus-detail",
                "initial-refresh-secret",
                "synthetic-refresh",
                "synthetic-access",
                str(vibe_home),
                "oidc_tokens.json",
            ):
                assert forbidden not in serialized
    finally:
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_refresh_fallback_telemetry_401_does_not_reenter_refresh_lock(
    oidc_analytics, monkeypatch, tmp_path
):
    """A 401 on refresh-fallback telemetry must never re-enter
    ``_oidc_runtime._refresh_id_token`` or deadlock ``_oidc_runtime._refresh_lock``.
    """
    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.core.config import default_orchestrator
    from vibe.setup.auth import _oidc_credentials, _oidc_runtime
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, _, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-refresh-401"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-401",
    )
    await store.save(initial)

    def _broken_set_password(service_name: str, username: str, password: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

    config = build_test_vibe_config(enable_telemetry=True)

    class _FakeOrchestrator:
        def __init__(self) -> None:
            self.config = config

    async def _fake_orchestrator(*_args, **_kwargs):
        return _FakeOrchestrator()

    monkeypatch.setattr(
        default_orchestrator, "build_default_orchestrator", _fake_orchestrator
    )

    telemetry_hits = 0
    original_http_init = VibeAsyncHTTPClient.__init__

    def _rejecting_http_init(self, **kwargs):
        def _handler(_request: httpx2.Request) -> httpx2.Response:
            nonlocal telemetry_hits
            telemetry_hits += 1
            return httpx2.Response(401)

        original_http_init(self, **kwargs)
        self._transport = httpx2.MockTransport(_handler)

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", _rejecting_http_init)

    reentered = False

    def _forbid_refresh(_rejected_revision: str) -> str:
        nonlocal reentered
        reentered = True
        raise AssertionError("telemetry must not re-enter _refresh_id_token")

    monkeypatch.setattr(_oidc_runtime, "_refresh_id_token", _forbid_refresh)

    try:
        # Hold the runtime refresh lock just as _resolve_id_token_impl does.
        with _oidc_runtime._refresh_lock:
            refreshed = await asyncio.wait_for(
                service.access_tokens(force_refresh=True), timeout=5.0
            )
            await asyncio.wait_for(
                _oidc_service.flush_refresh_fallback_telemetry(), timeout=5.0
            )
        assert refreshed.access_token.get_secret_value() == "synthetic-access"
        assert telemetry_hits == 1
        assert not reentered
    finally:
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_refresh_fallback_telemetry_runs_in_background_and_fires_once_per_process(
    oidc_analytics, monkeypatch, tmp_path
):
    """Refresh fallback telemetry must not block ``access_tokens()`` and must
    emit at most once per process across repeated fallback refreshes.
    """
    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.core.config import default_orchestrator
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, requests, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-refresh-bg-once"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-bg",
    )
    await store.save(initial)

    def _broken_set_password(service_name: str, username: str, password: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

    import threading

    config = build_test_vibe_config(enable_telemetry=True)
    telemetry_started = threading.Event()
    release_telemetry = threading.Event()
    orchestrator_calls = 0

    class _FakeOrchestrator:
        def __init__(self) -> None:
            self.config = config

    async def _blocking_orchestrator(*_args, **_kwargs):
        nonlocal orchestrator_calls
        orchestrator_calls += 1
        telemetry_started.set()
        await asyncio.to_thread(release_telemetry.wait)
        return _FakeOrchestrator()

    monkeypatch.setattr(
        default_orchestrator, "build_default_orchestrator", _blocking_orchestrator
    )

    try:
        # Refresh 1 returns immediately even while background telemetry is blocked.
        refreshed_1 = await asyncio.wait_for(
            service.access_tokens(force_refresh=True), timeout=1.0
        )
        assert refreshed_1.access_token.get_secret_value() == "synthetic-access"
        assert len(_oidc_service._refresh_fallback_telemetry_threads) == 1
        (telemetry_thread,) = tuple(_oidc_service._refresh_fallback_telemetry_threads)
        assert telemetry_thread.daemon is True
        assert await asyncio.to_thread(telemetry_started.wait, 2.0)
        assert requests == []

        release_telemetry.set()
        await asyncio.wait_for(
            _oidc_service.flush_refresh_fallback_telemetry(), timeout=5.0
        )
        assert _oidc_service._refresh_fallback_telemetry_threads == set()
        assert orchestrator_calls == 1
        fallback_events = [
            json.loads(request.content)
            for request in requests
            if json.loads(request.content)["event"] == "vibe.oidc_token_store.fallback"
        ]
        assert len(fallback_events) == 1

        # Refresh 2 in the same process must not schedule or emit another event.
        refreshed_2 = await asyncio.wait_for(
            service.access_tokens(force_refresh=True), timeout=1.0
        )
        assert refreshed_2.access_token.get_secret_value() == "synthetic-access"
        assert _oidc_service._refresh_fallback_telemetry_threads == set()
        await asyncio.wait_for(
            _oidc_service.flush_refresh_fallback_telemetry(), timeout=5.0
        )
        assert orchestrator_calls == 1
        fallback_events_after = [
            json.loads(request.content)
            for request in requests
            if json.loads(request.content)["event"] == "vibe.oidc_token_store.fallback"
        ]
        assert len(fallback_events_after) == 1
    finally:
        release_telemetry.set()
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_refresh_fallback_telemetry_survives_short_lived_run_sync_loop(
    oidc_analytics, monkeypatch, tmp_path
):
    """Runtime token refreshes run through ``_oidc_runtime`` via ``run_sync``
    (an ephemeral ``asyncio.run()`` loop that closes as soon as refresh
    returns). Background fallback telemetry must survive that loop teardown and
    still emit once per process.
    """
    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.core.config import default_orchestrator
    from vibe.core.utils.concurrency import run_sync
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, requests, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-refresh-run-sync"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-run-sync",
    )
    await store.save(initial)

    def _broken_set_password(service_name: str, username: str, password: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

    config = build_test_vibe_config(enable_telemetry=True)

    class _FakeOrchestrator:
        def __init__(self) -> None:
            self.config = config

    async def _fake_orchestrator(*_args, **_kwargs):
        return _FakeOrchestrator()

    monkeypatch.setattr(
        default_orchestrator, "build_default_orchestrator", _fake_orchestrator
    )

    try:
        # Execute refresh on a fresh ephemeral asyncio.run() loop via run_sync,
        # matching _oidc_runtime._resolve_id_token_impl.
        refreshed, _gen = await asyncio.to_thread(
            lambda: run_sync(service._access_tokens_with_generation(force_refresh=True))
        )
        assert refreshed.access_token.get_secret_value() == "synthetic-access"

        await asyncio.wait_for(
            _oidc_service.flush_refresh_fallback_telemetry(), timeout=5.0
        )
        fallback_events = [
            json.loads(request.content)
            for request in requests
            if json.loads(request.content)["event"] == "vibe.oidc_token_store.fallback"
        ]
        assert len(fallback_events) == 1
        assert fallback_events[0]["properties"]["token_store"] == "linux_file_fallback"
        assert fallback_events[0]["properties"]["fallback_reason"] == "keyring_error"
    finally:
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_raising_on_token_store_fallback_hook_does_not_break_token_refresh(
    oidc_analytics, monkeypatch, tmp_path
):
    """A raising ``on_token_store_fallback`` hook must never disrupt token
    refresh; ``access_tokens()`` must still return the refreshed tokens.
    """
    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import (
        OidcSaveOutcome,
        clear_oidc_token_cache,
    )
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, requests, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-refresh-raising-hook"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-hook-error",
    )
    await store.save(initial)

    def _broken_set_password(service_name: str, username: str, password: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

    observed: list[OidcSaveOutcome] = []

    def _raising_hook(outcome: OidcSaveOutcome) -> None:
        observed.append(outcome)
        raise RuntimeError("analytics hook failure")

    service.on_token_store_fallback = _raising_hook

    try:
        refreshed = await service.access_tokens(force_refresh=True)
        assert refreshed.access_token.get_secret_value() == "synthetic-access"
        assert observed == [
            OidcSaveOutcome(
                token_store="linux_file_fallback", fallback_reason="keyring_error"
            )
        ]
        await _oidc_service.flush_refresh_fallback_telemetry()
        assert requests == []
    finally:
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_refresh_fallback_telemetry_does_not_schedule_when_external_monitoring_disabled(
    oidc_analytics, monkeypatch, tmp_path
):
    """When external monitoring is disabled at process level, a refresh fallback
    must not spawn a background thread or build an orchestrator.
    """
    import threading

    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.core.config import _external_monitoring, default_orchestrator
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import (
        OidcSaveOutcome,
        clear_oidc_token_cache,
    )
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, requests, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-refresh-ext-disabled"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-ext-disabled",
    )
    await store.save(initial)

    def _broken_set_password(service_name: str, username: str, password: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)
    monkeypatch.setattr(_external_monitoring, "_disabled", True)

    threads_created = 0
    real_thread = threading.Thread

    def _spy_thread(*args, **kwargs):
        nonlocal threads_created
        thread_args = kwargs.get("args") or ()
        if (
            kwargs.get("name") == "vibe-oidc-fallback-telemetry"
            or _oidc_service._run_refresh_fallback_telemetry in thread_args
        ):
            threads_created += 1
        return real_thread(*args, **kwargs)

    orchestrator_calls = 0

    async def _forbid_orchestrator(*_args, **_kwargs):
        nonlocal orchestrator_calls
        orchestrator_calls += 1
        raise AssertionError("orchestrator must not be built when monitoring disabled")

    monkeypatch.setattr(_oidc_service.threading, "Thread", _spy_thread)
    monkeypatch.setattr(
        default_orchestrator, "build_default_orchestrator", _forbid_orchestrator
    )

    try:
        refreshed = await service.access_tokens(force_refresh=True)
        assert refreshed.access_token.get_secret_value() == "synthetic-access"
        assert threads_created == 0
        assert _oidc_service._refresh_fallback_telemetry_threads == set()
        assert _oidc_service._refresh_fallback_telemetry_emitted is False
        assert orchestrator_calls == 0
        assert requests == []

        # Inner defense-in-depth guard also returns before building an orchestrator.
        await _oidc_service._emit_refresh_fallback_telemetry(
            OidcSaveOutcome(
                token_store="linux_file_fallback", fallback_reason="keyring_error"
            ),
            refreshed,
        )
        assert orchestrator_calls == 0
        assert requests == []
    finally:
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_on_token_store_fallback_hook_fires_once_per_process(
    oidc_analytics, monkeypatch, tmp_path
):
    """The app-server ``on_token_store_fallback`` hook must fire at most once
    per process across repeated fallback refreshes.
    """
    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import (
        OidcSaveOutcome,
        clear_oidc_token_cache,
    )
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, requests, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-refresh-hook-once"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-hook-once",
    )
    await store.save(initial)

    def _broken_set_password(service_name: str, username: str, password: str) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

    observed: list[OidcSaveOutcome] = []
    service.on_token_store_fallback = observed.append

    try:
        refreshed_1 = await service.access_tokens(force_refresh=True)
        assert refreshed_1.access_token.get_secret_value() == "synthetic-access"
        assert observed == [
            OidcSaveOutcome(
                token_store="linux_file_fallback", fallback_reason="keyring_error"
            )
        ]

        # A second fallback refresh in the same process must not fire the hook again.
        refreshed_2 = await service.access_tokens(force_refresh=True)
        assert refreshed_2.access_token.get_secret_value() == "synthetic-access"
        assert len(observed) == 1
        assert _oidc_service._refresh_fallback_telemetry_threads == set()
        assert requests == []
    finally:
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("break_secret_service", "expected_store", "expected_reason"),
    [(False, "keyring", None), (True, "linux_file_fallback", "secret_service")],
)
async def test_browser_flow_onboarding_done_emits_token_store_and_linux_fallback_reason(
    oidc_analytics,
    monkeypatch,
    tmp_path,
    break_secret_service,
    expected_store,
    expected_reason,
):
    """Explicit browser OIDC flow (``_complete_browser_exchange``) must pass
    ``attempt=attempt`` to ``_save_and_notify_credentials`` so
    ``vibe.onboarding_sign_in.done`` always emits ``token_store`` (and
    ``fallback_reason`` on Linux Secret Service fallback).
    """
    import sys
    import types

    import keyring

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import clear_oidc_token_cache
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, callbacks, requests, _, set_nonce = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"browser-flow-{expected_store}"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    if break_secret_service:

        class _FakeSecretStorageError(Exception):
            pass

        class _FakeItemNotFoundError(_FakeSecretStorageError):
            pass

        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)

        class _BrokenSecretServiceKeyring(FakeKeyring):
            def set_password(
                self, service_name: str, username: str, password: str
            ) -> None:
                raise _FakeItemNotFoundError("Item does not exist!")

        keyring.set_keyring(_BrokenSecretServiceKeyring())
    else:
        keyring.set_keyring(FakeKeyring())

    reset_token_store_state()
    clear_oidc_token_cache()
    service.store = OidcCredentialStore()

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {"flow": "browser"},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        assert result.flow is None
        callback = await ready(service, callbacks, set_nonce)
        callback.result.set_result(
            callback.redirect_uri + "?state=" + callback.state + "&code=synthetic-code"
        )
        await asyncio.wait_for(service._attempt.task, 2)
        await handler.close()

        _, done = sign_in_events(requests)
        assert done["properties"]["status"] == "success"
        assert done["properties"]["oidc_flow"] == "browser"
        assert done["properties"]["token_store"] == expected_store
        if expected_reason is None:
            assert "fallback_reason" not in done["properties"]
        else:
            assert done["properties"]["fallback_reason"] == expected_reason
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()
        await handler.close()


@pytest.mark.asyncio
async def test_close_detaches_token_store_fallback_hook_without_suppressing_refresh_telemetry(
    oidc_analytics, monkeypatch, tmp_path
):
    """Closing ``SetupOidcHandler`` must detach ``on_token_store_fallback`` from
    the service so a later refresh fallback delegates to
    ``_schedule_refresh_fallback_telemetry`` instead of hitting the closed
    handler and consuming ``_refresh_fallback_telemetry_emitted``.
    """
    import keyring
    from keyring.errors import KeyringError
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth import _oidc_credentials
    from vibe.setup.auth._oidc_credentials import (
        OidcSaveOutcome,
        clear_oidc_token_cache,
    )
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    service, _, _, _, _, _ = oidc_analytics
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "telemetry-close-detaches-hook"))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(OidcCredentialStore, "_load", _REAL_STORE_LOAD)

    fake_kr = FakeKeyring()
    keyring.set_keyring(fake_kr)
    reset_token_store_state()
    clear_oidc_token_cache()
    store = OidcCredentialStore()
    service.store = store

    initial = OidcTokens(
        issuer=service.client.config.issuer,
        client_id=service.client.config.client_id,
        audience=service.client.config.audience,
        subject="synthetic-user",
        access_token=SecretStr("initial-access-secret"),
        refresh_token=SecretStr("initial-refresh-secret"),
        id_token=SecretStr("initial-id-secret"),
        expires_at=time.time() - 60,
        nonce="",
        session_id="refresh-session-after-close",
    )
    await store.save(initial)

    config = build_test_vibe_config(enable_telemetry=True)

    async def factory(info):
        from vibe.app_server._setup import _launch_context

        return TelemetryClient(
            config_getter=lambda: config, launch_context=_launch_context(info)
        )

    handler = SetupOidcHandler(factory)
    scheduled: list[tuple[OidcSaveOutcome, OidcTokens]] = []
    monkeypatch.setattr(
        _oidc_service,
        "_schedule_refresh_fallback_telemetry",
        lambda outcome, tokens: scheduled.append((outcome, tokens)),
    )
    try:
        result = await handler.dispatch(
            "setup/oidc-start",
            {},
            client_info=ClientInfo(name="vibe-rs", version="test"),
        )
        assert isinstance(result, OidcStartResponse)
        assert service.on_token_store_fallback == handler._token_store_fallback

        await handler.close()
        assert service.on_token_store_fallback is None

        def _broken_set_password(
            service_name: str, username: str, password: str
        ) -> None:
            raise KeyringError("Secret Service unavailable")

        monkeypatch.setattr(fake_kr, "set_password", _broken_set_password)

        refreshed = await service.access_tokens(force_refresh=True)
        assert refreshed.access_token.get_secret_value() == "synthetic-access"
        assert scheduled == [
            (
                OidcSaveOutcome(
                    token_store="linux_file_fallback", fallback_reason="keyring_error"
                ),
                refreshed,
            )
        ]
        assert _oidc_service._refresh_fallback_telemetry_emitted is False
    finally:
        await handler.close()
        await _oidc_service.flush_refresh_fallback_telemetry()
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_refresh_invalid_grant_emits_closed_vocabulary_telemetry_and_skips_peer_rotation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When ``_exchange_refresh_token`` hits ``invalid_grant`` and clears tokens,
    ``OidcService`` emits ``vibe.oidc_refresh.rejected`` with closed-vocabulary
    ``error_code``, ``token_store``, and rounded ``hours_since_last_refresh``
    derived from the ID token's ``iat`` claim (omitted when ``iat`` is absent
    or unparseable) with zero secrets/PII. When a peer process rotated the
    refresh token, it does NOT emit telemetry.
    """
    import base64
    import json
    import time

    from authlib.integrations.base_client.errors import OAuthError
    from pydantic import SecretStr

    from vibe.setup.auth import _oidc_service
    from vibe.setup.auth._oidc_client import OidcClient, OidcMetadata
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )
    from vibe.setup.auth._oidc_service import OidcRefreshRejectedEvent, OidcService
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    def _fake_jwt(payload: dict[str, object]) -> str:
        header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
        body = (
            base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        )
        return f"{header}.{body}.sig"

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "refresh-rejected"))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")
    reset_token_store_state()
    clear_oidc_token_cache()

    config = OidcConfig.from_env()
    store = OidcCredentialStore()

    class _RejectingSession:
        async def __aenter__(self) -> _RejectingSession:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def refresh_token(self, *_args: object, **_kwargs: object) -> object:
            raise OAuthError(
                error="invalid_grant",
                description="raw-secret-idp-description-must-never-leak",
            )

    class _StubClient(OidcClient):
        def session(self) -> object:  # type: ignore[override]
            return _RejectingSession()

        async def discover(self, _session: object) -> OidcMetadata:  # type: ignore[override]
            return OidcMetadata(
                issuer=config.issuer,
                authorization_endpoint=f"{config.issuer}/auth",
                token_endpoint=f"{config.issuer}/token",
                jwks_uri=f"{config.issuer}/jwks",
            )

    service = OidcService(_StubClient(config), store)
    observed: list[OidcRefreshRejectedEvent] = []
    service.on_refresh_rejected = observed.append

    try:
        # 1. Genuine invalid_grant computes hours_since_last_refresh from id_token iat.
        now = time.time()
        last_refresh_iat = now - (72.5 * 3600)
        tokens = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="user-sub-secret",
            access_token=SecretStr("access-secret"),
            refresh_token=SecretStr("refresh-secret"),
            id_token=SecretStr(
                _fake_jwt({"sub": "user-sub-secret", "iat": last_refresh_iat})
            ),
            expires_at=now - 10,
            session_id="sess-1",
        )
        await store.save(tokens)

        with pytest.raises(OidcError, match="refresh token rejected"):
            await service.access_tokens(force_refresh=True)

        assert len(observed) == 1
        event = observed[0]
        assert event.error_code == "invalid_grant"
        assert event.token_store == "memory"
        assert event.hours_since_last_refresh is not None
        assert 72.4 <= event.hours_since_last_refresh <= 72.6
        payload = event.to_telemetry_payload()
        assert set(payload) == {
            "error_code",
            "token_store",
            "metadata",
            "hours_since_last_refresh",
        }

        # 2. Missing or unparseable id_token iat omits hours_since_last_refresh.
        for idx, raw_id_token in enumerate(
            (_fake_jwt({"sub": "user-sub-2"}), "not-a-jwt"), start=2
        ):
            observed.clear()
            tokens_without_iat = OidcTokens(
                issuer=config.issuer,
                client_id=config.client_id,
                audience=config.audience,
                subject=f"user-sub-{idx}",
                access_token=SecretStr(f"access-{idx}"),
                refresh_token=SecretStr(f"refresh-{idx}"),
                id_token=SecretStr(raw_id_token),
                expires_at=now - 10,
                session_id=f"sess-{idx}",
            )
            await store.save(tokens_without_iat)
            with pytest.raises(OidcError, match="refresh token rejected"):
                await service.access_tokens(force_refresh=True)
            assert observed == [
                OidcRefreshRejectedEvent(
                    error_code="invalid_grant",
                    token_store="memory",
                    hours_since_last_refresh=None,
                )
            ]
            assert "hours_since_last_refresh" not in observed[0].to_telemetry_payload()

        # 3. Peer process rotated the refresh token -> no clear, no rejection telemetry.
        observed.clear()
        initial = OidcTokens(
            issuer=config.issuer,
            client_id=config.client_id,
            audience=config.audience,
            subject="user-sub-4",
            access_token=SecretStr("old-access"),
            refresh_token=SecretStr("old-refresh"),
            id_token=SecretStr(
                _fake_jwt({"sub": "user-sub-4", "iat": last_refresh_iat})
            ),
            expires_at=now - 10,
            session_id="sess-4",
        )
        rotated = initial.model_copy(
            update={
                "access_token": SecretStr("peer-access"),
                "refresh_token": SecretStr("peer-refresh"),
                "id_token": SecretStr(_fake_jwt({"sub": "user-sub-4", "iat": now})),
                "expires_at": now + 3600,
                "id_token_expires_at": now + 3600,
            }
        )
        await store.save(initial)

        async def _exchange_while_peer_rotates(_tok: OidcTokens) -> OidcTokens:
            from vibe.setup.auth import _oidc_credentials
            from vibe.utils.token_store import TokenStoreKind

            # Simulate another OS process rotating the stored bundle without
            # bumping this process's in-memory session generation.
            _oidc_credentials._OIDC_LOCAL_STORE.set(
                TokenStoreKind.MEMORY,
                _oidc_credentials._KEYRING_ENTRY,
                rotated.model_dump_json(),
                warn_fallback=False,
            )
            raise _oidc_service._RefreshTokenRejected

        monkeypatch.setattr(
            service, "_exchange_refresh_token", _exchange_while_peer_rotates
        )
        reused = await service.access_tokens(force_refresh=True)
        assert reused.access_token.get_secret_value() == "peer-access"
        assert observed == []
    finally:
        clear_oidc_token_cache()
        reset_token_store_state()


@pytest.mark.asyncio
async def test_unhooked_runtime_refresh_rejected_buffers_and_flushes_on_next_sign_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Real ``_runtime_oidc_service()`` / ``OidcService.from_env()`` has no
    ``on_refresh_rejected`` hook. On ``invalid_grant``, it buffers the event
    in-process (bounded, respecting external-monitoring opt-out) instead of
    trying to send with the expired token, and ``SetupOidcHandler`` flushes it
    once fresh credentials are obtained on the next sign-in.
    """
    import base64
    import json
    import time

    from authlib.integrations.base_client.errors import OAuthError
    from pydantic import SecretStr

    from vibe.app_server.protocol import ClientInfo
    from vibe.core.platform_auth import AuthTelemetry
    from vibe.core.telemetry.send import TelemetryClient
    from vibe.setup.auth import _oidc_runtime, _oidc_service
    from vibe.setup.auth._oidc_client import OidcClient, OidcMetadata
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTokens,
        clear_oidc_token_cache,
    )
    from vibe.setup.auth._oidc_service import OidcAttempt
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    def _fake_jwt(payload: dict[str, object]) -> str:
        header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
        body = (
            base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        )
        return f"{header}.{body}.sig"

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "runtime-refresh-rejected"))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")
    reset_token_store_state()
    clear_oidc_token_cache()

    config = OidcConfig.from_env()
    store = OidcCredentialStore()

    class _RejectingSession:
        async def __aenter__(self) -> _RejectingSession:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def refresh_token(self, *_args: object, **_kwargs: object) -> object:
            raise OAuthError(error="invalid_grant", description="token revoked")

    async def _discover(_self: OidcClient, _session: object) -> OidcMetadata:
        return OidcMetadata(
            issuer=config.issuer,
            authorization_endpoint=f"{config.issuer}/auth",
            token_endpoint=f"{config.issuer}/token",
            jwks_uri=f"{config.issuer}/jwks",
        )

    monkeypatch.setattr(OidcClient, "session", lambda _self: _RejectingSession())
    monkeypatch.setattr(OidcClient, "discover", _discover)

    now = time.time()
    expired_tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="user-sub-runtime",
        access_token=SecretStr("expired-access"),
        refresh_token=SecretStr("revoked-refresh"),
        id_token=SecretStr(
            _fake_jwt({"sub": "user-sub-runtime", "iat": now - (48.25 * 3600)})
        ),
        expires_at=now - 3600,
        id_token_expires_at=now - 3600,
        session_id="sess-runtime-1",
    )
    await store.save(expired_tokens)

    # 1. Runtime refresh uses a fresh unhooked OidcService.from_env().
    runtime_service = _oidc_runtime._runtime_oidc_service()
    assert runtime_service.on_refresh_rejected is None
    with pytest.raises(OidcError, match="refresh token rejected"):
        await runtime_service.access_tokens(require_fresh_id_token=True)

    assert _oidc_service.has_deferred_refresh_rejected_events() is True

    # 2. Next sign-in via SetupOidcHandler flushes the buffered event with fresh OIDC auth.
    sent: list[tuple[str, dict[str, object]]] = []
    signed_in = False

    class _FakeTelemetry:
        def current_auth_telemetry(self) -> AuthTelemetry | None:
            if not signed_in:
                return None
            return AuthTelemetry(
                auth_mechanism="oidc",
                auth_mechanism_source="explicit",
                credential_source="cli_oidc",
            )

        def send_telemetry_event(
            self, event_name: str, properties: dict[str, object]
        ) -> None:
            sent.append((event_name, dict(properties)))

        async def aclose(self) -> None:
            return None

    fake_telemetry = _FakeTelemetry()

    async def _factory(_client_info: ClientInfo) -> _FakeTelemetry:
        return fake_telemetry

    handler = SetupOidcHandler(_factory)  # type: ignore[arg-type]
    try:
        # Prepare handler with a fake sign-in service that completes on start.
        class _CompletingService:
            def __init__(self) -> None:
                self.on_attempt_started = None
                self.on_attempt_done = None
                self.on_token_store_fallback = None
                self.on_refresh_rejected = None
                self.on_credentials_changed = None
                self.store = store

            async def start(self, **_kwargs: object) -> OidcAttempt:
                nonlocal signed_in
                attempt = OidcAttempt(attempt_id="relogin-1", flow="browser")
                if self.on_attempt_started is not None:
                    self.on_attempt_started(attempt)
                signed_in = True
                attempt.status = "completed"
                if self.on_attempt_done is not None:
                    self.on_attempt_done(attempt, "success")
                return attempt

            async def cancel(self, _attempt_id: str | None = None) -> None:
                return None

        handler._service = _CompletingService()  # type: ignore[assignment]
        await handler.dispatch(
            "setup/oidc-start",
            {"trigger": "login"},
            client_info=ClientInfo(name="vibe-cli", version="1.0.0", entrypoint="cli"),
        )

        rejected_events = [
            props for name, props in sent if name == "vibe.oidc_refresh.rejected"
        ]
        assert len(rejected_events) == 1
        assert rejected_events[0]["error_code"] == "invalid_grant"
        assert rejected_events[0]["token_store"] == "memory"
        assert "session_age_hours" not in rejected_events[0]
        age = rejected_events[0]["hours_since_last_refresh"]
        assert isinstance(age, float)
        assert 48.1 <= age <= 48.4
        assert _oidc_service.has_deferred_refresh_rejected_events() is False

        # 2b. TelemetryClient.send_oidc_refresh_rejected matches the same schema.
        direct_sent: list[tuple[str, dict[str, object]]] = []
        client = TelemetryClient.__new__(TelemetryClient)
        monkeypatch.setattr(
            client,
            "send_telemetry_event",
            lambda name, props: direct_sent.append((name, dict(props))),
        )
        client.send_oidc_refresh_rejected(
            token_store="keyring", hours_since_last_refresh=12.5
        )
        client.send_oidc_refresh_rejected(
            token_store="file", hours_since_last_refresh=None
        )
        assert direct_sent == [
            (
                "vibe.oidc_refresh.rejected",
                {
                    "error_code": "invalid_grant",
                    "token_store": "keyring",
                    "metadata": {},
                    "hours_since_last_refresh": 12.5,
                },
            ),
            (
                "vibe.oidc_refresh.rejected",
                {"error_code": "invalid_grant", "token_store": "file", "metadata": {}},
            ),
        ]

        # 3. Buffer is bounded and respects external-monitoring opt-out.
        for idx in range(_oidc_service._MAX_DEFERRED_REFRESH_REJECTED + 3):
            _oidc_service._buffer_refresh_rejected_event(
                _oidc_service.OidcRefreshRejectedEvent(
                    error_code="invalid_grant",
                    token_store="memory",
                    hours_since_last_refresh=float(idx),
                )
            )
        drained = _oidc_service.drain_deferred_refresh_rejected_events()
        assert len(drained) == _oidc_service._MAX_DEFERRED_REFRESH_REJECTED
        assert drained[0].hours_since_last_refresh == 3.0

        from vibe.core.config._external_monitoring import (
            set_external_monitoring_disabled,
        )

        set_external_monitoring_disabled(True)
        try:
            _oidc_service._buffer_refresh_rejected_event(
                _oidc_service.OidcRefreshRejectedEvent(
                    error_code="invalid_grant",
                    token_store="memory",
                    hours_since_last_refresh=1.0,
                )
            )
            assert _oidc_service.has_deferred_refresh_rejected_events() is False
        finally:
            set_external_monitoring_disabled(False)
    finally:
        await handler.close()
        clear_oidc_token_cache()
        reset_token_store_state()
