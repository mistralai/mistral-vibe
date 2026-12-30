# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""Transports for the Runtime's outbound HTTP connections.

HTTPX2 applies the proxy settings of the environment only to the transports it
builds itself. A client that needs its own transport, for example to set socket
options, gets the same routing from ``env_proxy_transport``. Its ``NO_PROXY``
rules also accept CIDR ranges and ports.
"""

from collections.abc import Callable, Mapping, Sequence
from functools import cache
import ipaddress
import socket
import ssl
import threading
import time
from typing import TypedDict, Unpack
from urllib.parse import urlparse, urlsplit
from urllib.request import getproxies, getproxies_environment

import httpx2

type SocketOption = tuple[int, int, int]


class TransportOptions(TypedDict, total=False):
    verify: ssl.SSLContext
    limits: httpx2.Limits
    socket_options: Sequence[SocketOption]


def env_proxy_transport(
    *, proxies: Mapping[str, str] | None = None, **options: Unpack[TransportOptions]
) -> httpx2.AsyncBaseTransport:
    """A transport that sends each request through the proxy the environment
    sets, or through ``proxies``, read the way ``getproxies`` reports them.
    """
    proxy_info = getproxies() if proxies is None else proxies
    routes = {
        scheme: proxy_url
        for scheme in ("http", "https", "all")
        if (proxy_url := _normalize_proxy_url(proxy_info.get(scheme)))
    }
    if not routes:
        return httpx2.AsyncHTTPTransport(trust_env=False, **options)
    no_proxy = tuple(
        part.strip() for part in proxy_info.get("no", "").split(",") if part.strip()
    )
    return _EnvProxyTransport(routes, no_proxy, **options)


def egress_proxy_transport(
    *, proxy_url: str, **options: Unpack[TransportOptions]
) -> httpx2.AsyncBaseTransport:
    """A transport that sends every request through the egress proxy ``proxy_url``.

    It reads no proxy variable of the environment and has no direct route: a
    ``NO_PROXY`` rule or a scheme the proxy does not route never connects straight
    to the server. Pass the TLS context in ``verify``, as the transport reads no
    ``SSL_CERT_FILE`` itself.
    """
    return httpx2.AsyncHTTPTransport(
        proxy=checked_egress_proxy_url(proxy_url), trust_env=False, **options
    )


def checked_egress_proxy_url(proxy_url: str) -> str:
    """``proxy_url`` when it names an ``http`` or ``https`` proxy host, else ValueError."""
    try:
        parts = urlsplit(proxy_url)
        names_a_proxy = (
            parts.scheme in _EGRESS_PROXY_SCHEMES
            and bool(parts.hostname)
            and parts.port != 0
        )
    except ValueError:
        names_a_proxy = False
    if (
        not names_a_proxy
        or proxy_url != proxy_url.strip()
        or not proxy_url.isprintable()
    ):
        raise ValueError("egress proxy URL is invalid")
    return proxy_url


_EGRESS_PROXY_SCHEMES = frozenset({"http", "https"})


def proxy_settings(*, ttl_seconds: float | None = None) -> dict[str, str]:
    """What ``getproxies`` reports, without its slow system lookup on every call.

    The environment is read on every call, as it is cheap to read. Any proxy
    variable set there, even ``NO_PROXY`` alone, replaces the system's settings,
    as it does for ``getproxies``. Without one, ``getproxies`` asks the system
    (on macOS, its network configuration), so that answer is reused for
    ``ttl_seconds`` (defaults to ``_SYSTEM_PROXIES_TTL_S``).
    """
    if getproxies_environment():
        return getproxies()
    return _system_proxies.read(
        ttl_seconds=_SYSTEM_PROXIES_TTL_S if ttl_seconds is None else ttl_seconds
    )


# Long enough that a VPN or proxy switch reaches model calls within a minute.
_SYSTEM_PROXIES_TTL_S = 60.0


class _SystemProxies:
    # The wall clock, as the monotonic one stops while a Mac sleeps, and the
    # network often changes across a sleep. A wall clock can step backwards:
    # an answer from the future is read again rather than trusted.
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._fetched_at: float | None = None
        self._proxies: dict[str, str] = {}

    def read(self, *, ttl_seconds: float | None = None) -> dict[str, str]:
        effective_ttl = _SYSTEM_PROXIES_TTL_S if ttl_seconds is None else ttl_seconds
        now = self._clock()
        with self._lock:
            if (
                self._fetched_at is not None
                and 0 <= now - self._fetched_at < effective_ttl
            ):
                return self._proxies
        proxies = getproxies()
        with self._lock:
            self._proxies = proxies
            self._fetched_at = now
        return proxies


_system_proxies = _SystemProxies()


@cache
def keepalive_socket_options(
    *,
    idle_seconds: int | None = None,
    interval_seconds: int | None = None,
    probes: int | None = None,
) -> tuple[SocketOption, ...]:
    """TCP keepalive options that close a connection whose peer stopped answering.

    After a network change or a system sleep, a connection can stop receiving
    packets without a reset, and a read on it waits for its full timeout. With
    these options the operating system probes the connection after ``idle_seconds``
    without traffic, and closes it after ``probes`` probes ``interval_seconds``
    apart that get no answer. A peer that is alive answers the probes, however
    long its response takes.

    Platforms name these options differently and can reject one of them. HTTPX2
    sets the options after it connects, and a rejected option fails the
    connection, so only the options that a new socket accepts are returned.
    """
    idle = _KEEPALIVE_IDLE_S if idle_seconds is None else idle_seconds
    interval = _KEEPALIVE_INTERVAL_S if interval_seconds is None else interval_seconds
    count = _KEEPALIVE_PROBES if probes is None else probes
    candidates: list[SocketOption] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    for name, value in (
        ("TCP_KEEPIDLE", idle),
        ("TCP_KEEPALIVE", idle),
        ("TCP_KEEPINTVL", interval),
        ("TCP_KEEPCNT", count),
    ):
        if (option := getattr(socket, name, None)) is not None:
            candidates.append((socket.IPPROTO_TCP, option, value))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        return tuple(option for option in candidates if _accepts(probe, option))


_KEEPALIVE_IDLE_S = 30
_KEEPALIVE_INTERVAL_S = 10
_KEEPALIVE_PROBES = 3


def _accepts(probe: socket.socket, option: SocketOption) -> bool:
    try:
        probe.setsockopt(*option)
    except OSError:
        return False
    return True


class _EnvProxyTransport(httpx2.AsyncBaseTransport):
    def __init__(
        self,
        proxies: dict[str, str],
        no_proxy: tuple[str, ...],
        **options: Unpack[TransportOptions],
    ) -> None:
        self._no_proxy = no_proxy
        self._direct = httpx2.AsyncHTTPTransport(trust_env=False, **options)
        self._proxies = {
            scheme: httpx2.AsyncHTTPTransport(proxy=proxy, trust_env=False, **options)
            for scheme, proxy in proxies.items()
        }

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if _should_bypass_proxy(request.url, self._no_proxy):
            return await self._direct.handle_async_request(request)
        transport = self._proxies.get(request.url.scheme) or self._proxies.get("all")
        return await (transport or self._direct).handle_async_request(request)

    async def aclose(self) -> None:
        transports = [self._direct, *self._proxies.values()]
        for transport in dict.fromkeys(transports):
            await transport.aclose()


def _normalize_proxy_url(value: str | None) -> str | None:
    if value is None or not (value := value.strip()):
        return None
    if "://" in value:
        return value
    return f"http://{value}"


def _should_bypass_proxy(url: httpx2.URL, no_proxy: tuple[str, ...]) -> bool:
    host = url.host
    if host is None:
        return False
    host = host.strip("[]").lower()
    port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    return any(
        _no_proxy_rule_matches(rule.lower(), host, url.scheme, port)
        for rule in no_proxy
    )


def _no_proxy_rule_matches(rule: str, host: str, scheme: str, port: int | None) -> bool:
    if rule == "*":
        return True
    if (matches := _ip_network_rule_matches(rule, host)) is not None:
        return matches
    parsed_rule = _parse_no_proxy_host_rule(rule, scheme)
    if parsed_rule is None:
        return False
    rule, rule_port = parsed_rule
    if rule_port is not None and rule_port != port:
        return False
    if (matches := _ip_literal_rule_matches(rule, host)) is not None:
        return matches
    return _host_rule_matches(rule, host)


def _ip_network_rule_matches(rule: str, host: str) -> bool | None:
    try:
        network = ipaddress.ip_network(rule.strip("[]"), strict=False)
    except ValueError:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip in network


def _ip_literal_rule_matches(rule: str, host: str) -> bool | None:
    try:
        rule_ip = ipaddress.ip_address(rule)
    except ValueError:
        return None
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return host_ip == rule_ip


def _host_rule_matches(rule: str, host: str) -> bool:
    if rule.startswith("."):
        return host.endswith(rule)
    return host == rule or host.endswith(f".{rule}")


def _parse_no_proxy_host_rule(rule: str, scheme: str) -> tuple[str, int | None] | None:
    port: int | None = None
    if "://" in rule:
        parsed = urlparse(rule)
        if parsed.scheme and parsed.scheme != scheme:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        rule = parsed.hostname or ""
    elif rule.startswith("["):
        parsed = urlparse(f"//{rule}")
        try:
            port = parsed.port
        except ValueError:
            return None
        rule = parsed.hostname or rule
    elif rule.count(":") == 1:
        rule_host, _, raw_rule_port = rule.partition(":")
        if raw_rule_port.isdigit():
            rule = rule_host
            port = int(raw_rule_port)
    if not rule:
        return None
    return rule, port


__all__ = [
    "SocketOption",
    "TransportOptions",
    "checked_egress_proxy_url",
    "egress_proxy_transport",
    "env_proxy_transport",
    "keepalive_socket_options",
    "proxy_settings",
]
