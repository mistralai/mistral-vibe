"""Deterministic MCP naming and HTTP MCP App fingerprinting."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Final, Literal, Protocol

NAMING_VERSION: Final = "mistral.vibe.mcp-naming/v1"
_HTTP_TRANSPORTS: Final = frozenset({"http", "streamable-http"})
_NON_IDENTIFIER = re.compile(r"[^A-Za-z0-9_$]")


class _NamedServer(Protocol):
    @property
    def name(self) -> str: ...


class _AuthIdentity(Protocol):
    @property
    def server_fingerprint(self) -> str: ...


class MCPAppServer(Protocol):
    @property
    def transport(self) -> str: ...
    @property
    def url(self) -> str | None: ...
    @property
    def authorization(self) -> _AuthIdentity: ...


@dataclass(frozen=True, slots=True)
class TargetMcpAuthRequiredSignal:
    server_name: str
    reason: Literal["missing", "expired", "rejected", "invalid"]
    descriptor_revision: str
    observed_connection_revision: str | None = None


def mcp_tool_config_name(server_name: str, remote_name: str) -> str:
    return f"{server_name}_{remote_name}"


def group_names(servers: Sequence[_NamedServer], claimed: set[str]) -> dict[str, str]:
    cands = {s.name: f"mcp_{_NON_IDENTIFIER.sub('_', s.name) or '_'}" for s in servers}
    owners, result, used = Counter(cands.values()), {}, set(claimed)
    for srv in sorted(servers, key=lambda s: s.name):
        cand = cands[srv.name]
        if cand not in used and owners[cand] == 1:
            name = cand
        else:
            dig = hashlib.sha256(b"configured\0" + srv.name.encode()).hexdigest()
            for n in range(8, len(dig) + 1):
                if (name := f"{cand}_{dig[:n]}") not in used:
                    break
            else:
                raise ValueError("Unable to resolve deterministic MCP name collision")
        result[srv.name] = name
        used.add(name)
    return result


def mcp_app_fingerprint(server: MCPAppServer) -> str:
    if server.transport not in _HTTP_TRANSPORTS:
        raise ValueError(f"Unsupported non-HTTP MCP transport {server.transport!r}")
    data = {
        "transport": server.transport,
        "url": server.url,
        "authorization": server.authorization.server_fingerprint,
    }
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()
