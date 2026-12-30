from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
import socket

import pytest

from vibe.app_server.sandbox.network import BlockReason, NetworkPolicyEngine
from vibe.core.config.models import (
    SandboxConfig,
    SandboxNetworkAccess,
    SandboxNetworkConfig,
)
from vibe.core.sandbox import (
    SandboxContext,
    SandboxNetworkPolicy,
    resolve_sandbox_policy,
)

pytestmark = pytest.mark.asyncio

HOST = "api.example.test"
PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:4700:4700::1111"


def _policy(
    *,
    default: SandboxNetworkAccess = SandboxNetworkAccess.BLOCKED,
    allow: tuple[str, ...] = (),
    deny: tuple[str, ...] = (),
    allow_localhost: bool = False,
) -> SandboxNetworkPolicy:
    return SandboxNetworkPolicy(
        default=default, allow=allow, deny=deny, allow_localhost=allow_localhost
    )


async def _no_lookup(host: str, port: int) -> list[IPv4Address | IPv6Address]:
    pytest.fail(f"Unexpected DNS lookup for {host}:{port}")


class FakeLookup:
    def __init__(self, *answers: str, error: BaseException | None = None) -> None:
        self.answers = answers
        self.error = error
        self.queries: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> list[IPv4Address | IPv6Address]:
        self.queries.append((host, port))
        if self.error is not None:
            raise self.error
        return [ip_address(answer) for answer in self.answers]


async def test_effective_sandbox_lists_accept_domain_wildcards(tmp_path: Path) -> None:
    context = SandboxContext(
        project_roots=(tmp_path,),
        home=tmp_path,
        tmpdir=None,
        vibe_home=tmp_path / ".vibe",
    )
    config = SandboxConfig(
        network=SandboxNetworkConfig(allow=["pypi.org", "*.pythonhosted.org"])
    )
    policy = resolve_sandbox_policy(config, context=context, layers=[])
    engine = NetworkPolicyEngine(policy.network, lookup=FakeLookup(PUBLIC_V4))

    assert (await engine.evaluate("pypi.org", 443)).allowed
    assert (await engine.evaluate("files.pythonhosted.org", 443)).allowed
    assert not (await engine.evaluate("other.pypi.org", 443)).allowed

    invalid = SandboxConfig(network=SandboxNetworkConfig(deny=["api-*.pypi.org"]))
    policy = resolve_sandbox_policy(invalid, context=context, layers=[])
    with pytest.raises(ValueError):
        NetworkPolicyEngine(policy.network, lookup=_no_lookup)


@pytest.mark.parametrize(
    ("rule", "host"),
    [
        ("*.example.test", HOST),
        ("*.EXAMPLE.test.", "deep.api.example.test"),
        ("**.example.test", "example.test"),
        ("**.example.test", "deep.api.example.test"),
        ("*.faß.example", "api.xn--fa-hia.example"),
    ],
)
async def test_domain_wildcards_check_the_requested_host(rule: str, host: str) -> None:
    lookup = FakeLookup(PUBLIC_V4)
    engine = NetworkPolicyEngine(_policy(allow=(rule,)), lookup=lookup)
    assert (await engine.evaluate(host, 443)).allowed
    assert lookup.queries == [(host, 443)]

    denied = _policy(allow=(host,), deny=(rule,))
    engine = NetworkPolicyEngine(denied, lookup=_no_lookup)
    assert (await engine.evaluate(host, 443)).reason is BlockReason.DENIED


async def test_mixed_wildcards_only_include_explicit_parent_domains() -> None:
    policy = _policy(allow=("*.example.test", "**.other.test"))
    engine = NetworkPolicyEngine(policy, lookup=FakeLookup(PUBLIC_V4))

    assert not (await engine.evaluate("example.test", 443)).allowed
    assert (await engine.evaluate("api.example.test", 443)).allowed
    assert (await engine.evaluate("other.test", 443)).allowed
    assert (await engine.evaluate("api.other.test", 443)).allowed


async def test_wildcard_grant_still_checks_resolved_addresses() -> None:
    policy = _policy(allow=("*.example.test",))
    engine = NetworkPolicyEngine(policy, lookup=FakeLookup(PUBLIC_V4, "10.0.0.1"))
    assert (await engine.evaluate(HOST, 443)).reason is BlockReason.NON_PUBLIC


@pytest.mark.parametrize(
    ("host", "policy"),
    [
        ("example.test", _policy(allow=("*.example.test",))),
        ("notexample.test", _policy(allow=("**.example.test",))),
        ("example.test.other", _policy(allow=("*.example.test",))),
        (HOST, _policy()),
        (PUBLIC_V4, _policy()),
        ("localhost", _policy()),
        ("localhost", _policy(allow=("**.localhost",))),
        ("sub.api.example.test", _policy(allow=(HOST,))),
        (HOST, _policy(allow=(PUBLIC_V4,))),
    ],
)
async def test_unapproved_destinations_are_blocked_before_dns(
    host: str, policy: SandboxNetworkPolicy
) -> None:
    decision = await NetworkPolicyEngine(policy, lookup=_no_lookup).evaluate(host, 443)

    assert not decision.allowed
    assert decision.reason is BlockReason.NOT_ALLOWED
    assert decision.addresses == ()


@pytest.mark.parametrize(
    ("host", "policy"),
    [
        (HOST, _policy(allow=(HOST,), deny=(HOST,))),
        (HOST, _policy(allow=("**.example.test",), deny=(HOST,))),
        (HOST, _policy(default=SandboxNetworkAccess.ALLOWED, deny=(HOST,))),
        ("localhost", _policy(allow_localhost=True, deny=("localhost",))),
        ("localhost", _policy(allow_localhost=True, deny=("**.localhost",))),
        ("::1", _policy(allow_localhost=True, deny=("::1",))),
    ],
)
async def test_deny_overrides_grants_before_dns(
    host: str, policy: SandboxNetworkPolicy
) -> None:
    decision = await NetworkPolicyEngine(policy, lookup=_no_lookup).evaluate(host, 443)

    assert not decision.allowed
    assert decision.reason is BlockReason.DENIED
    assert decision.addresses == ()


@pytest.mark.parametrize(
    "policy", [_policy(allow=(HOST,)), _policy(default=SandboxNetworkAccess.ALLOWED)]
)
async def test_approved_name_returns_all_public_addresses(
    policy: SandboxNetworkPolicy,
) -> None:
    lookup = FakeLookup(PUBLIC_V4, PUBLIC_V6)
    decision = await NetworkPolicyEngine(policy, lookup=lookup).evaluate(HOST, 8443)

    assert lookup.queries == [(HOST, 8443)]
    assert decision.allowed
    assert decision.reason is None
    assert decision.host == HOST
    assert decision.port == 8443
    assert decision.addresses == (IPv4Address(PUBLIC_V4), IPv6Address(PUBLIC_V6))


@pytest.mark.parametrize(("host", "port"), [(PUBLIC_V4, 1), (PUBLIC_V6, 65535)])
async def test_default_allow_returns_public_literals_without_lookup(
    host: str, port: int
) -> None:
    policy = _policy(default=SandboxNetworkAccess.ALLOWED)
    decision = await NetworkPolicyEngine(policy, lookup=_no_lookup).evaluate(host, port)

    assert decision.allowed
    assert decision.port == port
    assert decision.addresses == (ip_address(host),)


@pytest.mark.parametrize(
    ("host", "first", "denied"),
    [(HOST, PUBLIC_V4, PUBLIC_V6), ("localhost", "127.0.0.1", "::1")],
)
async def test_one_denied_ip_blocks_the_entire_answer(
    host: str, first: str, denied: str
) -> None:
    policy = _policy(allow=(HOST,), deny=(denied,), allow_localhost=True)
    engine = NetworkPolicyEngine(policy, lookup=FakeLookup(first, denied))

    decision = await engine.evaluate(host, 443)

    assert not decision.allowed
    assert decision.reason is BlockReason.DENIED
    assert decision.addresses == ()


@pytest.mark.parametrize(
    "answers",
    [(PUBLIC_V4, "10.0.0.1"), ("fd00::1",), ("169.254.1.2",), ("127.0.0.1",), ("::1",)],
)
async def test_literal_grants_and_localhost_do_not_extend_to_dns_answers(
    answers: tuple[str, ...],
) -> None:
    policy = _policy(allow=(HOST, "10.0.0.1"), allow_localhost=True)
    engine = NetworkPolicyEngine(policy, lookup=FakeLookup(*answers))

    decision = await engine.evaluate(HOST, 443)

    assert not decision.allowed
    assert decision.reason is BlockReason.NON_PUBLIC
    assert decision.addresses == ()


@pytest.mark.parametrize("address", ["2002:a00:1::1", "2002:808:808::1"])
async def test_6to4_is_not_public_for_literals_or_dns_answers(address: str) -> None:
    policy = _policy(default=SandboxNetworkAccess.ALLOWED)
    engine = NetworkPolicyEngine(policy, lookup=FakeLookup(PUBLIC_V4, address))

    for host in (address, HOST):
        decision = await engine.evaluate(host, 443)
        assert decision.reason is BlockReason.NON_PUBLIC
        assert decision.addresses == ()


@pytest.mark.parametrize("host", [PUBLIC_V4, "10.0.0.1", "fd00::1", "127.0.0.1", "::1"])
async def test_exact_literal_grant_works_without_dns(host: str) -> None:
    engine = NetworkPolicyEngine(_policy(allow=(host,)), lookup=_no_lookup)

    decision = await engine.evaluate(host, 443)

    assert decision.allowed
    assert decision.reason is None
    assert decision.addresses == (ip_address(host),)


async def test_default_allow_and_localhost_do_not_grant_other_private_ips() -> None:
    policy = _policy(
        default=SandboxNetworkAccess.ALLOWED, allow=("10.0.0.1",), allow_localhost=True
    )
    decision = await NetworkPolicyEngine(policy, lookup=_no_lookup).evaluate(
        "10.0.0.2", 443
    )

    assert not decision.allowed
    assert decision.reason is BlockReason.NON_PUBLIC
    assert decision.addresses == ()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
async def test_localhost_switch_grants_literal_loopback_without_dns(host: str) -> None:
    engine = NetworkPolicyEngine(_policy(allow_localhost=True), lookup=_no_lookup)

    decision = await engine.evaluate(host, 443)

    assert decision.allowed
    assert decision.reason is None
    assert decision.addresses == (ip_address(host),)


@pytest.mark.parametrize(
    "policy", [_policy(allow_localhost=True), _policy(allow=("localhost",))]
)
async def test_localhost_grants_only_approve_loopback_answers(
    policy: SandboxNetworkPolicy,
) -> None:
    lookup = FakeLookup("127.0.0.1", "::1")
    decision = await NetworkPolicyEngine(policy, lookup=lookup).evaluate(
        "localhost", 8080
    )

    assert lookup.queries == [("localhost", 8080)]
    assert decision.allowed
    assert decision.reason is None
    assert decision.addresses == (IPv4Address("127.0.0.1"), IPv6Address("::1"))

    for answers in [(PUBLIC_V4,), ("::1", PUBLIC_V4)]:
        engine = NetworkPolicyEngine(policy, lookup=FakeLookup(*answers))
        blocked = await engine.evaluate("localhost", 8080)
        assert not blocked.allowed
        assert blocked.reason is BlockReason.NOT_ALLOWED
        assert blocked.addresses == ()


@pytest.mark.parametrize("error", [socket.gaierror(), TimeoutError(), None])
async def test_lookup_error_timeout_or_empty_answer_fails_closed(
    error: OSError | None,
) -> None:
    engine = NetworkPolicyEngine(_policy(allow=(HOST,)), lookup=FakeLookup(error=error))

    decision = await engine.evaluate(HOST, 443)

    assert not decision.allowed
    assert decision.reason is BlockReason.LOOKUP_FAILED
    assert decision.addresses == ()


async def test_lookup_cancellation_propagates() -> None:
    lookup = FakeLookup(error=asyncio.CancelledError())
    engine = NetworkPolicyEngine(_policy(allow=(HOST,)), lookup=lookup)

    with pytest.raises(asyncio.CancelledError):
        await engine.evaluate(HOST, 443)
