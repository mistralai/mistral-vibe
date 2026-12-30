from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, IPv6Network
import re

import httpx2

from vibe.core.tools.builtins.web_fetch import IPAddress, parse_ip_literal

_MAX_HOST_LENGTH = 253
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_SCOPE = re.compile(r"[a-zA-Z0-9_.-]+")
_NAT64 = IPv6Network("64:ff9b::/96")
_LOCAL_NAT64 = IPv6Network("64:ff9b:1::/48")

type Host = str | IPAddress


def parse_host(raw: str) -> Host:
    """Parse an exact host, never a URL, port or pattern."""
    if not raw or raw != raw.strip() or len(raw) > _MAX_HOST_LENGTH + 1:
        raise ValueError("Expected an exact hostname or IP address")
    if ":" in raw:
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1].replace("%25", "%", 1)
        address = IPv6Address(raw)
        if address.scope_id is not None and not _SCOPE.fullmatch(address.scope_id):
            raise ValueError("Invalid IPv6 scope")
        return address

    if not raw.isascii():
        try:
            raw = httpx2.URL(host=raw).raw_host.decode("ascii")
        except httpx2.InvalidURL as error:
            raise ValueError("Invalid hostname") from error
    name = raw.lower().removesuffix(".")
    if len(name) > _MAX_HOST_LENGTH or not all(
        _LABEL.fullmatch(label) for label in name.split(".")
    ):
        raise ValueError("Invalid hostname")
    # Use the same numeric IPv4 spellings as local web fetch, including short forms.
    return parse_ip_literal(name) or name


class HostRules:
    def __init__(self, rules: tuple[str, ...]) -> None:
        exact: set[Host] = set()
        suffixes: set[str] = set()
        wildcard_roots: set[str] = set()
        for rule in rules:
            if not rule.startswith(("*.", "**.")):
                exact.add(parse_host(rule))
                continue
            prefix, _, suffix = rule.partition(".")
            domain = parse_host(suffix)
            if not isinstance(domain, str):
                raise ValueError("Wildcards require a domain name")
            suffixes.add(f".{domain}")
            if prefix == "**":
                wildcard_roots.add(domain)
        self.exact = frozenset(exact)
        self._suffixes = tuple(suffixes)
        self._wildcard_roots = frozenset(wildcard_roots)

    def matches_pattern(self, host: str) -> bool:
        return host in self._wildcard_roots or host.endswith(self._suffixes)


def unscoped(address: IPAddress) -> IPAddress:
    if isinstance(address, IPv6Address) and address.scope_id is not None:
        return IPv6Address(address.packed)
    return address


def restriction_key(address: IPAddress) -> IPAddress:
    """Share IP denials across translated addresses, never grants."""
    if isinstance(address, IPv4Address):
        return address
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64:
        return IPv4Address(address.packed[-4:])
    return unscoped(address)


def is_loopback(host: Host) -> bool:
    if isinstance(host, str):
        return host == "localhost"
    if isinstance(host, IPv6Address) and host.ipv4_mapped is not None:
        return host.ipv4_mapped.is_loopback
    return host.is_loopback


def is_public(address: IPAddress) -> bool:
    ip = restriction_key(address)
    # Python before 3.12.4 classified 6to4 as globally reachable.
    if isinstance(ip, IPv6Address) and (
        ip.sixtofour is not None or ip in _LOCAL_NAT64 or ip.is_site_local
    ):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved
