from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import RSAKey
import keyring
from keyring.errors import KeyringError
from pydantic import SecretStr, ValidationError
import pytest

from vibe.setup.auth import _oidc_client, _oidc_runtime, _oidc_service
from vibe.setup.auth._oidc_callback import OidcCallback
from vibe.setup.auth._oidc_client import OidcClient, TokenResponse
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTokens,
)
from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

ISSUER = "https://issuer.example"
CLIENT_ID = "vibe-public-cli"
AUDIENCE = "https://api.example"
SUBJECT = "subject-123"
ACCESS_TOKEN = "opaque-access-secret"
REFRESH_TOKEN = "opaque-refresh-secret"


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

    async def expire(self) -> OidcTokens:
        tokens = await self.load()
        assert tokens is not None
        expired = tokens.model_copy(update={"expires_at": time.time() - 60})
        self.raw = expired.model_dump_json()
        return expired


class FakeCallback(OidcCallback):
    def __init__(self, redirect_uri: str, state: str) -> None:
        super().__init__(redirect_uri, state)
        self.closed = False

    async def __aenter__(self) -> FakeCallback:
        return self

    async def __aexit__(self, *args: object) -> None:
        self.closed = True
        if not self.result.done():
            self.result.cancel()


@dataclass
class FakeIssuer:
    key: RSAKey
    metadata: dict[str, Any] = field(
        default_factory=lambda: {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "jwks_uri": f"{ISSUER}/jwks",
            "userinfo_endpoint": f"{ISSUER}/userinfo",
            "revocation_endpoint": f"{ISSUER}/revoke",
            "id_token_signing_alg_values_supported": ["RS256"],
        }
    )
    requests: list[httpx2.Request] = field(default_factory=list)
    revocations: list[dict[str, list[str]]] = field(default_factory=list)
    revocation_status: int = 200
    authorization: dict[str, list[str]] = field(default_factory=dict)
    initial_response: dict[str, Any] | None = None
    refresh_response: dict[str, Any] = field(
        default_factory=lambda: {
            "access_token": "refreshed-access-secret",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    refresh_status: int = 200
    refresh_error: Callable[[httpx2.Request], Exception] | None = None
    userinfo: dict[str, Any] = field(default_factory=lambda: {"sub": SUBJECT})
    userinfo_status: int = 200

    def sign(self, **overrides: Any) -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": SUBJECT,
            "iat": now,
            "exp": now + 3600,
            "nonce": self.authorization.get("nonce", ["expected-nonce"])[0],
            **overrides,
        }
        return jwt.encode({"alg": "RS256", "kid": "issuer-key"}, claims, self.key)

    def token_response(self) -> dict[str, Any]:
        return {
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "id_token": self.sign(),
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    def reply(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        assert request.url.host == "issuer.example", "Unexpected external request"
        if request.url.path == "/.well-known/openid-configuration":
            assert "authorization" not in request.headers
            return httpx2.Response(200, json=self.metadata)
        if request.url.path == "/jwks":
            assert "authorization" not in request.headers
            return httpx2.Response(200, json={"keys": [self.key.as_dict()]})
        if request.url.path == "/token":
            assert request.method == "POST"
            assert "authorization" not in request.headers
            assert request.headers["content-type"].startswith(
                "application/x-www-form-urlencoded"
            )
            form = parse_qs(request.content.decode())
            assert form["client_id"] == [CLIENT_ID]
            assert "client_secret" not in form
            if form["grant_type"] == ["authorization_code"]:
                assert form["code"] == ["authorization-code-secret"]
                assert form["redirect_uri"] == [self.authorization["redirect_uri"][0]]
                verifier = form["code_verifier"][0]
                assert 43 <= len(verifier) <= 128
                digest = hashlib.sha256(verifier.encode()).digest()
                challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                assert self.authorization["code_challenge"] == [challenge]
                assert verifier not in urlencode(self.authorization, doseq=True)
                payload = self.initial_response
                return httpx2.Response(
                    200,
                    json=(payload if payload is not None else self.token_response()),
                )
            assert form["grant_type"] == ["refresh_token"]
            assert form["refresh_token"] == [REFRESH_TOKEN]
            if self.refresh_error is not None:
                raise self.refresh_error(request)
            return httpx2.Response(self.refresh_status, json=self.refresh_response)
        if request.url.path == "/userinfo":
            return httpx2.Response(self.userinfo_status, json=self.userinfo)
        if request.url.path == "/revoke":
            assert request.method == "POST"
            assert "authorization" not in request.headers
            self.revocations.append(parse_qs(request.content.decode()))
            return httpx2.Response(self.revocation_status)
        raise AssertionError(f"Unexpected issuer endpoint: {request.url.path}")

    def count(self, path: str) -> int:
        return sum(request.url.path == path for request in self.requests)


@dataclass
class Flow:
    client: OidcClient
    issuer: FakeIssuer
    store: FakeStore
    service: OidcService
    callbacks: list[FakeCallback]
    sessions: list[httpx2.AsyncClient]
    platform_transports: list[httpx2.AsyncBaseTransport | None] = field(
        default_factory=list
    )

    async def start(self) -> tuple[OidcAttempt, FakeCallback]:
        attempt = await self.service.start()
        async with asyncio.timeout(2):
            while self.service.poll(attempt.attempt_id).authorization_url is None:
                assert attempt.status == "waiting", attempt.detail
                await asyncio.sleep(0)
        assert attempt.authorization_url is not None
        self.issuer.authorization = parse_qs(urlsplit(attempt.authorization_url).query)
        return attempt, self.callbacks[-1]

    async def login(self) -> OidcAttempt:
        attempt, callback = await self.start()
        callback.result.set_result(
            f"{callback.redirect_uri}?"
            + urlencode({"code": "authorization-code-secret", "state": callback.state})
        )
        assert attempt.task is not None
        await asyncio.wait_for(attempt.task, 2)
        return attempt


@pytest.fixture(autouse=True)
def isolated_oidc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VIBE_CLI_OIDC_REDIRECT_URI", "http://127.0.0.1:8766/callback")

    def no_keyring(*args: object, **kwargs: object) -> None:
        pytest.fail("OIDC flow tests must use the fake store, not keyring")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, no_keyring)
    original_open = Path.open

    def no_dotenv(self: Path, *args: Any, **kwargs: Any):
        assert self.name != ".env", "OIDC must not read a .env file"
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", no_dotenv)

    async def no_network(*args: object, **kwargs: object) -> httpx2.Response:
        pytest.fail("OIDC tests must not use a real HTTP transport")

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", no_network)


@pytest.fixture(scope="module")
def rsa_key() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch, rsa_key: RSAKey) -> Flow:
    issuer = FakeIssuer(rsa_key)
    callbacks: list[FakeCallback] = []
    sessions: list[httpx2.AsyncClient] = []

    def make_session(**kwargs: Any) -> AsyncOAuth2Client:
        kwargs.pop("transport", None)
        session = AsyncOAuth2Client(
            transport=httpx2.MockTransport(issuer.reply), **kwargs
        )
        sessions.append(cast(httpx2.AsyncClient, session))
        return session

    def make_callback(redirect_uri: str, state: str) -> FakeCallback:
        callback = FakeCallback(redirect_uri, state)
        callbacks.append(callback)
        return callback

    platform_client = _oidc_service.MistralPlatformHTTPClient
    platform_transports: list[httpx2.AsyncBaseTransport | None] = []

    def make_platform_client(**kwargs: Any):
        platform_transports.append(kwargs.pop("transport", None))
        return platform_client(transport=httpx2.MockTransport(issuer.reply), **kwargs)

    monkeypatch.setattr(
        _oidc_service, "MistralPlatformHTTPClient", make_platform_client
    )
    monkeypatch.setattr(_oidc_client, "AsyncOAuth2Client", make_session)
    monkeypatch.setattr(_oidc_service, "OidcCallback", make_callback)
    client = OidcClient(OidcConfig.from_env())
    store = FakeStore()
    return Flow(
        client,
        issuer,
        store,
        OidcService(client, store),
        callbacks,
        sessions,
        platform_transports,
    )


@pytest.mark.asyncio
async def test_service_propagates_return_destination_to_callback(flow: Flow) -> None:
    flow.service.return_destination = "VS Code"
    try:
        _, callback = await flow.start()
        assert callback.return_destination == "VS Code"
    finally:
        await flow.service.cancel()


@pytest.mark.parametrize("issuer", [ISSUER, f"{ISSUER}/", f"{ISSUER}/realm/"])
def test_config_from_env_preserves_exact_issuer_identity(monkeypatch, issuer) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", issuer)
    config = OidcConfig.from_env()
    assert (config.issuer, config.client_id, config.audience) == (
        issuer,
        CLIENT_ID,
        AUDIENCE,
    )
    # Albe OIDC identity verification requires email (and sid), while profile
    # supplies the optional display-name claims: services/auth/services/oidc_id_token.py.
    assert set(config.scope.split()) == {"openid", "offline_access", "email", "profile"}
    assert config.redirect_uri == "http://127.0.0.1:8766/callback"


@pytest.mark.parametrize(
    "redirect",
    [
        "http://0.0.0.0:8766/callback",
        "http://localhost:8766/callback",
        "https://127.0.0.1:8766/callback",
        "http://127.0.0.1/callback",
        "http://127.0.0.1:0/callback",
        "http://127.0.0.1:99999/callback",
        "http://user:password@127.0.0.1:8766/callback",
        "http://127.0.0.1:8766/callback?other=1",
        "http://127.0.0.1:8766/callback#fragment",
    ],
)
def test_config_rejects_unbounded_or_unsafe_redirect(monkeypatch, redirect) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_REDIRECT_URI", redirect)
    with pytest.raises(OidcError):
        OidcConfig.from_env()


@pytest.mark.parametrize(
    "name,value",
    [
        ("VIBE_CLI_OIDC_ISSUER", "http://issuer.example"),
        ("VIBE_CLI_OIDC_ISSUER", "https://user:secret@issuer.example"),
        ("VIBE_CLI_OIDC_CLIENT_ID", ""),
        ("VIBE_CLI_OIDC_SCOPE", "profile email"),
    ],
)
def test_config_rejects_invalid_issuer_client_or_scope(
    monkeypatch, name, value
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(OidcError):
        OidcConfig.from_env()


@pytest.mark.asyncio
async def test_start_returns_attempt_before_allocating_resources(flow: Flow) -> None:
    attempt = await flow.service.start()
    assert attempt.attempt_id
    assert flow.service.poll(attempt.attempt_id) is attempt
    assert attempt.status == "waiting"
    assert attempt.authorization_url is None
    assert attempt.detail is None
    assert flow.sessions == []
    assert flow.callbacks == []
    assert flow.issuer.requests == []
    await asyncio.wait_for(flow.service.cancel(attempt.attempt_id), 0.5)
    assert attempt.task is not None
    assert attempt.task.cancelled()
    assert flow.sessions == []
    assert flow.callbacks == []
    assert flow.store.saved == []


@pytest.mark.parametrize("failure", ["session", "discovery", "callback", "url"])
@pytest.mark.asyncio
async def test_initialization_failure_is_polled_and_closes_resources(
    flow: Flow, monkeypatch, failure: str
) -> None:
    def fail_session():
        raise RuntimeError(ACCESS_TOKEN)

    async def fail_discovery(session):
        raise RuntimeError(ACCESS_TOKEN)

    async def fail_callback(self):
        raise RuntimeError(ACCESS_TOKEN)

    def fail_url(self, *args, **kwargs):
        raise RuntimeError(ACCESS_TOKEN)

    if failure == "session":
        monkeypatch.setattr(flow.client, "session", fail_session)
    elif failure == "discovery":
        monkeypatch.setattr(flow.client, "discover", fail_discovery)
    elif failure == "callback":
        monkeypatch.setattr(FakeCallback, "__aenter__", fail_callback)
    else:
        monkeypatch.setattr(AsyncOAuth2Client, "create_authorization_url", fail_url)
    attempt = await flow.service.start()
    assert attempt.status == "waiting"
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 1)
    assert flow.service.poll(attempt.attempt_id).status == "failed"
    assert attempt.authorization_url is None
    assert attempt.detail is not None
    assert ACCESS_TOKEN not in attempt.detail
    assert all(session.is_closed for session in flow.sessions)
    assert all(callback.closed for callback in flow.callbacks)
    assert all(callback.result.cancelled() for callback in flow.callbacks)
    assert flow.store.saved == []
    assert flow.issuer.count("/token") == 0


@pytest.mark.asyncio
async def test_whole_attempt_timeout_includes_discovery(
    flow: Flow, monkeypatch
) -> None:
    discovering = asyncio.Event()
    release = asyncio.Event()
    timeout = asyncio.timeout

    def short_timeout(delay):
        assert delay == 300
        return timeout(0.01)

    async def blocked_discovery(session):
        discovering.set()
        await release.wait()
        pytest.fail("Timed-out discovery was resumed")

    monkeypatch.setattr(_oidc_service.asyncio, "timeout", short_timeout)
    monkeypatch.setattr(flow.client, "discover", blocked_discovery)
    attempt = await flow.service.start()
    assert attempt.task is not None
    await asyncio.wait_for(discovering.wait(), 1)
    await asyncio.wait_for(attempt.task, 1)
    assert flow.service.poll(attempt.attempt_id).status == "failed"
    assert attempt.authorization_url is None
    assert flow.callbacks == []
    assert all(session.is_closed for session in flow.sessions)
    assert flow.store.saved == []


@pytest.mark.asyncio
async def test_repeated_start_cancels_previous_callback_before_replacement(
    flow: Flow,
) -> None:
    first, callback = await flow.start()
    second = await flow.service.start()
    try:
        assert second.attempt_id != first.attempt_id
        assert flow.service.poll(second.attempt_id) is second
        assert first.task is not None
        assert first.task.cancelled()
        assert callback.closed
        assert callback.result.cancelled()
        assert flow.sessions[0].is_closed
        with pytest.raises(OidcError, match="Unknown"):
            flow.service.poll(first.attempt_id)
        await flow.service.cancel(first.attempt_id)
        assert flow.service.poll(second.attempt_id) is second
    finally:
        await flow.service.cancel()
    assert all(session.is_closed for session in flow.sessions)
    assert all(callback.closed for callback in flow.callbacks)
    assert flow.store.saved == []


@pytest.mark.asyncio
async def test_pkce_login_persists_and_restart_reuses_bundle(flow: Flow) -> None:
    attempt = await flow.login()
    assert attempt.status == "completed", attempt.detail
    assert flow.service.poll(attempt.attempt_id) is attempt
    query = flow.issuer.authorization
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["audience"] == [AUDIENCE]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["nonce"][0]) >= 32
    assert len(query["state"][0]) >= 32
    assert query["nonce"] != query["state"]
    assert query["state"] == [flow.callbacks[0].state]
    tokens = await flow.store.load()
    assert tokens is not None
    assert (tokens.issuer, tokens.subject, tokens.client_id, tokens.audience) == (
        ISSUER,
        SUBJECT,
        CLIENT_ID,
        AUDIENCE,
    )
    assert tokens.access_token.get_secret_value() == ACCESS_TOKEN
    assert tokens.refresh_token == SecretStr(REFRESH_TOKEN)
    assert tokens.expires_at > time.time() + 3500
    assert tokens.id_token_expires_at is not None
    assert tokens.id_token_expires_at > time.time() + 3500
    assert len(flow.store.saved) == 1
    assert flow.callbacks[0].closed
    assert all(session.is_closed for session in flow.sessions)
    assert all(
        not session.follow_redirects and not session.trust_env
        for session in flow.sessions
    )
    assert flow.sessions[0].timeout.read == 20
    request_count = len(flow.issuer.requests)
    restart_store = FakeStore(flow.store.raw)
    restarted = OidcService(OidcClient(flow.client.config), restart_store)
    assert await restarted.access_tokens() == tokens
    assert len(flow.issuer.requests) == request_count
    assert restart_store.saved == []
    for value in (tokens, TokenResponse.model_validate(flow.issuer.token_response())):
        for secret in (ACCESS_TOKEN, REFRESH_TOKEN, tokens.id_token.get_secret_value()):
            assert secret not in repr(value)
            assert secret not in str(value)


@pytest.mark.asyncio
async def test_state_mismatch_is_rejected_before_token_exchange(flow: Flow) -> None:
    attempt, callback = await flow.start()
    callback.result.set_result(
        f"{callback.redirect_uri}?code=authorization-code-secret&state=wrong"
    )
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "failed"
    assert flow.issuer.count("/token") == 0
    assert flow.store.saved == []
    assert callback.closed
    assert "authorization-code-secret" not in (attempt.detail or "")


@pytest.mark.asyncio
async def test_cancel_closes_callback_and_session_without_persistence(
    flow: Flow,
) -> None:
    attempt, callback = await flow.start()
    await asyncio.sleep(0)
    assert not callback.result.done()
    await asyncio.wait_for(flow.service.cancel(attempt.attempt_id), 0.5)
    assert callback.result.cancelled()
    assert callback.closed
    assert all(session.is_closed for session in flow.sessions)
    assert flow.store.saved == []
    with pytest.raises(OidcError, match="Unknown"):
        flow.service.poll(attempt.attempt_id)


@pytest.mark.parametrize(
    "defect",
    [
        "wrong-signature",
        "missing-signature",
        "missing-nonce",
        "wrong-nonce",
        "missing-iss",
        "wrong-iss",
        "missing-aud",
        "wrong-aud",
        "missing-sub",
        "expired",
        "future-iat",
        "multiple-aud-without-azp",
        "wrong-azp",
        "wrong-at-hash",
    ],
)
@pytest.mark.asyncio
async def test_signed_id_token_checks_are_independent(flow: Flow, defect: str) -> None:
    claims = jwt.decode(flow.issuer.sign(), flow.issuer.key).claims
    if defect.startswith("missing-") and defect != "missing-signature":
        del claims[defect.removeprefix("missing-")]
    elif defect == "wrong-nonce":
        claims["nonce"] = "replayed-nonce"
    elif defect == "wrong-iss":
        claims["iss"] = "https://other-issuer.example"
    elif defect == "wrong-aud":
        claims["aud"] = AUDIENCE
    elif defect == "expired":
        claims["exp"] = int(time.time()) - 600
    elif defect == "future-iat":
        claims["iat"] = int(time.time()) + 600
    elif defect == "multiple-aud-without-azp":
        claims["aud"] = [CLIENT_ID, "other-client"]
    elif defect == "wrong-azp":
        claims["azp"] = "other-client"
    elif defect == "wrong-at-hash":
        claims["at_hash"] = "not-the-access-token-hash"
    signing_key = (
        RSAKey.generate_key(2048) if defect == "wrong-signature" else flow.issuer.key
    )
    signed = jwt.encode({"alg": "RS256", "kid": "issuer-key"}, claims, signing_key)
    if defect == "missing-signature":
        signed = signed.rsplit(".", 1)[0] + "."
    raw = {**flow.issuer.token_response(), "id_token": signed}
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        if defect in {"expired", "future-iat"}:
            with pytest.raises(OidcError, match="system clock skew"):
                await flow.client.validated_tokens(
                    session, metadata, raw, nonce="expected-nonce"
                )
        else:
            with pytest.raises(JoseError):
                await flow.client.validated_tokens(
                    session, metadata, raw, nonce="expected-nonce"
                )
    assert flow.store.saved == []


@pytest.mark.parametrize(
    "claim,delta",
    [("iat", 120), ("nbf", 120), ("exp", -120)],
    ids=["iat-2min-future", "nbf-2min-future", "exp-2min-past"],
)
@pytest.mark.asyncio
async def test_id_token_tolerates_two_minute_clock_skew(
    flow: Flow, claim: str, delta: int
) -> None:
    """Two minutes of clock skew (e.g. WSL2 / VM drift) succeeds within the
    300-second leeway.
    """
    now = int(time.time())
    signed = flow.issuer.sign(**{claim: now + delta})
    raw = {**flow.issuer.token_response(), "id_token": signed}
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        validated = await flow.client.validated_tokens(
            session, metadata, raw, nonce="expected-nonce"
        )
    assert validated.subject == SUBJECT


@pytest.mark.parametrize(
    "claim,delta",
    [("iat", 360), ("nbf", 360), ("exp", -360)],
    ids=["iat-6min-future", "nbf-6min-future", "exp-6min-past"],
)
@pytest.mark.asyncio
async def test_id_token_rejects_over_five_minute_clock_skew_with_actionable_message(
    flow: Flow, claim: str, delta: int
) -> None:
    """Clock skew beyond 5 minutes raises an ``OidcError`` telling the user to
    sync their system clock, surfacing cleanly on login and refresh.
    """
    now = int(time.time())
    signed = flow.issuer.sign(**{claim: now + delta})
    raw = {**flow.issuer.token_response(), "id_token": signed}
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        with pytest.raises(
            OidcError, match="system clock skew; sync your system clock and retry"
        ):
            await flow.client.validated_tokens(
                session, metadata, raw, nonce="expected-nonce"
            )

    flow.issuer.initial_response = raw
    attempt = await flow.login()
    assert attempt.status == "failed"
    assert attempt.detail is not None
    assert "system clock skew; sync your system clock and retry" in attempt.detail


@pytest.mark.parametrize(
    "field,value",
    [
        ("access_token", ""),
        ("token_type", "MAC"),
        ("expires_in", 0),
        ("expires_in", -1),
        ("expires_in", float("nan")),
        ("expires_in", float("inf")),
        ("id_token", None),
    ],
)
@pytest.mark.asyncio
async def test_token_response_constraints_are_not_inferred_from_id_token(
    flow, field, value
) -> None:
    raw = {**flow.issuer.token_response(), field: value}
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        with pytest.raises(OidcError):
            await flow.client.validated_tokens(
                session, metadata, raw, nonce="expected-nonce"
            )
    assert flow.issuer.count("/jwks") == 0


@pytest.mark.parametrize("field", ["access_token", "token_type", "expires_in"])
@pytest.mark.asyncio
async def test_required_token_response_fields(flow, field) -> None:
    raw = flow.issuer.token_response()
    del raw[field]
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        with pytest.raises(ValidationError):
            await flow.client.validated_tokens(
                session, metadata, raw, nonce="expected-nonce"
            )
    assert flow.issuer.count("/jwks") == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuer", "https://other.example"),
        ("token_endpoint", "http://insecure.example/token"),
        ("jwks_uri", "https://user:password@issuer.example/jwks"),
        ("userinfo_endpoint", "https://other.example/userinfo"),
        ("userinfo_endpoint", "https://issuer.example:8443/userinfo"),
    ],
)
@pytest.mark.asyncio
async def test_discovery_rejects_issuer_and_endpoint_substitution(
    flow, field, value
) -> None:
    flow.issuer.metadata[field] = value
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        with pytest.raises(OidcError):
            await flow.client.discover(session)
    assert len(flow.issuer.requests) == 1


@pytest.mark.parametrize("advertised", [["none"], ["HS256"], []])
@pytest.mark.asyncio
async def test_no_unsigned_or_symmetric_id_token_fallback(flow, advertised) -> None:
    flow.issuer.metadata["id_token_signing_alg_values_supported"] = advertised
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        with pytest.raises(OidcError, match="no supported"):
            await flow.client.validated_tokens(
                session, metadata, flow.issuer.token_response(), nonce="expected-nonce"
            )


@pytest.mark.parametrize("operation", ["access_tokens", "probe"])
@pytest.mark.parametrize("cancel_count", [1, 2])
@pytest.mark.asyncio
async def test_cancel_during_refresh_save_preserves_rotation_without_userinfo(
    flow: Flow, monkeypatch, operation, cancel_count
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    flow.issuer.refresh_response["refresh_token"] = "rotated-refresh-secret"
    stored = {
        ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens"): previous.model_dump_json()
    }
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def blocked_write(service, username, password):
        loop.call_soon_threadsafe(started.set)
        release.wait()
        stored[service, username] = password

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda service, username: stored.get((service, username)),
    )
    monkeypatch.setattr(keyring, "set_password", blocked_write)
    flow.service.store = OidcCredentialStore()
    task = asyncio.create_task(getattr(flow.service, operation)())
    try:
        await asyncio.wait_for(started.wait(), 2)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        rotated = await flow.service.store.load()
        assert rotated is not None
        assert rotated.refresh_token == SecretStr("rotated-refresh-secret")
        assert rotated.access_token == SecretStr("refreshed-access-secret")
        assert flow.issuer.count("/userinfo") == 0
        assert not flow.service._lock.locked()
        assert all(session.is_closed for session in flow.sessions)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["clear", "login"])
async def test_runtime_refresh_cannot_overwrite_another_service_mutation(
    flow: Flow, monkeypatch, replacement
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    stored = {
        ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens"): previous.model_dump_json()
    }
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda service, username: stored.get((service, username)),
    )
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, raw: stored.update({(service, username): raw}),
    )
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: stored.pop((service, username)),
    )
    flow.service.store = OidcCredentialStore()
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    new_login = previous.model_copy(
        update={"subject": "other-account", "access_token": SecretStr("other-access")}
    )

    async def reply(request):
        if request.url.path == "/token":
            loop.call_soon_threadsafe(started.set)
            await asyncio.to_thread(release.wait)
        return flow.issuer.reply(request)

    def runtime_service():
        client = OidcClient(flow.client.config)
        client.session = lambda: AsyncOAuth2Client(
            client_id=CLIENT_ID,
            token_endpoint_auth_method="none",
            transport=httpx2.MockTransport(reply),
            follow_redirects=False,
        )
        return OidcService(client, OidcCredentialStore())

    monkeypatch.setattr(OidcService, "from_env", runtime_service)
    task = asyncio.create_task(asyncio.to_thread(_oidc_runtime._resolve_id_token))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if replacement == "clear":
            await flow.service.clear()
        else:
            # Browser login persistence uses the setup service, independently of runtime.
            async with flow.service._lock:
                await flow.service.store.save(new_login, complete_on_cancel=True)
        release.set()
        with pytest.raises(OidcError, match="changed during refresh"):
            await asyncio.wait_for(task, 2)
        assert await flow.service.store.load() == (
            None if replacement == "clear" else new_login
        )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_force_refresh_renews_id_token_before_access_token_expires(flow) -> None:
    assert (await flow.login()).status == "completed"
    stored = await flow.store.load()
    assert stored is not None
    flow.issuer.refresh_response["id_token"] = flow.issuer.sign(nonce=stored.nonce)
    updated = await flow.service.access_tokens(force_refresh=True)
    assert updated.access_token == SecretStr("refreshed-access-secret")
    assert updated.id_token == SecretStr(flow.issuer.refresh_response["id_token"])
    assert flow.issuer.count("/token") == 2
    assert flow.issuer.count("/jwks") == 2


@pytest.mark.parametrize("rotated", [None, "rotated-refresh-secret"])
@pytest.mark.asyncio
async def test_refresh_on_access_rotates_or_preserves_refresh_token(
    flow, rotated
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    if rotated is not None:
        flow.issuer.refresh_response["refresh_token"] = rotated
    updated, concurrent = await asyncio.gather(
        flow.service.access_tokens(), flow.service.access_tokens()
    )
    assert updated == concurrent
    assert updated.access_token == SecretStr("refreshed-access-secret")
    assert updated.refresh_token == SecretStr(rotated or REFRESH_TOKEN)
    assert updated.id_token == previous.id_token
    assert updated.id_token_expires_at == previous.id_token_expires_at
    assert updated.subject == previous.subject
    assert updated.expires_at > time.time() + 3500
    assert await flow.store.load() == updated
    assert len(flow.store.saved) == 2
    assert flow.issuer.count("/token") == 2
    assert flow.issuer.count("/jwks") == 1


@pytest.mark.asyncio
async def test_refresh_retains_narrowed_grant_without_requesting_scope(
    flow: Flow, monkeypatch
) -> None:
    config = OidcConfig(
        ISSUER,
        CLIENT_ID,
        AUDIENCE,
        flow.client.config.redirect_uri,
        scope="openid offline_access email",
    )
    flow.client = OidcClient(config)
    flow.service = OidcService(flow.client, flow.store)
    original_reply = flow.issuer.reply

    def enforce_granted_scope(request: httpx2.Request) -> httpx2.Response:
        body = (
            parse_qs(request.content.decode()) if request.url.path == "/token" else {}
        )
        if body.get("grant_type") == ["refresh_token"] and "email" in (
            body.get("scope", [""])[0].split()
        ):
            return httpx2.Response(400, json={"error": "invalid_scope"})
        response = original_reply(request)
        if body.get("grant_type") == ["authorization_code"]:
            return httpx2.Response(
                200, json={**response.json(), "scope": "openid offline_access"}
            )
        return response

    monkeypatch.setattr(flow.issuer, "reply", enforce_granted_scope)
    assert (await flow.login()).status == "completed"
    assert flow.issuer.authorization["scope"] == ["openid offline_access email"]
    await flow.store.expire()
    updated = await flow.service.access_tokens()
    assert updated.access_token == SecretStr("refreshed-access-secret")
    refresh = flow.issuer.requests[-1]
    # Authlib 1.9.1 OAuth2Client.refresh_token defaults scope to self.scope.
    assert "scope" not in parse_qs(refresh.content.decode())
    assert await flow.store.load() == updated


@pytest.mark.asyncio
async def test_refresh_rejects_subject_change_without_overwriting_store(
    flow: Flow,
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    flow.issuer.refresh_response["id_token"] = flow.issuer.sign(sub="different-subject")
    with pytest.raises(OidcError, match="changed the authenticated identity"):
        await flow.service.access_tokens()
    assert await flow.store.load() == previous
    assert len(flow.store.saved) == 1


@pytest.mark.parametrize("valid_nonce", [False, True])
@pytest.mark.asyncio
async def test_refreshed_id_token_nonce_matches_initial_login_after_restart(
    flow: Flow, valid_nonce: bool
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    original_nonce = flow.issuer.authorization["nonce"][0]
    assert previous.nonce == original_nonce
    signed = flow.issuer.sign(nonce=original_nonce if valid_nonce else "replayed-nonce")
    flow.issuer.refresh_response["id_token"] = signed
    restart_store = FakeStore(flow.store.raw)
    restarted = OidcService(OidcClient(flow.client.config), restart_store)
    if valid_nonce:
        updated = await restarted.access_tokens()
        assert updated.id_token == SecretStr(signed)
        assert updated.nonce == original_nonce
        assert updated.subject == SUBJECT
        assert await restart_store.load() == updated
        assert len(restart_store.saved) == 1
    else:
        with pytest.raises(JoseError, match="nonce"):
            await restarted.access_tokens()
        assert await restart_store.load() == previous
        assert restart_store.saved == []
    assert flow.issuer.count("/token") == 2
    assert flow.issuer.count("/jwks") == 2


@pytest.mark.parametrize(
    "error,status,message",
    [
        ("invalid_grant", 400, "re-login required"),
        ("temporarily_unavailable", 400, "retry"),
        ("server_error", 400, "retry"),
    ],
)
@pytest.mark.asyncio
async def test_refresh_oauth_errors_handle_credentials_and_hide_description(
    flow, error, status, message
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
    )

    assert (await flow.login()).status == "completed"
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    previous = await flow.store.expire()
    flow.issuer.refresh_status = status
    flow.issuer.refresh_response = {"error": error, "error_description": REFRESH_TOKEN}
    with pytest.raises(OidcError, match=message) as raised:
        await flow.service.access_tokens()
    assert REFRESH_TOKEN not in str(raised.value)
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    assert len(flow.store.saved) == 1
    if error == "invalid_grant":
        assert await flow.store.load() is None
        assert flow.store.clears == 1
    else:
        assert await flow.store.load() == previous
        assert flow.store.clears == 0
        flow.issuer.refresh_status = 200
        flow.issuer.refresh_response = {
            "access_token": "retry-access",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        assert (await flow.service.access_tokens()).access_token == SecretStr(
            "retry-access"
        )


@pytest.mark.asyncio
async def test_refresh_network_failure_does_not_destroy_stored_credentials(
    flow: Flow,
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    flow.issuer.refresh_error = lambda request: httpx2.ReadTimeout(
        "transient", request=request
    )
    with pytest.raises(httpx2.ReadTimeout):
        await flow.service.access_tokens()
    assert await flow.store.load() == previous
    assert len(flow.store.saved) == 1
    flow.issuer.refresh_error = None
    assert (await flow.service.access_tokens()).expires_at > time.time() + 3500


@pytest.mark.asyncio
async def test_refresh_http_503_preserves_credentials_and_can_retry(flow: Flow) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    flow.issuer.refresh_status = 503
    flow.issuer.refresh_response = {
        "error": "temporarily_unavailable",
        "error_description": REFRESH_TOKEN,
    }
    with pytest.raises(httpx2.HTTPStatusError) as raised:
        await flow.service.access_tokens()
    assert raised.value.response.status_code == 503
    assert REFRESH_TOKEN not in str(raised.value)
    assert await flow.store.load() == previous
    assert len(flow.store.saved) == 1
    assert flow.store.clears == 0
    flow.issuer.refresh_status = 200
    flow.issuer.refresh_response = {
        "access_token": "retry-access",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    assert (await flow.service.access_tokens()).access_token == SecretStr(
        "retry-access"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuer", "https://other.example"),
        ("client_id", "other-client"),
        ("audience", "other-audience"),
        ("refresh_token", None),
    ],
)
@pytest.mark.asyncio
async def test_restart_rejects_changed_configuration_or_missing_refresh(
    flow, field, value
) -> None:
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    flow.store.raw = previous.model_copy(update={field: value}).model_dump_json()
    requests = len(flow.issuer.requests)
    with pytest.raises(OidcError, match="re-login required"):
        await OidcService(flow.client, flow.store).access_tokens()
    assert len(flow.issuer.requests) == requests
    assert len(flow.store.saved) == 1


@pytest.mark.asyncio
async def test_probe_uses_bearer_access_token_and_returns_only_verified_identity(
    flow: Flow,
) -> None:
    assert (await flow.login()).status == "completed"
    await flow.store.expire()
    assert await flow.service.probe() == {"issuer": ISSUER, "subject": SUBJECT}
    request = flow.issuer.requests[-1]
    assert request.url.path == "/userinfo"
    assert request.headers["authorization"] == "Bearer refreshed-access-secret"
    tokens = await flow.store.load()
    assert tokens is not None
    assert tokens.id_token.get_secret_value() not in request.headers["authorization"]
    assert REFRESH_TOKEN not in request.headers["authorization"]
    assert not request.url.query


@pytest.mark.asyncio
async def test_probe_uses_shared_proxy_aware_platform_transport(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.platform_auth import MistralPlatformHTTPClient
    from vibe.utils import http

    assert (await flow.login()).status == "completed"
    await flow.service.probe()
    assert flow.platform_transports == [None]

    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {"https": "http://proxy.local:8080", "no": "10.0.0.0/8"},
    )
    http.configure_ssl_context(enable_system_trust_store=True)
    async with MistralPlatformHTTPClient(
        base_url=f"{ISSUER}/userinfo",
        audience=AUDIENCE,
        credentials=cast(Any, object()),
        timeout=20,
    ) as client:
        assert client._trust_env is False
        assert isinstance(client._transport, http._EnvProxyTransport)
        assert client._transport._no_proxy == ("10.0.0.0/8",)
        assert client._transport._direct._pool._ssl_context is http.build_ssl_context()
        assert (
            client._transport._proxies["https"]._pool._ssl_context
            is http.build_ssl_context()
        )


@pytest.mark.parametrize("identity", [{"sub": "other-subject"}, {}, {"sub": 123}])
@pytest.mark.asyncio
async def test_probe_rejects_userinfo_subject_mismatch(flow, identity) -> None:
    assert (await flow.login()).status == "completed"
    flow.issuer.userinfo = identity
    with pytest.raises(OidcError, match="subject mismatch"):
        await flow.service.probe()
    assert len(flow.store.saved) == 1


@pytest.mark.asyncio
async def test_probe_unauthorized_requires_login_without_exposing_tokens(
    flow: Flow,
) -> None:
    assert (await flow.login()).status == "completed"
    flow.issuer.userinfo_status = 401
    with pytest.raises(OidcError, match="re-login required") as raised:
        await flow.service.probe()
    assert ACCESS_TOKEN not in str(raised.value)
    assert len(flow.store.saved) == 1


@pytest.mark.asyncio
async def test_failed_login_never_persists_or_exposes_token_payload(flow: Flow) -> None:
    flow.issuer.initial_response = {
        "access_token": ACCESS_TOKEN,
        "refresh_token": REFRESH_TOKEN,
    }
    attempt = await flow.login()
    assert attempt.status == "failed"
    assert attempt.detail is not None
    assert ACCESS_TOKEN not in attempt.detail
    assert REFRESH_TOKEN not in attempt.detail
    assert flow.store.saved == []
    assert flow.callbacks[-1].closed
    assert all(session.is_closed for session in flow.sessions)


@pytest.mark.asyncio
async def test_declined_authorization_preserves_safe_detail(flow: Flow) -> None:
    attempt, callback = await flow.start()
    callback.result.set_exception(OidcError("OIDC authorization was declined"))
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "failed"
    assert attempt.detail == "OIDC authorization was declined"
    assert attempt.error_type == "oidc_error"
    assert flow.store.saved == []
    assert flow.issuer.count("/token") == 0


@pytest.mark.parametrize("write_fails", [False, True])
@pytest.mark.parametrize("cancel_count", [1, 2])
@pytest.mark.asyncio
async def test_cancel_during_login_save_reports_storage_outcome(
    flow: Flow, monkeypatch, write_fails, cancel_count
) -> None:
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    stored = {}
    outcomes = []

    def blocked_write(service, username, password):
        loop.call_soon_threadsafe(started.set)
        release.wait()
        if write_fails:
            raise KeyringError(ACCESS_TOKEN)
        stored[service, username] = password

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    if write_fails:
        monkeypatch.setenv("VIBE_TOKEN_STORE", "keyring")
    monkeypatch.setattr(keyring, "set_password", blocked_write)
    flow.service.store = OidcCredentialStore()
    flow.service.on_attempt_done = lambda attempt, status: outcomes.append(status)
    attempt, callback = await flow.start()
    callback.result.set_result(
        f"{callback.redirect_uri}?"
        + urlencode({"code": "authorization-code-secret", "state": callback.state})
    )
    assert attempt.task is not None
    cancel_task = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        cancel_task = asyncio.create_task(flow.service.cancel(attempt.attempt_id))
        await asyncio.sleep(0)
        for _ in range(cancel_count - 1):
            attempt.task.cancel()
            await asyncio.sleep(0)
        assert not cancel_task.done()
        assert stored == {}
        release.set()
        await asyncio.wait_for(cancel_task, 2)
        assert not attempt.task.cancelled()
        assert attempt.status == ("failed" if write_fails else "completed")
        assert outcomes == (["error"] if write_fails else ["success"])
        assert bool(stored) is not write_fails
        if write_fails:
            assert attempt.error_type == "storage_error"
            assert attempt.detail is not None
            assert "VIBE_TOKEN_STORE=file" in attempt.detail
            assert "VIBE_TOKEN_STORE=memory" in attempt.detail
            assert ACCESS_TOKEN not in attempt.detail
        assert callback.closed
        assert all(session.is_closed for session in flow.sessions)
    finally:
        release.set()
        if cancel_task is not None:
            await asyncio.gather(cancel_task, return_exceptions=True)
        await flow.service.cancel()


@pytest.mark.asyncio
async def test_store_failure_never_marks_login_completed(
    flow: Flow, monkeypatch
) -> None:
    async def failing_save(
        tokens: OidcTokens, *, complete_on_cancel: bool = False
    ) -> None:
        raise RuntimeError(f"backend failed: {tokens.access_token.get_secret_value()}")

    monkeypatch.setattr(flow.store, "save", failing_save)
    attempt = await flow.login()
    assert flow.issuer.count("/token") == 1
    assert flow.issuer.count("/jwks") == 1
    assert attempt.status == "failed"
    assert attempt.detail is not None
    assert ACCESS_TOKEN not in attempt.detail
    assert await flow.store.load() is None
    assert flow.store.saved == []
    assert flow.callbacks[-1].closed
    assert all(session.is_closed for session in flow.sessions)


@pytest.mark.asyncio
async def test_probe_off_origin_userinfo_never_receives_access_token(
    flow: Flow,
) -> None:
    assert (await flow.login()).status == "completed"
    flow.issuer.metadata["userinfo_endpoint"] = "https://attacker.example/userinfo"
    with pytest.raises(OidcError, match="issuer origin"):
        await flow.service.probe()
    assert flow.issuer.count("/userinfo") == 0
    assert all(request.url.host == "issuer.example" for request in flow.issuer.requests)


@pytest.mark.asyncio
async def test_clear_invalidates_inflight_refresh_before_save_or_return(
    flow: Flow, monkeypatch
) -> None:
    assert (await flow.login()).status == "completed"
    await flow.store.expire()
    refreshing = asyncio.Event()
    release = asyncio.Event()
    clearing = asyncio.Event()
    operations = []
    original_reply = flow.issuer.reply
    original_save = flow.store._save
    original_clear = flow.store._clear
    original_service_clear = flow.service.clear

    async def blocked_reply(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            refreshing.set()
            await release.wait()
        return original_reply(request)

    def record_save(tokens: OidcTokens) -> None:
        operations.append("save")
        original_save(tokens)

    def record_clear(**kwargs: bool) -> None:
        operations.append("clear")
        original_clear(**kwargs)

    async def record_service_clear() -> None:
        clearing.set()
        await original_service_clear()

    monkeypatch.setattr(flow.issuer, "reply", blocked_reply)
    monkeypatch.setattr(flow.store, "_save", record_save)
    monkeypatch.setattr(flow.store, "_clear", record_clear)
    monkeypatch.setattr(flow.service, "clear", record_service_clear)
    refresh_task = asyncio.create_task(flow.service.access_tokens())
    clear_task = None
    try:
        await asyncio.wait_for(refreshing.wait(), 1)
        clear_task = asyncio.create_task(flow.service.clear())
        await asyncio.wait_for(clearing.wait(), 1)
        assert not clear_task.done()
        assert flow.store.clears == 0
        release.set()
        with pytest.raises(OidcError, match="changed during refresh"):
            await asyncio.wait_for(refresh_task, 1)
        await asyncio.wait_for(clear_task, 1)
        # Logout invalidated the in-flight refresh before it could be saved or
        # returned to its caller.
        assert operations == ["clear"]
        assert await flow.store.load() is None
        assert flow.store.clears == 1
        requests = len(flow.issuer.requests)
        with pytest.raises(OidcError, match="no stored credentials"):
            await flow.service.access_tokens()
        await asyncio.sleep(0)
        assert len(flow.issuer.requests) == requests
        assert operations == ["clear"]
        assert await flow.store.load() is None
    finally:
        release.set()
        tasks = [refresh_task, *([clear_task] if clear_task is not None else [])]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_clear_cancels_pending_login_before_clearing_store(flow: Flow) -> None:
    attempt, callback = await flow.start()
    await asyncio.sleep(0)
    await asyncio.wait_for(flow.service.clear(), 0.5)
    assert callback.closed
    assert callback.result.cancelled()
    assert all(session.is_closed for session in flow.sessions)
    assert await flow.store.load() is None
    assert flow.store.clears == 1
    assert flow.store.saved == []
    with pytest.raises(OidcError, match="Unknown"):
        flow.service.poll(attempt.attempt_id)


@pytest.mark.parametrize("action", ["cancel", "clear", "restart"])
@pytest.mark.asyncio
async def test_blocked_discovery_is_owned_and_cancelled_without_callback_or_save(
    flow: Flow, monkeypatch, action: str
) -> None:
    discovering = asyncio.Event()
    release = asyncio.Event()
    original_reply = flow.issuer.reply

    async def blocked_reply(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/openid-configuration":
            discovering.set()
            await release.wait()
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", blocked_reply)
    attempt = await flow.service.start()
    try:
        await asyncio.wait_for(discovering.wait(), 1)
        assert flow.service.poll(attempt.attempt_id).authorization_url is None
        assert attempt.status == "waiting"
        assert flow.callbacks == []
        assert len(flow.sessions) == 1
        assert not flow.sessions[0].is_closed
        if action == "clear":
            await asyncio.wait_for(flow.service.clear(), 0.5)
            assert flow.store.clears == 1
        elif action == "restart":
            replacement = await asyncio.wait_for(flow.service.start(), 0.5)
            assert replacement.attempt_id != attempt.attempt_id
            assert flow.service.poll(replacement.attempt_id) is replacement
            await flow.service.cancel(attempt.attempt_id)
            assert flow.service.poll(replacement.attempt_id) is replacement
        else:
            await asyncio.wait_for(flow.service.cancel(attempt.attempt_id), 0.5)
        assert not release.is_set()
        assert attempt.task is not None
        assert attempt.task.cancelled()
        assert flow.sessions[0].is_closed
        assert flow.callbacks == []
        assert await flow.store.load() is None
        assert flow.store.saved == []
        assert flow.issuer.count("/token") == 0
        with pytest.raises(OidcError, match="Unknown"):
            flow.service.poll(attempt.attempt_id)
    finally:
        await flow.service.cancel()
        release.set()
    assert all(session.is_closed for session in flow.sessions)
    assert flow.callbacks == []
    assert flow.store.saved == []


@pytest.mark.parametrize("first", ["start", "clear"])
@pytest.mark.asyncio
async def test_concurrent_start_and_clear_follow_lock_order(
    flow: Flow, first: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await flow.service._lock.acquire()
    acquire = flow.service._lock.acquire
    queued: list[None] = []
    both_queued = asyncio.Event()

    async def queue_on_lock() -> bool:
        queued.append(None)
        if len(queued) == 2:
            both_queued.set()
        return await acquire()

    monkeypatch.setattr(flow.service._lock, "acquire", queue_on_lock)
    operations = (
        (flow.service.start(), flow.service.clear())
        if first == "start"
        else (flow.service.clear(), flow.service.start())
    )
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        await both_queued.wait()
        flow.service._lock.release()
        results = await asyncio.gather(*tasks)
        attempt = results[0] if first == "start" else results[1]
        assert attempt is not None
        assert flow.store.clears == 1
        if first == "start":
            with pytest.raises(OidcError, match="Unknown"):
                flow.service.poll(attempt.attempt_id)
            assert attempt.task is not None
            assert attempt.task.cancelled()
        else:
            assert flow.service.poll(attempt.attempt_id) is attempt
    finally:
        if flow.service._lock.locked():
            flow.service._lock.release()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await flow.service.cancel()
    assert all(session.is_closed for session in flow.sessions)
    assert all(callback.closed for callback in flow.callbacks)
    assert flow.store.saved == []


@pytest.mark.asyncio
async def test_clear_revokes_refresh_token_after_local_deletion(
    flow: Flow, monkeypatch
) -> None:
    assert (await flow.login()).status == "completed"
    revoked_after_clear = []
    original_reply = flow.issuer.reply

    def record_order(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/revoke":
            revoked_after_clear.append(flow.store.clears == 1)
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", record_order)
    await flow.service.clear()
    assert await flow.store.load() is None
    assert revoked_after_clear == [True]
    assert flow.issuer.revocations == [
        {
            "token": [REFRESH_TOKEN],
            "token_type_hint": ["refresh_token"],
            "client_id": [CLIENT_ID],
        }
    ]
    assert all(session.is_closed for session in flow.sessions)


@pytest.mark.asyncio
async def test_clear_revokes_the_rotated_refresh_token_from_keyring(flow: Flow) -> None:
    assert (await flow.login()).status == "completed"
    await flow.store.load()
    rotated = OidcTokens.model_validate_json(cast(str, flow.store.raw)).model_copy(
        update={"refresh_token": SecretStr("rotated-by-other-process")}
    )
    # Another process rotated the token behind this process's cached copy.
    flow.store.raw = rotated.model_dump_json()
    await flow.service.clear()
    assert [form["token"] for form in flow.issuer.revocations] == [
        ["rotated-by-other-process"]
    ]


def _fail_requests_to(path: str) -> Callable[[Flow, pytest.MonkeyPatch], None]:
    def arrange(flow: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
        original_reply = flow.issuer.reply

        def failing_reply(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == path:
                raise httpx2.ConnectError(f"boom {REFRESH_TOKEN}", request=request)
            return original_reply(request)

        monkeypatch.setattr(flow.issuer, "reply", failing_reply)

    return arrange


def _advertise_revocation_endpoint(
    url: str | None,
) -> Callable[[Flow, pytest.MonkeyPatch], None]:
    def arrange(flow: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
        if url is None:
            monkeypatch.delitem(flow.issuer.metadata, "revocation_endpoint")
        else:
            monkeypatch.setitem(flow.issuer.metadata, "revocation_endpoint", url)

    return arrange


def _reply_with_revocation_status(
    status: int,
) -> Callable[[Flow, pytest.MonkeyPatch], None]:
    def arrange(flow: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(flow.issuer, "revocation_status", status)

    return arrange


@pytest.mark.parametrize(
    "arrange,reason",
    [
        pytest.param(
            _reply_with_revocation_status(503), "HTTPStatusError 503", id="http"
        ),
        pytest.param(_fail_requests_to("/revoke"), "ConnectError", id="network"),
        pytest.param(
            _fail_requests_to("/.well-known/openid-configuration"),
            "ConnectError",
            id="discovery",
        ),
        pytest.param(_advertise_revocation_endpoint(None), "OidcError", id="absent"),
        pytest.param(
            _advertise_revocation_endpoint("http://issuer.example/revoke"),
            "OidcError",
            id="insecure",
        ),
        pytest.param(
            _advertise_revocation_endpoint("https://other.example/revoke"),
            "OidcError",
            id="off-origin",
        ),
    ],
)
@pytest.mark.asyncio
async def test_revocation_failure_still_signs_out_and_logs_no_token(
    flow: Flow,
    monkeypatch,
    caplog,
    arrange: Callable[[Flow, pytest.MonkeyPatch], None],
    reason: str,
) -> None:
    assert (await flow.login()).status == "completed"
    arrange(flow, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="vibe"):
        await flow.service.clear()
    assert await flow.store.load() is None
    assert flow.store.clears == 1
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        f"OIDC refresh token revocation failed ({reason}); signed out locally"
    ]
    for secret in (REFRESH_TOKEN, ACCESS_TOKEN):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    "url", ["http://insecure.example/revoke", "https://other.example/revoke"]
)
@pytest.mark.asyncio
async def test_bad_revocation_endpoint_does_not_affect_sign_in_or_refresh(
    flow: Flow, url: str
) -> None:
    flow.issuer.metadata["revocation_endpoint"] = url
    assert (await flow.login()).status == "completed"
    await flow.store.expire()
    refreshed = await flow.service.access_tokens()
    assert refreshed.access_token == SecretStr("refreshed-access-secret")


@pytest.mark.asyncio
async def test_revocation_timeout_does_not_block_sign_out(
    flow: Flow, monkeypatch, caplog
) -> None:
    assert (await flow.login()).status == "completed"
    original_reply = flow.issuer.reply
    never = asyncio.Event()

    async def hanging_reply(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/revoke":
            await never.wait()
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", hanging_reply)
    monkeypatch.setattr(_oidc_service, "REVOCATION_TIMEOUT_SECONDS", 0.05)
    with caplog.at_level(logging.WARNING, logger="vibe"):
        await flow.service.clear()
    assert await flow.store.load() is None
    assert "TimeoutError" in caplog.text
    assert all(session.is_closed for session in flow.sessions)


@pytest.mark.asyncio
async def test_clear_without_oidc_session_does_not_contact_issuer(flow: Flow) -> None:
    await flow.service.clear()
    assert flow.store.clears == 1
    assert flow.issuer.requests == []
    assert flow.sessions == []


@pytest.mark.parametrize(
    "update,reason",
    [
        pytest.param({"refresh_token": None}, "no refresh token", id="no-refresh"),
        pytest.param(
            {"issuer": "https://other.example"},
            "issuer or client changed",
            id="other-issuer",
        ),
    ],
)
@pytest.mark.asyncio
async def test_clear_skips_revocation_it_cannot_send_to_this_issuer(
    flow: Flow, caplog, update: dict[str, Any], reason: str
) -> None:
    assert (await flow.login()).status == "completed"
    tokens = OidcTokens.model_validate_json(cast(str, flow.store.raw))
    flow.store.raw = tokens.model_copy(update=update).model_dump_json()
    requests = len(flow.issuer.requests)
    with caplog.at_level(logging.INFO, logger="vibe"):
        await flow.service.clear()
    assert await flow.store.load() is None
    assert len(flow.issuer.requests) == requests
    assert f"OIDC sign-out skipped revocation: {reason}" in caplog.messages


@pytest.mark.asyncio
async def test_clear_skips_revocation_when_stored_session_is_unreadable(
    flow: Flow, monkeypatch, caplog
) -> None:
    assert (await flow.login()).status == "completed"

    def unreadable() -> OidcTokens | None:
        raise OidcStorageError("Stored OIDC credentials are invalid")

    monkeypatch.setattr(flow.store, "_load", unreadable)
    requests = len(flow.issuer.requests)
    with caplog.at_level(logging.INFO, logger="vibe"):
        await flow.service.clear()
    assert flow.store.clears == 1
    assert len(flow.issuer.requests) == requests
    assert (
        "OIDC sign-out skipped revocation: no readable stored session"
        in caplog.messages
    )


@pytest.mark.parametrize("new_subject", ["other-account", SUBJECT])
@pytest.mark.asyncio
async def test_newer_signin_during_refresh_is_preserved_including_after_restart(
    flow: Flow, monkeypatch, new_subject: str
) -> None:
    """Whether the newer sign-in is a different account or the same user
    re-authenticating, an older in-flight refresh neither returns stale tokens
    nor overwrites storage, and restarting reads the newer session.
    """
    assert (await flow.login()).status == "completed"
    first_tokens = await flow.store.expire()
    assert first_tokens.session_id is not None

    refreshing = asyncio.Event()
    release = asyncio.Event()
    original_reply = flow.issuer.reply

    async def blocked_refresh_reply(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["refresh_token"]:
                refreshing.set()
                await release.wait()
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", blocked_refresh_reply)

    # Refresh runs on a second service instance sharing the same store (as in
    # runtime HTTP refresh vs. setup login).
    refresh_service = OidcService(flow.client, flow.store)
    refresh_task = asyncio.create_task(refresh_service.access_tokens())
    try:
        await asyncio.wait_for(refreshing.wait(), 2)

        # Complete a newer browser sign-in while the refresh is in flight.
        flow.issuer.initial_response = {
            "access_token": "newer-signin-access",
            "refresh_token": "newer-signin-refresh",
            "id_token": flow.issuer.sign(sub=new_subject),
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        attempt, callback = await flow.start()
        # Re-sign the ID token with the new attempt's nonce.
        flow.issuer.initial_response["id_token"] = flow.issuer.sign(sub=new_subject)
        callback.result.set_result(
            f"{callback.redirect_uri}?"
            + urlencode({"code": "authorization-code-secret", "state": callback.state})
        )
        assert attempt.task is not None
        await asyncio.wait_for(attempt.task, 2)
        assert attempt.status == "completed", attempt.detail

        newer_tokens = await flow.store.load()
        assert newer_tokens is not None
        assert newer_tokens.subject == new_subject
        assert newer_tokens.session_id != first_tokens.session_id
        assert newer_tokens.access_token == SecretStr("newer-signin-access")

        # Release the obsolete refresh: it must fail and leave storage untouched.
        release.set()
        with pytest.raises(OidcError, match="changed during refresh"):
            await asyncio.wait_for(refresh_task, 2)

        assert await flow.store.load() == newer_tokens

        # Restart: a fresh service reading from persisted storage gets the newer session.
        restart_store = FakeStore(flow.store.raw)
        restarted = OidcService(OidcClient(flow.client.config), restart_store)
        assert await restarted.access_tokens() == newer_tokens
    finally:
        release.set()
        if not refresh_task.done():
            refresh_task.cancel()
        await asyncio.gather(refresh_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_logout_during_refresh_persists_signed_out_across_restart(
    flow: Flow, monkeypatch
) -> None:
    """Logout while a refresh is in flight invalidates the refresh before it
    can save or return, and a restart afterward remains signed out.
    """
    assert (await flow.login()).status == "completed"
    await flow.store.expire()

    refreshing = asyncio.Event()
    release = asyncio.Event()
    original_reply = flow.issuer.reply

    async def blocked_refresh(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            refreshing.set()
            await release.wait()
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", blocked_refresh)

    refresh_service = OidcService(flow.client, flow.store)
    refresh_task = asyncio.create_task(refresh_service.access_tokens())
    try:
        await asyncio.wait_for(refreshing.wait(), 2)
        await flow.service.clear()
        release.set()
        with pytest.raises(OidcError, match="changed during refresh"):
            await asyncio.wait_for(refresh_task, 2)
        assert await flow.store.load() is None

        # Restart: fresh store/service sees the user stays signed out.
        restart_store = FakeStore(flow.store.raw)
        restarted = OidcService(OidcClient(flow.client.config), restart_store)
        with pytest.raises(OidcError, match="no stored credentials"):
            await restarted.access_tokens()
    finally:
        release.set()
        if not refresh_task.done():
            refresh_task.cancel()
        await asyncio.gather(refresh_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_same_session_refresh_reuses_peer_token_on_cas_mismatch(
    flow: Flow, monkeypatch
) -> None:
    """If two refresh requests of the same session race (e.g. lock unavailable
    or timed out) and the loser loses CAS on save, it reloads and reuses the
    winner's fresh token bundle instead of raising ``changed during refresh``.
    """
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    assert previous.session_id is not None

    loser_in_flight = asyncio.Event()
    release_loser = asyncio.Event()
    original_reply = flow.issuer.reply
    refresh_calls = 0

    async def racing_reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal refresh_calls
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["refresh_token"]:
                refresh_calls += 1
                call_num = refresh_calls
                if call_num == 1:
                    loser_in_flight.set()
                    await release_loser.wait()
                    return httpx2.Response(
                        200,
                        json={
                            "access_token": "loser-access",
                            "refresh_token": "loser-refresh",
                            "id_token": flow.issuer.sign(nonce=previous.nonce),
                            "token_type": "Bearer",
                            "expires_in": 3600,
                        },
                    )
                return httpx2.Response(
                    200,
                    json={
                        "access_token": "winner-access",
                        "refresh_token": "winner-refresh",
                        "id_token": flow.issuer.sign(nonce=previous.nonce),
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", racing_reply)

    loser_service = OidcService(flow.client, flow.store)
    winner_service = OidcService(flow.client, flow.store)
    loser_task = asyncio.create_task(loser_service.access_tokens())
    try:
        await asyncio.wait_for(loser_in_flight.wait(), 2)
        winner = await winner_service.access_tokens()
        assert winner.access_token == SecretStr("winner-access")

        release_loser.set()
        loser = await asyncio.wait_for(loser_task, 2)
        assert loser == winner
        assert await flow.store.load() == winner
    finally:
        release_loser.set()
        if not loser_task.done():
            loser_task.cancel()
        await asyncio.gather(loser_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_same_session_refresh_reuses_peer_token_on_invalid_grant(
    flow: Flow, monkeypatch
) -> None:
    """If a racing refresh receives ``invalid_grant`` because a peer already
    rotated the single-use refresh token for the same session, it reloads and
    reuses the peer's rotated bundle instead of falsely reporting sign-in expired.
    """
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()

    loser_in_flight = asyncio.Event()
    release_loser = asyncio.Event()
    original_reply = flow.issuer.reply
    refresh_calls = 0

    async def single_use_reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal refresh_calls
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["refresh_token"]:
                refresh_calls += 1
                if refresh_calls == 1:
                    loser_in_flight.set()
                    await release_loser.wait()
                    return httpx2.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": "refresh token already rotated",
                        },
                    )
                return httpx2.Response(
                    200,
                    json={
                        "access_token": "winner-access",
                        "refresh_token": "winner-rotated-refresh",
                        "id_token": flow.issuer.sign(nonce=previous.nonce),
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", single_use_reply)

    loser_service = OidcService(flow.client, flow.store)
    winner_service = OidcService(flow.client, flow.store)
    loser_task = asyncio.create_task(loser_service.access_tokens())
    try:
        await asyncio.wait_for(loser_in_flight.wait(), 2)
        winner = await winner_service.access_tokens()
        assert winner.refresh_token == SecretStr("winner-rotated-refresh")

        release_loser.set()
        loser = await asyncio.wait_for(loser_task, 2)
        assert loser == winner
    finally:
        release_loser.set()
        if not loser_task.done():
            loser_task.cancel()
        await asyncio.gather(loser_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intervening", ["unchanged", "logout", "relogin_same_user", "generation_bumped"]
)
async def test_invalid_grant_does_not_reuse_unrotated_or_different_session_token(
    flow: Flow, monkeypatch, intervening: str
) -> None:
    """``invalid_grant`` must still fail with ``re-login required`` unless the
    stored slot holds a fresh peer-rotated token of the exact same session
    without an intervening logout/re-login.
    """
    from vibe.setup.auth._oidc_credentials import bump_oidc_slot_generation

    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()

    original_reply = flow.issuer.reply

    async def invalid_grant_reply(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["refresh_token"]:
                if intervening == "logout":
                    flow.store.raw = None
                elif intervening == "relogin_same_user":
                    newer = previous.model_copy(
                        update={
                            "session_id": "different-session-id",
                            "access_token": SecretStr("newer-access"),
                            "refresh_token": SecretStr("newer-refresh"),
                            "expires_at": time.time() + 3600,
                        }
                    )
                    flow.store.raw = newer.model_dump_json()
                elif intervening == "generation_bumped":
                    rotated = previous.model_copy(
                        update={
                            "access_token": SecretStr("rotated-access"),
                            "refresh_token": SecretStr("rotated-refresh"),
                            "expires_at": time.time() + 3600,
                        }
                    )
                    flow.store.raw = rotated.model_dump_json()
                    bump_oidc_slot_generation()
                return httpx2.Response(
                    400, json={"error": "invalid_grant", "error_description": "revoked"}
                )
        return original_reply(request)

    monkeypatch.setattr(flow.issuer, "reply", invalid_grant_reply)
    with pytest.raises(OidcError, match="re-login required: refresh token rejected"):
        await flow.service.access_tokens()

    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
    )

    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC
    if intervening == "unchanged":
        assert await flow.store.load() is None
        assert flow.store.clears == 1
    elif intervening == "logout":
        assert await flow.store.load() is None
        assert flow.store.clears == 0
    elif intervening == "relogin_same_user":
        stored = await flow.store.load()
        assert stored is not None
        assert stored.session_id == "different-session-id"
        assert flow.store.clears == 0
    else:
        stored = await flow.store.load()
        assert stored is not None
        assert stored.refresh_token == SecretStr("rotated-refresh")
        assert flow.store.clears == 0


def _multiprocess_oidc_setup_snippet() -> str:
    return """
import asyncio, hashlib, json, os, sys, time
from pathlib import Path
from urllib.parse import parse_qs

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2
from joserfc import jwt
from joserfc.jwk import RSAKey
import keyring
from keyring.errors import PasswordDeleteError

from vibe.setup.auth import _oidc_credentials, _oidc_runtime
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils import keyring as keyring_utils
from vibe.utils.file_lock import exclusive_file_lock

slot_file = Path(sys.argv[1])
lock_base = Path(sys.argv[2])
idp_state_file = Path(sys.argv[3])
key_json = json.loads(sys.argv[4])
ready_file = Path(sys.argv[5])
release_file = Path(sys.argv[6])

_oidc_credentials._cross_process_lock_path = lambda: lock_base
keyring_utils._should_use_macos_security = lambda: False
os.environ["VIBE_TOKEN_STORE"] = "keyring"
os.environ.pop("VIBE_TEST_DISABLE_KEYRING", None)
os.environ["VIBE_CLI_OIDC_ISSUER"] = "https://issuer.example"
os.environ["VIBE_CLI_OIDC_CLIENT_ID"] = "vibe-public-cli"
os.environ["VIBE_CLI_OIDC_AUDIENCE"] = "https://api.example"

def get_pw(service, username):
    return slot_file.read_text("utf-8") if slot_file.exists() else None

def set_pw(service, username, value):
    tmp = slot_file.with_name(f"{slot_file.name}.{os.getpid()}.tmp")
    tmp.write_text(value, "utf-8")
    os.replace(tmp, slot_file)

def del_pw(service, username):
    if not slot_file.exists():
        raise PasswordDeleteError()
    slot_file.unlink()

keyring.get_password = get_pw
keyring.set_password = set_pw
keyring.delete_password = del_pw

rsa_key = RSAKey.import_key(key_json)

def sign_id_token(nonce: str, jti: str) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://issuer.example",
        "aud": "vibe-public-cli",
        "sub": "subject-123",
        "iat": now,
        "exp": now + 3600,
        "nonce": nonce,
        "jti": jti,
    }
    return jwt.encode({"alg": "RS256", "kid": "issuer-key"}, claims, rsa_key)

async def idp_reply(request: httpx2.Request) -> httpx2.Response:
    if request.url.path == "/.well-known/openid-configuration":
        return httpx2.Response(
            200,
            json={
                "issuer": "https://issuer.example",
                "authorization_endpoint": "https://issuer.example/authorize",
                "token_endpoint": "https://issuer.example/token",
                "jwks_uri": "https://issuer.example/jwks",
                "id_token_signing_alg_values_supported": ["RS256"],
            },
        )
    if request.url.path == "/jwks":
        return httpx2.Response(200, json={"keys": [rsa_key.as_dict(private=False)]})
    if request.url.path == "/token":
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["refresh_token"]
        sent_rt = form["refresh_token"][0]
        if not ready_file.exists():
            ready_file.write_text("ready", "utf-8")
        while not release_file.exists():
            await asyncio.sleep(0.01)
        with exclusive_file_lock(idp_state_file):
            state = json.loads(idp_state_file.read_text("utf-8"))
            state["refresh_calls"] += 1
            if sent_rt != state["valid_refresh_token"]:
                idp_state_file.write_text(json.dumps(state), "utf-8")
                return httpx2.Response(
                    400,
                    json={"error": "invalid_grant", "error_description": "reused"},
                )
            n = state["refresh_calls"]
            new_rt = f"rotated-refresh-{n}"
            new_id = sign_id_token(state["nonce"], f"jti-{n}")
            state["valid_refresh_token"] = new_rt
            idp_state_file.write_text(json.dumps(state), "utf-8")
            return httpx2.Response(
                200,
                json={
                    "access_token": f"rotated-access-{n}",
                    "refresh_token": new_rt,
                    "id_token": new_id,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
    raise AssertionError(f"Unexpected path: {request.url.path}")

def build_service() -> OidcService:
    client = OidcClient(OidcConfig.from_env())
    client.session = lambda: AsyncOAuth2Client(
        client_id="vibe-public-cli",
        token_endpoint_auth_method="none",
        transport=httpx2.MockTransport(idp_reply),
        follow_redirects=False,
    )
    return OidcService(client, OidcCredentialStore())

OidcService.from_env = classmethod(lambda cls: build_service())
"""


@pytest.mark.parametrize("trigger", ["expired", "rejected_id_token"])
def test_concurrent_processes_serialize_oidc_refresh_and_reuse_rotated_token(
    tmp_path: Path, trigger: str
) -> None:
    """Two real OS processes share one backing credential store and a strict
    single-use refresh-token IdP. Both trigger refresh concurrently (either due
    to expiry or a 401 on the same ID token). The cross-process refresh lock
    serializes them so only one refresh hits the IdP and both processes obtain
    the rotated ID token without false ``sign-in has expired`` errors.
    """
    slot_file = tmp_path / "shared-keyring.json"
    lock_base = tmp_path / "slot-lock"
    idp_state_file = tmp_path / "idp-state.json"
    ready_file = tmp_path / "proc-a-in-refresh"
    release_file = tmp_path / "release-idp"

    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    now = int(time.time())
    nonce = "session-nonce"
    initial_id_token = jwt.encode(
        {"alg": "RS256", "kid": "issuer-key"},
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": SUBJECT,
            "iat": now - 100,
            "exp": now - 10 if trigger == "expired" else now + 3600,
            "nonce": nonce,
            "jti": "jti-0",
        },
        key,
    )
    initial_tokens = OidcTokens(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        audience=AUDIENCE,
        subject=SUBJECT,
        access_token=SecretStr("initial-access"),
        refresh_token=SecretStr("initial-refresh"),
        id_token=SecretStr(initial_id_token),
        expires_at=float(now - 10 if trigger == "expired" else now + 3600),
        nonce=nonce,
        id_token_expires_at=float(now - 10 if trigger == "expired" else now + 3600),
        session_id="shared-session-1",
    )
    slot_file.write_text(initial_tokens.model_dump_json(), encoding="utf-8")
    idp_state_file.write_text(
        json.dumps({
            "refresh_calls": 0,
            "valid_refresh_token": "initial-refresh",
            "nonce": nonce,
        }),
        encoding="utf-8",
    )

    rejected_rev = hashlib.sha256(initial_id_token.encode()).hexdigest()
    proc_b_waiting_file = tmp_path / "proc-b-waiting-for-lock"
    worker_script = (
        _multiprocess_oidc_setup_snippet()
        + """
from contextlib import asynccontextmanager

trigger = sys.argv[7]
rejected_rev = sys.argv[8]
waiting_file = Path(sys.argv[9]) if sys.argv[9] else None

if waiting_file is not None:
    orig_refresh_lock = OidcCredentialStore.refresh_lock

    @asynccontextmanager
    async def signaling_refresh_lock(self):
        waiting_file.write_text("waiting", "utf-8")
        async with orig_refresh_lock(self):
            yield

    OidcCredentialStore.refresh_lock = signaling_refresh_lock

if trigger == "expired":
    token = _oidc_runtime._resolve_id_token()
else:
    token = _oidc_runtime._refresh_id_token(rejected_rev)
print(token)
"""
    )

    base_args = [
        sys.executable,
        "-c",
        worker_script,
        str(slot_file),
        str(lock_base),
        str(idp_state_file),
        json.dumps(key.as_dict(private=True)),
        str(ready_file),
        str(release_file),
        trigger,
        rejected_rev,
    ]
    child_env = {**os.environ, "VIBE_HOME": str(tmp_path / "vibe-home")}
    proc_a = subprocess.Popen(
        [*base_args, ""],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_env,
    )
    proc_b: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists():
            assert proc_a.poll() is None, (
                proc_a.stderr.read() if proc_a.stderr else "proc_a exited early"
            )
            assert time.monotonic() < deadline, "Timed out waiting for proc_a refresh"
            time.sleep(0.01)

        # Start Process B while Process A holds the cross-process refresh lock.
        proc_b = subprocess.Popen(
            [*base_args, str(proc_b_waiting_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
        )
        wait_deadline = time.monotonic() + 10.0
        while not proc_b_waiting_file.exists():
            assert proc_b.poll() is None, (
                proc_b.stderr.read() if proc_b.stderr else "proc_b exited early"
            )
            assert time.monotonic() < wait_deadline, (
                "Timed out waiting for proc_b to contend on refresh_lock"
            )
            time.sleep(0.01)
        # Process B must wait on the refresh lock rather than failing or racing.
        assert proc_b.poll() is None

        release_file.write_text("go", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=15)
        out_b, err_b = proc_b.communicate(timeout=15)
        assert proc_a.returncode == 0, f"proc_a failed: {out_a} {err_a}"
        assert proc_b.returncode == 0, f"proc_b failed: {out_b} {err_b}"

        token_a = out_a.strip()
        token_b = out_b.strip()
        assert token_a
        assert token_a != initial_id_token
        assert token_b == token_a

        idp_state = json.loads(idp_state_file.read_text("utf-8"))
        assert idp_state["refresh_calls"] == 1
        assert lock_base.with_name(f".{lock_base.name}.refresh.lock").exists()
    finally:
        release_file.write_text("go", encoding="utf-8")
        for proc in (proc_a, proc_b):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_cross_process_logout_completes_immediately_during_in_flight_refresh(
    tmp_path: Path,
) -> None:
    """While Process A holds the cross-process refresh lock across an in-flight
    HTTP refresh, Process B calling ``OidcService.clear()`` must complete
    immediately (never blocked by the refresh lock) and Process A must fail
    without undoing the logout.
    """
    slot_file = tmp_path / "shared-keyring.json"
    lock_base = tmp_path / "slot-lock"
    idp_state_file = tmp_path / "idp-state.json"
    ready_file = tmp_path / "proc-a-in-refresh"
    release_file = tmp_path / "release-idp"

    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    now = int(time.time())
    nonce = "session-nonce"
    initial_id_token = jwt.encode(
        {"alg": "RS256", "kid": "issuer-key"},
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": SUBJECT,
            "iat": now - 100,
            "exp": now - 10,
            "nonce": nonce,
            "jti": "jti-0",
        },
        key,
    )
    initial_tokens = OidcTokens(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        audience=AUDIENCE,
        subject=SUBJECT,
        access_token=SecretStr("initial-access"),
        refresh_token=SecretStr("initial-refresh"),
        id_token=SecretStr(initial_id_token),
        expires_at=float(now - 10),
        nonce=nonce,
        id_token_expires_at=float(now - 10),
        session_id="shared-session-logout",
    )
    slot_file.write_text(initial_tokens.model_dump_json(), encoding="utf-8")
    idp_state_file.write_text(
        json.dumps({
            "refresh_calls": 0,
            "valid_refresh_token": "initial-refresh",
            "nonce": nonce,
        }),
        encoding="utf-8",
    )

    refresh_script = (
        _multiprocess_oidc_setup_snippet()
        + """
from vibe.setup.auth._oidc_config import OidcError
try:
    _oidc_runtime._resolve_id_token()
    print("UNEXPECTED_SUCCESS")
except OidcError as exc:
    print(f"OIDC_ERROR:{exc}")
"""
    )
    logout_script = (
        _multiprocess_oidc_setup_snippet()
        + """
asyncio.run(OidcService.from_env().clear())
print("CLEARED")
"""
    )

    child_env = {**os.environ, "VIBE_HOME": str(tmp_path / "vibe-home")}
    base_args = [
        str(slot_file),
        str(lock_base),
        str(idp_state_file),
        json.dumps(key.as_dict(private=True)),
        str(ready_file),
        str(release_file),
    ]
    proc_a = subprocess.Popen(
        [sys.executable, "-c", refresh_script, *base_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_env,
    )
    proc_b: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists():
            assert proc_a.poll() is None, (
                proc_a.stderr.read() if proc_a.stderr else "proc_a exited early"
            )
            assert time.monotonic() < deadline, "Timed out waiting for proc_a refresh"
            time.sleep(0.01)

        # Logout in Process B must succeed while Process A is still blocked on
        # HTTP inside the refresh lock.
        proc_b = subprocess.Popen(
            [sys.executable, "-c", logout_script, *base_args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
        )
        out_b, err_b = proc_b.communicate(timeout=10)
        assert proc_b.returncode == 0, f"proc_b failed: {out_b} {err_b}"
        assert out_b.strip() == "CLEARED"
        assert not slot_file.exists()
        assert proc_a.poll() is None

        # Release Process A: it must fail and must NOT restore the deleted slot.
        release_file.write_text("go", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=15)
        assert proc_a.returncode == 0, f"proc_a failed: {out_a} {err_a}"
        assert "changed during refresh" in out_a
        assert not slot_file.exists()
    finally:
        release_file.write_text("go", encoding="utf-8")
        for proc in (proc_a, proc_b):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_rotated", [False, True])
async def test_logout_while_waiting_on_refresh_lock_fences_refresh_and_does_not_return_tokens(
    flow: Flow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, peer_rotated: bool
) -> None:
    """If ``OidcService.clear()`` runs on the same service while ``access_tokens()``
    is waiting to acquire ``refresh_lock()``, ``clear()`` bumps the session
    generation before waiting on ``self._lock`` (so the keyring slot is not yet
    deleted). Once ``refresh_lock()`` is acquired, ``access_tokens()`` must
    detect the pre-wait generation mismatch and fail immediately without
    returning peer-rotated tokens or sending a refresh request.
    """
    from contextlib import asynccontextmanager

    from vibe.setup.auth import _oidc_credentials

    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()
    stored: dict[tuple[str, str], str] = {
        ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens"): previous.model_dump_json()
    }
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr(
        _oidc_credentials, "_cross_process_lock_path", lambda: tmp_path / "slot-lock"
    )
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda service, username: stored.get((service, username)),
    )
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, raw: stored.__setitem__((service, username), raw),
    )
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: stored.pop((service, username), None),
    )
    _oidc_credentials.clear_oidc_token_cache()

    store = OidcCredentialStore()
    flow.service.store = store
    waiting_on_lock = asyncio.Event()
    orig_refresh_lock = store.refresh_lock

    @asynccontextmanager
    async def signaling_refresh_lock():
        waiting_on_lock.set()
        async with orig_refresh_lock():
            yield

    monkeypatch.setattr(store, "refresh_lock", signaling_refresh_lock)

    refresh_task: asyncio.Task[OidcTokens] | None = None
    clear_task: asyncio.Task[None] | None = None
    try:
        # Hold the cross-process refresh lock from a separate handle to simulate
        # a peer process mid-refresh.
        async with OidcCredentialStore().refresh_lock():
            refresh_task = asyncio.create_task(flow.service.access_tokens())
            await asyncio.wait_for(waiting_on_lock.wait(), 2)
            # Yield so refresh_task enters async_file_lock and blocks on contention.
            await asyncio.sleep(0.02)
            assert not refresh_task.done()

            # Invoke clear() on the same service: it bumps session generation
            # immediately, then blocks on flow.service._lock (slot still intact).
            clear_task = asyncio.create_task(flow.service.clear())
            await asyncio.sleep(0)
            assert not clear_task.done()
            assert ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens") in stored

            if peer_rotated:
                rotated = previous.model_copy(
                    update={
                        "access_token": SecretStr("peer-rotated-access"),
                        "refresh_token": SecretStr("peer-rotated-refresh"),
                        "expires_at": time.time() + 3600,
                    }
                )
                stored["ai.mistral.vibe.oidc", "cli-oidc:v1:tokens"] = (
                    rotated.model_dump_json()
                )

        # Peer released the refresh lock: refresh_task must be fenced, send no
        # refresh request, and let clear_task delete the slot cleanly.
        assert refresh_task is not None
        assert clear_task is not None
        with pytest.raises(OidcError, match="changed during refresh"):
            await asyncio.wait_for(refresh_task, 2)
        await asyncio.wait_for(clear_task, 2)
        assert flow.issuer.count("/token") == 1
        assert await store.load() is None
    finally:
        pending: list[asyncio.Task[Any]] = [
            t for t in (refresh_task, clear_task) if t is not None
        ]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_rotated", [False, True])
async def test_logout_during_load_with_generations_fences_refresh_and_does_not_return_tokens(
    flow: Flow, monkeypatch: pytest.MonkeyPatch, peer_rotated: bool
) -> None:
    """If ``OidcService.clear()`` runs on the same service while
    ``access_tokens()`` is awaiting ``load_with_generations()``, ``clear()``
    bumps the session generation before blocking on ``self._lock`` (so the
    slot is still intact). Once ``load_with_generations()`` returns unusable
    tokens, ``_access_tokens_with_generation()`` must preserve the initial
    generation and fail instead of adopting the post-logout generation on
    ``reload_with_generations()``.
    """
    assert (await flow.login()).status == "completed"
    previous = await flow.store.expire()

    load_started = asyncio.Event()
    release_load = asyncio.Event()
    orig_load = flow.store.load_with_generations

    async def paused_load_with_generations() -> tuple[OidcTokens | None, int, int]:
        result = await orig_load()
        load_started.set()
        await release_load.wait()
        return result

    monkeypatch.setattr(
        flow.store, "load_with_generations", paused_load_with_generations
    )

    refresh_task: asyncio.Task[OidcTokens] | None = None
    clear_task: asyncio.Task[None] | None = None
    try:
        refresh_task = asyncio.create_task(flow.service.access_tokens())
        await asyncio.wait_for(load_started.wait(), 2)
        assert not refresh_task.done()

        # Invoke clear() on the same service: it bumps session generation
        # immediately, then blocks on flow.service._lock (slot still intact).
        clear_task = asyncio.create_task(flow.service.clear())
        await asyncio.sleep(0)
        assert not clear_task.done()
        assert flow.store.raw is not None

        if peer_rotated:
            rotated = previous.model_copy(
                update={
                    "access_token": SecretStr("peer-rotated-access"),
                    "refresh_token": SecretStr("peer-rotated-refresh"),
                    "expires_at": time.time() + 3600,
                }
            )
            flow.store.raw = rotated.model_dump_json()

        release_load.set()
        with pytest.raises(OidcError, match="changed during refresh"):
            await asyncio.wait_for(refresh_task, 2)
        await asyncio.wait_for(clear_task, 2)
        assert flow.issuer.count("/token") == 1
        assert await flow.store.load() is None
    finally:
        release_load.set()
        pending: list[asyncio.Task[Any]] = [
            t for t in (refresh_task, clear_task) if t is not None
        ]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def _use_auto_browser_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")


@pytest.mark.asyncio
async def test_callback_port_in_use_surfaces_actionable_error_and_bind_reason(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_auto_browser_flow(monkeypatch)

    async def fail_busy(self: FakeCallback) -> FakeCallback:
        raise OSError(errno.EADDRINUSE, "secret-os-bind-detail")

    monkeypatch.setattr(FakeCallback, "__aenter__", fail_busy)
    attempt = await flow.service.start()
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "failed"
    assert attempt.error_type == "unexpected_error"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail == (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert "VIBE_CLI_OIDC_FLOW=device" not in attempt.detail
    assert "secret-os-bind-detail" not in attempt.detail
    assert all(session.is_closed for session in flow.sessions)
    assert all(callback.closed for callback in flow.callbacks)


@pytest.mark.asyncio
async def test_callback_port_in_use_omits_device_hint_when_browser_flow_is_explicit(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_busy(self: FakeCallback) -> FakeCallback:
        raise OSError(errno.EADDRINUSE, "secret-os-bind-detail")

    monkeypatch.setattr(FakeCallback, "__aenter__", fail_busy)

    # Explicit flow="browser" overrides VIBE_CLI_OIDC_FLOW=device (ACP browser-auth).
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    attempt = await flow.service.start(flow="browser")
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "failed"
    assert attempt.error_type == "unexpected_error"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail == (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert "VIBE_CLI_OIDC_FLOW=device" not in attempt.detail
    assert "secret-os-bind-detail" not in attempt.detail

    # Explicit VIBE_CLI_OIDC_FLOW=browser also omits the device-code suggestion.
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")
    attempt_env = await flow.service.start()
    assert attempt_env.task is not None
    await asyncio.wait_for(attempt_env.task, 2)
    assert attempt_env.error_reason == "callback_bind_error"
    assert attempt_env.detail == (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert all(session.is_closed for session in flow.sessions)
    assert all(callback.closed for callback in flow.callbacks)


@pytest.mark.asyncio
async def test_callback_real_port_collision_surfaces_actionable_error(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_auto_browser_flow(monkeypatch)
    blocker = await asyncio.start_server(lambda _r, _w: None, "127.0.0.1", 0)
    try:
        sockets = blocker.sockets
        assert sockets
        busy_port = sockets[0].getsockname()[1]
        config = OidcConfig(
            issuer=flow.client.config.issuer,
            client_id=flow.client.config.client_id,
            audience=flow.client.config.audience,
            redirect_uri=f"http://127.0.0.1:{busy_port}/callback",
            scope=flow.client.config.scope,
        )
        flow.client = OidcClient(config)
        flow.service = OidcService(flow.client, flow.store)
        monkeypatch.setattr(_oidc_service, "OidcCallback", OidcCallback)

        attempt = await flow.service.start()
        assert attempt.task is not None
        await asyncio.wait_for(attempt.task, 2)
        assert attempt.status == "failed"
        assert attempt.error_type == "unexpected_error"
        assert attempt.error_reason == "callback_bind_error"
        assert attempt.detail is not None
        assert f"Port {busy_port}" in attempt.detail
        assert "already in use" in attempt.detail
        assert all(session.is_closed for session in flow.sessions)
    finally:
        blocker.close()
        await blocker.wait_closed()


@pytest.mark.asyncio
async def test_callback_non_busy_os_error_surfaces_bind_detail_and_reason(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_auto_browser_flow(monkeypatch)

    class _WinExcludedPortError(OSError):
        winerror = 10013

    async def fail_permission(self: FakeCallback) -> FakeCallback:
        raise _WinExcludedPortError(errno.EACCES, "secret-os-permission-detail")

    monkeypatch.setattr(FakeCallback, "__aenter__", fail_permission)
    attempt = await flow.service.start()
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "failed"
    assert attempt.error_type == "unexpected_error"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail == "Could not open the local sign-in callback on port 8766"
    assert "VIBE_CLI_OIDC_FLOW=device" not in attempt.detail
    assert "secret-os-permission-detail" not in attempt.detail
    assert all(session.is_closed for session in flow.sessions)
    assert all(callback.closed for callback in flow.callbacks)

    attempt_explicit = await flow.service.start(flow="browser")
    assert attempt_explicit.task is not None
    await asyncio.wait_for(attempt_explicit.task, 2)
    assert attempt_explicit.status == "failed"
    assert attempt_explicit.error_reason == "callback_bind_error"
    assert (
        attempt_explicit.detail
        == "Could not open the local sign-in callback on port 8766"
    )
    assert "VIBE_CLI_OIDC_FLOW=device" not in attempt_explicit.detail
    assert "secret-os-permission-detail" not in attempt_explicit.detail


@pytest.mark.asyncio
async def test_callback_windows_busy_port_and_unparseable_redirect_uri_fallback(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_auto_browser_flow(monkeypatch)

    class _WinBusyError(OSError):
        winerror = 10048

    async def fail_win_busy(self: FakeCallback) -> FakeCallback:
        raise _WinBusyError(errno.EACCES, "secret-win-bind-detail")

    monkeypatch.setattr(FakeCallback, "__aenter__", fail_win_busy)
    attempt = await flow.service.start()
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "failed"
    assert attempt.error_type == "unexpected_error"
    assert attempt.error_reason == "callback_bind_error"
    assert attempt.detail == (
        "Port 8766 for the local sign-in callback is already in use; "
        "close the program using it and try again"
    )
    assert "secret-win-bind-detail" not in attempt.detail

    bad_config = OidcConfig(
        issuer=flow.client.config.issuer,
        client_id=flow.client.config.client_id,
        audience=flow.client.config.audience,
        redirect_uri="http://127.0.0.1:invalid/callback",
        scope=flow.client.config.scope,
    )
    flow.client = OidcClient(bad_config)
    flow.service = OidcService(flow.client, flow.store)
    attempt_bad_port = await flow.service.start()
    assert attempt_bad_port.task is not None
    await asyncio.wait_for(attempt_bad_port.task, 2)
    assert attempt_bad_port.status == "failed"
    assert attempt_bad_port.error_type == "unexpected_error"
    assert attempt_bad_port.error_reason == "callback_bind_error"
    assert attempt_bad_port.detail == (
        "The local sign-in callback port is already in use; "
        "close the program using it and try again"
    )
    assert "secret-win-bind-detail" not in attempt_bad_port.detail

    async def fail_eacces(self: FakeCallback) -> FakeCallback:
        raise OSError(errno.EACCES, "secret-eacces-detail")

    monkeypatch.setattr(FakeCallback, "__aenter__", fail_eacces)
    attempt_bad_port_eacces = await flow.service.start(flow="browser")
    assert attempt_bad_port_eacces.task is not None
    await asyncio.wait_for(attempt_bad_port_eacces.task, 2)
    assert attempt_bad_port_eacces.error_reason == "callback_bind_error"
    assert (
        attempt_bad_port_eacces.detail
        == "Could not open the local sign-in callback port"
    )
    assert "secret-eacces-detail" not in attempt_bad_port_eacces.detail


@pytest.mark.asyncio
async def test_oidc_login_always_persists_ignore_shell_api_key(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        AuthMechanismSource,
        ResolvedAuthMechanism,
        read_persisted_auth_mechanism_with_source,
        resolve_cli_auth_mechanism,
    )

    # Without shell MISTRAL_API_KEY: explicit OIDC still persists ignore_shell_api_key=True
    # so adding MISTRAL_API_KEY to the shell later (e.g. for lgtm/SDK) never silently flips
    # interactive Vibe back to API-key auth.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    attempt = await flow.login()
    assert attempt.status == "completed"
    assert read_persisted_auth_mechanism_with_source() == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=True,
    )
    shell_env = {"MISTRAL_API_KEY": "added-later-shell-key"}
    assert (
        resolve_cli_auth_mechanism(entrypoint="cli", environ=shell_env).mechanism
        is AuthMechanism.OIDC
    )
    assert (
        resolve_cli_auth_mechanism(
            entrypoint="programmatic", environ=shell_env
        ).mechanism
        is AuthMechanism.API_KEY
    )
    assert (
        resolve_cli_auth_mechanism(
            entrypoint="cli", environ={**shell_env, "CI": "1"}
        ).mechanism
        is AuthMechanism.API_KEY
    )

    # With explicit shell MISTRAL_API_KEY already set: ignore_shell_api_key is True.
    monkeypatch.setenv("MISTRAL_API_KEY", "added-later-shell-key")
    attempt_with_shell = await flow.login()
    assert attempt_with_shell.status == "completed"
    assert read_persisted_auth_mechanism_with_source() == ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC,
        source=AuthMechanismSource.EXPLICIT,
        ignore_shell_api_key=True,
    )


def test_record_attempt_failure_surfaces_storage_error_message_or_fallback() -> None:
    attempt = OidcAttempt(attempt_id="attempt-1", flow="browser")
    _oidc_service._record_attempt_failure(
        attempt,
        OidcStorageError(
            "Could not save OIDC credentials to keyring: "
            "macOS Keychain is locked or unavailable (common over SSH); "
            "unlock it in Keychain Access or run 'security unlock-keychain' "
            "and retry"
        ),
    )
    assert attempt.status == "failed"
    assert attempt.error_type == "storage_error"
    assert attempt.error_reason == "storage_error"
    assert attempt.detail == (
        "Could not save OIDC credentials to keyring: "
        "macOS Keychain is locked or unavailable (common over SSH); "
        "unlock it in Keychain Access or run 'security unlock-keychain' and retry"
    )

    empty_attempt = OidcAttempt(attempt_id="attempt-2", flow="browser")
    _oidc_service._record_attempt_failure(empty_attempt, OidcStorageError(""))
    assert empty_attempt.status == "failed"
    assert empty_attempt.error_type == "storage_error"
    assert empty_attempt.error_reason == "storage_error"
    assert (
        empty_attempt.detail
        == "OIDC sign-in failed; check issuer, client registration, and token storage availability"
    )


@pytest.mark.asyncio
async def test_browser_flow_surfaces_macos_keychain_guidance_in_attempt_detail(
    flow: Flow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vibe.setup.auth import _oidc_credentials
    from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    for var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    reset_token_store_state()
    _oidc_credentials.clear_oidc_token_cache()
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    def _fail_set(service: str, username: str, password: str) -> None:
        raise KeyringError(
            "raw-os-detail /Users/alice/Library/Keychains " + ACCESS_TOKEN
        )

    monkeypatch.setattr(keyring, "set_password", _fail_set)
    flow.service = OidcService(flow.client, OidcCredentialStore())

    attempt = await flow.login()

    assert attempt.flow == "browser"
    assert attempt.status == "failed"
    assert attempt.error_type == "storage_error"
    assert attempt.error_reason == "storage_error"
    assert attempt.detail == (
        "Could not save OIDC credentials to keyring: "
        "macOS Keychain is locked or unavailable (common over SSH); "
        "unlock it in Keychain Access or run 'security unlock-keychain' "
        "and retry (in the CLI, you can also set VIBE_TOKEN_STORE=file to "
        "store tokens in a 0600 file under $VIBE_HOME instead, or "
        "VIBE_TOKEN_STORE=memory for the current process)"
    )
    assert "raw-os-detail" not in attempt.detail
    assert "/Users/alice" not in attempt.detail
    assert ACCESS_TOKEN not in attempt.detail
    assert REFRESH_TOKEN not in attempt.detail


@pytest.mark.asyncio
async def test_validated_tokens_preserves_v1_wire_schema(flow: Flow) -> None:
    """Serialized ``OidcTokens`` keeps the exact v1 field set so older Vibe
    processes enforcing ``extra='forbid'`` can still read updated bundles.
    """
    expected_v1_fields = {
        "version",
        "issuer",
        "client_id",
        "audience",
        "subject",
        "access_token",
        "refresh_token",
        "id_token",
        "expires_at",
        "nonce",
        "id_token_expires_at",
        "tenant",
        "session_id",
    }
    session = flow.client.session()
    async with cast(httpx2.AsyncClient, session):
        metadata = await flow.client.discover(session)
        initial = await flow.client.validated_tokens(
            session, metadata, flow.issuer.token_response(), nonce="expected-nonce"
        )
        assert set(json.loads(initial.model_dump_json())) == expected_v1_fields

        refreshed = await flow.client.validated_tokens(
            session,
            metadata,
            {
                **flow.issuer.token_response(),
                "access_token": "access-2",
                "refresh_token": "ref-2",
            },
            previous=initial,
        )
        assert set(json.loads(refreshed.model_dump_json())) == expected_v1_fields
        assert refreshed.session_id == initial.session_id
