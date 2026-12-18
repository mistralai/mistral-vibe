from __future__ import annotations

import hashlib
from typing import Any

import pytest

from mistralai_vibe_local_harness.vibe import (
    _mcp_apps as local_apps,
    _mcp_models as local_models,
    _mcp_naming as local_naming,
)
from vibe.app_server import _mcp_naming as vibe_naming, _session_backend_port as port

_GAMMA = hashlib.sha256(b"configured\0gamma").hexdigest()[:8]


def _local(
    name: str,
    *,
    fp: str = "fp-1",
    transport: local_models.MCPTransportKind = "http",
    url: str | None = "https://mcp.example.test/v1",
) -> local_models.ResolvedMCPServerConfig:
    auth = local_models.MCPAuthorizationRef(name, fp, "static", "rev-1")
    return local_models.ResolvedMCPServerConfig(
        name=name, transport=transport, url=url, env={}, authorization=auth
    )


def test_naming_version_and_tool_config_name_parity():
    pairs = [("github", "list_issues"), ("my-srv", "search.docs"), ("a_b", "c-d")]
    assert vibe_naming.NAMING_VERSION == local_naming.NAMING_VERSION
    assert [vibe_naming.mcp_tool_config_name(s, t) for s, t in pairs] == [
        local_naming.mcp_tool_config_name(s, t) for s, t in pairs
    ]


@pytest.mark.parametrize(
    ("names", "claimed"),
    [
        (["github", "linear"], set()),
        (["my-api", "my_api"], set()),
        (["a-b", "a.b", "a_b", "123-srv", ""], set()),
        (["alpha", "beta"], {"mcp_alpha"}),
        (["my-api", "my_api"], {"mcp_my_api"}),
        (["gamma"], {"mcp_gamma", f"mcp_gamma_{_GAMMA}"}),
    ],
)
def test_group_names_parity(names, claimed):
    servers = [_local(name) for name in names]
    expected = local_naming._group_names(servers, set(claimed))
    assert vibe_naming._group_names(servers, set(claimed)) == expected
    assert vibe_naming._group_names(list(reversed(servers)), set(claimed)) == expected


def test_http_app_fingerprint_parity_and_non_http_rejection():
    cases = [
        _local("s1", url="https://a.example/mcp", fp="f1"),
        _local("s2", transport="streamable-http", url="https://b.example/mcp", fp="f2"),
    ]
    expected = [local_apps.mcp_app_fingerprint(s) for s in cases]
    assert [vibe_naming.mcp_app_fingerprint(s) for s in cases] == expected
    auth = port.MCPAuthorizationRef("s1", "f1", "static", "rev-1")
    rest: Any = (None, (), None, {}, auth, None, 10.0, 30.0, False, False, frozenset())
    vibe_srv = port.ResolvedMCPServerConfig(
        "s1", "http", "https://a.example/mcp", *rest
    )
    assert vibe_naming.mcp_app_fingerprint(vibe_srv) == expected[0]
    with pytest.raises(ValueError, match="non-HTTP"):
        vibe_naming.mcp_app_fingerprint(_local("s3", transport="stdio", url=None))
