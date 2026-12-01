from __future__ import annotations

import logging
from pathlib import Path
import ssl

import httpcore2
import httpx2
import pytest

from tests.stubs.mtls import write_mtls_files
from vibe.utils.http import (
    VibeAsyncHTTPClient,
    _EnvProxyTransport,
    _normalize_proxy_url,
    _should_bypass_proxy,
    build_proxy_aware_transport,
    build_ssl_context,
    configure_ssl_context,
)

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


@pytest.fixture(autouse=True)
def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.asyncio
async def test_vibe_async_http_client_accepts_ipv6_cidr_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("NO_PROXY", "fc00::/7")

    client = VibeAsyncHTTPClient()
    try:
        assert isinstance(client, VibeAsyncHTTPClient)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_vibe_async_http_client_builds_proxy_transport_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {
            "http": "proxy.local:8080",
            "https": "https://secure-proxy.local:8443",
            "no": " fc00::/7, .asml.com, ",
        },
    )

    client = VibeAsyncHTTPClient(verify=build_ssl_context())
    try:
        assert client._trust_env is False
        assert isinstance(client._transport, _EnvProxyTransport)
        assert client._transport._no_proxy == ("fc00::/7", ".asml.com")
        assert set(client._transport._proxies) == {"http", "https"}
        assert client._transport._direct._pool._ssl_context is build_ssl_context()
        assert (
            client._transport._proxies["http"]._pool._ssl_context is build_ssl_context()
        )
        https_pool = client._transport._proxies["https"]._pool
        assert isinstance(https_pool, httpcore2.AsyncHTTPProxy)
        assert https_pool._ssl_context is build_ssl_context()
        assert https_pool._proxy_ssl_context is build_ssl_context()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_build_proxy_aware_transport_respects_system_trust_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_ssl_context(enable_system_trust_store=True)
    ctx = build_ssl_context()
    monkeypatch.setattr("vibe.utils.http.getproxies", lambda: {})
    assert build_proxy_aware_transport(verify=ctx) is None

    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {"https": "https://secure-proxy.local:8443", "no": "10.0.0.0/8"},
    )
    transport = build_proxy_aware_transport(verify=ctx)
    assert isinstance(transport, _EnvProxyTransport)
    try:
        assert transport._no_proxy == ("10.0.0.0/8",)
        assert transport._direct._pool._ssl_context is ctx
        https_pool = transport._proxies["https"]._pool
        assert isinstance(https_pool, httpcore2.AsyncHTTPProxy)
        assert https_pool._ssl_context is ctx
        assert https_pool._proxy_ssl_context is ctx
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_vibe_async_http_client_keeps_explicit_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.utils.http.getproxies", lambda: {"http": "proxy.local:8080", "no": "*"}
    )
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200))

    client = VibeAsyncHTTPClient(transport=transport)
    try:
        assert client._trust_env is False
        assert client._transport is transport
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_env_proxy_transport_propagates_non_sslcontext_verify_and_cert_to_https_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {"https": "https://secure-proxy.local:8443"},
    )
    files = write_mtls_files(tmp_path)

    # verify=False propagates to both target and https proxy SSLContext.
    t_false = build_proxy_aware_transport(verify=False)
    assert isinstance(t_false, _EnvProxyTransport)
    try:
        direct_ctx = t_false._direct._pool._ssl_context
        https_pool = t_false._proxies["https"]._pool
        assert isinstance(https_pool, httpcore2.AsyncHTTPProxy)
        assert direct_ctx is not None
        assert direct_ctx.verify_mode == ssl.CERT_NONE
        assert https_pool._ssl_context is direct_ctx
        assert https_pool._proxy_ssl_context is direct_ctx
    finally:
        await t_false.aclose()

    # verify="<ca_path>" propagates to both target and https proxy SSLContext.
    t_path = build_proxy_aware_transport(verify=str(files.ca_file))
    assert isinstance(t_path, _EnvProxyTransport)
    try:
        direct_ctx = t_path._direct._pool._ssl_context
        https_pool = t_path._proxies["https"]._pool
        assert isinstance(https_pool, httpcore2.AsyncHTTPProxy)
        assert direct_ctx is not None
        assert https_pool._ssl_context is direct_ctx
        assert https_pool._proxy_ssl_context is direct_ctx
    finally:
        await t_path.aclose()

    # cert=(cert, key) is loaded once onto the resolved SSLContext and shared with https proxy.
    t_cert = build_proxy_aware_transport(
        verify=True, cert=(str(files.client_cert_file), str(files.client_key_file))
    )
    assert isinstance(t_cert, _EnvProxyTransport)
    try:
        direct_ctx = t_cert._direct._pool._ssl_context
        https_pool = t_cert._proxies["https"]._pool
        assert isinstance(https_pool, httpcore2.AsyncHTTPProxy)
        assert direct_ctx is not None
        assert https_pool._ssl_context is direct_ctx
        assert https_pool._proxy_ssl_context is direct_ctx
    finally:
        await t_cert.aclose()


@pytest.mark.asyncio
async def test_env_proxy_transport_isolates_invalid_proxy_url_per_scheme_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_url = "socks://alice:super-secret-pass@broken-proxy.local:1080"
    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {
            "http": secret_url,
            "https": "http://valid-proxy.local:8080",
            "no": "127.0.0.0/8",
        },
    )

    with caplog.at_level(logging.WARNING, logger="vibe"):
        transport = build_proxy_aware_transport(verify=build_ssl_context())

    assert isinstance(transport, _EnvProxyTransport)
    assert "super-secret-pass" not in caplog.text
    assert "alice" not in caplog.text
    assert "broken-proxy.local" not in caplog.text
    assert "'http'" in caplog.text
    for expected_scheme in ("http", "https", "socks5", "socks5h"):
        assert expected_scheme in caplog.text

    routed: list[str] = []

    async def fake_direct(request: httpx2.Request) -> httpx2.Response:
        routed.append(f"direct:{request.url}")
        return httpx2.Response(200)

    async def fake_https_proxy(request: httpx2.Request) -> httpx2.Response:
        routed.append(f"https-proxy:{request.url}")
        return httpx2.Response(200)

    monkeypatch.setattr(transport._direct, "handle_async_request", fake_direct)
    monkeypatch.setattr(
        transport._proxies["https"], "handle_async_request", fake_https_proxy
    )

    try:
        # Unrelated HTTPS request still routes through valid HTTPS proxy.
        resp_https = await transport.handle_async_request(
            httpx2.Request(
                "GET", "https://issuer.example/.well-known/openid-configuration"
            )
        )
        assert resp_https.status_code == 200
        # NO_PROXY host still goes direct even on the broken scheme.
        resp_bypass = await transport.handle_async_request(
            httpx2.Request("GET", "http://127.0.0.1:8766/callback")
        )
        assert resp_bypass.status_code == 200
        assert routed == [
            "https-proxy:https://issuer.example/.well-known/openid-configuration",
            "direct:http://127.0.0.1:8766/callback",
        ]
        # Non-bypassed request on the broken scheme fails closed with an
        # httpx2.ProxyError (subclass of httpx2.HTTPError) without leaking credentials.
        request = httpx2.Request("GET", "http://example.com/")
        with pytest.raises(httpx2.ProxyError, match="'http'") as exc_info:
            await transport.handle_async_request(request)
        assert isinstance(exc_info.value, httpx2.HTTPError)
        assert exc_info.value.request is request
        assert "super-secret-pass" not in str(exc_info.value)
        assert "alice" not in str(exc_info.value)
        for expected_scheme in ("http", "https", "socks5", "socks5h"):
            assert expected_scheme in str(exc_info.value)
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_env_proxy_transport_invalid_all_proxy_raises_proxy_error_with_supported_schemes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {"all": "socks://alice:secret@broken-proxy.local:1080"},
    )
    transport = build_proxy_aware_transport(verify=build_ssl_context())
    assert isinstance(transport, _EnvProxyTransport)
    try:
        request = httpx2.Request("GET", "https://example.com/")
        with pytest.raises(httpx2.ProxyError, match="'all'") as exc_info:
            await transport.handle_async_request(request)
        assert isinstance(exc_info.value, httpx2.HTTPError)
        assert exc_info.value.request is request
        assert "secret" not in str(exc_info.value)
        assert "alice" not in str(exc_info.value)
        for expected_scheme in ("http", "https", "socks5", "socks5h"):
            assert expected_scheme in str(exc_info.value)
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_env_proxy_transport_aclose_closes_all_children_even_if_one_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "vibe.utils.http.getproxies",
        lambda: {"http": "http://proxy.local:8080", "https": "http://proxy.local:8443"},
    )
    transport = build_proxy_aware_transport(verify=build_ssl_context())
    assert isinstance(transport, _EnvProxyTransport)

    closed: list[str] = []

    async def fail_direct() -> None:
        closed.append("direct")
        raise RuntimeError("direct close failed")

    async def fail_http() -> None:
        closed.append("http")
        raise RuntimeError("http close failed")

    async def ok_https() -> None:
        closed.append("https")

    monkeypatch.setattr(transport._direct, "aclose", fail_direct)
    monkeypatch.setattr(transport._proxies["http"], "aclose", fail_http)
    monkeypatch.setattr(transport._proxies["https"], "aclose", ok_https)

    with pytest.raises(RuntimeError, match="direct close failed"):
        await transport.aclose()

    assert closed == ["direct", "http", "https"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(None, None, id="missing"),
        pytest.param("", None, id="empty"),
        pytest.param(
            " proxy.local:8080 ", "http://proxy.local:8080", id="adds-http-scheme"
        ),
        pytest.param(
            "https://secure-proxy.local:8443",
            "https://secure-proxy.local:8443",
            id="keeps-existing-scheme",
        ),
    ],
)
def test_normalize_proxy_url(value: str | None, expected: str | None) -> None:
    assert _normalize_proxy_url(value) == expected


@pytest.mark.parametrize(
    ("url", "rules", "expected"),
    [
        pytest.param(
            "https://[fc00::1]/", ("fc00::/7",), True, id="ipv6-cidr-matches-ip-literal"
        ),
        pytest.param(
            "https://api.mistral.ai/",
            ("fc00::/7",),
            False,
            id="cidr-does-not-resolve-hostnames",
        ),
        pytest.param(
            "http://127.0.0.1/",
            ("127.0.0.0/8",),
            True,
            id="ipv4-cidr-matches-ip-literal",
        ),
        pytest.param("http://127.0.0.1/", ("127.0.0.1",), True, id="ipv4-literal"),
        pytest.param(
            "https://foo.127.0.0.1/",
            ("127.0.0.1",),
            False,
            id="ipv4-literal-does-not-suffix-match-hostname",
        ),
        pytest.param("http://[::1]/", ("::1",), True, id="ipv6-literal"),
        pytest.param("https://api.mistral.ai/", ("*",), True, id="wildcard"),
        pytest.param("https://asml.com/", ("asml.com",), True, id="bare-domain"),
        pytest.param(
            "https://portal.asml.com/", ("asml.com",), True, id="bare-domain-subdomain"
        ),
        pytest.param(
            "https://asml.com/", (".asml.com",), False, id="leading-dot-excludes-apex"
        ),
        pytest.param(
            "https://portal.asml.com/", (".asml.com",), True, id="leading-dot-subdomain"
        ),
        pytest.param(
            "http://localhost:8000/", ("localhost:8000",), True, id="host-port-match"
        ),
        pytest.param(
            "http://127.0.0.1:8000/",
            ("127.0.0.1:8000",),
            True,
            id="ipv4-literal-port-match",
        ),
        pytest.param(
            "http://foo.127.0.0.1:8000/",
            ("127.0.0.1:8000",),
            False,
            id="ipv4-literal-port-does-not-suffix-match-hostname",
        ),
        pytest.param(
            "http://localhost:9000/",
            ("localhost:8000",),
            False,
            id="host-port-mismatch",
        ),
        pytest.param(
            "http://example.com/",
            ("https://example.com",),
            False,
            id="scheme-specific-mismatch",
        ),
        pytest.param(
            "https://example.com/",
            ("https://example.com",),
            True,
            id="scheme-specific-match",
        ),
        pytest.param(
            "https://example.com/",
            ("https://example.com:443",),
            True,
            id="scheme-port-default-match",
        ),
        pytest.param(
            "https://example.com:8443/",
            ("https://example.com:443",),
            False,
            id="scheme-port-mismatch",
        ),
        pytest.param(
            "http://[::1]:8000/", ("[::1]:8000",), True, id="bracketed-ipv6-port-match"
        ),
    ],
)
def test_should_bypass_proxy_documents_supported_no_proxy_rules(
    url: str, rules: tuple[str, ...], expected: bool
) -> None:
    assert _should_bypass_proxy(httpx2.URL(url), rules) is expected
