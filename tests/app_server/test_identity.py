from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_account_gateway import FakeAccountGateway
from vibe.app_server._connection_protocol import (
    ClientCapabilities,
    ClientInfo,
    PlatformCredentialsCapability,
    PlatformCredentialsResolveParams,
    PlatformCredentialsSnapshot,
)
from vibe.app_server._identity import (
    HttpIdentityGateway,
    IdentityController,
    IdentityGatewayUnauthorized,
    IdentityGatewayUnavailable,
    IdentityResult,
)
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._sign_in_endpoints import SignInEndpoints
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import AccountPlanKind, IdentityEntityView, IdentityView
from vibe.app_server.protocol import (
    IdentityReadParams,
    IdentityReadResponse,
    ServerRequest,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.identity_cache import IdentityCache
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialIdentity,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.setup.auth._oidc_tenant import OidcTenant
from vibe.setup.auth.whoami import SharedAccountGateway, WhoAmICache, WhoAmIResult


@pytest.mark.parametrize(
    ("first_name", "last_name", "email", "expected"),
    [
        ("Ada", "Lovelace", "ada@example.com", "Ada Lovelace"),
        ("Ada", None, "ada@example.com", "Ada"),
        (None, "Lovelace", "ada@example.com", "ada@example.com"),
        (None, None, "ada@example.com", "ada@example.com"),
        (None, None, None, None),
    ],
)
def test_identity_view_name_resolution(
    first_name: str | None,
    last_name: str | None,
    email: str | None,
    expected: str | None,
) -> None:
    view = IdentityView(
        id="user-1", email=email, first_name=first_name, last_name=last_name
    )
    assert view.name == expected


@pytest.mark.asyncio
async def test_http_identity_gateway_parses_response(respx_mock) -> None:
    route = respx_mock.get("https://api.mistral.ai/v1/users/me").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "user-1",
                "email": "ada@example.com",
                "first_name": "Ada",
                "last_name": "Lovelace",
                "workspace": {"id": "ws-1", "name": "Analytical Engine"},
                "organization": {"id": "org-1", "name": "Mistral"},
            },
        )
    )

    result = await HttpIdentityGateway().read(
        base_url="https://api.mistral.ai/v1",
        credentials=ApiKeyPlatformCredentialProvider.from_api_key("server-secret"),
    )

    assert result.id == "user-1"
    assert result.workspace is not None
    assert result.workspace.name == "Analytical Engine"
    assert route.calls.last.request.headers["Authorization"] == "Bearer server-secret"


@pytest.mark.asyncio
async def test_http_identity_gateway_accepts_an_expiring_oauth_snapshot(
    respx_mock,
) -> None:
    route = respx_mock.get("https://api.mistral.ai/v1/users/me").mock(
        return_value=httpx.Response(200, json={"id": "user-1"})
    )
    credentials = AsyncMock(spec=PlatformCredentialProvider)
    credentials.resolve.return_value = PlatformCredentialSnapshot(
        kind="oauth_access_token",
        headers={"Authorization": "Bearer oauth-access-token"},
        cache_namespace="oauth:desktop-connection",
        revision="oauth:revision-1",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        source="desktop",
    )

    result = await HttpIdentityGateway().read(
        base_url="https://api.mistral.ai/v1", credentials=credentials
    )

    assert result.id == "user-1"
    assert route.calls.last.request.headers["Authorization"] == (
        "Bearer oauth-access-token"
    )


@pytest.mark.asyncio
async def test_http_identity_gateway_ignores_extra_response_fields(respx_mock) -> None:
    respx_mock.get("https://api.mistral.ai/v1/users/me").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "user-1",
                "email": "ada@example.com",
                "api_key": "leaked-secret",
            },
        )
    )

    result = await HttpIdentityGateway().read(
        base_url="https://api.mistral.ai/v1",
        credentials=ApiKeyPlatformCredentialProvider.from_api_key("server-secret"),
    )

    assert result == IdentityResult(id="user-1", email="ada@example.com")
    assert "leaked-secret" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_http_identity_gateway_maps_unauthorized_status(
    respx_mock, status_code: int
) -> None:
    respx_mock.get("https://api.mistral.ai/v1/users/me").mock(
        return_value=httpx.Response(status_code)
    )

    with pytest.raises(IdentityGatewayUnauthorized):
        await HttpIdentityGateway().read(
            base_url="https://api.mistral.ai/v1",
            credentials=ApiKeyPlatformCredentialProvider.from_api_key("server-secret"),
        )


@pytest.mark.asyncio
async def test_http_identity_gateway_maps_server_error_to_unavailable(
    respx_mock,
) -> None:
    respx_mock.get("https://api.mistral.ai/v1/users/me").mock(
        return_value=httpx.Response(500)
    )

    with pytest.raises(IdentityGatewayUnavailable):
        await HttpIdentityGateway().read(
            base_url="https://api.mistral.ai/v1",
            credentials=ApiKeyPlatformCredentialProvider.from_api_key("server-secret"),
        )


@pytest.mark.asyncio
async def test_http_identity_gateway_maps_malformed_response_to_unavailable(
    respx_mock,
) -> None:
    # Producer contract: dashboard/users/public/schemas.py::UserIdentity requires
    # a string id. Exercise the client-side guard with a response that violates it.
    respx_mock.get("https://api.mistral.ai/v1/users/me").mock(
        return_value=httpx.Response(200, json={"id": 123})
    )

    with pytest.raises(IdentityGatewayUnavailable, match="Invalid identity response"):
        await HttpIdentityGateway().read(
            base_url="https://api.mistral.ai/v1",
            credentials=ApiKeyPlatformCredentialProvider.from_api_key("server-secret"),
        )


@pytest.mark.asyncio
async def test_http_identity_gateway_maps_transport_failure_to_unavailable(
    respx_mock,
) -> None:
    request = httpx.Request("GET", "https://api.mistral.ai/v1/users/me")
    respx_mock.get(request.url).mock(
        side_effect=httpx.ConnectError("identity unavailable", request=request)
    )

    with pytest.raises(IdentityGatewayUnavailable):
        await HttpIdentityGateway().read(
            base_url="https://api.mistral.ai/v1",
            credentials=ApiKeyPlatformCredentialProvider.from_api_key("server-secret"),
        )


def _browser_identity() -> IdentityResult:
    return IdentityResult.model_validate({
        "id": "user-1",
        "email": "ada@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        "organization": {"id": "org-browser", "name": "Domain Logic"},
    })


class _StaticIdentityGateway:
    def __init__(self, result: IdentityResult) -> None:
        self._result = result

    async def read(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
    ) -> IdentityResult:
        del base_url, credentials, timeout
        return self._result


def _identity_host() -> Any:
    return cast(
        Any,
        SimpleNamespace(
            config=build_test_vibe_config(), identity_cache=IdentityCache()
        ),
    )


def _oidc_account_context(
    *,
    organization_id: str | None = "org-personal",
    organization_name: str | None = "Personal",
    workspace_id: str | None = "ws-personal",
    workspace_name: str | None = "Personal Default",
) -> WhoAmIResult:
    return WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="FREE",
        organization_id=organization_id,
        organization_name=organization_name,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
    )


def _oidc_provider() -> PlatformCredentialProvider:
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    class _OidcProvider(CliOidcPlatformCredentialProvider):
        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            return PlatformCredentialSnapshot(
                kind="oidc_id_token",
                headers={"Authorization": "Bearer <SECRET>"},
                cache_namespace="cli-oidc:test",
                revision="rev-1",
                principal="oidc:v1:user-1:personal",
            )

    return _OidcProvider(
        OidcTenantResolver(), id_token=None, stored_tokens=lambda: None
    )


@pytest.mark.asyncio
async def test_identity_controller_keeps_tenant_for_api_key_credentials() -> None:
    account_gateway = FakeAccountGateway(_oidc_account_context())
    controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: ApiKeyPlatformCredentialProvider.from_api_key("sk-test"),
        account_gateway=account_gateway,
    )

    view = await controller.read()

    assert view is not None
    assert view.email == "ada@example.com"
    assert view.workspace is not None
    assert view.workspace.id == "ws-browser"
    assert view.workspace.name == "Domain Logic WS"
    assert view.organization is not None
    assert view.organization.id == "org-browser"
    assert view.organization.name == "Domain Logic"
    assert account_gateway.calls == []


@pytest.mark.asyncio
async def test_identity_controller_populates_oidc_tenant_from_account_context() -> None:
    account_gateway = FakeAccountGateway(_oidc_account_context())
    controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _oidc_provider(),
        account_gateway=SharedAccountGateway(account_gateway),
    )

    view = await controller.read()

    assert view is not None
    assert view.id == "user-1"
    assert view.email == "ada@example.com"
    assert view.first_name == "Ada"
    assert view.last_name == "Lovelace"
    assert view.workspace == IdentityEntityView(
        id="ws-personal", name="Personal Default"
    )
    assert view.organization == IdentityEntityView(id="org-personal", name="Personal")
    assert len(account_gateway.calls) == 1
    dumped = view.model_dump(mode="json")
    assert dumped == {
        "id": "user-1",
        "email": "ada@example.com",
        "firstName": "Ada",
        "lastName": "Lovelace",
        "workspace": {"id": "ws-personal", "name": "Personal Default"},
        "organization": {"id": "org-personal", "name": "Personal"},
    }


class _SignedInOidc:
    """A Desktop connection's ID token, signed in to a self-hosted server."""

    def sign_in_endpoints(self) -> SignInEndpoints | None:
        return SignInEndpoints.from_audience("https://api.mais.example")

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        del target
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={"Authorization": "Bearer <SECRET>"},
            cache_namespace="desktop-oidc:test",
            revision="rev-1",
            principal="oidc:v1:user-1:personal",
        )


@pytest.mark.asyncio
async def test_identity_controller_reads_no_account_context_on_a_self_hosted_server() -> (
    None
):
    """*Prepare*: An ID-token session signed in to a self-hosted server, whose
    console does not serve a token's account read.
    *Do*: Read the identity.
    *Assert*: The user is named without the console being read, and without a
    tenant the server did not vouch for.
    """
    # Prepare
    host = cast(
        Any,
        SimpleNamespace(
            config=build_test_vibe_config(), identity_cache=IdentityCache()
        ),
    )
    account_gateway = FakeAccountGateway(_oidc_account_context())
    controller = IdentityController(
        host,
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=cast(Any, lambda _: _SignedInOidc()),
        account_gateway=SharedAccountGateway(account_gateway),
    )

    # Do
    view = await controller.read()

    # Assert
    assert view is not None
    assert view.email == "ada@example.com"
    assert (view.workspace, view.organization) == (None, None)
    assert account_gateway.calls == []


@pytest.mark.asyncio
async def test_identity_controller_populates_oidc_tenant_from_whoami_cache() -> None:
    host = _identity_host()
    whoami_cache = WhoAmICache()
    whoami_cache.populate(
        base_url=host.config.console_base_url,
        principal="oidc:v1:user-1:personal",
        result=_oidc_account_context(),
    )
    controller = IdentityController(
        host,
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _oidc_provider(),
        whoami_cache=whoami_cache,
    )

    view = await controller.read()

    assert view is not None
    assert view.workspace == IdentityEntityView(
        id="ws-personal", name="Personal Default"
    )
    assert view.organization == IdentityEntityView(id="org-personal", name="Personal")


@pytest.mark.asyncio
async def test_identity_controller_omits_incomplete_oidc_account_context_entities() -> (
    None
):
    account_gateway = FakeAccountGateway(
        _oidc_account_context(
            organization_id="org-personal",
            organization_name=None,
            workspace_id="ws-personal",
            workspace_name="Personal Default",
        )
    )
    controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _oidc_provider(),
        account_gateway=SharedAccountGateway(account_gateway),
    )

    view = await controller.read()

    assert view is not None
    assert view.organization is None
    assert view.workspace == IdentityEntityView(
        id="ws-personal", name="Personal Default"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unavailable", "unauthorized"), [(True, False), (False, True)]
)
async def test_identity_controller_omits_untrusted_tenant_for_oidc_when_account_context_fails(
    unavailable: bool, unauthorized: bool
) -> None:
    account_gateway = FakeAccountGateway(
        unavailable=unavailable, unauthorized=unauthorized
    )
    controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _oidc_provider(),
        account_gateway=SharedAccountGateway(account_gateway),
    )

    view = await controller.read()

    assert view is not None
    assert view.id == "user-1"
    assert view.email == "ada@example.com"
    assert view.first_name == "Ada"
    assert view.last_name == "Lovelace"
    assert view.workspace is None
    assert view.organization is None
    # Preserve explicit null fields for ACP / IDE IdentityDtoSchema contract.
    dumped = view.model_dump(mode="json")
    assert dumped["workspace"] is None
    assert dumped["organization"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared", "cached", "direct", "timeout"])
async def test_identity_controller_fails_closed_on_unexpected_oidc_account_context_error_or_timeout(
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["shared", "cached", "direct", "timeout"],
) -> None:
    import vibe.app_server._identity as identity_module

    class _ExplodingAccountGateway:
        async def read(
            self,
            *,
            base_url: str,
            credentials: PlatformCredentialProvider,
            timeout: float | None = None,
        ) -> WhoAmIResult:
            del base_url, credentials, timeout
            if mode == "timeout":
                await asyncio.sleep(10)
            raise RuntimeError("boom")

    if mode == "timeout":
        monkeypatch.setattr(identity_module, "_ACCOUNT_CONTEXT_TIMEOUT_SECONDS", 0.02)

    gateway = _ExplodingAccountGateway()
    controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _oidc_provider(),
        account_gateway=(
            SharedAccountGateway(gateway) if mode in {"shared", "timeout"} else gateway
        ),
        whoami_cache=WhoAmICache() if mode == "cached" else None,
    )

    view = await controller.read()

    assert view is not None
    assert view.id == "user-1"
    assert view.email == "ada@example.com"
    assert view.workspace is None
    assert view.organization is None
    dumped = view.model_dump(mode="json")
    assert dumped["workspace"] is None
    assert dumped["organization"] is None


@pytest.mark.asyncio
async def test_identity_controller_omits_tenant_for_oauth_and_unknown_credentials() -> (
    None
):
    class _OAuthProvider:
        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            return PlatformCredentialSnapshot(
                kind="oauth_access_token",
                headers={"Authorization": "Bearer <SECRET>"},
                cache_namespace="oauth:test",
                revision="rev-oauth",
            )

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: Literal["http_unauthorized"],
        ) -> PlatformCredentialResult:
            del target, observed, reason
            return PlatformCredentialRequired(reason="rejected")

    class _FlakyProvider(_OAuthProvider):
        def __init__(self) -> None:
            self._calls = 0

        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            self._calls += 1
            if self._calls == 1:
                return PlatformCredentialSnapshot(
                    kind="api_key",
                    headers={"Authorization": "Bearer sk-ephemeral"},
                    cache_namespace="custom:flaky",
                    revision="rev-flaky",
                )
            return PlatformCredentialRequired(reason="transient")

    oauth_account = FakeAccountGateway(_oidc_account_context())
    oauth_controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _OAuthProvider(),
        account_gateway=oauth_account,
    )
    oauth_view = await oauth_controller.read()
    assert oauth_view is not None
    assert oauth_view.workspace is None
    assert oauth_view.organization is None
    assert oauth_account.calls == []

    flaky_account = FakeAccountGateway(_oidc_account_context())
    flaky_controller = IdentityController(
        _identity_host(),
        gateway=_StaticIdentityGateway(_browser_identity()),
        credentials=lambda _: _FlakyProvider(),
        account_gateway=flaky_account,
    )
    flaky_view = await flaky_controller.read()
    assert flaky_view is not None
    assert flaky_view.workspace is None
    assert flaky_view.organization is None
    assert flaky_account.calls == []


def _oidc_id_token(subject: str = "user-1") -> str:
    def part(value: Mapping[str, object]) -> str:
        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    claims = {"iss": "https://auth.mistral.ai", "aud": "desktop", "sub": subject}
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account_gateway", "expected_workspace", "expected_organization"),
    [
        (
            FakeAccountGateway(_oidc_account_context()),
            IdentityEntityView(id="ws-personal", name="Personal Default"),
            IdentityEntityView(id="org-personal", name="Personal"),
        ),
        (FakeAccountGateway(unavailable=True), None, None),
    ],
)
async def test_identity_read_rpc_populates_or_fails_closed_for_oidc_account_context(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    account_gateway: FakeAccountGateway,
    expected_workspace: IdentityEntityView | None,
    expected_organization: IdentityEntityView | None,
) -> None:
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-personal", "ws-personal")),
    )
    token = _oidc_id_token()
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        account_gateway=SharedAccountGateway(account_gateway),
        identity_gateway=_StaticIdentityGateway(_browser_identity()),
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)

    async def broker() -> None:
        async for message in client.incoming():
            if not isinstance(message, ServerRequest):
                continue
            if message.method != "platformCredentials/resolve":
                continue
            params = PlatformCredentialsResolveParams.model_validate(message.params)
            await client.respond(
                message.id,
                PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oidc_id_token",
                    token=token,
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="desktop-oidc-rev",
                ),
            )

    broker_task: asyncio.Task[None] | None = None
    session_id: str | None = None
    try:
        await client.initialize(
            ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oidc_id_token"
                )
            ),
        )
        await client.notify("initialized")
        broker_task = asyncio.create_task(broker())
        started = validate_wire(
            SessionStartResponse,
            await client.request("session/start", SessionStartParams()),
        )
        session_id = started.state.session.id

        identity = validate_wire(
            IdentityReadResponse,
            await client.request(
                "identity/read", IdentityReadParams(session_id=session_id)
            ),
        ).identity

        assert identity is not None
        assert identity.id == "user-1"
        assert identity.workspace == expected_workspace
        assert identity.organization == expected_organization
        assert len(account_gateway.calls) == 1
    finally:
        if session_id is not None:
            with suppress(Exception):
                await client.request(
                    "session/stop", SessionStopParams(session_id=session_id)
                )
        await client.close()
        if broker_task is not None:
            broker_task.cancel()
            with suppress(asyncio.CancelledError):
                await broker_task
