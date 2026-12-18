from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import inspect
import json
import os
from pathlib import Path
import socket
import ssl
import time
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpcore2
import httpx
import httpx2
from joserfc import jwt
from joserfc.jwk import RSAKey
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.mtls import write_mtls_files
from vibe.core.telemetry.send import TelemetryClient
from vibe.setup.auth._oidc_callback import OidcCallback
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils import http as http_module
from vibe.utils.http import _EnvProxyTransport, build_ssl_context, configure_ssl_context

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

_ORIGINAL_SEND_TELEMETRY_EVENT = TelemetryClient.send_telemetry_event


class _MemoryStore(OidcCredentialStore):
    def __init__(self) -> None:
        self.raw: str | None = None

    def _load(self) -> OidcTokens | None:
        return (
            OidcTokens.model_validate_json(self.raw) if self.raw is not None else None
        )

    def _save(self, tokens: OidcTokens) -> None:
        self.raw = tokens.model_dump_json()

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


@dataclass
class _RecordedProxy:
    url: str
    port: int
    connect_targets: list[str] = field(default_factory=list)
    http_requests: list[str] = field(default_factory=list)


@asynccontextmanager
async def _local_http_proxy(
    *,
    forward_connect_to: tuple[str, int] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> AsyncIterator[_RecordedProxy]:
    """Minimal asyncio HTTP(S) proxy supporting CONNECT tunnels and plain forwarding."""
    recorded = _RecordedProxy(url="", port=0)

    async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.write_eof()
            except (OSError, AttributeError):
                pass

    async def handle(
        client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            raw_head = await asyncio.wait_for(
                client_reader.readuntil(b"\r\n\r\n"), timeout=5
            )
            request_line = raw_head.split(b"\r\n", 1)[0].decode("ascii")
            method, target, _ = request_line.split(" ", 2)
            if method == "CONNECT":
                recorded.connect_targets.append(target)
                host, raw_port = target.rsplit(":", 1)
                dest_host, dest_port = (
                    forward_connect_to
                    if forward_connect_to is not None
                    else (host, int(raw_port))
                )
                upstream_reader, upstream_writer = await asyncio.open_connection(
                    dest_host, dest_port
                )
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                await asyncio.gather(
                    pipe(client_reader, upstream_writer),
                    pipe(upstream_reader, client_writer),
                    return_exceptions=True,
                )
            else:
                recorded.http_requests.append(f"{method} {target}")
                client_writer.write(
                    b"HTTP/1.1 501 Not Implemented\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
                await client_writer.drain()
        except (
            OSError,
            ssl.SSLError,
            TimeoutError,
            ValueError,
            asyncio.IncompleteReadError,
        ):
            pass
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            client_writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ssl_context)
    port = server.sockets[0].getsockname()[1]
    scheme = "https" if ssl_context is not None else "http"
    host = "localhost" if ssl_context is not None else "127.0.0.1"
    recorded.port = port
    recorded.url = f"{scheme}://{host}:{port}"
    try:
        yield recorded
    finally:
        server.close()
        await server.wait_closed()


type _RouteHandler = Callable[
    [str, str, dict[str, str], bytes], tuple[int, dict[str, Any]]
]


@asynccontextmanager
async def _local_https_server(
    cert_file: Path, key_file: Path, handler: _RouteHandler
) -> AsyncIterator[int]:
    """Minimal asyncio HTTPS/1.1 JSON server bound to 127.0.0.1 with a private CA cert."""
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            head_lines = raw_head.decode("iso-8859-1").split("\r\n")
            method, target, _ = head_lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in head_lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            content_length = int(headers.get("content-length", "0"))
            body = (
                await asyncio.wait_for(reader.readexactly(content_length), timeout=5)
                if content_length > 0
                else b""
            )
            status, payload = handler(method, target, headers, body)
            encoded = json.dumps(payload).encode("utf-8")
            reason = "OK" if status == 200 else "Created" if status == 201 else "Error"
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\n"
                "Connection: close\r\n\r\n".encode("ascii")
                + encoded
            )
            await writer.drain()
        except (
            OSError,
            ssl.SSLError,
            TimeoutError,
            ValueError,
            asyncio.IncompleteReadError,
        ):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ssl_ctx)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        await server.wait_closed()


@pytest.fixture(autouse=True)
def _clean_proxy_and_oidc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)


def _make_oidc_server_handler(
    *, issuer: str, client_id: str, subject: str, key: RSAKey
) -> tuple[_RouteHandler, list[str], dict[str, str]]:
    seen_paths: list[str] = []
    state: dict[str, str] = {"nonce": ""}

    def sign_id_token(nonce: str) -> str:
        now = int(time.time())
        return jwt.encode(
            {"alg": "RS256", "kid": "proxy-key"},
            {
                "iss": issuer,
                "aud": client_id,
                "sub": subject,
                "iat": now,
                "exp": now + 3600,
                "nonce": nonce,
                "sid": "proxy-sid",
                "email": "proxy@example.invalid",
            },
            key,
        )

    def handle(
        method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        path = urlsplit(target).path
        seen_paths.append(path)
        if path == "/.well-known/openid-configuration":
            return (
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/authorize",
                    "token_endpoint": f"{issuer}/token",
                    "jwks_uri": f"{issuer}/jwks",
                    "userinfo_endpoint": f"{issuer}/userinfo",
                    "revocation_endpoint": f"{issuer}/revoke",
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if path == "/jwks":
            return 200, {"keys": [key.as_dict(private=False)]}
        if path == "/token":
            form = parse_qs(body.decode("utf-8"))
            grant_type = form["grant_type"][0]
            if grant_type == "authorization_code":
                return (
                    200,
                    {
                        "access_token": "proxy-access-1",
                        "refresh_token": "proxy-refresh-1",
                        "id_token": sign_id_token(state["nonce"]),
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
            if grant_type == "refresh_token":
                return (
                    200,
                    {
                        "access_token": "proxy-access-2",
                        "refresh_token": "proxy-refresh-2",
                        "id_token": sign_id_token(state["nonce"]),
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        if path == "/userinfo":
            assert headers.get("authorization") in {
                "Bearer proxy-access-1",
                "Bearer proxy-access-2",
            }
            return 200, {"sub": subject}
        if path == "/revoke":
            return 200, {}
        if path == "/v1/datalake/events":
            assert headers.get("authorization", "").startswith("Bearer ")
            assert headers.get("x-external-organization-id") == "proxy-org"
            return 201, {"status": "ok"}
        raise AssertionError(f"Unexpected path {method} {target}")

    return handle, seen_paths, state


async def _drive_real_loopback_login(
    service: OidcService,
    state_box: dict[str, str],
    *,
    send_callback: Callable[[str, int, str], Awaitable[bytes]] | None = None,
) -> None:
    attempt = await service.start()
    async with asyncio.timeout(5):
        while attempt.authorization_url is None:
            assert attempt.status == "waiting", attempt.detail
            await asyncio.sleep(0.01)
    query = parse_qs(urlsplit(attempt.authorization_url).query)
    state_box["nonce"] = query["nonce"][0]
    redirect_uri = query["redirect_uri"][0]
    parsed_redirect = urlsplit(redirect_uri)
    assert parsed_redirect.hostname == "127.0.0.1"
    assert parsed_redirect.port is not None
    callback_target = f"{parsed_redirect.path}?" + urlencode({
        "code": "proxy-auth-code",
        "state": query["state"][0],
    })
    if send_callback is not None:
        response = await send_callback(
            parsed_redirect.hostname, parsed_redirect.port, callback_target
        )
    else:
        reader, writer = await asyncio.open_connection(
            parsed_redirect.hostname, parsed_redirect.port
        )
        try:
            writer.write(
                f"GET {callback_target} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed_redirect.port}\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=5)
        finally:
            writer.close()
            await writer.wait_closed()
    assert response.startswith(b"HTTP/1.1 200 OK")
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, timeout=5)
    assert attempt.status == "completed", attempt.detail


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("enable_system_trust_store", [False, True])
@pytest.mark.asyncio
async def test_oidc_full_flow_routes_through_https_proxy_with_custom_ca(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enable_system_trust_store: bool
) -> None:
    """Discovery, JWKS, token exchange, refresh, UserInfo, revocation, and OIDC
    telemetry all tunnel through HTTPS_PROXY and trust SSL_CERT_FILE (with
    enable_system_trust_store both False and True), while the loopback callback
    keeps working directly.
    """
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    configure_ssl_context(enable_system_trust_store=enable_system_trust_store)
    key = RSAKey.generate_key(2048, parameters={"kid": "proxy-key"})
    client_id = "proxy-test-client"
    subject = "proxy-user-1"

    # Server binds 127.0.0.1:<port>; issuer uses https://localhost:<port> which
    # matches the test leaf cert SAN (DNS:localhost, IP:127.0.0.1).
    holder: dict[str, Any] = {}

    def dispatch(
        method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        return holder["handler"](method, target, headers, body)

    async with (
        _local_https_server(
            files.server_cert_file, files.server_key_file, dispatch
        ) as https_port,
        _local_http_proxy(forward_connect_to=("127.0.0.1", https_port)) as proxy,
    ):
        issuer = f"https://localhost:{https_port}"
        handler, seen_paths, state_box = _make_oidc_server_handler(
            issuer=issuer, client_id=client_id, subject=subject, key=key
        )
        holder["handler"] = handler

        callback_port = _free_loopback_port()
        redirect_uri = f"http://127.0.0.1:{callback_port}/callback"
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", issuer)
        monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", client_id)
        monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", issuer)
        monkeypatch.setenv("VIBE_CLI_OIDC_REDIRECT_URI", redirect_uri)
        monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "proxy-org")

        config = OidcConfig.from_env()
        store = _MemoryStore()
        service = OidcService(OidcClient(config), store)

        # 1. Login: discovery + loopback callback + token exchange + JWKS
        await _drive_real_loopback_login(service, state_box)
        assert "/.well-known/openid-configuration" in seen_paths
        assert "/token" in seen_paths
        assert "/jwks" in seen_paths
        assert f"localhost:{https_port}" in proxy.connect_targets
        # Loopback callback was handled directly by OidcCallback, never proxied.
        assert proxy.http_requests == []

        # 2. Refresh: discovery + token refresh + JWKS via proxy
        connects_before_refresh = len(proxy.connect_targets)
        refreshed = await service.access_tokens(force_refresh=True)
        assert refreshed.access_token.get_secret_value() == "proxy-access-2"
        assert len(proxy.connect_targets) > connects_before_refresh

        # 3. UserInfo probe via MistralPlatformHTTPClient through proxy
        connects_before_probe = len(proxy.connect_targets)
        identity = await service.probe()
        assert identity == {"issuer": issuer, "subject": subject}
        assert "/userinfo" in seen_paths
        assert len(proxy.connect_targets) > connects_before_probe

        # 4. OIDC Telemetry through TelemetryClient -> VibeAsyncHTTPClient -> proxy
        monkeypatch.setattr(
            TelemetryClient, "send_telemetry_event", _ORIGINAL_SEND_TELEMETRY_EVENT
        )
        monkeypatch.setattr(OidcCredentialStore, "_load", lambda _self: store._load())
        monkeypatch.setattr(OidcService, "from_env", classmethod(lambda _cls: service))
        vibe_config = build_test_vibe_config(
            enable_telemetry=True,
            providers=[
                {
                    "name": "mistral",
                    "api_base": f"{issuer}/v1",
                    "api_key_env_var": "MISTRAL_API_KEY",
                    "backend": "mistral",
                }
            ],
        )
        telemetry = TelemetryClient(config_getter=lambda: vibe_config)
        connects_before_telemetry = len(proxy.connect_targets)
        telemetry.send_telemetry_event("vibe.test_proxy", {"step": "ok"})
        await telemetry.aclose()
        assert "/v1/datalake/events" in seen_paths
        assert len(proxy.connect_targets) > connects_before_telemetry

        # 5. Sign-out revocation via proxy
        connects_before_clear = len(proxy.connect_targets)
        await service.clear()
        assert "/revoke" in seen_paths
        assert len(proxy.connect_targets) > connects_before_clear


@pytest.mark.asyncio
async def test_oidc_redirect_is_not_followed_through_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Redirect suppression stays enforced on OIDC calls routed through a proxy."""
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    configure_ssl_context(enable_system_trust_store=False)

    async def handle_redirect(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            writer.write(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: https://evil.example/steal\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()

    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(
        certfile=files.server_cert_file, keyfile=files.server_key_file
    )
    server = await asyncio.start_server(handle_redirect, "127.0.0.1", 0, ssl=ssl_ctx)
    https_port = server.sockets[0].getsockname()[1]
    try:
        async with _local_http_proxy(
            forward_connect_to=("127.0.0.1", https_port)
        ) as proxy:
            issuer = f"https://localhost:{https_port}"
            monkeypatch.setenv("HTTPS_PROXY", proxy.url)
            client = OidcClient(
                OidcConfig(issuer, "client", issuer, "http://127.0.0.1:8766/callback")
            )
            session = client.session()
            async with cast(httpx2.AsyncClient, session):
                with pytest.raises(httpx2.HTTPStatusError) as exc_info:
                    await client.discover(session)
            assert exc_info.value.response.status_code == 302
            assert proxy.connect_targets == [f"localhost:{https_port}"]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_oidc_no_proxy_cidr_bypasses_proxy_for_session_and_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CIDR rules in NO_PROXY bypass HTTPS_PROXY for both OidcClient.session()
    and OidcService.probe() (UserInfo).
    """
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    configure_ssl_context(enable_system_trust_store=False)
    key = RSAKey.generate_key(2048, parameters={"kid": "proxy-key"})
    client_id = "cidr-client"
    subject = "cidr-user"
    holder: dict[str, Any] = {}

    def dispatch(
        method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        return holder["handler"](method, target, headers, body)

    async with (
        _local_https_server(
            files.server_cert_file, files.server_key_file, dispatch
        ) as https_port,
        _local_http_proxy(forward_connect_to=("127.0.0.1", https_port)) as proxy,
    ):
        issuer = f"https://127.0.0.1:{https_port}"
        handler, seen_paths, state_box = _make_oidc_server_handler(
            issuer=issuer, client_id=client_id, subject=subject, key=key
        )
        holder["handler"] = handler

        callback_port = _free_loopback_port()
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", "127.0.0.0/8")
        monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", issuer)
        monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", client_id)
        monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", issuer)
        monkeypatch.setenv(
            "VIBE_CLI_OIDC_REDIRECT_URI", f"http://127.0.0.1:{callback_port}/callback"
        )

        service = OidcService(OidcClient(OidcConfig.from_env()), _MemoryStore())
        await _drive_real_loopback_login(service, state_box)
        identity = await service.probe()
        assert identity == {"issuer": issuer, "subject": subject}
        assert "/.well-known/openid-configuration" in seen_paths
        assert "/token" in seen_paths
        assert "/jwks" in seen_paths
        assert "/userinfo" in seen_paths
        # Every request bypassed the proxy thanks to 127.0.0.0/8 CIDR NO_PROXY.
        assert proxy.connect_targets == []


@pytest.mark.asyncio
async def test_oidc_rejects_untrusted_ca_through_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When SSL_CERT_FILE does not trust the issuer/proxy CA, TLS verification
    still fails closed instead of silently bypassing certificate checks.
    """
    files = write_mtls_files(tmp_path)
    # Intentionally do NOT set SSL_CERT_FILE to files.ca_file.
    configure_ssl_context(enable_system_trust_store=False)
    key = RSAKey.generate_key(2048, parameters={"kid": "proxy-key"})
    holder: dict[str, Any] = {}

    def dispatch(
        method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        return holder["handler"](method, target, headers, body)

    async with (
        _local_https_server(
            files.server_cert_file, files.server_key_file, dispatch
        ) as https_port,
        _local_http_proxy(forward_connect_to=("127.0.0.1", https_port)) as proxy,
    ):
        issuer = f"https://localhost:{https_port}"
        handler, _, _ = _make_oidc_server_handler(
            issuer=issuer, client_id="client", subject="user", key=key
        )
        holder["handler"] = handler
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        client = OidcClient(
            OidcConfig(issuer, "client", issuer, "http://127.0.0.1:8766/callback")
        )
        session = client.session()
        async with cast(httpx2.AsyncClient, session):
            with pytest.raises(httpx2.ConnectError):
                await client.discover(session)
        assert f"localhost:{https_port}" in proxy.connect_targets


@pytest.mark.asyncio
async def test_oidc_session_uses_shared_proxy_transport_and_tls_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OidcClient.session() configures _EnvProxyTransport with the effective
    SSLContext (including proxy_ssl_context for HTTPS proxies), keeps
    follow_redirects=False and trust_env=False.
    """
    monkeypatch.setattr(
        http_module,
        "getproxies",
        lambda: {
            "https": "https://corp-proxy.example:8443",
            "no": "fc00::/7, .internal.example",
        },
    )
    configure_ssl_context(enable_system_trust_store=True)
    ctx = build_ssl_context()
    client = OidcClient(
        OidcConfig(
            "https://auth.mistral.ai",
            "client-id",
            "https://api.mistral.ai",
            "http://127.0.0.1:8766/callback",
        )
    )
    session = cast(httpx2.AsyncClient, client.session())
    try:
        assert session.follow_redirects is False
        assert session.trust_env is False
        assert isinstance(session._transport, _EnvProxyTransport)
        assert session._transport._no_proxy == ("fc00::/7", ".internal.example")
        assert session._transport._direct._pool._ssl_context is ctx
        https_proxy_pool = session._transport._proxies["https"]._pool
        assert isinstance(https_proxy_pool, httpcore2.AsyncHTTPProxy)
        assert https_proxy_pool._ssl_context is ctx
        assert https_proxy_pool._proxy_ssl_context is ctx
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_oidc_https_proxy_verifies_proxy_certificate_with_custom_ca(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An ``https://`` proxy uses Vibe's SSLContext for the proxy TLS handshake too."""
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    configure_ssl_context(enable_system_trust_store=False)
    key = RSAKey.generate_key(2048, parameters={"kid": "proxy-key"})
    holder: dict[str, Any] = {}

    def dispatch(
        method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, Any]]:
        return holder["handler"](method, target, headers, body)

    proxy_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    proxy_ssl.load_cert_chain(
        certfile=files.server_cert_file, keyfile=files.server_key_file
    )

    async with (
        _local_https_server(
            files.server_cert_file, files.server_key_file, dispatch
        ) as https_port,
        _local_http_proxy(
            forward_connect_to=("127.0.0.1", https_port), ssl_context=proxy_ssl
        ) as proxy,
    ):
        issuer = f"https://localhost:{https_port}"
        handler, seen_paths, _ = _make_oidc_server_handler(
            issuer=issuer, client_id="https-proxy-client", subject="user", key=key
        )
        holder["handler"] = handler
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        client = OidcClient(
            OidcConfig(
                issuer, "https-proxy-client", issuer, "http://127.0.0.1:8766/callback"
            )
        )
        session = client.session()
        async with cast(httpx2.AsyncClient, session):
            metadata = await client.discover(session)
        assert metadata.issuer == issuer
        assert "/.well-known/openid-configuration" in seen_paths
        assert f"localhost:{https_port}" in proxy.connect_targets


@pytest.mark.asyncio
async def test_oidc_callback_ignores_http_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loopback callback listener binds 127.0.0.1 directly regardless of proxy env."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    async with OidcCallback("http://127.0.0.1:0/callback", "state-123") as callback:
        assert callback._server is not None
        host, port = callback._server.sockets[0].getsockname()[:2]
        assert host == "127.0.0.1"
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(
                b"GET /callback?state=state-123&code=abc HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n\r\n"
            )
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=2)
        finally:
            writer.close()
            await writer.wait_closed()
        assert response.startswith(b"HTTP/1.1 200 OK")
        assert (
            await callback.result
            == "http://127.0.0.1:0/callback?state=state-123&code=abc"
        )


@pytest.mark.asyncio
async def test_env_proxy_transport_satisfies_authlib_httpx_async_transport_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canary for ``OidcClient.session()`` transport injection: Authlib's
    ``AsyncOAuth2Client`` shares ``httpx2.AsyncClient`` with
    ``_EnvProxyTransport`` (via ``authlib.integrations.httpx_client._compat``),
    and the transport stays compatible with both ``httpx2.AsyncBaseTransport``
    and upstream ``httpx.AsyncBaseTransport``.
    """
    assert issubclass(AsyncOAuth2Client, httpx2.AsyncClient)
    assert issubclass(_EnvProxyTransport, httpx2.AsyncBaseTransport)

    for base_cls in (httpx2.AsyncBaseTransport, httpx.AsyncBaseTransport):
        expected_methods = {
            name
            for name, _ in inspect.getmembers(base_cls, predicate=inspect.isfunction)
            if not name.startswith("_") or name in ("__aenter__", "__aexit__")
        }
        actual_methods = {
            name
            for name, _ in inspect.getmembers(
                _EnvProxyTransport, predicate=inspect.isfunction
            )
            if not name.startswith("_") or name in ("__aenter__", "__aexit__")
        }
        assert expected_methods <= actual_methods

        for method_name in ("handle_async_request", "aclose"):
            base_params = list(
                inspect.signature(getattr(base_cls, method_name)).parameters
            )
            env_params = list(
                inspect.signature(getattr(_EnvProxyTransport, method_name)).parameters
            )
            assert env_params == base_params

    monkeypatch.setattr(
        http_module,
        "getproxies",
        lambda: {"https": "http://proxy.example:8080", "no": "127.0.0.0/8"},
    )
    client = OidcClient(
        OidcConfig(
            "https://auth.mistral.ai",
            "client-id",
            "https://api.mistral.ai",
            "http://127.0.0.1:8766/callback",
        )
    )
    session = client.session()
    typed_session = cast(httpx2.AsyncClient, session)
    transport = typed_session._transport
    assert isinstance(transport, _EnvProxyTransport)

    async def fake_proxy_send(request: httpx2.Request) -> httpx2.Response:
        assert isinstance(request, httpx2.Request)
        return httpx2.Response(200, json={"ok": True})

    monkeypatch.setattr(
        transport._proxies["https"], "handle_async_request", fake_proxy_send
    )
    try:
        response = await session.request(
            "GET",
            "https://auth.mistral.ai/.well-known/openid-configuration",
            withhold_token=True,
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}
    finally:
        await typed_session.aclose()
