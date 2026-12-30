from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum, auto
from ipaddress import IPv6Address

from vibe.app_server.sandbox.network._hosts import (
    Host,
    HostRules,
    is_loopback,
    is_public,
    parse_host,
    restriction_key,
    unscoped,
)
from vibe.core.config.models import SandboxNetworkAccess
from vibe.core.sandbox import SandboxNetworkPolicy
from vibe.core.tools.builtins.web_fetch import IPAddress

type HostLookup = Callable[[str, int], Awaitable[list[IPAddress]]]
_MAX_PORT = 65535


class BlockReason(StrEnum):
    INVALID_HOST = auto()
    DENIED = auto()
    NOT_ALLOWED = auto()
    NON_PUBLIC = auto()
    LOOKUP_FAILED = auto()


@dataclass(frozen=True, slots=True)
class NetworkDecision:
    host: str
    port: int
    addresses: tuple[IPAddress, ...] = ()
    reason: BlockReason | None = None

    @property
    def allowed(self) -> bool:
        return bool(self.addresses) and self.reason is None


class NetworkPolicyEngine:
    def __init__(
        self,
        policy: SandboxNetworkPolicy,
        *,
        lookup: HostLookup,
        dns_timeout: float = 2.0,
    ) -> None:
        self._lookup = lookup
        self._dns_timeout = dns_timeout
        self._default = policy.default
        self._allow_localhost = policy.allow_localhost
        self._allowed = HostRules(policy.allow)
        self._denied = HostRules(policy.deny)
        self._denied_ips = frozenset(
            restriction_key(host)
            for host in self._denied.exact
            if not isinstance(host, str)
            and not (isinstance(host, IPv6Address) and host.scope_id is not None)
        )

    def _is_denied(self, host: Host) -> bool:
        if host in self._denied.exact:
            return True
        if isinstance(host, str):
            return self._denied.matches_pattern(host)
        return restriction_key(host) in self._denied_ips

    def _has_grant(self, host: Host) -> bool:
        if host in self._allowed.exact:
            return True
        if isinstance(host, str):
            return not is_loopback(host) and self._allowed.matches_pattern(host)
        return unscoped(host) in self._allowed.exact

    def _blocked(self, host: Host) -> BlockReason | None:
        if self._is_denied(host):
            return BlockReason.DENIED
        if self._has_grant(host):
            return None
        if is_loopback(host):
            return None if self._allow_localhost else BlockReason.NOT_ALLOWED
        if self._default is SandboxNetworkAccess.BLOCKED:
            return BlockReason.NOT_ALLOWED
        if not isinstance(host, str) and not is_public(host):
            return BlockReason.NON_PUBLIC
        return None

    async def evaluate(self, host: str, port: int) -> NetworkDecision:
        """Return the only addresses a direct connection may use, without another lookup."""
        if not 0 < port <= _MAX_PORT:
            return NetworkDecision(host, port, reason=BlockReason.INVALID_HOST)
        try:
            target = parse_host(host)
        except ValueError:
            return NetworkDecision(host, port, reason=BlockReason.INVALID_HOST)
        if reason := self._blocked(target):
            return NetworkDecision(str(target), port, reason=reason)
        if not isinstance(target, str):
            return NetworkDecision(str(target), port, addresses=(target,))
        return await self._resolve(target, port)

    async def _resolve(self, target: str, port: int) -> NetworkDecision:
        try:
            answers = await asyncio.wait_for(
                self._lookup(target, port), self._dns_timeout
            )
        except OSError:
            answers = []
        if not answers:
            return NetworkDecision(target, port, reason=BlockReason.LOOKUP_FAILED)
        if any(self._is_denied(ip) for ip in answers):
            return NetworkDecision(target, port, reason=BlockReason.DENIED)
        if target == "localhost":
            if not all(is_loopback(ip) for ip in answers):
                return NetworkDecision(target, port, reason=BlockReason.NOT_ALLOWED)
        elif not all(is_public(ip) for ip in answers):
            return NetworkDecision(target, port, reason=BlockReason.NON_PUBLIC)
        return NetworkDecision(target, port, addresses=tuple(answers))
