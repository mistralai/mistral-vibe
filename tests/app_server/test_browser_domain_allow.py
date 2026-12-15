"""Tests for ``config/browser_domains/allow`` host endpoint."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
import tomllib
from typing import Any, cast

import pytest
import tomli_w

from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    SERVER_METHODS,
    AppServerResponseError,
    BrowserDomainAllowResponse,
    ClientInfo,
    Notification,
    ProtocolErrorCode,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import VibeConfigSchema
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.managed_config_cache import (
    managed_config_cache_key,
    store_cached_managed_config,
)


class _RecordingHost:
    def __init__(self) -> None:
        self.reloads = 0

    async def reload_config_files(self) -> None:
        self.reloads += 1

    async def config_rules_revoked(self, rules: Any) -> None:
        self.reloads += 1


def _handler(
    services: ProcessServices,
    *,
    open_sessions: OpenSessions | None = None,
    config_changes: ConfigChanges | None = None,
) -> HostRequestHandler:
    return HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=services.org_config,
        worktrees=services.worktrees,
        experiments=services.experiments,
        model_catalog=services.model_catalog,
        session_configs=services.session_configs,
        open_sessions=open_sessions,
        config_changes=config_changes,
    )


async def _connect(process: HarnessProcess) -> AppServerClient:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    await client.initialize(ClientInfo(name="browser-domain-test", version="1"))
    await client.notify("initialized")
    return client


async def _next_config_changed(incoming: AsyncIterator[object]) -> Notification:
    async def wait() -> Notification:
        async for message in incoming:
            if isinstance(message, Notification) and message.method == "config/changed":
                return message
        raise AssertionError("Connection closed before config/changed")

    return await asyncio.wait_for(wait(), timeout=2)


@pytest.mark.asyncio
async def test_config_browser_domains_allow_persists_canonical_origins_and_reloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    assert "config/browser_domains/allow" in SERVER_METHODS
    vibe_home = tmp_path / ".vibe"
    vibe_home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))

    open_sessions = OpenSessions()
    host = _RecordingHost()
    open_sessions.register(cast(Any, host))
    changes = ConfigChanges()
    seen_changes = 0

    def _inc() -> None:
        nonlocal seen_changes
        seen_changes += 1

    unsubscribe = changes.subscribe(_inc)
    handler = _handler(
        process_services, open_sessions=open_sessions, config_changes=changes
    )
    try:
        # 1. Invalid / malformed / credential / port-0 / bidi origins are rejected.
        for bad in (
            "",
            "   ",
            "javascript:alert(1)",
            "https://user:pass@example.com/",
            "https://example.com:0/",
            "https://example\u202e.com/",
        ):
            rejected = cast(
                BrowserDomainAllowResponse,
                (
                    await handler.dispatch(
                        "config/browser_domains/allow", {"origin": bad}
                    )
                ).response,
            )
            assert rejected.rejected is True
            assert rejected.added is False
        assert host.reloads == 0

        # 2. Leading www. folds to canonical origin, writes allowlist_extra, and reloads.
        first = cast(
            BrowserDomainAllowResponse,
            (
                await handler.dispatch(
                    "config/browser_domains/allow",
                    {"origin": "https://WWW.Example.com:443/article"},
                )
            ).response,
        )
        assert first.rejected is False
        assert first.origin == "https://example.com"
        assert first.added is True
        assert first.failures == []
        assert host.reloads == 1
        assert seen_changes == 1

        # 3. Duplicate (apex or www.) is idempotent and does not trigger extra reloads.
        second = cast(
            BrowserDomainAllowResponse,
            (
                await handler.dispatch(
                    "config/browser_domains/allow", {"origin": "https://example.com"}
                )
            ).response,
        )
        assert second.origin == "https://example.com"
        assert second.added is False
        assert host.reloads == 1
        assert seen_changes == 1

        # 4. Non-default ports, non-foldable www. suffixes, and IPv6 stay exact.
        port_resp = cast(
            BrowserDomainAllowResponse,
            (
                await handler.dispatch(
                    "config/browser_domains/allow",
                    {"origin": "https://www.example.com:8443/path"},
                )
            ).response,
        )
        assert port_resp.origin == "https://example.com:8443"
        assert port_resp.added is True

        gh_resp = cast(
            BrowserDomainAllowResponse,
            (
                await handler.dispatch(
                    "config/browser_domains/allow", {"origin": "https://www.github.io/"}
                )
            ).response,
        )
        assert gh_resp.origin == "https://www.github.io"
        assert gh_resp.added is True

        ipv6 = cast(
            BrowserDomainAllowResponse,
            (
                await handler.dispatch(
                    "config/browser_domains/allow", {"origin": "http://[::1]:3000/app"}
                )
            ).response,
        )
        assert ipv6.origin == "http://[::1]:3000"
        assert ipv6.added is True

        persisted = tomllib.loads(
            (vibe_home / "config.toml").read_text(encoding="utf-8")
        )
        assert persisted["tools"]["browser"]["allowlist_extra"] == [
            "http://[::1]:3000",
            "https://example.com",
            "https://example.com:8443",
            "https://www.github.io",
        ]
    finally:
        unsubscribe()


@pytest.mark.asyncio
async def test_config_browser_domains_allow_respects_locks_never_malformed_and_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    vibe_home = tmp_path / ".vibe"
    vibe_home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    config_file = vibe_home / "config.toml"

    open_sessions = OpenSessions()
    host = _RecordingHost()
    open_sessions.register(cast(Any, host))

    # 1. User permission = "never" rejects without mutating config.
    config_file.write_text(
        tomli_w.dumps({"tools": {"browser": {"permission": "never"}}}), encoding="utf-8"
    )
    handler = _handler(process_services, open_sessions=open_sessions)
    never_resp = cast(
        BrowserDomainAllowResponse,
        (
            await handler.dispatch(
                "config/browser_domains/allow", {"origin": "https://example.com"}
            )
        ).response,
    )
    assert never_resp.rejected is True
    assert never_resp.added is False
    assert host.reloads == 0

    # 2. Malformed existing allowlist_extra (string / non-list) rejects without corruption.
    for bad_toml in (
        '[tools.browser]\nallowlist_extra = "https://keep.example"\n',
        "[tools.browser]\nallowlist_extra = [123]\n",
        '[tools]\nbrowser = "ask"\n',
    ):
        config_file.write_text(bad_toml, encoding="utf-8")
        malformed_resp = cast(
            BrowserDomainAllowResponse,
            (
                await handler.dispatch(
                    "config/browser_domains/allow", {"origin": "https://example.com"}
                )
            ).response,
        )
        assert malformed_resp.rejected is True
        assert malformed_resp.added is False
        assert config_file.read_text(encoding="utf-8") == bad_toml
    assert host.reloads == 0

    # 3. Write failure surfaces failures without claiming added or reloading
    #    (monkeypatched so it works identically under root Linux CI and Windows).
    config_file.write_text("", encoding="utf-8")

    def _deny_write(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError(13, "Permission denied", str(config_file))

    monkeypatch.setattr(
        "vibe.core.config.layers._base.tempfile.NamedTemporaryFile", _deny_write
    )
    ro_resp = cast(
        BrowserDomainAllowResponse,
        (
            await handler.dispatch(
                "config/browser_domains/allow", {"origin": "https://example.com"}
            )
        ).response,
    )
    assert ro_resp.added is False
    assert ro_resp.failures
    assert host.reloads == 0


@pytest.mark.asyncio
async def test_config_browser_domains_allow_rejects_when_org_admin_enforces_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    vibe_home = tmp_path / ".vibe"
    vibe_home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    (vibe_home / "config.toml").write_text("", encoding="utf-8")
    store_cached_managed_config(
        managed_config_cache_key(VibeConfigSchema()),
        '[tools.browser]\nallowlist = ["https://corp.example"]\n',
    )
    open_sessions = OpenSessions()
    host = _RecordingHost()
    open_sessions.register(cast(Any, host))
    handler = _handler(process_services, open_sessions=open_sessions)

    locked_resp = cast(
        BrowserDomainAllowResponse,
        (
            await handler.dispatch(
                "config/browser_domains/allow", {"origin": "https://example.com"}
            )
        ).response,
    )
    assert locked_resp.rejected is True
    assert locked_resp.added is False
    assert host.reloads == 0


@pytest.mark.asyncio
async def test_config_browser_domains_allow_over_wire_and_invalid_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    vibe_home = tmp_path / ".vibe"
    vibe_home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    process = HarnessProcess(services=process_services)
    client = await _connect(process)
    incoming = client.incoming()
    try:
        await client.request("config/subscribe", {})

        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("config/browser_domains/allow", {"wrong": 1})
        assert exc_info.value.error.code == ProtocolErrorCode.INVALID_PARAMS

        raw = await client.request(
            "config/browser_domains/allow", {"origin": "https://www.mistral.ai/news"}
        )
        assert raw["origin"] == "https://mistral.ai"
        assert raw["added"] is True
        assert raw["rejected"] is False
        await _next_config_changed(incoming)
    finally:
        await incoming.aclose()
        await client.close()
        await process.close()
