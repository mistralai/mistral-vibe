from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, IPv6Address, ip_address

import pytest

from vibe.app_server.sandbox.network import BlockReason, NetworkPolicyEngine
from vibe.core.config.models import SandboxNetworkAccess
from vibe.core.sandbox import SandboxNetworkPolicy


def _engine(
    *,
    allow: tuple[str, ...] = (),
    deny: tuple[str, ...] = (),
    open_network: bool = False,
) -> NetworkPolicyEngine:
    async def no_lookup(host: str, port: int) -> list[IPv4Address | IPv6Address]:
        pytest.fail(f"Unexpected lookup of {host}:{port}")

    policy = SandboxNetworkPolicy(
        default=SandboxNetworkAccess.ALLOWED
        if open_network
        else SandboxNetworkAccess.BLOCKED,
        allow=allow,
        deny=deny,
        allow_localhost=False,
    )
    return NetworkPolicyEngine(policy, lookup=no_lookup)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule", "requested"),
    [
        ("Example.COM.", "EXAMPLE.com"),
        ("example.com", "example.com."),
        ("bücher.example", "xn--bcher-kva.example"),
        ("xn--bcher-kva.example", "BÜCHER.example"),
        ("faß.example", "xn--fa-hia.example"),
        ("[::1]", "0:0:0:0:0:0:0:1"),
        ("fe80::1", "fe80::1%eth0"),
    ],
)
async def test_rules_and_requests_use_the_same_host_name(
    rule: str, requested: str
) -> None:
    engine = _engine(deny=(rule,), open_network=True)
    assert (await engine.evaluate(requested, 443)).reason is BlockReason.DENIED


@pytest.mark.asyncio
async def test_unicode_host_uses_web_fetch_spelling_for_lookup() -> None:
    async def lookup(host: str, port: int) -> list[IPv4Address | IPv6Address]:
        assert host == "xn--fa-hia.example"
        return [IPv4Address("93.184.216.34")]

    policy = SandboxNetworkPolicy(
        default=SandboxNetworkAccess.BLOCKED,
        allow=("faß.example",),
        deny=(),
        allow_localhost=False,
    )
    engine = NetworkPolicyEngine(policy, lookup=lookup)
    assert (await engine.evaluate("faß.example", 443)).allowed
    assert (
        await engine.evaluate("fass.example", 443)
    ).reason is BlockReason.NOT_ALLOWED


@pytest.mark.parametrize(
    "host",
    [
        "",
        "😀.example",
        " ",
        ".",
        ".example.com",
        "api..example",
        "example.com..",
        "*",
        "**",
        "*.",
        "***.example.com",
        "*.*.example.com",
        "api-*.example.com",
        "*.example.com:443",
        "*.127.0.0.1",
        "**.127.1",
        "*.[::1]",
        "api?.example",
        "a b",
        "a\x00b",
        "user@host",
        "example.com:443",
        "[::1]:80",
        "https://example.com",
        "example.org/path",
        "10.0.0.0/8",
        "[example.org]",
        "[::1]suffix",
        "[::1",
        "fe80::1%",
        "fe80::1%ab%c",
        "a" * 64 + ".example",
    ],
)
@pytest.mark.asyncio
async def test_invalid_rules_raise_and_invalid_requests_do_not_resolve(
    host: str,
) -> None:
    with pytest.raises(ValueError):
        _engine(allow=(host,))
    with pytest.raises(ValueError):
        _engine(deny=(host,))
    decision = await _engine(open_network=True).evaluate(host, 443)
    assert decision.reason is BlockReason.INVALID_HOST
    assert not decision.addresses


@pytest.mark.asyncio
@pytest.mark.parametrize("pattern", ["*.example.com", "**.example.com"])
async def test_wildcards_are_rules_not_destinations(pattern: str) -> None:
    decision = await _engine(allow=(pattern,)).evaluate(pattern, 443)
    assert decision.reason is BlockReason.INVALID_HOST


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [-1, 0, 65536])
async def test_invalid_port_is_rejected_before_lookup(port: int) -> None:
    decision = await _engine(open_network=True).evaluate("example.org", port)
    assert not decision.allowed
    assert not decision.addresses


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host", ["127.1", "0177.0.0.1", "2130706433", "0x7f000001", "::ffff:127.0.0.1"]
)
async def test_equivalent_numeric_hosts_obey_the_ip_denylist(host: str) -> None:
    engine = _engine(allow=(host,), deny=("127.0.0.1",))
    assert (await engine.evaluate(host, 80)).reason is BlockReason.DENIED


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["8.8.8.8", "::ffff:8.8.8.8", "64:ff9b::8.8.8.8"])
async def test_embedded_addresses_share_denials_but_not_grants(rule: str) -> None:
    blocked = _engine(deny=(rule,), open_network=True)
    restricted = _engine(allow=(rule,))
    for literal in ("8.8.8.8", "::ffff:8.8.8.8", "64:ff9b::8.8.8.8"):
        assert (await blocked.evaluate(literal, 80)).reason is BlockReason.DENIED
        decision = await restricted.evaluate(literal, 80)
        assert decision.allowed == (literal == rule)
        if decision.allowed:
            assert decision.addresses == (ip_address(literal),)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "127.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "64:ff9b::10.0.0.1",
        "100.64.0.1",
        "224.0.0.1",
        "ff02::1",
        "64:ff9b:1::1",
        "::",
        "0.0.0.0",
    ],
)
async def test_default_allow_does_not_override_local_restrictions(host: str) -> None:
    assert not (await _engine(open_network=True).evaluate(host, 443)).allowed


@pytest.mark.asyncio
async def test_ipv6_scope_is_part_of_an_exact_grant() -> None:
    engine = _engine(allow=("fe80::1%en0",))
    decision = await engine.evaluate("[fe80::1%25en0]", 443)
    assert decision.addresses == (IPv6Address("fe80::1%en0"),)
    assert not (await engine.evaluate("fe80::1%en1", 443)).allowed
    assert not (await engine.evaluate("fe80::1", 443)).allowed


@pytest.mark.asyncio
async def test_resolution_has_a_deadline() -> None:
    async def pending(host: str, port: int) -> list[IPv4Address | IPv6Address]:
        await asyncio.Event().wait()
        return []

    policy = SandboxNetworkPolicy(
        default=SandboxNetworkAccess.ALLOWED, allow=(), deny=(), allow_localhost=False
    )
    engine = NetworkPolicyEngine(policy, lookup=pending, dns_timeout=0)
    assert (
        await engine.evaluate("example.org", 443)
    ).reason is BlockReason.LOOKUP_FAILED
