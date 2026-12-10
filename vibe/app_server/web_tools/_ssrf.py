"""SSRF protection, address-class policy, and DNS-pinned HTTP transport for local web_fetch."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import ipaddress
import socket
import ssl
from typing import cast
from urllib.request import getproxies

import httpcore2
import httpx2

from vibe.core.tools.builtins.web_fetch import (
    IPAddress,
    WebFetchConfig,
    host_matches_domain_pattern,
    host_or_ip_matches_private_entry,
    normalize_hostname,
    parse_ip_literal,
    unwrap_ip,
)
from vibe.utils.http import (
    _normalize_proxy_url,
    _should_bypass_proxy,
    build_proxy_aware_transport,
    build_ssl_context,
)

type DnsResolver = Callable[[str, int], Awaitable[list[str]]]


class SSRFError(ValueError):
    """Raised when a target host or resolved IP violates web_fetch network policy."""


# Cloud metadata endpoints: ALWAYS refused, no override possible.
_CLOUD_METADATA_IPS: frozenset[IPAddress] = frozenset({
    ipaddress.ip_address("169.254.169.254"),  # AWS / GCP / Azure / DO / OCI
    ipaddress.ip_address("169.254.170.2"),  # AWS ECS task metadata
    ipaddress.ip_address("169.254.169.253"),  # AWS DNS
    ipaddress.ip_address("169.254.169.123"),  # AWS NTP
    ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud metadata
    ipaddress.ip_address("fd00:ec2::254"),  # AWS IPv6 IMDS
})

_CLOUD_METADATA_HOSTS: tuple[str, ...] = (
    "metadata.google.internal",
    "metadata.goog",
    "metadata.azure.internal",
    "instance-data",
    "metadata",
)

# Suffixes blocked on proxied connections unless explicitly listed in private_hosts.
_INTERNAL_PROXY_SUFFIXES: tuple[str, ...] = (
    ".internal",
    ".local",
    ".localdomain",
    ".corp",
    ".lan",
    ".home",
    ".intra",
    ".arpa",
    ".svc",
)

# Address networks classified explicitly beyond stdlib flags.
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_ULA_NET = ipaddress.ip_network("fc00::/7")
_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
_UNSPECIFIED_V4 = ipaddress.ip_network("0.0.0.0/8")
_DOCUMENTATION_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("2001:db8::/32"),
)
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_IETF_PROTOCOL_NET = ipaddress.ip_network("192.0.0.0/24")
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")


def is_cloud_metadata_hostname(host: str) -> bool:
    norm = normalize_hostname(host)
    if not norm:
        return False
    return any(
        norm == blocked or norm.endswith(f".{blocked}")
        for blocked in _CLOUD_METADATA_HOSTS
    )


def _embedded_ipv4(ip: IPAddress) -> ipaddress.IPv4Address | None:
    """Extract an embedded IPv4 address from IPv6 transition mechanisms."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        # Both server and client IPv4 addresses live in teredo; check client.
        return ip.teredo[1]
    if ip in _NAT64_WELL_KNOWN_NET:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _is_private_ip(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return ip in _CGNAT_NET or any(ip in net for net in _RFC1918_NETS)
    return ip in _ULA_NET


def _is_reserved_or_non_routable(ip: IPAddress) -> bool:
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        if (
            ip in _UNSPECIFIED_V4
            or ip in _BENCHMARK_NET
            or ip in _IETF_PROTOCOL_NET
            or ip == ipaddress.IPv4Address("255.255.255.255")
        ):
            return True
    elif ip in _NAT64_LOCAL_NET:
        return True
    return any(ip.version == net.version and ip in net for net in _DOCUMENTATION_NETS)


def validate_ip_address(host: str, ip: IPAddress, config: WebFetchConfig) -> None:
    """Enforce address-class policy on a single resolved IP address."""
    unwrapped = unwrap_ip(ip)

    # 1. Cloud metadata: ALWAYS refused, no override.
    if unwrapped in _CLOUD_METADATA_IPS or ip in _CLOUD_METADATA_IPS:
        raise SSRFError("Access to cloud metadata addresses is permanently blocked.")

    # Check embedded IPv4 in 6to4 / Teredo / NAT64 transition addresses too.
    embedded = _embedded_ipv4(ip)
    if embedded is not None and embedded != unwrapped:
        validate_ip_address(host, embedded, config)

    # 2. Link-local: ALWAYS refused, no override.
    if (
        unwrapped.is_link_local
        or (
            isinstance(unwrapped, ipaddress.IPv4Address) and unwrapped in _LINK_LOCAL_V4
        )
        or (
            isinstance(unwrapped, ipaddress.IPv6Address) and unwrapped in _LINK_LOCAL_V6
        )
    ):
        raise SSRFError("Access to link-local addresses is permanently blocked.")

    # 3. Loopback: refused unless allow_loopback = True.
    if unwrapped.is_loopback:
        if not config.allow_loopback:
            raise SSRFError(
                "Access to loopback addresses is blocked (enable tools.web_fetch.allow_loopback to allow)."
            )
        return

    # 4. Private (RFC 1918, CGNAT, ULA): allowed only when host or IP matches private_hosts.
    if _is_private_ip(unwrapped):
        if any(
            host_or_ip_matches_private_entry(host, unwrapped, entry)
            for entry in config.private_hosts
        ):
            return
        raise SSRFError(
            "Access to private network addresses is blocked unless configured in tools.web_fetch.private_hosts."
        )

    # 5. Reserved / multicast / unspecified / documentation / benchmark: ALWAYS refused.
    if _is_reserved_or_non_routable(unwrapped) or not unwrapped.is_global:
        raise SSRFError(
            "Access to reserved or non-routable IP addresses is permanently blocked."
        )


def check_domain_policy(host: str, config: WebFetchConfig) -> None:
    """Check hostname against cloud metadata, denied_domains, and allowed_domains."""
    norm = normalize_hostname(host)
    if not norm:
        raise SSRFError("Hostname cannot be empty.")

    if is_cloud_metadata_hostname(norm):
        raise SSRFError("Access to cloud metadata hostnames is permanently blocked.")

    if any(
        host_matches_domain_pattern(norm, pattern) for pattern in config.denied_domains
    ):
        raise SSRFError("Fetching from this domain is blocked by denied_domains.")

    if config.allowed_domains_disjoint:
        raise SSRFError(
            "Fetching is blocked because no domain matches both admin and user allowed_domains."
        )

    if config.allowed_domains and not any(
        host_matches_domain_pattern(norm, pattern) for pattern in config.allowed_domains
    ):
        raise SSRFError(
            "Fetching from this domain is not permitted by allowed_domains."
        )


def check_proxy_hostname_policy(host: str, config: WebFetchConfig) -> None:
    """Extra hostname guards when requests traverse an HTTP proxy."""
    norm = normalize_hostname(host)
    if is_cloud_metadata_hostname(norm):
        raise SSRFError("Access to cloud metadata hostnames is permanently blocked.")
    if norm == "localhost" or norm.endswith(".localhost"):
        if not config.allow_loopback:
            raise SSRFError(
                "Access to loopback addresses is blocked (enable tools.web_fetch.allow_loopback to allow)."
            )
        return
    is_single_label = "." not in norm and parse_ip_literal(norm) is None
    has_internal_suffix = any(
        norm.endswith(suffix) for suffix in _INTERNAL_PROXY_SUFFIXES
    )
    if (is_single_label or has_internal_suffix) and not any(
        host_or_ip_matches_private_entry(norm, None, entry)
        for entry in config.private_hosts
    ):
        raise SSRFError(
            "Access to single-label or internal hostnames via proxy is blocked "
            "unless configured in tools.web_fetch.private_hosts."
        )


async def default_dns_resolver(host: str, port: int) -> list[str]:
    """Resolve *host* asynchronously via the event loop's ``getaddrinfo``."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    seen: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        addr = str(sockaddr[0])
        if addr not in seen:
            seen.add(addr)
            ips.append(addr)
    return ips


async def resolve_and_validate_host(
    host: str,
    port: int,
    config: WebFetchConfig,
    *,
    resolver: DnsResolver | None = None,
    via_proxy: bool = False,
) -> tuple[str, ...]:
    """Validate hostname policy, resolve DNS, and validate ALL resolved IPs.

    Returns the validated canonical IP addresses to pin for direct TCP connects.
    """
    norm = normalize_hostname(host)
    check_domain_policy(norm, config)
    if via_proxy:
        check_proxy_hostname_policy(norm, config)

    # IP literals: validate directly without DNS lookup.
    literal = parse_ip_literal(norm)
    if literal is not None:
        validate_ip_address(norm, literal, config)
        return (str(literal),)

    # Reject localhost syntactically before DNS if loopback is disabled.
    if (
        norm == "localhost" or norm.endswith(".localhost")
    ) and not config.allow_loopback:
        raise SSRFError(
            "Access to loopback addresses is blocked (enable tools.web_fetch.allow_loopback to allow)."
        )

    resolve_fn = resolver or default_dns_resolver
    try:
        raw_ips = await resolve_fn(norm, port)
    except OSError as error:
        if via_proxy:
            # Enterprise split-horizon proxy networks (e.g. corporate egress proxies)
            # often do not expose external DNS to client laptops; failing closed on
            # local OSError would break all public fetches behind such proxies.
            # IP literals (checked above before DNS) never reach this branch, and
            # domain allow/deny + cloud metadata + single-label + internal-suffix
            # policies have already been enforced above.
            return ()
        raise SSRFError("Failed to resolve target hostname.") from error

    if not raw_ips:
        if via_proxy:
            # Same split-horizon corporate proxy boundary as OSError above.
            return ()
        raise SSRFError("Target hostname resolved to no IP addresses.")

    validated_ips: list[str] = []
    seen: set[str] = set()
    for raw_ip in raw_ips:
        parsed = parse_ip_literal(raw_ip)
        if parsed is None:
            raise SSRFError("DNS resolution returned an invalid IP address.")
        validate_ip_address(norm, parsed, config)
        canonical = str(parsed)
        if canonical not in seen:
            seen.add(canonical)
            validated_ips.append(canonical)
    return tuple(validated_ips)


class PinnedDNSNetworkBackend(httpcore2.AsyncNetworkBackend):
    """``httpcore2`` network backend that connects strictly to pre-validated IPs.

    The connection pool still passes the original hostname for the ``Host``
    header, TLS SNI, and X.509 certificate hostname verification, eliminating
    DNS rebinding between validation and TCP connect.
    """

    def __init__(self, *, inner: httpcore2.AsyncNetworkBackend | None = None) -> None:
        self._inner: httpcore2.AsyncNetworkBackend = (
            inner
            if inner is not None
            else cast(httpcore2.AsyncNetworkBackend, httpcore2.AnyIOBackend())
        )
        self._pinned: dict[tuple[str, int], tuple[str, ...]] = {}

    def pin(self, host: str, port: int, ips: Iterable[str]) -> None:
        self._pinned[(normalize_hostname(host), port)] = tuple(ips)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        key = (normalize_hostname(host), port)
        pinned_ips = self._pinned.get(key)
        if not pinned_ips:
            raise httpcore2.ConnectError(
                "Refused direct TCP connection to unpinned host."
            )
        last_error: Exception | None = None
        for ip in pinned_ips:
            try:
                return await self._inner.connect_tcp(
                    host=ip,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout, OSError) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        raise httpcore2.ConnectError("Unix sockets are not permitted for web_fetch.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedDirectTransport(httpx2.AsyncHTTPTransport):
    """Direct ``httpx2`` transport backed by ``PinnedDNSNetworkBackend``."""

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext,
        network_backend: PinnedDNSNetworkBackend,
        limits: httpx2.Limits | None = None,
    ) -> None:
        resolved_limits = limits or httpx2.Limits(
            max_connections=4, max_keepalive_connections=0
        )
        super().__init__(
            verify=ssl_context,
            trust_env=False,
            http1=True,
            http2=False,
            limits=resolved_limits,
        )
        # Replace the default connection pool with one bound to our DNS-pinned backend.
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=resolved_limits.max_connections,
            max_keepalive_connections=resolved_limits.max_keepalive_connections,
            keepalive_expiry=resolved_limits.keepalive_expiry,
            http1=True,
            http2=False,
            network_backend=network_backend,
        )


class PinnedWebFetchTransport(httpx2.AsyncBaseTransport):
    """Proxy- and CIDR-``NO_PROXY``-aware transport with DNS pinning on direct connections."""

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        network_backend: PinnedDNSNetworkBackend | None = None,
    ) -> None:
        ctx = ssl_context or build_ssl_context(include_client_cert=False)
        self.network_backend = network_backend or PinnedDNSNetworkBackend()
        self._direct = _PinnedDirectTransport(
            ssl_context=ctx, network_backend=self.network_backend
        )
        proxy_info = getproxies()
        self._proxies = {
            scheme: proxy_url
            for scheme in ("http", "https", "all")
            if (proxy_url := _normalize_proxy_url(proxy_info.get(scheme)))
        }
        self._no_proxy = tuple(
            part.strip() for part in proxy_info.get("no", "").split(",") if part.strip()
        )
        self._proxy_transport: httpx2.AsyncBaseTransport | None = (
            build_proxy_aware_transport(verify=ctx) if self._proxies else None
        )

    def uses_proxy_for(self, url: httpx2.URL) -> bool:
        if self._proxy_transport is None:
            return False
        if _should_bypass_proxy(url, self._no_proxy):
            return False
        return url.scheme in self._proxies or "all" in self._proxies

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.uses_proxy_for(request.url) and self._proxy_transport is not None:
            return await self._proxy_transport.handle_async_request(request)
        return await self._direct.handle_async_request(request)

    async def aclose(self) -> None:
        errors: list[BaseException] = []
        for transport in (self._direct, self._proxy_transport):
            if transport is None:
                continue
            try:
                await transport.aclose()
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise errors[0]


__all__ = [
    "DnsResolver",
    "PinnedDNSNetworkBackend",
    "PinnedWebFetchTransport",
    "SSRFError",
    "check_domain_policy",
    "check_proxy_hostname_policy",
    "default_dns_resolver",
    "is_cloud_metadata_hostname",
    "resolve_and_validate_host",
    "validate_ip_address",
]
