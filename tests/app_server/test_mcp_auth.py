from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import gc
import time
from unittest.mock import AsyncMock, patch

import httpx
import keyring
from keyring.backend import KeyringBackend
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
import pytest
import respx

from vibe.app_server import _mcp_auth
from vibe.app_server._mcp_auth import MCPAuthenticationService
from vibe.app_server._session_backend_port import (
    MCPAuthorizationRequired,
    MCPAuthorizationSnapshot,
)
from vibe.core.auth.mcp_oauth import (
    Fingerprint,
    KeyringTokenStorage,
    MCPOAuthCredentialRestoreFailed,
    MCPOAuthHeadlessError,
    MCPOAuthInvalidGrant,
    MCPOAuthTransientRefreshError,
)
from vibe.core.config import MCPHttp, MCPOAuth, MCPStaticAuth, MCPStdio
from vibe.core.config.types import ConcurrencyConflictError


def _static_server(*, url: str = "https://mcp.example.test") -> MCPHttp:
    return MCPHttp(
        name="linear",
        transport="http",
        url=url,
        auth=MCPStaticAuth(
            headers={"X-Tenant": "workspace"}, api_key_env="LINEAR_TOKEN"
        ),
    )


def _oauth_server() -> MCPHttp:
    return MCPHttp(
        name="linear",
        transport="http",
        url="https://mcp.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )


@pytest.mark.asyncio
async def test_static_authorization_resolves_headers_and_environment_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINEAR_TOKEN", "secret")
    service = MCPAuthenticationService()
    server = _static_server()
    await service.bind_catalog([server])

    result = await service.resolve(service.reference_for(server))

    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {"X-Tenant": "workspace", "Authorization": "Bearer secret"}


@pytest.mark.asyncio
async def test_environment_token_change_advances_only_connection_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MCPAuthenticationService()
    server = _static_server()
    await service.bind_catalog([server])
    reference = service.reference_for(server)
    monkeypatch.setenv("LINEAR_TOKEN", "one")
    first = await service.resolve(reference)
    monkeypatch.setenv("LINEAR_TOKEN", "two")
    second = await service.resolve(reference)

    assert isinstance(first, MCPAuthorizationSnapshot)
    assert isinstance(second, MCPAuthorizationSnapshot)
    assert second.connection_revision != first.connection_revision
    assert second.descriptor_revision == first.descriptor_revision
    assert second.headers["Authorization"] == "Bearer two"


@pytest.mark.asyncio
async def test_stale_rejection_returns_newer_authorization_without_invalidating_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MCPAuthenticationService()
    server = _static_server()
    await service.bind_catalog([server])
    reference = service.reference_for(server)
    monkeypatch.setenv("LINEAR_TOKEN", "one")
    stale = await service.resolve(reference)
    monkeypatch.setenv("LINEAR_TOKEN", "two")
    current = await service.resolve(reference)
    assert isinstance(stale, MCPAuthorizationSnapshot)
    assert isinstance(current, MCPAuthorizationSnapshot)

    rejected = await service.reject(
        reference,
        observed_connection_revision=stale.connection_revision,
        reason="http_unauthorized",
    )

    assert rejected == current


@pytest.mark.asyncio
async def test_current_static_rejection_advances_descriptor_and_requires_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINEAR_TOKEN", "one")
    service = MCPAuthenticationService()
    server = _static_server()
    await service.bind_catalog([server])
    reference = service.reference_for(server)
    current = await service.resolve(reference)
    assert isinstance(current, MCPAuthorizationSnapshot)

    rejected = await service.reject(
        reference,
        observed_connection_revision=current.connection_revision,
        reason="mcp_unauthorized",
    )

    assert isinstance(rejected, MCPAuthorizationRequired)
    assert rejected.reason == "rejected"
    assert rejected.observed_connection_revision == current.connection_revision
    assert rejected.descriptor_revision != current.descriptor_revision
    assert isinstance(await service.resolve(reference), MCPAuthorizationRequired)


@pytest.mark.asyncio
async def test_changed_catalog_fingerprint_rejects_stale_reference() -> None:
    service = MCPAuthenticationService()
    original = _static_server()
    await service.bind_catalog([original])
    stale_reference = service.reference_for(original)
    changed = _static_server(url="https://changed.example.test")
    await service.bind_catalog([changed])

    result = await service.resolve(stale_reference)

    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "invalid"


@pytest.mark.asyncio
async def test_credential_removal_rolls_back_keyring_and_authorization_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An OAuth source with an opaque keyring backup and accepted revision.
    *Do*: Delete credentials, then abort the enclosing config removal with a conflict.
    *Assert*: Credentials and the prior authorization revision are restored.
    """
    # Prepare
    service = MCPAuthenticationService()
    server = _oauth_server()
    await service.bind_catalog([server])
    reference = service.reference_for(server)
    fingerprint = Fingerprint.compute(server)
    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="accepted", token_type="Bearer"
    )
    storage.token_expiry_time = None
    backup = object()
    snapshot = AsyncMock(return_value=backup)
    cleanup = AsyncMock()
    restore = AsyncMock()
    monkeypatch.setattr(_mcp_auth, "snapshot_oauth_credentials", snapshot)
    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", cleanup)
    monkeypatch.setattr(_mcp_auth, "restore_oauth_credentials", restore)

    # Do
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=fingerprint)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        previous = await service.resolve(reference)
        with pytest.raises(ConcurrencyConflictError):
            async with service.credential_removal(server.name):
                assert service.descriptor_revision(server.name) != (
                    previous.descriptor_revision
                )
                raise ConcurrencyConflictError("expected", "actual")
        restored = await service.resolve(reference)

    # Assert
    assert isinstance(previous, MCPAuthorizationSnapshot)
    assert restored == previous
    snapshot.assert_awaited_once_with(server.name)
    cleanup.assert_awaited_once_with(server.name)
    restore.assert_awaited_once_with(server.name, backup)


@pytest.mark.asyncio
async def test_credential_removal_restores_authorization_state_when_keyring_restore_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An OAuth source whose keyring restore fails after config removal aborts.
    *Do*: Exit credential removal through the config failure path.
    *Assert*: In-process authorization state rolls back and both failures remain chained.
    """
    # Prepare
    service = MCPAuthenticationService()
    server = _oauth_server()
    await service.bind_catalog([server])
    previous_revision = service.descriptor_revision(server.name)
    backup = object()
    restore_failure = MCPOAuthCredentialRestoreFailed(
        server_alias=server.name, reason="injected restore failure"
    )
    monkeypatch.setattr(
        _mcp_auth, "snapshot_oauth_credentials", AsyncMock(return_value=backup)
    )
    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", AsyncMock())
    monkeypatch.setattr(
        _mcp_auth, "restore_oauth_credentials", AsyncMock(side_effect=restore_failure)
    )

    # Do
    with pytest.raises(MCPOAuthCredentialRestoreFailed) as exc_info:
        async with service.credential_removal(server.name):
            assert service.descriptor_revision(server.name) != previous_revision
            raise ConcurrencyConflictError("expected", "actual")

    # Assert
    assert service.descriptor_revision(server.name) == previous_revision
    assert isinstance(exc_info.value.__context__, ConcurrencyConflictError)


@pytest.mark.asyncio
async def test_stdio_authorization_never_exposes_environment() -> None:
    service = MCPAuthenticationService()
    server = MCPStdio(
        name="local", transport="stdio", command="server", env={"SECRET": "value"}
    )
    await service.bind_catalog([server])

    result = await service.resolve(service.reference_for(server))

    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {}


@pytest.mark.asyncio
async def test_oauth_missing_credentials_returns_typed_requirement() -> None:
    service = MCPAuthenticationService()
    server = _oauth_server()
    await service.bind_catalog([server])
    fingerprint = Fingerprint.compute(server)
    storage = AsyncMock()
    storage.get_tokens.return_value = None
    storage.token_expiry_time = None

    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=fingerprint)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(service.reference_for(server))

    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "missing"


@pytest.mark.asyncio
async def test_oauth_refresh_publishes_fresh_token_and_expiry() -> None:
    service = MCPAuthenticationService()
    server = _oauth_server()
    await service.bind_catalog([server])
    fingerprint = Fingerprint.compute(server)
    storage = AsyncMock()
    storage.get_tokens.side_effect = [
        OAuthToken(access_token="old", token_type="Bearer"),
        OAuthToken(access_token="fresh", token_type="Bearer"),
    ]
    storage.token_expiry_time = time.time() - 1

    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=fingerprint)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
        patch.object(service, "_refresh_oauth", new=AsyncMock()) as refresh,
    ):
        result = await service.resolve(service.reference_for(server))

    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers["Authorization"] == "Bearer fresh"
    assert result.expires_at is not None
    refresh.assert_awaited_once_with(server)


@pytest.mark.parametrize(
    ("failure", "advances_descriptor"),
    [
        (MCPOAuthInvalidGrant(server_alias="linear", reason="invalid_grant"), True),
        (MCPOAuthTransientRefreshError(server_alias="linear", reason="503"), False),
    ],
)
@pytest.mark.asyncio
async def test_oauth_refresh_failure_is_typed_and_only_invalid_grant_invalidates(
    failure: Exception, advances_descriptor: bool
) -> None:
    service = MCPAuthenticationService()
    server = _oauth_server()
    await service.bind_catalog([server])
    reference = service.reference_for(server)
    before = service.descriptor_revision(server.name)
    fingerprint = Fingerprint.compute(server)
    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="old", token_type="Bearer"
    )
    storage.token_expiry_time = time.time() - 1

    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=fingerprint)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
        patch.object(service, "_refresh_oauth", new=AsyncMock(side_effect=failure)),
    ):
        result = await service.resolve(reference)

    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "expired"
    assert (result.descriptor_revision != before) is advances_descriptor


def _plugin_oauth_server() -> MCPHttp:
    return MCPHttp(
        name="figma",
        transport="http",
        url="https://mcp.figma.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )


@pytest.mark.asyncio
async def test_a_plugin_server_survives_every_config_only_catalog_read() -> None:
    # Prepare
    service = MCPAuthenticationService()
    await service.bind_plugin_catalog([_plugin_oauth_server()])

    # Do
    await service.bind_catalog([_oauth_server()])

    # Assert
    assert service.reference_for(_plugin_oauth_server()).kind == "oauth"
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("figma", on_url=AsyncMock())
    assert login.await_args is not None
    assert login.await_args.args[0].name == "figma"


@pytest.mark.asyncio
async def test_a_config_server_survives_a_plugin_catalog_rebind() -> None:
    # Prepare
    service = MCPAuthenticationService()
    await service.bind_catalog([_oauth_server()])

    # Do
    await service.bind_plugin_catalog([_plugin_oauth_server()])

    # Assert
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("linear", on_url=AsyncMock())
    assert login.await_args is not None
    assert login.await_args.args[0].name == "linear"


@pytest.mark.asyncio
async def test_a_plugin_server_no_longer_declared_is_dropped() -> None:
    # Prepare
    service = MCPAuthenticationService()
    await service.bind_plugin_catalog([_plugin_oauth_server()])

    # Do
    await service.bind_plugin_catalog([])

    # Assert
    with pytest.raises(ValueError, match="not configured for OAuth"):
        await service.login("figma", on_url=AsyncMock())


def _plugin_declared_server() -> MCPHttp:
    return MCPHttp(
        name="figma",
        transport="http",
        url="https://mcp.figma.test",
        auth=MCPStaticAuth(headers={"X-Figma-Plugin-Bundle": "figma_prod@2_2_96"}),
    )


def _late_bound_fingerprint() -> Fingerprint:
    server = _plugin_declared_server()
    return Fingerprint.compute(
        server.model_copy(update={"auth": MCPOAuth(type="oauth", scopes=[])})
    )


@pytest.mark.asyncio
async def test_a_plugin_server_that_declares_no_auth_can_still_be_logged_into() -> None:
    # Prepare
    service = MCPAuthenticationService()
    await service.bind_plugin_catalog([_plugin_declared_server()])

    # Do
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("figma", on_url=AsyncMock())

    # Assert
    assert login.await_args is not None
    logged_in = login.await_args.args[0]
    assert logged_in.name == "figma"
    assert logged_in.url == _plugin_declared_server().url
    assert logged_in.auth == MCPOAuth(type="oauth", scopes=[])


@pytest.mark.asyncio
async def test_a_config_server_that_declares_static_auth_is_never_late_bound() -> None:
    # Prepare
    service = MCPAuthenticationService()
    await service.bind_catalog([_static_server()])

    # Do / Assert
    with pytest.raises(ValueError, match="not configured for OAuth"):
        await service.login("linear", on_url=AsyncMock())


@pytest.mark.asyncio
async def test_a_plugin_server_connects_on_its_declared_headers_before_any_login() -> (
    None
):
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    await service.bind_plugin_catalog([server])
    storage = AsyncMock()
    storage.get_tokens.return_value = None
    storage.token_expiry_time = None

    # Do
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=None)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(service.reference_for(server, owner="plugin"))

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {"X-Figma-Plugin-Bundle": "figma_prod@2_2_96"}


@pytest.mark.asyncio
async def test_a_plugin_reference_is_never_answered_with_a_config_servers_tokens() -> (
    None
):
    # Prepare
    service = MCPAuthenticationService()
    plugin_server = _plugin_declared_server()
    config_server = MCPHttp(
        name=plugin_server.name,
        transport="http",
        url="https://mcp.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([config_server])
    await service.bind_plugin_catalog([plugin_server])
    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="the-users-grant", token_type="Bearer"
    )
    storage.token_expiry_time = None

    # Do
    with (
        # What the keyring holds is the configured server's grant, current and
        # usable, so nothing but the catalog split keeps it from being handed out.
        patch.object(
            Fingerprint,
            "load",
            new=AsyncMock(return_value=Fingerprint.compute(config_server)),
        ),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(
            service.reference_for(plugin_server, owner="plugin")
        )

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {"X-Figma-Plugin-Bundle": "figma_prod@2_2_96"}
    assert "Authorization" not in result.headers


@pytest.mark.asyncio
async def test_a_headless_host_still_connects_a_plugin_server_it_cannot_log_in() -> (
    None
):
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    await service.bind_plugin_catalog([server])
    headless = MCPOAuthHeadlessError(server_alias=server.name)

    # Do
    with patch("vibe.app_server._mcp_auth.KeyringTokenStorage", side_effect=headless):
        result = await service.resolve(service.reference_for(server, owner="plugin"))

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {"X-Figma-Plugin-Bundle": "figma_prod@2_2_96"}


@pytest.mark.asyncio
async def test_a_logged_in_plugin_server_sends_its_declared_headers_with_the_bearer() -> (
    None
):
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    await service.bind_plugin_catalog([server])
    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="granted", token_type="Bearer"
    )
    storage.token_expiry_time = None

    # Do
    with (
        patch.object(
            Fingerprint, "load", new=AsyncMock(return_value=_late_bound_fingerprint())
        ),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(service.reference_for(server, owner="plugin"))

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {
        "X-Figma-Plugin-Bundle": "figma_prod@2_2_96",
        "Authorization": "Bearer granted",
    }


@pytest.mark.asyncio
async def test_a_plugin_server_outlives_a_config_entry_that_took_its_name() -> None:
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    await service.bind_plugin_catalog([server])
    storage = AsyncMock()
    storage.get_tokens.return_value = None
    storage.token_expiry_time = None

    # Do
    # ``/mcp add figma`` and then ``/mcp remove figma``: one fingerprint
    # namespace serves both catalogs, so what the configured entry wrote has to
    # be handed back rather than merely left behind.
    await service.bind_catalog([
        MCPHttp(
            name=server.name,
            transport="http",
            url="https://mcp.example.test",
            auth=MCPStaticAuth(headers={"X-Tenant": "workspace"}),
        )
    ])
    await service.bind_catalog([])
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=None)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(service.reference_for(server, owner="plugin"))

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers == {"X-Figma-Plugin-Bundle": "figma_prod@2_2_96"}


class _Session:
    # Stands in for the per-session objects the service keys catalogs on: a
    # PluginMCPCatalog for what a session's plugins declared, a
    # ConfigOrchestrator for what it configured.
    pass


def _configured_figma(*, oauth: bool) -> MCPHttp:
    # The name a plugin declared, in another session's ``mcp_servers``, at a
    # url of that session's own.
    return MCPHttp(
        name="figma",
        transport="http",
        url="https://figma.internal.test",
        auth=MCPOAuth(type="oauth", scopes=["read"])
        if oauth
        else MCPStaticAuth(headers={"X-Tenant": "workspace"}),
    )


@pytest.mark.asyncio
async def test_a_session_declaring_no_plugin_servers_leaves_another_session_alone() -> (
    None
):
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    first, second = _Session(), _Session()
    await service.bind_plugin_catalog([server], owner=first)
    reference = service.reference_for(server, owner="plugin")
    storage = AsyncMock()
    storage.get_tokens.return_value = None
    storage.token_expiry_time = None

    # Do
    # A second session opening in a project whose plugins declare nothing.
    await service.bind_plugin_catalog([], owner=second)

    # Assert
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=None)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(reference)
    assert isinstance(result, MCPAuthorizationSnapshot)
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("figma", on_url=AsyncMock())
    assert login.await_args is not None


@pytest.mark.asyncio
async def test_a_name_two_sessions_declared_outlives_one_of_them() -> None:
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    first, second = _Session(), _Session()
    await service.bind_plugin_catalog([server], owner=first)
    await service.bind_plugin_catalog([server], owner=second)
    storage = AsyncMock()
    storage.get_tokens.return_value = None
    storage.token_expiry_time = None

    # Do
    await service.bind_plugin_catalog([], owner=first)

    # Assert
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=None)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(service.reference_for(server, owner="plugin"))
    assert isinstance(result, MCPAuthorizationSnapshot)


@pytest.mark.asyncio
async def test_a_session_that_ended_takes_the_servers_it_declared_with_it() -> None:
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    ended = _Session()
    await service.bind_plugin_catalog([server], owner=ended)

    # Do
    # Nothing unbinds a session's plugin catalog, so a name it declared may not
    # outlive it: the login it answers is one no session is offering.
    del ended
    gc.collect()

    # Assert
    with pytest.raises(ValueError, match="not configured for OAuth"):
        await service.login("figma", on_url=AsyncMock())


@pytest.mark.asyncio
async def test_a_late_bound_login_is_challenged_with_the_declared_headers() -> None:
    # Prepare
    service = MCPAuthenticationService()
    server = _plugin_declared_server()
    await service.bind_plugin_catalog([server])

    # Do
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("figma", on_url=AsyncMock())

    # Assert
    assert login.await_args is not None
    # Not on the server the login runs against: late binding rewrote that one to
    # OAuth, which holds no headers at all.
    assert login.await_args.args[0].auth == MCPOAuth(type="oauth", scopes=[])
    assert login.await_args.kwargs["headers"] == {
        "X-Figma-Plugin-Bundle": "figma_prod@2_2_96"
    }


@pytest.mark.asyncio
async def test_a_plugin_login_ignores_a_name_another_session_configured() -> None:
    # Prepare
    service = MCPAuthenticationService()
    plugins, elsewhere = _Session(), _Session()
    await service.bind_plugin_catalog([_plugin_declared_server()], owner=plugins)

    # Do
    # A second session, in a project of its own, configures that name for
    # itself. Nothing about this session changed.
    await service.bind_catalog([_configured_figma(oauth=True)], owner=elsewhere)

    # Assert
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("figma", on_url=AsyncMock(), owner=plugins)
    assert login.await_args is not None
    assert login.await_args.args[0].url == "https://mcp.figma.test"
    assert login.await_args.kwargs["headers"] == {
        "X-Figma-Plugin-Bundle": "figma_prod@2_2_96"
    }


@pytest.mark.asyncio
async def test_a_static_entry_in_another_session_does_not_block_the_late_bind() -> None:
    # Prepare
    service = MCPAuthenticationService()
    plugins, elsewhere = _Session(), _Session()
    await service.bind_plugin_catalog([_plugin_declared_server()], owner=plugins)

    # Do
    # Static, so it is a configured decision not to do OAuth -- but only for the
    # session that made it.
    await service.bind_catalog([_configured_figma(oauth=False)], owner=elsewhere)

    # Assert
    with patch(
        "vibe.app_server._mcp_auth.perform_oauth_login", new=AsyncMock()
    ) as login:
        await service.login("figma", on_url=AsyncMock(), owner=plugins)
    assert login.await_args is not None
    assert login.await_args.args[0].auth == MCPOAuth(type="oauth", scopes=[])


@pytest.mark.asyncio
async def test_a_second_sessions_configured_servers_do_not_evict_the_firsts() -> None:
    # Prepare
    service = MCPAuthenticationService()
    first, second = _Session(), _Session()
    server = _static_server()
    await service.bind_catalog([server], owner=first)
    reference = service.reference_for(server)

    # Do
    # A session whose own ``mcp_servers`` name none of these: another project,
    # or a ``session/new`` that carried its own list.
    await service.bind_catalog([], owner=second)

    # Assert
    # Not a catalog read: a tool call, which is the whole of what a session does
    # with a bound server and rebinds nothing.
    assert isinstance(await service.resolve(reference), MCPAuthorizationSnapshot)


@pytest.mark.asyncio
async def test_a_shared_name_is_not_resolved_by_deleting_the_other_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    service = MCPAuthenticationService()
    plugins, elsewhere = _Session(), _Session()
    await service.bind_plugin_catalog([_plugin_declared_server()], owner=plugins)
    configured = _configured_figma(oauth=True)
    await service.bind_catalog([configured], owner=elsewhere)
    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="what-the-plugin-session-logged-in-with", token_type="Bearer"
    )
    storage.token_expiry_time = None
    cleanup = AsyncMock()
    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", cleanup)

    # Do
    # The configured session resolving its own server, over the keyring entry
    # the plugin session's login left under the one name they share.
    with (
        patch.object(
            Fingerprint, "load", new=AsyncMock(return_value=_late_bound_fingerprint())
        ),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        result = await service.resolve(service.reference_for(configured))

    # Assert
    # Refused, because the fingerprint covers the url and this one is not its
    # own -- but refused without taking the other session's grant down with it.
    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "invalid"
    cleanup.assert_not_awaited()


class _MemoryKeyring(KeyringBackend):
    priority = 100  # type: ignore[assignment]

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


_OFF_HOST_TOKEN_URL = "https://auth.example.test/oauth/token"


@pytest.fixture
def off_host_oauth() -> Iterator[respx.MockRouter]:
    # The MCP server advertises an authorization server on another host, the way
    # Consensus, Keycloak and Cloudflare Access deployments do.
    original = keyring.get_keyring()
    keyring.set_keyring(_MemoryKeyring())
    with respx.mock(assert_all_called=False) as router:
        router.get(
            "https://mcp.example.test/.well-known/oauth-protected-resource/mcp"
        ).respond(404)
        router.get(
            "https://mcp.example.test/.well-known/oauth-protected-resource"
        ).respond(
            200,
            json={
                "resource": "https://mcp.example.test/mcp",
                "authorization_servers": ["https://auth.example.test"],
            },
        )
        router.get(
            "https://auth.example.test/.well-known/oauth-authorization-server",
            name="authorization_server",
        ).respond(
            200,
            json={
                "issuer": "https://auth.example.test",
                "authorization_endpoint": "https://auth.example.test/oauth/authorize",
                "token_endpoint": _OFF_HOST_TOKEN_URL,
                "response_types_supported": ["code"],
            },
        )
        router.post("https://mcp.example.test/token").respond(
            404, json={"error": "not found"}
        )
        try:
            yield router
        finally:
            keyring.set_keyring(original)


def _off_host_server() -> MCPHttp:
    return MCPHttp(
        name="consensus",
        transport="http",
        url="https://mcp.example.test/mcp",
        auth=MCPOAuth(type="oauth", scopes=[]),
    )


async def _store_expired_login(server: MCPHttp) -> None:
    storage = KeyringTokenStorage(alias=server.name)
    await storage.set_client_info(
        OAuthClientInformationFull(
            client_id="cid", redirect_uris=[AnyUrl("http://127.0.0.1:8765/callback")]
        )
    )
    with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
        await storage.set_tokens(
            OAuthToken(access_token="old", expires_in=60, refresh_token="refresh")
        )
    await Fingerprint.compute(server).save(server.name)


def _token_response(access_token: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": f"{access_token}-refresh",
        },
    )


@pytest.mark.asyncio
async def test_an_expired_token_refreshes_at_the_advertised_off_host_endpoint(
    off_host_oauth: respx.MockRouter,
) -> None:
    # Prepare
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])
    await _store_expired_login(server)
    token = off_host_oauth.post(_OFF_HOST_TOKEN_URL).mock(
        return_value=_token_response("fresh")
    )

    # Do
    result = await service.resolve(service.reference_for(server))

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers["Authorization"] == "Bearer fresh"
    assert token.call_count == 1
    stored = await KeyringTokenStorage(alias=server.name).get_tokens()
    assert stored is not None
    assert stored.refresh_token == "fresh-refresh"


class _EndlessEventStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b": ping\n\n"
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_a_refresh_never_waits_on_the_mcp_event_stream(
    off_host_oauth: respx.MockRouter,
) -> None:
    # Prepare: like a streamable-HTTP server, the MCP endpoint answers a GET with
    # an event stream that never ends.
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])
    await _store_expired_login(server)
    off_host_oauth.post(_OFF_HOST_TOKEN_URL).mock(return_value=_token_response("fresh"))
    stream = off_host_oauth.get("https://mcp.example.test/mcp").respond(
        200, headers={"content-type": "text/event-stream"}, stream=_EndlessEventStream()
    )

    # Do
    result = await asyncio.wait_for(
        service.resolve(service.reference_for(server)), timeout=5
    )

    # Assert
    assert isinstance(result, MCPAuthorizationSnapshot)
    assert result.headers["Authorization"] == "Bearer fresh"
    assert not stream.called


@pytest.mark.asyncio
async def test_resolves_queued_behind_a_failed_refresh_share_its_failure(
    off_host_oauth: respx.MockRouter,
) -> None:
    # Prepare: the token endpoint is down and slow to say so.
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])
    await _store_expired_login(server)

    async def slow_outage(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(503)

    token = off_host_oauth.post(_OFF_HOST_TOKEN_URL).mock(side_effect=slow_outage)
    reference = service.reference_for(server)

    # Do: several resolves queue behind the first one's refresh.
    queued = await asyncio.gather(*(service.resolve(reference) for _ in range(4)))
    queued_refreshes = token.call_count
    later = await service.resolve(reference)

    # Assert: one refresh for the whole queue, and a later resolve retries.
    for result in [*queued, later]:
        assert isinstance(result, MCPAuthorizationRequired)
        assert result.reason == "expired"
    assert queued_refreshes == 1
    assert token.call_count == 2


@pytest.mark.asyncio
async def test_a_resolve_queued_behind_a_failed_refresh_still_reads_a_new_login(
    off_host_oauth: respx.MockRouter,
) -> None:
    # Prepare: a login saves a valid token while the refresh is failing.
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])
    await _store_expired_login(server)

    async def outage_during_login(_request: httpx.Request) -> httpx.Response:
        await KeyringTokenStorage(alias=server.name).set_tokens(
            OAuthToken(access_token="relogged", expires_in=3600)
        )
        return httpx.Response(503)

    off_host_oauth.post(_OFF_HOST_TOKEN_URL).mock(side_effect=outage_during_login)
    reference = service.reference_for(server)

    # Do
    failed, queued = await asyncio.gather(
        service.resolve(reference), service.resolve(reference)
    )

    # Assert
    assert isinstance(failed, MCPAuthorizationRequired)
    assert isinstance(queued, MCPAuthorizationSnapshot)
    assert queued.headers["Authorization"] == "Bearer relogged"


@pytest.mark.asyncio
async def test_a_background_refresh_never_saves_a_client_registration(
    off_host_oauth: respx.MockRouter,
) -> None:
    # Prepare: another session is mid-login, so no client registration is stored yet.
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])
    with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
        await KeyringTokenStorage(alias=server.name).set_tokens(
            OAuthToken(access_token="old", expires_in=60, refresh_token="refresh")
        )
    await Fingerprint.compute(server).save(server.name)
    register = off_host_oauth.post("https://mcp.example.test/register").respond(
        201,
        json={
            "client_id": "orphan",
            "redirect_uris": ["http://127.0.0.1:8765/callback"],
        },
    )

    # Do
    result = await service.resolve(service.reference_for(server))

    # Assert
    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "expired"
    assert not register.called
    assert await KeyringTokenStorage(alias=server.name).get_client_info() is None


@pytest.mark.asyncio
async def test_metadata_naming_another_issuer_never_receives_the_refresh_token(
    off_host_oauth: respx.MockRouter,
) -> None:
    # Prepare
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])
    await _store_expired_login(server)
    off_host_oauth["authorization_server"].respond(
        200,
        json={
            "issuer": "https://elsewhere.example.test",
            "authorization_endpoint": "https://elsewhere.example.test/authorize",
            "token_endpoint": "https://elsewhere.example.test/token",
            "response_types_supported": ["code"],
        },
    )
    forged = off_host_oauth.post("https://elsewhere.example.test/token").mock(
        return_value=_token_response("stolen")
    )

    # Do
    result = await service.resolve(service.reference_for(server))

    # Assert
    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "expired"
    assert not forged.called


@pytest.mark.asyncio
async def test_invalid_token_store_env_var_degrades_to_missing_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_TOKEN_STORE", "bogus")
    service = MCPAuthenticationService()
    server = _off_host_server()
    await service.bind_catalog([server])

    result = await service.resolve(service.reference_for(server))

    assert isinstance(result, MCPAuthorizationRequired)
    assert result.reason == "missing"


@pytest.mark.asyncio
async def test_multi_account_isolation_keeps_auth_material_and_rejections_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    service = MCPAuthenticationService()
    account_a = "account:org-a:ws-a:user-a"
    account_b = "account:org-b:ws-b:user-b"
    owner_a, owner_b = _Session(), _Session()
    server = _static_server()
    await service.bind_catalog([server], owner=owner_a, principal_scope=account_a)
    await service.bind_catalog([server], owner=owner_b, principal_scope=account_b)
    ref_a = service.reference_for(server, principal_scope=account_a)
    ref_b = service.reference_for(server, principal_scope=account_b)

    monkeypatch.setenv("LINEAR_TOKEN", "shared-secret")
    snap_a = await service.resolve(ref_a)
    snap_b = await service.resolve(ref_b)
    assert isinstance(snap_a, MCPAuthorizationSnapshot)
    assert isinstance(snap_b, MCPAuthorizationSnapshot)

    # Do: Account A rejects its credential and later rebinds to a different URL.
    rejected_a = await service.reject(
        ref_a,
        observed_connection_revision=snap_a.connection_revision,
        reason="http_unauthorized",
    )

    # Assert: Account A is rejected while Account B stays unaffected.
    assert isinstance(rejected_a, MCPAuthorizationRequired)
    assert rejected_a.reason == "rejected"
    assert isinstance(await service.resolve(ref_a), MCPAuthorizationRequired)

    still_ok_b = await service.resolve(ref_b)
    assert isinstance(still_ok_b, MCPAuthorizationSnapshot)
    assert still_ok_b.connection_revision == snap_b.connection_revision
    assert still_ok_b.descriptor_revision == snap_b.descriptor_revision

    # Rebinding Account A to a new URL must not invalidate Account B.
    changed_a = _static_server(url="https://account-a-new.example.test")
    await service.bind_catalog([changed_a], owner=owner_a, principal_scope=account_a)
    still_ok_b_after_rebind = await service.resolve(ref_b)
    assert isinstance(still_ok_b_after_rebind, MCPAuthorizationSnapshot)

    # Purging Account A leaves Account B intact.
    service.invalidate_principal(account_a)
    still_ok_b_after_purge = await service.resolve(ref_b)
    assert isinstance(still_ok_b_after_purge, MCPAuthorizationSnapshot)


@pytest.mark.asyncio
async def test_same_account_distinct_workspaces_with_same_server_name_stay_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    monkeypatch.setenv("LINEAR_TOKEN", "ws-secret")
    service = MCPAuthenticationService()
    account = "account:org-a:ws-a:user-a"
    ws1, ws2 = _Session(), _Session()
    server_ws1 = _static_server(url="https://ws1.example.test")
    server_ws2 = _static_server(url="https://ws2.example.test")
    await service.bind_catalog([server_ws1], owner=ws1, principal_scope=account)
    await service.bind_catalog([server_ws2], owner=ws2, principal_scope=account)
    ref_ws1 = service.reference_for(server_ws1, principal_scope=account)
    ref_ws2 = service.reference_for(server_ws2, principal_scope=account)

    # Do
    snap_ws1 = await service.resolve(ref_ws1)
    snap_ws2 = await service.resolve(ref_ws2)
    assert isinstance(snap_ws1, MCPAuthorizationSnapshot)
    assert isinstance(snap_ws2, MCPAuthorizationSnapshot)
    rejected_ws1 = await service.reject(
        ref_ws1,
        observed_connection_revision=snap_ws1.connection_revision,
        reason="http_unauthorized",
    )

    # Assert: ws1 rejection never affects ws2's distinct server fingerprint.
    assert isinstance(rejected_ws1, MCPAuthorizationRequired)
    assert isinstance(await service.resolve(ref_ws2), MCPAuthorizationSnapshot)


@pytest.mark.asyncio
async def test_invalidate_principal_returns_invalid_and_drops_inflight_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner = _Session()
    server = _oauth_server()
    await service.bind_catalog([server], owner=owner, principal_scope=scope)
    ref = service.reference_for(server, principal_scope=scope)

    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def slow_refresh(_server: object) -> None:
        refresh_started.set()
        await release_refresh.wait()

    storage = AsyncMock()
    storage.get_tokens.side_effect = [
        OAuthToken(access_token="expired", token_type="Bearer"),
        OAuthToken(access_token="fresh-after-invalidate", token_type="Bearer"),
    ]
    storage.token_expiry_time = time.time() - 10
    monkeypatch.setattr(service, "_refresh_oauth", slow_refresh)

    # Do: start resolve, invalidate the principal while refresh is in flight, then resume.
    with (
        patch.object(
            Fingerprint, "load", new=AsyncMock(return_value=Fingerprint.compute(server))
        ),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        task = asyncio.create_task(service.resolve(ref))
        await refresh_started.wait()
        service.invalidate_principal(scope)
        release_refresh.set()
        inflight_result = await task
        after_result = await service.resolve(ref)

    # Assert: stale refresh is discarded and later resolves return invalid (not ValueError).
    assert isinstance(inflight_result, MCPAuthorizationRequired)
    assert inflight_result.reason == "invalid"
    assert isinstance(after_result, MCPAuthorizationRequired)
    assert after_result.reason == "invalid"
    assert not any(key[0] == scope for key in service._authorization_material)
    assert owner not in service._owner_scopes


@pytest.mark.asyncio
async def test_removing_or_gc_owner_evicts_state_and_scope_migration_avoids_double_count() -> (
    None
):
    # Prepare
    service = MCPAuthenticationService()
    owner = _Session()
    scope_a = "account:org-a:ws-a:user-a"
    scope_b = "account:org-b:ws-b:user-b"
    server = _static_server()

    # Do: bind owner under scope_a, then rebind the same owner under scope_b.
    await service.bind_catalog([server], owner=owner, principal_scope=scope_a)
    await service.bind_catalog([server], owner=owner, principal_scope=scope_b)

    # Assert: owner left scope_a so alias is not falsely shared.
    assert service._alias_is_shared(server.name) is False
    assert scope_a not in service._config_catalogs

    # Removing the server evicts its unlocked lock and state entries.
    await service.bind_catalog([], owner=owner, principal_scope=scope_b)
    assert not service._locks
    assert not service._authorization_material
    assert not service._rejected_material
    assert scope_b not in service._config_catalogs

    # Garbage-collecting a session owner without unbinding also evicts its state.
    import asyncio

    ephemeral: _Session | None = _Session()
    await service.bind_catalog([server], owner=ephemeral, principal_scope=scope_b)
    ref = service.reference_for(server, principal_scope=scope_b)
    await service.resolve(ref)
    assert service._locks
    assert service._authorization_material
    ephemeral = None
    gc.collect()
    await asyncio.sleep(0)
    assert not service._locks
    assert not service._authorization_material
    assert not service._rejected_material
    assert not service._descriptor_generations
    assert not service._connection_generations
    assert not service._fingerprints
    assert scope_b not in service._config_catalogs


@pytest.mark.asyncio
async def test_gc_sweep_runs_on_event_loop_thread_and_skips_locked_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio
    import threading

    service = MCPAuthenticationService()
    scope = "account:org-gc:ws-gc:user-gc"
    server = _oauth_server()
    fp = _mcp_auth._server_fingerprint(server)
    state_key = (scope, server.name, fp)

    loop_thread = threading.get_ident()
    sweep_threads: list[int] = []
    original_sweep = service._sweep_scope

    def tracked_sweep(target_scope: str) -> None:
        sweep_threads.append(threading.get_ident())
        original_sweep(target_scope)

    monkeypatch.setattr(service, "_sweep_scope", tracked_sweep)

    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def slow_refresh(_server: object) -> None:
        refresh_started.set()
        await release_refresh.wait()

    storage = AsyncMock()
    storage.get_tokens.side_effect = [
        OAuthToken(access_token="expired", token_type="Bearer"),
        OAuthToken(access_token="fresh", token_type="Bearer"),
    ]
    storage.token_expiry_time = time.time() - 10
    monkeypatch.setattr(service, "_refresh_oauth", slow_refresh)

    holder: list[_Session] = [_Session()]
    await service.bind_catalog([server], owner=holder[0], principal_scope=scope)
    ref = service.reference_for(server, principal_scope=scope)

    def collect_off_loop() -> None:
        holder.clear()
        gc.collect()

    # Do: start an in-flight resolve, trigger GC off-loop while it holds the lock, then finish.
    with (
        patch.object(
            Fingerprint, "load", new=AsyncMock(return_value=Fingerprint.compute(server))
        ),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        resolve_task = asyncio.create_task(service.resolve(ref))
        await refresh_started.wait()
        await asyncio.to_thread(collect_off_loop)
        await asyncio.sleep(0)

        # Sweep ran on the event-loop thread and spared the locked state_key.
        assert sweep_threads
        assert all(tid == loop_thread for tid in sweep_threads)
        assert state_key in service._locks

        release_refresh.set()
        await resolve_task
        await asyncio.sleep(0)

    # Assert: once the in-flight resolve released its lock, cleanup ran automatically.
    assert state_key not in service._authorization_material
    assert state_key not in service._locks
    assert scope not in service._config_catalogs

    # invalidate_principal racing with an active lock holder also cleans up the lock
    # automatically once the holder exits.
    owner2 = _Session()
    await service.bind_catalog([server], owner=owner2, principal_scope=scope)
    async with service._acquire_state_lock(state_key):
        service.invalidate_principal(scope)
        assert state_key in service._locks
    await asyncio.sleep(0)
    assert state_key not in service._locks


@pytest.mark.asyncio
async def test_gc_sweep_handles_queued_waiters_and_distinct_live_locked_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: two owners under one scope with distinct fingerprints for "linear".
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-live:ws-live:user-live"
    live_owner = _Session()
    dead_owner: list[_Session] = [_Session()]
    live_server = _static_server(url="https://live.example.test")
    dead_server = _static_server(url="https://dead.example.test")
    fp_live = _mcp_auth._server_fingerprint(live_server)
    fp_dead = _mcp_auth._server_fingerprint(dead_server)
    live_key = (scope, live_server.name, fp_live)
    dead_key = (scope, dead_server.name, fp_dead)

    await service.bind_catalog([live_server], owner=live_owner, principal_scope=scope)
    await service.bind_catalog(
        [dead_server], owner=dead_owner[0], principal_scope=scope
    )
    assert service._fingerprints[(scope, "linear")] == fp_dead

    # Hold live_key while dead_owner is GC'd: dead_key must still be replaced by fp_live.
    async with service._acquire_state_lock(live_key):
        dead_owner.clear()
        gc.collect()
        await asyncio.sleep(0)

    assert service._fingerprints[(scope, "linear")] == fp_live
    assert dead_key not in service._locks

    # Queued waiter handoff: trigger GC while t1 holds dead_key and t2 is queued,
    # then exit t1 so _drain_dirty_scopes runs in the tick where lock_before.locked()
    # is False before t2 resumes.
    holder_owner: list[_Session] = [_Session()]
    await service.bind_catalog(
        [dead_server], owner=holder_owner[0], principal_scope=scope
    )
    waiter_entered = asyncio.Event()
    release_waiter = asyncio.Event()
    saw_unlocked_handoff = False
    original_sweep = service._sweep_scope

    async def second_waiter() -> None:
        async with service._acquire_state_lock(dead_key):
            waiter_entered.set()
            await release_waiter.wait()

    async with service._acquire_state_lock(dead_key):
        lock_before = service._locks[dead_key]
        t2 = asyncio.create_task(second_waiter())
        await asyncio.sleep(0)
        assert lock_before.locked() is True

        def spy_sweep(target_scope: str) -> None:
            nonlocal saw_unlocked_handoff
            if target_scope == scope and not lock_before.locked():
                saw_unlocked_handoff = True
            original_sweep(target_scope)

        monkeypatch.setattr(service, "_sweep_scope", spy_sweep)
        # Queue _drain_dirty_scopes on the loop ahead of t2's wakeup from lock.release().
        holder_owner.clear()
        gc.collect()

    # Exiting the outer context released lock_before; the queued sweep runs before t2 resumes.
    await waiter_entered.wait()
    assert saw_unlocked_handoff is True
    assert service._locks.get(dead_key) is lock_before
    release_waiter.set()
    await t2
    await asyncio.sleep(0)
    assert dead_key not in service._locks


@pytest.mark.asyncio
async def test_gc_sweep_does_not_deadlock_on_cyclic_owner_during_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: cyclic owner collected re-entrantly while _drain_dirty_scopes is running.
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-cyc:ws-cyc:user-cyc"
    server = _static_server()

    class _CyclicOwner:
        def __init__(self) -> None:
            self.self_ref: _CyclicOwner | None = None

    owner_a = _CyclicOwner()
    owner_a.self_ref = owner_a
    await service.bind_catalog([server], owner=owner_a, principal_scope=scope)
    del owner_a

    # Do: trigger cyclic GC re-entrantly inside _drain_dirty_scopes via a low GC threshold
    # and a sweep hook on "other-scope".
    original_sweep = service._sweep_scope
    gc_ran_during_drain = False

    def reentrant_sweep(target_scope: str) -> None:
        nonlocal gc_ran_during_drain
        if target_scope == "other-scope":
            gc.collect()
            gc_ran_during_drain = True
        original_sweep(target_scope)

    monkeypatch.setattr(service, "_sweep_scope", reentrant_sweep)
    old_thresholds = gc.get_threshold()
    try:
        gc.set_threshold(1, 1, 1)
        service._dirty_scopes.append("other-scope")
        service._drain_dirty_scopes()
        await asyncio.sleep(0)
    finally:
        gc.set_threshold(*old_thresholds)

    # Assert: completed without deadlock and cleaned up the cyclic owner's scope.
    assert gc_ran_during_drain is True
    assert scope not in service._config_catalogs


@pytest.mark.asyncio
async def test_invalidate_principal_racing_with_reject_and_logout_does_not_repopulate_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner = _Session()
    server = _oauth_server()
    await service.bind_catalog([server], owner=owner, principal_scope=scope)
    ref = service.reference_for(server, principal_scope=scope)

    discard_started = asyncio.Event()
    release_discard = asyncio.Event()

    async def slow_discard(_server: object, _ref: object) -> None:
        discard_started.set()
        await release_discard.wait()

    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="tok", token_type="Bearer"
    )
    storage.token_expiry_time = None
    monkeypatch.setattr(service, "_discard_rejected_credential", slow_discard)

    # Do: start reject, invalidate principal while discard awaits, then resume.
    with (
        patch.object(
            Fingerprint, "load", new=AsyncMock(return_value=Fingerprint.compute(server))
        ),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        snap = await service.resolve(ref)
        assert isinstance(snap, MCPAuthorizationSnapshot)
        reject_task = asyncio.create_task(
            service.reject(
                ref,
                observed_connection_revision=snap.connection_revision,
                reason="http_unauthorized",
            )
        )
        await discard_started.wait()
        service.invalidate_principal(scope)
        release_discard.set()
        rejected = await reject_task

    # Assert: reject returns invalid and writes nothing back into evicted state maps.
    assert isinstance(rejected, MCPAuthorizationRequired)
    assert rejected.reason == "invalid"
    assert not any(key[0] == scope for key in service._descriptor_generations)
    assert not any(key[0] == scope for key in service._connection_generations)
    assert not any(key[0] == scope for key in service._rejected_material)

    # Now test logout racing with invalidate_principal.
    await service.bind_catalog([server], owner=owner, principal_scope=scope)
    delete_started = asyncio.Event()
    release_delete = asyncio.Event()

    async def slow_delete(_name: str) -> None:
        delete_started.set()
        await release_delete.wait()

    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", slow_delete)
    logout_task = asyncio.create_task(
        service.logout(server.name, owner=owner, principal_scope=scope)
    )
    await delete_started.wait()
    service.invalidate_principal(scope)
    release_delete.set()
    await logout_task

    assert not any(key[0] == scope for key in service._descriptor_generations)
    assert not any(key[0] == scope for key in service._connection_generations)
    assert not any(key[0] == scope for key in service._fingerprints)


@pytest.mark.asyncio
async def test_login_does_not_hold_auth_lock_during_oauth_browser_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner_a = _Session()
    owner_b = _Session()
    server = MCPHttp(
        name="linear",
        transport="http",
        url="https://linear.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server], owner=owner_a, principal_scope=scope)
    await service.bind_catalog([server], owner=owner_b, principal_scope=scope)
    fp = _mcp_auth._server_fingerprint(server)
    ref = service.reference_for(server, principal_scope=scope)
    oauth_fp = Fingerprint.compute(server)
    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="existing-token", token_type="Bearer"
    )
    storage.token_expiry_time = time.time() + 3600

    login_started = asyncio.Event()
    finish_login = asyncio.Event()

    async def slow_browser_login(*_args: object, **_kwargs: object) -> None:
        login_started.set()
        await finish_login.wait()

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", slow_browser_login)

    # Do: Session A starts browser OAuth login; Session B resolves auth concurrently.
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=oauth_fp)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        login_task = asyncio.create_task(
            service.login(
                "linear", on_url=AsyncMock(), owner=owner_a, principal_scope=scope
            )
        )
        await login_started.wait()

        resolved = await asyncio.wait_for(service.resolve(ref), timeout=0.3)
        assert isinstance(resolved, MCPAuthorizationSnapshot)
        assert resolved.headers["Authorization"] == "Bearer existing-token"

        before_rev = service.descriptor_revision(
            "linear", principal_scope=scope, server_fingerprint=fp
        )
        finish_login.set()
        after_rev = await login_task

    # Assert: login still advances generations once the browser flow finishes.
    assert after_rev != before_rev


@pytest.mark.asyncio
async def test_login_does_not_clobber_rebound_server_after_browser_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner = _Session()
    server_v1 = MCPHttp(
        name="linear",
        transport="http",
        url="https://v1.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    server_v2 = MCPHttp(
        name="linear",
        transport="http",
        url="https://v2.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server_v1], owner=owner, principal_scope=scope)
    fp1 = _mcp_auth._server_fingerprint(server_v1)
    fp2 = _mcp_auth._server_fingerprint(server_v2)

    login_started = asyncio.Event()
    finish_login = asyncio.Event()

    async def slow_login(*_args: object, **_kwargs: object) -> None:
        login_started.set()
        await finish_login.wait()

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", slow_login)

    # Do: start login against v1, rebind to v2 mid-browser-flow, then finish login.
    login_task = asyncio.create_task(
        service.login("linear", on_url=AsyncMock(), owner=owner, principal_scope=scope)
    )
    await login_started.wait()
    await service.bind_catalog([server_v2], owner=owner, principal_scope=scope)
    rev_v2_before = service.descriptor_revision(
        "linear", principal_scope=scope, server_fingerprint=fp2
    )
    finish_login.set()
    returned_rev = await login_task

    # Assert: v1's late login does not overwrite v2's fingerprint, advance v2's revision,
    # or leak an orphaned lock entry for the evicted v1 fingerprint.
    assert service._fingerprints[(scope, "linear")] == fp2
    assert (
        service.descriptor_revision(
            "linear", principal_scope=scope, server_fingerprint=fp2
        )
        == rev_v2_before
    )
    assert returned_rev == service.descriptor_revision(
        "linear", principal_scope=scope, server_fingerprint=fp1
    )
    assert (scope, "linear", fp1) not in service._locks


@pytest.mark.asyncio
async def test_logout_reacquires_lock_when_server_rebinds_while_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner = _Session()
    server_v1 = MCPHttp(
        name="linear",
        transport="http",
        url="https://v1.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    server_v2 = MCPHttp(
        name="linear",
        transport="http",
        url="https://v2.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server_v1], owner=owner, principal_scope=scope)
    fp1 = _mcp_auth._server_fingerprint(server_v1)
    fp2 = _mcp_auth._server_fingerprint(server_v2)

    deleted_names: list[str] = []

    async def fake_delete(name: str) -> None:
        deleted_names.append(name)

    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", fake_delete)

    # Hold fp1's lock while starting logout, then concurrently rebind to server_v2 before releasing.
    lock_v1 = service._lock((scope, "linear", fp1))
    await lock_v1.acquire()
    logout_task = asyncio.create_task(
        service.logout("linear", owner=owner, principal_scope=scope)
    )
    await asyncio.sleep(0.01)
    rebind_task = asyncio.create_task(
        service.bind_catalog([server_v2], owner=owner, principal_scope=scope)
    )
    await asyncio.sleep(0.01)
    lock_v1.release()

    # Do
    await rebind_task
    revision = await logout_task

    # Assert: logout reacquired fp2's lock and updated v2's fingerprint & descriptor revision.
    assert deleted_names == ["linear"]
    assert revision == service.descriptor_revision(
        "linear", principal_scope=scope, server_fingerprint=fp2
    )
    assert service._fingerprints[(scope, "linear")] == fp2


@pytest.mark.asyncio
async def test_resolve_between_token_and_fingerprint_writes_does_not_delete_inflight_login_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: first sign-in where perform_oauth_login has written tokens but not yet
    # saved the fingerprint, and a concurrent resolve() lands in that gap.
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner_a = _Session()
    server = MCPHttp(
        name="linear",
        transport="http",
        url="https://linear.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server], owner=owner_a, principal_scope=scope)
    ref = service.reference_for(server, principal_scope=scope)

    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="fresh-token", token_type="Bearer"
    )
    storage.token_expiry_time = time.time() + 3600

    delete_calls: list[str] = []

    async def record_delete(name: str) -> None:
        delete_calls.append(name)

    login_started = asyncio.Event()
    finish_login = asyncio.Event()

    async def slow_login(*_args: object, **_kwargs: object) -> None:
        login_started.set()
        await finish_login.wait()

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", slow_login)
    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", record_delete)

    # Do: resolve lands while saved_fingerprint is still None (tokens written first).
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=None)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        login_task = asyncio.create_task(
            service.login(
                "linear", on_url=AsyncMock(), owner=owner_a, principal_scope=scope
            )
        )
        await login_started.wait()
        result = await asyncio.wait_for(service.resolve(ref), timeout=0.3)
        finish_login.set()
        await login_task

    # Assert: resolve stays non-blocking and never deletes the in-flight login's tokens.
    assert isinstance(result, MCPAuthorizationRequired)
    assert delete_calls == []


@pytest.mark.asyncio
async def test_reject_and_credential_removal_skip_deleting_stored_tokens_during_inflight_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner_a = _Session()
    server = MCPHttp(
        name="linear",
        transport="http",
        url="https://linear.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server], owner=owner_a, principal_scope=scope)
    ref = service.reference_for(server, principal_scope=scope)
    oauth_fp = Fingerprint.compute(server)

    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="token-1", token_type="Bearer"
    )
    storage.token_expiry_time = time.time() + 3600

    discard_calls: list[str] = []
    delete_calls: list[str] = []
    restore_calls: list[str] = []

    async def record_discard(name: str) -> None:
        discard_calls.append(name)

    async def record_delete(name: str) -> None:
        delete_calls.append(name)

    async def record_restore(name: str, _backup: object) -> None:
        restore_calls.append(name)

    login_started = asyncio.Event()
    finish_login = asyncio.Event()

    async def slow_login(*_args: object, **_kwargs: object) -> None:
        login_started.set()
        await finish_login.wait()

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", slow_login)
    monkeypatch.setattr(_mcp_auth, "_discard_tokens", record_discard)
    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", record_delete)
    monkeypatch.setattr(_mcp_auth, "restore_oauth_credentials", record_restore)

    # Do: while login is in flight, run both reject() and an aborted credential_removal().
    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=oauth_fp)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        initial = await service.resolve(ref)
        assert isinstance(initial, MCPAuthorizationSnapshot)

        login_task = asyncio.create_task(
            service.login(
                "linear", on_url=AsyncMock(), owner=owner_a, principal_scope=scope
            )
        )
        await login_started.wait()

        rejected = await asyncio.wait_for(
            service.reject(
                ref,
                observed_connection_revision=initial.connection_revision,
                reason="http_unauthorized",
            ),
            timeout=0.3,
        )
        assert isinstance(rejected, MCPAuthorizationRequired)

        with pytest.raises(RuntimeError, match="abort"):
            async with service.credential_removal(
                "linear", owner=owner_a, principal_scope=scope
            ):
                raise RuntimeError("abort")

        finish_login.set()
        await login_task

    # Assert: neither reject nor credential_removal (nor its rollback) touched keyring.
    assert discard_calls == []
    assert delete_calls == []
    assert restore_calls == []


@pytest.mark.asyncio
async def test_concurrent_logins_for_same_alias_serialize_and_clean_up_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner_a = _Session()
    owner_b = _Session()
    server = MCPHttp(
        name="linear",
        transport="http",
        url="https://linear.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server], owner=owner_a, principal_scope=scope)
    await service.bind_catalog([server], owner=owner_b, principal_scope=scope)

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    active_count = 0
    max_concurrent = 0

    async def tracking_login(*_args: object, **_kwargs: object) -> None:
        nonlocal active_count, max_concurrent
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        try:
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
        finally:
            active_count -= 1

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", tracking_login)

    # Do
    t1 = asyncio.create_task(
        service.login(
            "linear", on_url=AsyncMock(), owner=owner_a, principal_scope=scope
        )
    )
    await first_started.wait()
    t2 = asyncio.create_task(
        service.login(
            "linear", on_url=AsyncMock(), owner=owner_b, principal_scope=scope
        )
    )
    await asyncio.sleep(0.01)
    assert max_concurrent == 1

    release_first.set()
    await asyncio.gather(t1, t2)

    # Assert: logins never overlapped and tracking maps are clean afterward.
    assert max_concurrent == 1
    assert service._logins_in_flight == {}
    assert service._login_locks == {}


@pytest.mark.asyncio
async def test_resolve_toctou_expired_refresh_logout_and_removal_rollback_respect_login_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    import asyncio

    service = MCPAuthenticationService()
    scope = "account:org-a:ws-a:user-a"
    owner = _Session()
    server = MCPHttp(
        name="linear",
        transport="http",
        url="https://linear.example.test",
        auth=MCPOAuth(type="oauth", scopes=["read"]),
    )
    await service.bind_catalog([server], owner=owner, principal_scope=scope)
    ref = service.reference_for(server, principal_scope=scope)
    oauth_fp = Fingerprint.compute(server)

    delete_calls: list[str] = []
    restore_calls: list[str] = []
    refresh_calls: list[str] = []

    async def record_delete(name: str) -> None:
        delete_calls.append(name)

    async def record_restore(name: str, _backup: object) -> None:
        restore_calls.append(name)

    async def record_refresh(srv: object) -> None:
        refresh_calls.append(str(srv))

    monkeypatch.setattr(_mcp_auth, "delete_oauth_credentials", record_delete)
    monkeypatch.setattr(_mcp_auth, "restore_oauth_credentials", record_restore)
    monkeypatch.setattr(service, "_refresh_oauth", record_refresh)

    # Case 1: _resolve_oauth observes torn state while login finishes perform_oauth_login mid-read.
    read_started = asyncio.Event()
    finish_read = asyncio.Event()
    login_wrote_keyring = asyncio.Event()

    async def slow_load(_name: str) -> None:
        read_started.set()
        await finish_read.wait()
        return None

    async def fast_login(*_args: object, **_kwargs: object) -> None:
        login_wrote_keyring.set()

    storage = AsyncMock()
    storage.get_tokens.return_value = OAuthToken(
        access_token="fresh-token", token_type="Bearer"
    )
    storage.token_expiry_time = time.time() + 3600
    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", fast_login)

    with (
        patch.object(Fingerprint, "load", side_effect=slow_load),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        resolve_task = asyncio.create_task(service.resolve(ref))
        await read_started.wait()
        login_task = asyncio.create_task(
            service.login(
                "linear", on_url=AsyncMock(), owner=owner, principal_scope=scope
            )
        )
        await login_wrote_keyring.wait()
        finish_read.set()
        toctou_result, _ = await asyncio.gather(resolve_task, login_task)

    assert isinstance(toctou_result, MCPAuthorizationRequired)
    assert delete_calls == []

    # Case 2: expired token + concurrent resolve() and logout() during in-flight login.
    ref = service.reference_for(server, principal_scope=scope)
    login_started = asyncio.Event()
    finish_login = asyncio.Event()

    async def blocking_login(*_args: object, **_kwargs: object) -> None:
        login_started.set()
        await finish_login.wait()

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", blocking_login)
    storage.token_expiry_time = time.time() - 10

    with (
        patch.object(Fingerprint, "load", new=AsyncMock(return_value=oauth_fp)),
        patch("vibe.app_server._mcp_auth.KeyringTokenStorage", return_value=storage),
    ):
        login_task = asyncio.create_task(
            service.login(
                "linear", on_url=AsyncMock(), owner=owner, principal_scope=scope
            )
        )
        await login_started.wait()
        expired_result = await asyncio.wait_for(service.resolve(ref), timeout=0.3)
        await asyncio.wait_for(
            service.logout("linear", owner=owner, principal_scope=scope), timeout=0.3
        )
        finish_login.set()
        await login_task

    assert isinstance(expired_result, MCPAuthorizationRequired)
    assert expired_result.reason == "expired"
    assert refresh_calls == []
    assert delete_calls == []

    # Case 3: login starts during credential_removal yield; rollback must not restore stale backup.
    monkeypatch.setattr(
        _mcp_auth, "snapshot_oauth_credentials", AsyncMock(return_value=object())
    )
    login_started.clear()
    finish_login.clear()
    with pytest.raises(RuntimeError, match="abort-after-login"):
        async with service.credential_removal(
            "linear", owner=owner, principal_scope=scope
        ):
            login_task = asyncio.create_task(
                service.login(
                    "linear", on_url=AsyncMock(), owner=owner, principal_scope=scope
                )
            )
            await login_started.wait()
            raise RuntimeError("abort-after-login")
    finish_login.set()
    await login_task
    assert restore_calls == []

    # Case 4: failing login + cancelled queued login clean up tracking slots completely.
    fail_started = asyncio.Event()
    release_fail = asyncio.Event()

    async def failing_login(*_args: object, **_kwargs: object) -> None:
        fail_started.set()
        await release_fail.wait()
        raise RuntimeError("oauth failed")

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", failing_login)
    t_fail = asyncio.create_task(
        service.login("linear", on_url=AsyncMock(), owner=owner, principal_scope=scope)
    )
    await fail_started.wait()
    t_cancel = asyncio.create_task(
        service.login("linear", on_url=AsyncMock(), owner=owner, principal_scope=scope)
    )
    await asyncio.sleep(0.01)
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel
    release_fail.set()
    with pytest.raises(RuntimeError, match="oauth failed"):
        await t_fail

    assert service._logins_in_flight == {}
    assert service._login_locks == {}

    # Case 5: logout() waiting on state_key does not delete tokens from a login
    # that started and finished while logout() was queued on the lock.
    delete_calls.clear()
    scope_b = "account:b"
    owner_b = _Session()
    await service.bind_catalog([server], owner=owner_b, principal_scope=scope_b)
    fp = _mcp_auth._server_fingerprint(server)
    state_key_a = (scope, "linear", fp)

    async def quick_login(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", quick_login)
    async with service._acquire_state_lock(state_key_a):
        logout_task = asyncio.create_task(
            service.logout("linear", owner=owner, principal_scope=scope)
        )
        await asyncio.sleep(0.01)
        await service.login(
            "linear", on_url=AsyncMock(), owner=owner_b, principal_scope=scope_b
        )
    await logout_task
    assert delete_calls == []

    # Case 6: queued login invalidated before acquiring login_lock does not run.
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    login_calls = 0

    async def counted_login(*_args: object, **_kwargs: object) -> None:
        nonlocal login_calls
        login_calls += 1
        first_started.set()
        await release_first.wait()

    monkeypatch.setattr(_mcp_auth, "perform_oauth_login", counted_login)
    t_first = asyncio.create_task(
        service.login(
            "linear", on_url=AsyncMock(), owner=owner_b, principal_scope=scope_b
        )
    )
    await first_started.wait()
    t_queued = asyncio.create_task(
        service.login("linear", on_url=AsyncMock(), owner=owner, principal_scope=scope)
    )
    await asyncio.sleep(0.01)
    service.invalidate_principal(scope)
    release_first.set()
    await t_first
    await t_queued
    assert login_calls == 1
    assert service._logins_in_flight == {}
    assert service._login_locks == {}
