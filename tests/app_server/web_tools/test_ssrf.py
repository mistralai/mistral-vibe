"""SSRF, address-class policy, DNS pinning, rebinding, and proxy pre-check tests."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import cast

import httpcore2
import httpx2
import pytest

from vibe.app_server.web_tools._ssrf import (
    PinnedDNSNetworkBackend,
    PinnedWebFetchTransport,
    SSRFError,
    resolve_and_validate_host,
    validate_ip_address,
)
from vibe.app_server.web_tools._web_fetch import run_web_fetch
from vibe.core.tools.builtins.web_fetch import (
    WebFetch,
    WebFetchArgs,
    WebFetchConfig,
    parse_ip_literal,
)


@pytest.mark.parametrize(
    "ip_str",
    [
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "fd00:ec2::254",
        "::ffff:169.254.169.254",
        "::ffff:100.100.100.200",
    ],
)
def test_cloud_metadata_ips_always_blocked_even_with_overrides(ip_str: str) -> None:
    config = WebFetchConfig(
        allow_loopback=True,
        private_hosts=["0.0.0.0/0", "::/0", "169.254.0.0/16", "fd00::/8"],
    )
    ip = ipaddress.ip_address(ip_str)
    with pytest.raises(SSRFError, match="metadata"):
        validate_ip_address(ip_str, ip, config)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    [
        "metadata.google.internal",
        "metadata.google.internal.",
        "sub.metadata.google.internal",
        "metadata.goog",
        "METADATA.GOOG.",
    ],
)
async def test_cloud_metadata_hostnames_always_blocked(host: str) -> None:
    config = WebFetchConfig(
        allow_loopback=True,
        private_hosts=["**.internal", "**.goog", "metadata.google.internal"],
    )
    with pytest.raises(SSRFError, match="metadata"):
        await resolve_and_validate_host(host, 80, config)


@pytest.mark.parametrize(
    "ip_str", ["169.254.1.1", "169.254.254.254", "fe80::1", "::ffff:169.254.1.1"]
)
def test_link_local_ips_always_blocked_even_with_overrides(ip_str: str) -> None:
    config = WebFetchConfig(
        allow_loopback=True, private_hosts=["169.254.0.0/16", "fe80::/10"]
    )
    with pytest.raises(SSRFError, match="link-local"):
        validate_ip_address(ip_str, ipaddress.ip_address(ip_str), config)


@pytest.mark.parametrize(
    "ip_str", ["127.0.0.1", "127.255.255.254", "::1", "::ffff:127.0.0.1"]
)
def test_loopback_blocked_by_default_and_allowed_when_enabled(ip_str: str) -> None:
    ip = ipaddress.ip_address(ip_str)
    with pytest.raises(SSRFError, match="loopback"):
        validate_ip_address(ip_str, ip, WebFetchConfig(allow_loopback=False))
    validate_ip_address(ip_str, ip, WebFetchConfig(allow_loopback=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["localhost", "localhost.", "api.localhost"])
async def test_localhost_hostname_respects_allow_loopback(host: str) -> None:
    async def fake_dns(_host: str, _port: int) -> list[str]:
        return ["127.0.0.1"]

    with pytest.raises(SSRFError, match="loopback"):
        await resolve_and_validate_host(
            host, 80, WebFetchConfig(allow_loopback=False), resolver=fake_dns
        )
    ips = await resolve_and_validate_host(
        host, 80, WebFetchConfig(allow_loopback=True), resolver=fake_dns
    )
    assert ips == ("127.0.0.1",)


@pytest.mark.parametrize(
    "ip_str",
    [
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.5",
        "100.64.0.1",
        "fc00::1",
        "fd12:3456::1",
        "::ffff:10.0.0.1",
        "::ffff:192.168.1.5",
    ],
)
def test_private_ips_blocked_by_default(ip_str: str) -> None:
    ip = ipaddress.ip_address(ip_str)
    with pytest.raises(SSRFError, match="private"):
        validate_ip_address("internal.example.com", ip, WebFetchConfig())


@pytest.mark.asyncio
async def test_private_ips_allowed_by_private_hosts_glob_and_cidr() -> None:
    async def fake_dns(_host: str, _port: int) -> list[str]:
        return ["10.20.3.4"]

    cfg_glob = WebFetchConfig(private_hosts=["*.corp.example.com"])
    assert await resolve_and_validate_host(
        "wiki.corp.example.com", 443, cfg_glob, resolver=fake_dns
    ) == ("10.20.3.4",)
    with pytest.raises(SSRFError, match="private"):
        await resolve_and_validate_host(
            "corp.example.com", 443, cfg_glob, resolver=fake_dns
        )

    cfg_cidr = WebFetchConfig(private_hosts=["10.20.0.0/16"])
    assert await resolve_and_validate_host(
        "anything.example.org", 443, cfg_cidr, resolver=fake_dns
    ) == ("10.20.3.4",)


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("2130706433", "127.0.0.1"),  # decimal loopback
        ("0177.0.0.1", "127.0.0.1"),  # octal loopback
        ("0x7f.0.0.1", "127.0.0.1"),  # hex loopback
        ("127.1", "127.0.0.1"),  # shortened loopback
        ("2852039166", "169.254.169.254"),  # decimal metadata
        ("0251.0376.0251.0376", "169.254.169.254"),  # octal metadata
        ("::ffff:169.254.169.254", "169.254.169.254"),
        ("::ffff:127.0.0.1", "127.0.0.1"),
    ],
)
def test_noncanonical_ip_literals_normalized_and_blocked(
    literal: str, expected: str
) -> None:
    parsed = parse_ip_literal(literal)
    assert parsed is not None
    assert str(parsed) == expected
    with pytest.raises(SSRFError):
        validate_ip_address(literal, parsed, WebFetchConfig())


@pytest.mark.parametrize(
    "ip_str",
    [
        "0.0.0.0",
        "0.1.2.3",
        "::",
        "224.0.0.1",
        "ff02::1",
        "240.0.0.1",
        "255.255.255.255",
        "192.0.2.1",
        "198.51.100.1",
        "203.0.113.1",
        "198.18.0.1",
        "2001:db8::1",
    ],
)
def test_reserved_multicast_unspecified_documentation_always_blocked(
    ip_str: str,
) -> None:
    config = WebFetchConfig(allow_loopback=True, private_hosts=["0.0.0.0/0", "::/0"])
    with pytest.raises(SSRFError):
        validate_ip_address(ip_str, ipaddress.ip_address(ip_str), config)


@pytest.mark.asyncio
async def test_mixed_dns_results_refused_if_any_ip_is_forbidden() -> None:
    async def fake_dns(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "169.254.169.254"]

    with pytest.raises(SSRFError, match="metadata"):
        await resolve_and_validate_host(
            "dual.example.com", 443, WebFetchConfig(), resolver=fake_dns
        )


def test_permission_resolution_never_calls_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail_getaddrinfo(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("DNS must never be resolved during permission resolution")

    monkeypatch.setattr(socket, "getaddrinfo", fail_getaddrinfo)
    tool = WebFetch.from_config(WebFetchConfig)
    ctx = tool.resolve_permission(WebFetchArgs(url="https://docs.example.com/guide"))
    assert ctx is not None
    assert not called


@pytest.mark.asyncio
async def test_dns_pinning_connects_to_pinned_ip_with_original_host_and_defeats_rebinding() -> (
    None
):
    """Fake resolver returns 127.0.0.1 first then 169.254.169.254; proves:
    1. DNS is resolved once per hop.
    2. TCP connects directly to the pinned IP (127.0.0.1) without re-resolving.
    3. HTTP Host header keeps the original hostname (`rebind.example.com`).
    """
    received_headers: list[str] = []

    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw = await reader.readuntil(b"\r\n\r\n")
        received_headers.append(raw.decode("latin-1"))
        body = b"Pinned OK"
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    dns_calls = 0

    async def rebinding_resolver(_host: str, _port: int) -> list[str]:
        nonlocal dns_calls
        dns_calls += 1
        if dns_calls == 1:
            return ["127.0.0.1"]
        return ["169.254.169.254"]

    connect_targets: list[tuple[str, int]] = []
    real_backend = cast(httpcore2.AsyncNetworkBackend, httpcore2.AnyIOBackend())

    class RecordingBackend(httpcore2.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            connect_targets.append((host, port))
            return await real_backend.connect_tcp(
                host=host,
                port=port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            return await real_backend.connect_unix_socket(path)

        async def sleep(self, seconds: float) -> None:
            await real_backend.sleep(seconds)

    pinned_backend = PinnedDNSNetworkBackend(inner=RecordingBackend())
    transport = PinnedWebFetchTransport(network_backend=pinned_backend)

    config = WebFetchConfig(allow_loopback=True, allowed_ports=[port])
    try:
        async with server:
            result = await run_web_fetch(
                WebFetchArgs(url=f"http://rebind.example.com:{port}/hello"),
                config=config,
                dns_resolver=rebinding_resolver,
                http_transport=transport,
            )
    finally:
        await transport.aclose()

    assert dns_calls == 1
    assert connect_targets == [("127.0.0.1", port)]
    assert any(
        f"host: rebind.example.com:{port}" in hdr.lower() for hdr in received_headers
    )
    assert "Pinned OK" in result.content


@pytest.mark.asyncio
async def test_unpinned_host_is_refused_by_pinned_backend() -> None:
    backend = PinnedDNSNetworkBackend()
    with pytest.raises(httpcore2.ConnectError, match="unpinned"):
        await backend.connect_tcp("unpinned.example.com", 443)


@pytest.mark.asyncio
async def test_proxy_prechecks_block_internal_suffixes_and_private_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)

    transport = PinnedWebFetchTransport()
    try:
        assert transport.uses_proxy_for(httpx2.URL("https://service.internal/secret"))
    finally:
        await transport.aclose()

    # 1. Internal suffixes (.internal, .local) blocked before CONNECT.
    for host in ("service.internal", "printer.local", "metadata.google.internal"):
        with pytest.raises(SSRFError):
            await resolve_and_validate_host(host, 443, WebFetchConfig(), via_proxy=True)

    # 2. Local DNS returning a private IP is blocked even via proxy.
    async def private_dns(_host: str, _port: int) -> list[str]:
        return ["10.0.0.5"]

    with pytest.raises(SSRFError, match="private"):
        await resolve_and_validate_host(
            "sneaky.example.com",
            443,
            WebFetchConfig(),
            resolver=private_dns,
            via_proxy=True,
        )

    # 3. Explicitly configured private_hosts allows .internal via proxy.
    cfg = WebFetchConfig(private_hosts=["*.corp.internal"])
    assert await resolve_and_validate_host(
        "docs.corp.internal", 443, cfg, resolver=private_dns, via_proxy=True
    ) == ("10.0.0.5",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    [
        "redis",
        "vault",
        "jenkins",
        "db.localdomain",
        "app.corp",
        "nas.lan",
        "router.home",
        "wiki.intra",
        "1.0.0.127.in-addr.arpa",
        "api.default.svc",
    ],
)
async def test_proxy_blocks_single_label_and_expanded_internal_suffixes(
    host: str,
) -> None:
    with pytest.raises(SSRFError, match="single-label or internal"):
        await resolve_and_validate_host(host, 443, WebFetchConfig(), via_proxy=True)

    # Explicitly allowlisting the host in private_hosts permits proxy resolution
    # (subject to DNS IP checks).
    async def private_dns(_h: str, _p: int) -> list[str]:
        return ["10.20.0.5"]

    cfg = WebFetchConfig(private_hosts=[host, "10.20.0.0/16"])
    assert await resolve_and_validate_host(
        host, 443, cfg, resolver=private_dns, via_proxy=True
    ) == ("10.20.0.5",)


def test_no_proxy_normalizes_trailing_dot_and_noncanonical_ips() -> None:
    from vibe.utils.http import _should_bypass_proxy

    no_proxy = ("corp.example.com", "10.0.0.0/8")
    assert _should_bypass_proxy(
        httpx2.URL("https://corp.example.com./secret"), no_proxy
    )
    assert _should_bypass_proxy(
        httpx2.URL("https://CORP.EXAMPLE.COM./secret"), no_proxy
    )
    assert _should_bypass_proxy(httpx2.URL("http://[::ffff:10.0.0.5]/"), no_proxy)
    # 167772165 == 10.0.0.5 in decimal IPv4.
    assert _should_bypass_proxy(httpx2.URL("http://167772165/"), no_proxy)
    assert not _should_bypass_proxy(httpx2.URL("https://public.example.org/"), no_proxy)

    # Leading-zero non-octal IPv4 literal (08.0.0.1) must not normalize to 8.0.0.1.
    from vibe.utils.http import _normalize_no_proxy_host

    assert _normalize_no_proxy_host("08.0.0.1") == "08.0.0.1"
    assert parse_ip_literal("08.0.0.1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ip_literal", ["169.254.169.254", "127.0.0.1", "10.0.0.1", "2130706433"]
)
async def test_proxy_mode_blocks_ip_literals_before_dns_even_if_dns_errors(
    ip_literal: str,
) -> None:
    dns_called = False

    async def failing_dns(_host: str, _port: int) -> list[str]:
        nonlocal dns_called
        dns_called = True
        raise OSError("split-horizon no external dns")

    with pytest.raises(SSRFError):
        await resolve_and_validate_host(
            ip_literal, 80, WebFetchConfig(), resolver=failing_dns, via_proxy=True
        )
    assert not dns_called


def test_web_fetch_ssl_context_excludes_corporate_mtls_client_cert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssl

    from vibe.utils import http as http_mod

    loaded_certs: list[str] = []
    original_load = http_mod._load_client_certificate

    def spy_load(ctx: ssl.SSLContext, cert: http_mod.ClientCertificate) -> None:
        loaded_certs.append(cert.cert_file)

    monkeypatch.setattr(http_mod, "_load_client_certificate", spy_load)
    monkeypatch.setattr(http_mod, "_pinned", False)
    previous_cert = http_mod._client_certificate
    previous_sys = http_mod._use_system_trust_store
    try:
        http_mod.configure_ssl_context(
            enable_system_trust_store=False,
            client_certificate=http_mod.ClientCertificate(cert_file="/fake/mtls.pem"),
        )
        # Normal client context loads mTLS cert.
        http_mod.build_ssl_context(include_client_cert=True)
        assert loaded_certs == ["/fake/mtls.pem"]

        # Trust-only context and PinnedWebFetchTransport MUST NEVER load mTLS cert.
        loaded_certs.clear()
        trust_only = http_mod.build_ssl_context(include_client_cert=False)
        assert isinstance(trust_only, ssl.SSLContext)
        assert loaded_certs == []

        transport = PinnedWebFetchTransport()
        assert loaded_certs == []
        del transport
    finally:
        monkeypatch.setattr(http_mod, "_load_client_certificate", original_load)
        http_mod.configure_ssl_context(
            enable_system_trust_store=previous_sys, client_certificate=previous_cert
        )
