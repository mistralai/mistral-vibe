from __future__ import annotations

import asyncio
import json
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
