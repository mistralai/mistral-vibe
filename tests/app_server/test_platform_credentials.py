from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import tomllib
from unittest.mock import AsyncMock

from git import Repo
import httpx2
import pytest
import tomli_w

from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from tests.stubs.process_services import FakeModelCatalogServer, FakeOrgConfigServer
from vibe.app_server._connection_protocol import (
    ClientAccount,
    ClientCapabilities,
    ClientInfo,
    InitializeParams,
    PlatformCredentialsCapability,
    PlatformCredentialsRegistration,
    PlatformCredentialsResolveParams,
    PlatformCredentialsSnapshot,
    PlatformCredentialsUnavailable,
)
from vibe.app_server._model import validate_wire
from vibe.app_server._platform_credentials import (
    ConnectionPlatformCredentialProvider,
    aliases_from_declaration,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AutoWorktreeInput,
    IdentityReadParams,
    IdentityReadResponse,
    ProtocolError,
    ProtocolErrorCode,
    ServerRequest,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.core.identity import IdentityResult
from vibe.core.llm import model_probe
from vibe.core.llm.utility_completion import FAST_MODEL_CANDIDATES
from vibe.core.platform_auth import (
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.setup.auth._oidc_config import OidcError
from vibe.setup.auth._oidc_tenant import (
    OidcTenant,
    OidcTenantResolver,
    OidcUnauthorized,
)

# Captured before the conftest fixture stubs it out.
_REAL_PROBE = model_probe._probe


class _ResolvingIdentityGateway:
    def __init__(self) -> None:
        self.snapshots: list[PlatformCredentialSnapshot] = []

    async def read(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
    ) -> IdentityResult:
        del timeout
        resolved = await credentials.resolve(
            PlatformCredentialTarget(base_url=base_url)
        )
        if not isinstance(resolved, PlatformCredentialSnapshot):
            raise RuntimeError("Expected the identity credential to resolve")
        self.snapshots.append(resolved)
        return IdentityResult.model_validate({
            "id": "desktop-user",
            "workspace": {"id": "ws-browser", "name": "Browser Workspace"},
            "organization": {"id": "org-browser", "name": "Browser Org"},
        })


@pytest.mark.asyncio
async def test_resolves_desktop_access_token_for_platform_origin() -> None:
    requests: list[PlatformCredentialsResolveParams] = []

    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requests.append(params)
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token="access-token",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision="revision-1",
        )

    provider = ConnectionPlatformCredentialProvider(
        resolve, tenants=OidcTenantResolver()
    )
    result = await provider.resolve(
        PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    )

    assert isinstance(result, PlatformCredentialSnapshot)
    assert result.headers == {"Authorization": "Bearer access-token"}
    assert result.expires_at == datetime.fromtimestamp(2_000_000_000, tz=UTC)
    assert requests == [
        PlatformCredentialsResolveParams(
            audience="https://api.mistral.ai", minimum_validity_ms=60_000
        )
    ]
    assert "access-token" not in repr(result)


@pytest.mark.asyncio
async def test_rejection_is_revision_aware() -> None:
    rejected_revisions: list[str | None] = []

    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        rejected_revisions.append(params.rejected_revision)
        revision = (
            "revision-2" if params.rejected_revision == "revision-1" else "revision-1"
        )
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token="new-access-token"
            if revision == "revision-2"
            else "old-access-token",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=revision,
        )

    provider = ConnectionPlatformCredentialProvider(
        resolve, tenants=OidcTenantResolver()
    )
    target = PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    first = await provider.resolve(target)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert first.revision == "revision-1"

    result = await provider.reject(
        target, observed=first.identity, reason="http_unauthorized"
    )

    assert isinstance(result, PlatformCredentialSnapshot)
    assert result.revision == "revision-2"
    assert rejected_revisions == [None, "revision-1"]


@pytest.mark.asyncio
async def test_invalidation_discards_an_in_flight_snapshot() -> None:
    requested = asyncio.Event()
    release = asyncio.Event()

    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requested.set()
        await release.wait()
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token="stale-access-token",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision="stale-revision",
        )

    provider = ConnectionPlatformCredentialProvider(
        resolve, tenants=OidcTenantResolver()
    )
    pending = asyncio.create_task(
        provider.resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
    )
    await requested.wait()
    provider.invalidate()
    release.set()

    assert await pending == PlatformCredentialRequired(
        reason="reauthentication_required"
    )


@pytest.mark.asyncio
async def test_unavailable_response_never_falls_back_to_an_api_key() -> None:
    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsUnavailable:
        del params
        return PlatformCredentialsUnavailable(
            status="unavailable", reason="reauthentication_required"
        )

    provider = ConnectionPlatformCredentialProvider(
        resolve, tenants=OidcTenantResolver()
    )

    assert await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    ) == PlatformCredentialRequired(reason="reauthentication_required")


@pytest.mark.asyncio
async def test_app_server_resolves_host_credentials_over_json_rpc(
    process_services: ProcessServices,
) -> None:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
        ClientCapabilities(
            platform_credentials=PlatformCredentialsCapability(
                version=1, kind="oauth_access_token"
            )
        ),
    )
    await client.notify("initialized")
    provider = server._server.platform_credentials("MISTRAL_API_KEY")
    resolution = asyncio.create_task(
        provider.resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
    )
    incoming = client.incoming()

    request = await anext(incoming)
    assert isinstance(request, ServerRequest)
    assert request.method == "platformCredentials/resolve"
    assert request.params == {
        "audience": "https://api.mistral.ai",
        "minimumValidityMs": 60_000,
    }
    await client.respond(
        request.id,
        {
            "status": "ready",
            "kind": "oauth_access_token",
            "token": "desktop-access-token",
            "audience": "https://api.mistral.ai",
            "expiresAt": 2_000_000_000_000,
            "revision": "desktop-revision-1",
        },
    )

    resolved = await resolution
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {"Authorization": "Bearer desktop-access-token"}

    stale_resolution = asyncio.create_task(
        provider.resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
    )
    stale_request = await anext(incoming)
    assert isinstance(stale_request, ServerRequest)
    await client.notify("platformCredentials/invalidated", {"reason": "logout"})
    await client.respond(
        stale_request.id,
        {
            "status": "ready",
            "kind": "oauth_access_token",
            "token": "stale-desktop-access-token",
            "audience": "https://api.mistral.ai",
            "expiresAt": 2_000_000_000_000,
            "revision": "stale-desktop-revision",
        },
    )
    assert await stale_resolution == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    await incoming.aclose()
    await client.close()


@pytest.mark.asyncio
async def test_connection_without_capability_keeps_api_key_mode(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "cli-api-key")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(ClientInfo(name="cli-test", version="1", entrypoint="cli"))
    await client.notify("initialized")

    provider = server._server.platform_credentials("MISTRAL_API_KEY")
    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.kind == "api_key"
    assert resolved.headers == {"Authorization": "Bearer cli-api-key"}
    await client.close()


@pytest.mark.asyncio
async def test_identity_read_uses_connection_oauth_credentials(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "api-key-that-must-not-be-used")
    gateway = _ResolvingIdentityGateway()
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        identity_gateway=gateway,
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    requests: list[PlatformCredentialsResolveParams] = []

    async def broker() -> None:
        async for message in client.incoming():
            if not isinstance(message, ServerRequest):
                continue
            if message.method != "platformCredentials/resolve":
                continue
            params = PlatformCredentialsResolveParams.model_validate(message.params)
            requests.append(params)
            await client.respond(
                message.id,
                PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oauth_access_token",
                    token="desktop-identity-token",
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="desktop-identity-revision",
                ),
            )

    broker_task: asyncio.Task[None] | None = None
    session_id: str | None = None
    try:
        await client.initialize(
            ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oauth_access_token"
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
        assert identity.id == "desktop-user"
        assert identity.workspace is None
        assert identity.organization is None
        assert requests
        assert all(request.audience == "https://api.mistral.ai" for request in requests)
        assert gateway.snapshots
        assert all(
            snapshot.kind == "oauth_access_token" for snapshot in gateway.snapshots
        )
        assert all(
            snapshot.headers == {"Authorization": "Bearer desktop-identity-token"}
            for snapshot in gateway.snapshots
        )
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


@pytest.mark.asyncio
async def test_identity_read_without_capability_keeps_api_key_credentials(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "cli-identity-api-key")
    gateway = _ResolvingIdentityGateway()
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        identity_gateway=gateway,
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    session_id: str | None = None
    try:
        await client.initialize(
            ClientInfo(name="cli-test", version="1", entrypoint="cli")
        )
        await client.notify("initialized")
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
        assert identity.id == "desktop-user"
        assert identity.workspace is not None
        assert identity.workspace.name == "Browser Workspace"
        assert identity.organization is not None
        assert identity.organization.name == "Browser Org"
        assert gateway.snapshots
        assert all(snapshot.kind == "api_key" for snapshot in gateway.snapshots)
        assert all(
            snapshot.headers == {"Authorization": "Bearer cli-identity-api-key"}
            for snapshot in gateway.snapshots
        )
    finally:
        if session_id is not None:
            with suppress(Exception):
                await client.request(
                    "session/stop", SessionStopParams(session_id=session_id)
                )
        await client.close()


def _id_token(subject: str = "desktop-user") -> str:
    def part(value: Mapping[str, object]) -> str:
        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    claims = {"iss": "https://auth.mistral.ai", "aud": "desktop", "sub": subject}
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


def _http_status_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "https://api.mistral.ai/v1/users/me/workspaces")
    return httpx2.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx2.Response(status, request=request),
    )


def _id_token_resolver(
    token: str,
    requests: list[PlatformCredentialsResolveParams] | None = None,
    *,
    organization_id: str | None = None,
    workspace_id: str | None = None,
):
    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        if requests is not None:
            requests.append(params)
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=token,
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=f"revision-{len(requests or [])}",
            organization_id=organization_id,
            workspace_id=workspace_id,
        )

    return resolve


@pytest.mark.asyncio
async def test_desktop_id_token_carries_the_discovered_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    token = _id_token()
    discover = AsyncMock(return_value=OidcTenant("org-1", "ws-1"))
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
    )

    first = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )
    second = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(first, PlatformCredentialSnapshot)
    assert first.kind == "oidc_id_token"
    assert first.follows_redirects is False
    assert first.headers == {
        "Authorization": f"Bearer {token}",
        "x-external-organization-id": "org-1",
        "x-external-workspace-id": "ws-1",
    }
    assert first.principal is not None
    assert first.principal.startswith("oidc:v1:")
    assert provider.cached_principal() == first.principal
    assert isinstance(second, PlatformCredentialSnapshot)
    assert second.principal == first.principal
    discover.assert_awaited_once_with("https://api.mistral.ai", token, "")


@pytest.mark.asyncio
async def test_desktop_id_token_honors_the_tenant_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user with workspaces in more than one organization would be resolved
    into the first one in the discovery list, which may be the org without the
    model entitlement. The tenant overrides exist for exactly that, and a
    Desktop whose launch command or environment sets them must not have its
    requests silently land in another organization.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "chosen-org")
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "chosen-workspace")
    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token),
        kind="oidc_id_token",
        # An override that reaches discovery is a bug: the whole point of the
        # explicit selection is that no guesswork runs at all.
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {
        "Authorization": f"Bearer {token}",
        "x-external-organization-id": "chosen-org",
        "x-external-workspace-id": "chosen-workspace",
    }


@pytest.mark.asyncio
async def test_desktop_id_token_uses_the_tenant_the_desktop_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(
            token,
            organization_id="5DD1788a-dd1b-43f5-b95c-aeb48676a276",
            workspace_id="f8539dce-729c-4200-a52c-88208cebc654",
        ),
        kind="oidc_id_token",
        # A named tenant that still reaches discovery would defeat it.
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {
        "Authorization": f"Bearer {token}",
        "x-external-organization-id": "5dd1788a-dd1b-43f5-b95c-aeb48676a276",
        "x-external-workspace-id": "f8539dce-729c-4200-a52c-88208cebc654",
    }


@pytest.mark.asyncio
async def test_tenant_env_override_beats_the_desktop_named_tenant(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "pinned-org")
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(
            token, organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276"
        ),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )

    with caplog.at_level(
        logging.WARNING, logger="vibe.app_server._platform_credentials"
    ):
        resolved = await provider.resolve(
            PlatformCredentialTarget("https://api.mistral.ai/v1")
        )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "pinned-org"
    assert "shadows" in caplog.text
    assert "5dd1788a-dd1b-43f5-b95c-aeb48676a276" in caplog.text


@pytest.mark.asyncio
async def test_desktop_id_token_env_workspace_beats_the_desktop_named_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace-only override reaches discovery filtered to it, so that
    workspace's own organization answers and the pair cannot disagree.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "chosen-workspace")
    token = _id_token()
    discover = AsyncMock(return_value=OidcTenant("org-2", "chosen-workspace"))
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(
            token,
            organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276",
            workspace_id="f8539dce-729c-4200-a52c-88208cebc654",
        ),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
    )

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {
        "Authorization": f"Bearer {token}",
        "x-external-organization-id": "org-2",
        "x-external-workspace-id": "chosen-workspace",
    }
    discover.assert_awaited_once_with(
        "https://api.mistral.ai", token, "chosen-workspace"
    )


@pytest.mark.asyncio
async def test_malformed_desktop_named_tenant_falls_back_to_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    token = _id_token()
    discover = AsyncMock(return_value=OidcTenant("org-1", "ws-1"))
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token, organization_id="not-a-uuid"),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
    )

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["x-external-organization-id"] == "org-1"
    discover.assert_awaited_once_with("https://api.mistral.ai", token, "")


@pytest.mark.asyncio
async def test_malformed_desktop_named_workspace_keeps_the_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(
            token,
            organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276",
            workspace_id="not-a-uuid",
        ),
        kind="oidc_id_token",
        # A named organization that still reaches discovery would defeat it.
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {
        "Authorization": f"Bearer {token}",
        "x-external-organization-id": "5dd1788a-dd1b-43f5-b95c-aeb48676a276",
    }


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        httpx2.ConnectError("offline"),
        _http_status_error(503),
        _http_status_error(429),
    ],
    ids=["timeout", "offline", "server-error", "rate-limited"],
)
@pytest.mark.asyncio
async def test_desktop_id_token_discovery_without_an_answer_is_transient(
    failure: Exception,
) -> None:
    """*Prepare*: A Desktop ID token whose workspace discovery gets no usable
      answer: it fails, times out, or the platform is down or busy.
    *Do*: Resolve the credential.
    *Assert*: It is ``transient``, which waits and retries, not a request to
      sign in again: nothing said the sign-in was bad.
    """
    # Prepare
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token()),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=failure)),
    )

    # Do
    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    # Assert
    assert result == PlatformCredentialRequired(reason="transient")


@pytest.mark.parametrize(
    "failure",
    [
        OidcError(
            "No accessible OIDC workspace found; check membership or workspace override"
        ),
        _http_status_error(403),
        ValueError("unreadable workspaces page"),
    ],
    ids=["no-workspace", "forbidden", "unreadable-answer"],
)
@pytest.mark.asyncio
async def test_desktop_id_token_discovery_refusal_requires_sign_in(
    failure: Exception,
) -> None:
    """*Prepare*: A Desktop ID token whose workspace discovery answers that the
      user has no workspace, refuses the request, or answers with a page this
      client cannot read.
    *Do*: Resolve the credential.
    *Assert*: It asks to sign in again, as before: the same request fails the
      same way until the user's access changes.
    """
    # Prepare
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token()),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=failure)),
    )

    # Do
    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    # Assert
    assert result == PlatformCredentialRequired(reason="reauthentication_required")


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("Desktop platform credential request failed"),
        PlatformCredentialsUnavailable(status="unavailable", reason="transient"),
    ],
    ids=["broker-error", "desktop-transient"],
)
@pytest.mark.asyncio
async def test_a_desktop_that_cannot_answer_is_transient(
    answer: Exception | PlatformCredentialsUnavailable,
) -> None:
    """*Prepare*: A Desktop broker that fails to answer (the app server raises
      for a JSON-RPC error or an unreadable answer), or answers ``transient``.
    *Do*: Resolve the credential.
    *Assert*: It is ``transient``.
    """

    # Prepare
    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsUnavailable:
        del params
        if isinstance(answer, Exception):
            raise answer
        return answer

    provider = ConnectionPlatformCredentialProvider(
        resolve, kind="oidc_id_token", tenants=OidcTenantResolver()
    )

    # Do
    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    # Assert
    assert result == PlatformCredentialRequired(reason="transient")


@pytest.mark.parametrize(
    "answer",
    [
        {"code": -32603, "message": "broker failed"},
        {
            "status": "ready",
            "kind": "oidc_id_token",
            "token": "t",
            "audience": "https://api.mistral.ai",
            "expiresAt": 2_000_000_000_000,
            "revision": "r",
            "unknownField": "from a newer Desktop",
        },
    ],
    ids=["json-rpc-error", "unknown-field"],
)
@pytest.mark.asyncio
async def test_a_desktop_answer_the_app_server_cannot_use_is_transient(
    process_services: ProcessServices, answer: dict[str, object]
) -> None:
    """*Prepare*: A Desktop connection that answers a credential request with a
      JSON-RPC error, or with a field this app server does not know.
    *Do*: Resolve the credential over the connection.
    *Assert*: It is ``transient``, not a failed connection or a sign-in prompt.
    """
    # Prepare
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
        ClientCapabilities(
            platform_credentials=PlatformCredentialsCapability(
                version=1, kind="oauth_access_token"
            )
        ),
    )
    await client.notify("initialized")
    provider = server._server.platform_credentials("MISTRAL_API_KEY")
    resolution = asyncio.create_task(
        provider.resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
    )
    incoming = client.incoming()
    request = await anext(incoming)
    assert isinstance(request, ServerRequest)

    # Do
    if "code" in answer:
        await client.respond(
            request.id,
            error=ProtocolError(code=ProtocolErrorCode.INTERNAL_ERROR, message="x"),
        )
    else:
        await client.respond(request.id, answer)
    result = await resolution

    # Assert
    assert result == PlatformCredentialRequired(reason="transient")
    await incoming.aclose()
    await client.close()


@pytest.mark.asyncio
async def test_desktop_discovery_401_refreshes_the_token_once() -> None:
    """*Prepare*: A Desktop ID token that workspace discovery refuses (401),
      and a Desktop that refreshes it into one discovery accepts.
    *Do*: Resolve the credential.
    *Assert*: Desktop is asked once for a replacement, and that one is sent:
      a refusal is not mistaken for a transient failure.
    """
    # Prepare
    provider, requests, discovery = _refreshing_desktop(refreshed_token_accepted=True)

    # Do
    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    # Assert
    assert isinstance(result, PlatformCredentialSnapshot)
    assert [request.rejected_revision for request in requests] == [None, "old"]
    assert discovery.await_count == 2


@pytest.mark.asyncio
async def test_desktop_kind_mismatch_or_opaque_token_is_invalid() -> None:
    access = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token()),
        tenants=OidcTenantResolver(),
        kind="oauth_access_token",
    )
    opaque = ConnectionPlatformCredentialProvider(
        _id_token_resolver("not-a-jwt"),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    assert await access.resolve(target) == PlatformCredentialRequired(reason="invalid")
    assert await opaque.resolve(target) == PlatformCredentialRequired(reason="invalid")


@pytest.mark.asyncio
async def test_invalidation_during_tenant_discovery_discards_that_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        nonlocal calls
        del audience, id_token, workspace_id
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return OidcTenant("stale-org", "stale-ws")
        return OidcTenant("org-2", "ws-2")

    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token()),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    pending = asyncio.create_task(provider.resolve(target))
    await started.wait()
    provider.invalidate()
    joined = asyncio.create_task(provider.resolve(target))
    await asyncio.sleep(0)
    release.set()

    assert await pending == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    assert await joined == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    assert provider.cached_principal() is None
    fresh = await provider.resolve(target)
    assert isinstance(fresh, PlatformCredentialSnapshot)
    assert fresh.headers["x-external-organization-id"] == "org-2"
    assert calls == 2


@pytest.mark.asyncio
async def test_desktop_invalidation_rediscovers_the_tenant() -> None:
    discover = AsyncMock(
        side_effect=[OidcTenant("org-1", "ws-1"), OidcTenant("org-2", "ws-2")]
    )
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token()),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    before = await provider.resolve(target)
    provider.invalidate()
    assert provider.cached_principal() is None
    after = await provider.resolve(target)

    assert isinstance(before, PlatformCredentialSnapshot)
    assert isinstance(after, PlatformCredentialSnapshot)
    assert after.headers["x-external-organization-id"] == "org-2"
    assert after.principal != before.principal


@pytest.mark.asyncio
async def test_app_server_accepts_the_desktop_id_token_capability(
    process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _id_token()
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-1", None)),
    )
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
        ClientCapabilities(
            platform_credentials=PlatformCredentialsCapability(
                version=1, kind="oidc_id_token"
            )
        ),
    )
    await client.notify("initialized")
    provider = server._server.platform_credentials("MISTRAL_API_KEY")
    resolution = asyncio.create_task(
        provider.resolve(PlatformCredentialTarget("https://api.mistral.ai/v1"))
    )
    incoming = client.incoming()
    request = await anext(incoming)
    assert isinstance(request, ServerRequest)
    await client.respond(
        request.id,
        {
            "status": "ready",
            "kind": "oidc_id_token",
            "token": token,
            "audience": "https://api.mistral.ai",
            "expiresAt": 2_000_000_000_000,
            "revision": "desktop-id-1",
        },
    )

    resolved = await resolution
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {
        "Authorization": f"Bearer {token}",
        "x-external-organization-id": "org-1",
    }
    await incoming.aclose()
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "https://console.mistral.ai/api/vibe/account-context",
        "https://chat.mistral.ai/api/vibe/managed-config",
        "https://api.eu.mistral.ai/v1",
        "https://api.eu.mistral.ai:443/v1",
        "https://API.EU.MISTRAL.AI/v1",
        "https://api.us.mistral.ai/v1",
        "https://api.us.mistral.ai:443/v1",
        "https://API.US.MISTRAL.AI/v1",
    ],
)
async def test_desktop_id_token_reaches_the_registered_web_origins(
    base_url: str,
) -> None:
    # Desktop lends the token for the API audience only; chat, console, and
    # registered regional APIs accept that same token, so the server asks for
    # it and sends it there.
    requests: list[PlatformCredentialsResolveParams] = []
    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token, requests),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    resolved = await provider.resolve(PlatformCredentialTarget(base_url))

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == f"Bearer {token}"
    assert [request.audience for request in requests] == ["https://api.mistral.ai"]


ACME_REGISTRATION = PlatformCredentialsRegistration(
    issuer="https://auth.acme.example",
    audience="https://api.acme.example",
    web_origins=["https://chat.acme.example", "https://console.acme.example"],
    regional_api_origins=["https://api.eu.acme.example"],
)


def _token_of(issuer: str) -> str:
    def part(value: Mapping[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    claims = {"iss": issuer, "aud": "desktop", "sub": "user"}
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.eu.acme.example/v1",
        "https://chat.acme.example/api/vibe/managed-config",
        "https://console.acme.example/api/vibe/account-context",
    ],
)
async def test_desktop_id_token_reaches_the_origins_declared_for_its_issuer(
    base_url: str,
) -> None:
    token = _token_of(ACME_REGISTRATION.issuer)
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token, requests),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
        declared_aliases=aliases_from_declaration(ACME_REGISTRATION),
    )

    resolved = await provider.resolve(PlatformCredentialTarget(base_url))

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == f"Bearer {token}"
    assert [request.audience for request in requests] == [ACME_REGISTRATION.audience]


@pytest.mark.asyncio
async def test_initialize_declares_the_registration_over_json_rpc(
    process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The wire shape Desktop sends (camelCase, plus a field this server does
    # not know) reaches the connection's provider through ``initialize``.
    token = _token_of(ACME_REGISTRATION.issuer)
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-1", None)),
    )
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.request(
        "initialize",
        {
            "clientInfo": {
                "name": "desktop-test",
                "version": "1",
                "entrypoint": "desktop",
            },
            "capabilities": {
                "platformCredentials": {"version": 1, "kind": "oidc_id_token"},
                "platformCredentialsRegistration": {
                    "issuer": ACME_REGISTRATION.issuer,
                    "audience": ACME_REGISTRATION.audience,
                    "webOrigins": ["https://chat.acme.example"],
                    "regionalApiOrigins": ["https://api.eu.acme.example"],
                    "futureField": True,
                },
            },
        },
    )
    await client.notify("initialized")
    provider = server._server.platform_credentials("MISTRAL_API_KEY")
    resolution = asyncio.create_task(
        provider.resolve(
            PlatformCredentialTarget(
                "https://chat.acme.example/api/vibe/managed-config"
            )
        )
    )
    incoming = client.incoming()
    request = await anext(incoming)
    assert isinstance(request, ServerRequest)
    assert request.method == "platformCredentials/resolve"
    assert request.params is not None
    assert request.params["audience"] == ACME_REGISTRATION.audience
    await client.respond(
        request.id,
        {
            "status": "ready",
            "kind": "oidc_id_token",
            "token": token,
            "audience": ACME_REGISTRATION.audience,
            "expiresAt": 2_000_000_000_000,
            "revision": "desktop-id-1",
        },
    )

    resolved = await resolution
    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == f"Bearer {token}"
    await incoming.aclose()
    await client.close()


@pytest.mark.asyncio
async def test_undeclared_origin_of_a_non_built_in_issuer_gets_no_alias() -> None:
    # Without the client's declaration, staging-like hosts are unregistered:
    # the token is asked for that host's own audience, never the declared one.
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_token_of(ACME_REGISTRATION.issuer), requests),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    await provider.resolve(PlatformCredentialTarget("https://api.eu.acme.example/v1"))

    assert [request.audience for request in requests] == ["https://api.eu.acme.example"]


@pytest.mark.parametrize(
    "registration",
    [
        None,
        # Every check is pinned in tests/setup/auth/test_oidc_config.py.
        ACME_REGISTRATION.model_copy(
            update={"web_origins": ["https://chat.mistral.ai"]}
        ),
    ],
)
def test_unsafe_declared_registration_is_dropped(
    registration: PlatformCredentialsRegistration | None,
) -> None:
    assert aliases_from_declaration(registration) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "foreign_issuer"),
    [
        (
            "https://chat.mistral.ai/api/vibe/managed-config",
            "https://auth.acme.example",
        ),
        ("https://api.eu.mistral.ai/v1", "https://auth.acme.example"),
        ("https://api.us.mistral.ai/v1", "https://auth.acme.example"),
        ("https://api.eu.acme.example/v1", "https://auth.mistral.ai"),
        (
            "https://chat.acme.example/api/vibe/managed-config",
            "https://auth.mistral.ai",
        ),
        ("https://api.eu.acme.example/v1", "https://auth.other.example"),
    ],
)
async def test_desktop_id_token_of_another_issuer_never_reaches_a_web_origin(
    base_url: str, foreign_issuer: str
) -> None:
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_token_of(foreign_issuer)),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
        declared_aliases=aliases_from_declaration(ACME_REGISTRATION),
    )

    resolved = await provider.resolve(PlatformCredentialTarget(base_url))

    assert resolved == PlatformCredentialRequired(reason="invalid")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected_audience"),
    [
        ("https://chat.example.com/x", "https://chat.example.com"),
        ("https://api.ap.mistral.ai/v1", "https://api.ap.mistral.ai"),
        ("https://api.us.acme.example/v1", "https://api.us.acme.example"),
        ("https://api.acme.mistral.ai/v1", "https://api.acme.mistral.ai"),
        ("https://api.eu.mistral.ai:8443/v1", "https://api.eu.mistral.ai:8443"),
        ("https://api.us.mistral.ai:8443/v1", "https://api.us.mistral.ai:8443"),
        ("http://api.eu.mistral.ai/v1", "http://api.eu.mistral.ai"),
        ("http://api.us.mistral.ai/v1", "http://api.us.mistral.ai"),
    ],
)
async def test_desktop_token_never_reaches_an_unregistered_origin(
    base_url: str, expected_audience: str
) -> None:
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token(), requests),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    await provider.resolve(PlatformCredentialTarget(base_url))

    # Asked for its own origin, which Desktop refuses: nothing is redirected.
    assert [request.audience for request in requests] == [expected_audience]


@pytest.mark.asyncio
async def test_a_desktop_connection_starts_a_session_without_an_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Desktop runs on its own sign-in: no API key, no CLI setup beforehand."""
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-1", "ws-1")),
    )
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    token = _id_token()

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
                    revision="desktop-id-1",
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

        assert session_id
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


@pytest.mark.asyncio
async def test_a_desktop_connection_runs_utility_calls_without_an_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, tmp_path: Path
) -> None:
    """Worktree naming and the fast-model probe send Desktop's ID token with
    its tenant headers, as the session's own model calls do, with no API key.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-1", "ws-1")),
    )
    completion = FakeUtilityCompletion("pong", "repair-oauth-redirect").install(
        monkeypatch
    )
    # The real probe, which the suite otherwise keeps off the network.
    monkeypatch.setattr(model_probe, "_probe", _REAL_PROBE)
    monkeypatch.setattr(
        model_probe.MODEL_AVAILABILITY, "_source", model_probe.CompletionProbeSource()
    )
    repo = Repo.init(tmp_path, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (tmp_path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    token = _id_token()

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
                    revision="desktop-id-1",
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
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=SessionOptions(
                        cwd=str(tmp_path),
                        workspace_roots=[str(tmp_path)],
                        # Smart approve is what the session-open probe runs for.
                        agent="smart-approve",
                        worktree=AutoWorktreeInput(prompt="fix the oauth redirect"),
                    )
                ),
            ),
        )
        session_id = started.state.session.id
        async with asyncio.timeout(5):
            while len(completion.requests) < 2:
                await asyncio.sleep(0.01)

        calls = {
            request.metadata.get("call_type") if request.metadata else None: request
            for request in completion.requests
        }
        assert set(calls) == {"model_probe", "worktree_title"}
        probe_metadata = calls["model_probe"].metadata
        assert probe_metadata is not None
        assert probe_metadata["agent_entrypoint"] == "desktop"
        assert probe_metadata["client_name"] == "desktop-test"
        assert probe_metadata["client_version"] == "1"
        for request in calls.values():
            assert request.credential.headers["Authorization"] == f"Bearer {token}"
            assert request.credential.headers["x-external-organization-id"] == "org-1"
            assert request.credential.follow_redirects is False
        # The probe found the fast model, which then named the worktree.
        assert calls["worktree_title"].route.model == FAST_MODEL_CANDIDATES[0].name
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


def _refreshing_desktop(
    *, refreshed_token_accepted: bool
) -> tuple[
    ConnectionPlatformCredentialProvider,
    list[PlatformCredentialsResolveParams],
    AsyncMock,
]:
    """Desktop refreshes a refused ID token, as ``resolveOidcIdToken`` does,
    and answers ``unauthorized_after_refresh`` when the refreshed one is
    refused too. Workspace discovery refuses the first token, and the
    refreshed one unless ``refreshed_token_accepted``.
    """
    old, fresh = _id_token(), _id_token() + "-refreshed"
    requests: list[PlatformCredentialsResolveParams] = []

    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot | PlatformCredentialsUnavailable:
        requests.append(params)
        if params.rejected_revision == "fresh":
            return PlatformCredentialsUnavailable(
                status="unavailable", reason="unauthorized_after_refresh"
            )
        refreshed = params.rejected_revision == "old"
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=fresh if refreshed else old,
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision="fresh" if refreshed else "old",
        )

    async def discover(audience: str, token: str, workspace: str) -> OidcTenant:
        del audience, workspace
        if token == fresh and refreshed_token_accepted:
            return OidcTenant("org-1", "ws-1")
        raise OidcUnauthorized("refused")

    discovery = AsyncMock(side_effect=discover)
    provider = ConnectionPlatformCredentialProvider(
        resolve, kind="oidc_id_token", tenants=OidcTenantResolver(discovery)
    )
    return provider, requests, discovery


@pytest.mark.asyncio
async def test_desktop_discovery_401_after_a_refresh_asks_to_update_or_sign_in() -> (
    None
):
    """401 -> Desktop refreshes -> 401 again: Desktop's own answer, the mixed
    reason, is reported; no third token is sent.
    """
    provider, requests, discovery = _refreshing_desktop(refreshed_token_accepted=False)

    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert result == PlatformCredentialRequired(reason="unauthorized_after_refresh")
    assert [request.rejected_revision for request in requests] == [None, "old", "fresh"]
    assert discovery.await_count == 2


@pytest.mark.asyncio
async def test_desktop_discovery_401_recovers_when_the_refreshed_token_works() -> None:
    """401 -> Desktop refreshes -> 200: the refreshed token is sent."""
    provider, requests, _ = _refreshing_desktop(refreshed_token_accepted=True)

    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert isinstance(result, PlatformCredentialSnapshot)
    assert result.revision == "fresh"
    assert [request.rejected_revision for request in requests] == [None, "old"]


@pytest.mark.asyncio
async def test_desktop_reports_its_unauthorized_after_refresh_reason() -> None:
    """A model call's 401 reaches Desktop through ``reject``: Desktop's
    answer for a refreshed token is passed through unchanged.
    """

    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsUnavailable:
        del params
        return PlatformCredentialsUnavailable(
            status="unavailable", reason="unauthorized_after_refresh"
        )

    provider = ConnectionPlatformCredentialProvider(
        resolve, kind="oidc_id_token", tenants=OidcTenantResolver()
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    observed = PlatformCredentialSnapshot(
        kind="oidc_id_token",
        headers={"Authorization": "Bearer t"},
        cache_namespace="oidc_id_token:desktop_connection",
        revision="fresh",
        source="test",
    ).identity

    result = await provider.reject(
        target, observed=observed, reason="http_unauthorized"
    )

    assert result == PlatformCredentialRequired(reason="unauthorized_after_refresh")


@pytest.mark.asyncio
async def test_a_desktop_connection_without_credentials_never_sends_an_api_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "api-key-of-another-environment")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="desktop-test", version="1", entrypoint="desktop")
    )
    await client.notify("initialized")

    provider = server._server.platform_credentials("MISTRAL_API_KEY")
    resolved = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert resolved == PlatformCredentialRequired(reason="credential_unavailable")
    await client.close()


@pytest.mark.asyncio
async def test_a_desktop_session_without_credentials_starts_without_asking_for_a_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    session_id: str | None = None
    try:
        await client.initialize(
            ClientInfo(name="desktop-test", version="1", entrypoint="desktop")
        )
        await client.notify("initialized")

        started = validate_wire(
            SessionStartResponse,
            await client.request("session/start", SessionStartParams()),
        )
        session_id = started.state.session.id

        assert session_id
    finally:
        if session_id is not None:
            with suppress(Exception):
                await client.request(
                    "session/stop", SessionStopParams(session_id=session_id)
                )
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("offered", [True, False])
async def test_initialize_says_whether_the_app_server_took_desktop_credentials(
    process_services: ProcessServices, offered: bool
) -> None:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        response = await client.initialize(
            ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oidc_id_token"
                )
                if offered
                else None
            ),
        )

        assert response.platform_credentials is offered
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_desktop_invalidation_during_discovery_401_does_not_trigger_stale_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Desktop invalidates the session (logout/account change) while
    workspace discovery is returning HTTP 401 for an older token, the app
    server must not issue a follow-up refresh request carrying the stale
    revision; it must report ``reauthentication_required`` instead.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    started = asyncio.Event()
    release = asyncio.Event()
    requests: list[PlatformCredentialsResolveParams] = []

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        del audience, id_token, workspace_id
        started.set()
        await release.wait()
        raise OidcUnauthorized("refused")

    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token("alice"), requests),
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    pending = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(started.wait(), 2)
    provider.invalidate()
    release.set()

    assert await asyncio.wait_for(pending, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    # Only the initial resolve was sent to Desktop; no follow-up rejected_revision call.
    assert [request.rejected_revision for request in requests] == [None]
    assert provider.cached_principal() is None


@pytest.mark.asyncio
async def test_desktop_invalidation_discards_concurrent_discoveries_for_multiple_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When two resolutions for different users are both in workspace discovery
    and Desktop invalidates, neither stale user's tenant is cached or committed.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    started_alice = asyncio.Event()
    started_bob = asyncio.Event()
    release = asyncio.Event()
    tokens_iter = iter([_id_token("alice"), _id_token("bob")])

    async def resolve(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        tok = next(tokens_iter)
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=tok,
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=f"rev-{tok[-8:]}",
        )

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        del audience, workspace_id
        if id_token == _id_token("alice"):
            started_alice.set()
        else:
            started_bob.set()
        await release.wait()
        return OidcTenant("stale-org", "stale-ws")

    tenants = OidcTenantResolver(discover)
    provider = ConnectionPlatformCredentialProvider(
        resolve, kind="oidc_id_token", tenants=tenants
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    first = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(started_alice.wait(), 2)
    second = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(started_bob.wait(), 2)

    provider.invalidate()
    release.set()

    results = await asyncio.wait_for(asyncio.gather(first, second), 2)
    assert results == [
        PlatformCredentialRequired(reason="reauthentication_required"),
        PlatformCredentialRequired(reason="reauthentication_required"),
    ]
    assert provider.cached_principal() is None
    from vibe.setup.auth._oidc_tenant import TenantSelection

    for subject in ("alice", "bob"):
        assert (
            tenants.cached(
                "https://api.mistral.ai",
                f"https://auth.mistral.ai\0desktop\0{subject}",
                TenantSelection(),
            )
            is None
        )


@pytest.mark.asyncio
async def test_desktop_invalidation_clears_same_user_when_one_of_two_discoveries_finishes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent discoveries for the same user (different workspace
    selections): the first fails and exits its ``finally`` block before
    ``invalidate()`` fires while the second is still in flight. Because
    ``_discovery_users`` is reference-counted, ``invalidate()`` still sees the
    in-flight user and drops its stale tenant cache entry.
    """
    from vibe.setup.auth._oidc_tenant import TenantSelection

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    token = _id_token("alice")

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        del audience, id_token
        if workspace_id == "ws-a":
            first_started.set()
            await release_first.wait()
            raise OidcError("no access to ws-a")
        second_started.set()
        await release_second.wait()
        return OidcTenant("stale-org", "ws-b")

    tenants = OidcTenantResolver(discover)
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token), kind="oidc_id_token", tenants=tenants
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "ws-a")
    first = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(first_started.wait(), 2)

    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "ws-b")
    second = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(second_started.wait(), 2)

    # First discovery exits (failure, so ``self._user`` is never committed)
    # while second discovery is still in flight for the same user.
    release_first.set()
    assert await asyncio.wait_for(first, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )

    provider.invalidate()
    release_second.set()
    assert await asyncio.wait_for(second, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    assert provider.cached_principal() is None
    assert (
        tenants.cached(
            "https://api.mistral.ai",
            "https://auth.mistral.ai\0desktop\0alice",
            TenantSelection(workspace_id="ws-b"),
        )
        is None
    )


@pytest.mark.asyncio
async def test_desktop_old_discovery_finally_does_not_decrement_post_invalidation_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery #1 for user U starts -> ``invalidate()`` clears
    ``_discovery_users`` -> Discovery #2 for U starts -> Discovery #1 finishes
    (its ``finally`` must NOT decrement Discovery #2's entry) -> second
    ``invalidate()`` still sees U in ``_discovery_users`` and clears its tenant
    cache.
    """
    from vibe.setup.auth._oidc_tenant import TenantSelection

    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    token = _id_token("alice")

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        del audience, id_token
        if workspace_id == "ws-1":
            first_started.set()
            await release_first.wait()
            return OidcTenant("org-1", "ws-1")
        second_started.set()
        await release_second.wait()
        return OidcTenant("org-2", "ws-2")

    tenants = OidcTenantResolver(discover)
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token), kind="oidc_id_token", tenants=tenants
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    # 1. Start discovery #1 for alice.
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "ws-1")
    first = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(first_started.wait(), 2)

    # 2. First invalidation clears ``_discovery_users`` and bumps generation.
    provider.invalidate()

    # 3. Start discovery #2 for alice under the new generation.
    monkeypatch.setenv("VIBE_CLI_OIDC_WORKSPACE_ID", "ws-2")
    second = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(second_started.wait(), 2)

    # 4. Discovery #1 finishes: its ``finally`` must NOT pop alice's new count.
    release_first.set()
    assert await asyncio.wait_for(first, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )

    # 5. Second invalidation must still know alice has discovery #2 in flight.
    provider.invalidate()
    release_second.set()
    assert await asyncio.wait_for(second, 2) == PlatformCredentialRequired(
        reason="reauthentication_required"
    )
    assert provider.cached_principal() is None
    assert (
        tenants.cached(
            "https://api.mistral.ai",
            "https://auth.mistral.ai\0desktop\0alice",
            TenantSelection(workspace_id="ws-2"),
        )
        is None
    )


@pytest.mark.asyncio
async def test_desktop_non_compliant_broker_returning_same_revision_stops_looping() -> (
    None
):
    """If a buggy or racing Desktop broker returns the exact same rejected
    revision, ``ConnectionPlatformCredentialProvider`` refuses to resend it and
    returns a clear ``PlatformCredentialRequired`` error instead of looping.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    token = _id_token("alice")

    async def sticky_broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requests.append(params)
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=token,
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision="stuck-revision",
            organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276",
        )

    provider = ConnectionPlatformCredentialProvider(
        sticky_broker,
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    first = await provider.resolve(target)
    assert isinstance(first, PlatformCredentialSnapshot)

    rejected = await provider.reject(
        target, observed=first.identity, reason="http_unauthorized"
    )
    assert rejected == PlatformCredentialRequired(
        reason="rejected", observed_revision="stuck-revision"
    )
    # Subsequent resolves must also withhold the stuck revision.
    again = await provider.resolve(target)
    assert again == PlatformCredentialRequired(
        reason="rejected", observed_revision="stuck-revision"
    )
    # Subsequent reject for the same withheld revision does not even hit Desktop.
    calls_before = len(requests)
    assert await provider.reject(
        target, observed=first.identity, reason="http_unauthorized"
    ) == PlatformCredentialRequired(
        reason="rejected", observed_revision="stuck-revision"
    )
    assert len(requests) == calls_before


@pytest.mark.asyncio
async def test_desktop_delayed_401_for_older_revision_does_not_invalidate_newer_token() -> (
    None
):
    """A delayed 401 naming an older revision after rotation must not ask
    Desktop to refresh the newer revision or withhold it.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    current_revision = ["rev-1"]

    async def broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requests.append(params)
        if params.rejected_revision == current_revision[0]:
            current_revision[0] = "rev-2"
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token=f"token-{current_revision[0]}",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=current_revision[0],
        )

    provider = ConnectionPlatformCredentialProvider(
        broker, tenants=OidcTenantResolver()
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    old = await provider.resolve(target)
    assert isinstance(old, PlatformCredentialSnapshot)
    assert old.revision == "rev-1"

    # First 401 rotates rev-1 -> rev-2.
    fresh = await provider.reject(
        target, observed=old.identity, reason="http_unauthorized"
    )
    assert isinstance(fresh, PlatformCredentialSnapshot)
    assert fresh.revision == "rev-2"

    # Late 401 still naming rev-1 arrives after rotation.
    late = await provider.reject(
        target, observed=old.identity, reason="http_unauthorized"
    )
    assert isinstance(late, PlatformCredentialSnapshot)
    assert late.revision == "rev-2"
    # Answered from the cached latest snapshot without any extra Desktop round-trip.
    assert [r.rejected_revision for r in requests] == [None, "rev-1"]


@pytest.mark.asyncio
async def test_desktop_concurrent_401s_forward_single_refresh_request() -> None:
    """Concurrent 401s for the same Desktop revision serialize behind the
    rejection lock so Desktop only refreshes once and queued 401s reuse the
    refreshed snapshot without extra Desktop resolve round-trips.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    current_revision = ["rev-1"]

    async def broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requests.append(params)
        if params.rejected_revision == "rev-1":
            refresh_started.set()
            await release_refresh.wait()
            current_revision[0] = "rev-2"
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token=f"token-{current_revision[0]}",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=current_revision[0],
        )

    provider = ConnectionPlatformCredentialProvider(
        broker, tenants=OidcTenantResolver()
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    old = await provider.resolve(target)
    assert isinstance(old, PlatformCredentialSnapshot)

    first = asyncio.create_task(
        provider.reject(target, observed=old.identity, reason="http_unauthorized")
    )
    await asyncio.wait_for(refresh_started.wait(), 2)
    others = [
        asyncio.create_task(
            provider.reject(target, observed=old.identity, reason="http_unauthorized")
        )
        for _ in range(3)
    ]
    await asyncio.sleep(0.01)
    release_refresh.set()

    results = await asyncio.wait_for(asyncio.gather(first, *others), 5)
    assert all(
        isinstance(r, PlatformCredentialSnapshot) and r.revision == "rev-2"
        for r in results
    )
    # Only the initial resolve and a single refresh for rev-1 hit Desktop:
    # the 3 queued rejects reuse the cached rev-2 snapshot with zero extra RPCs.
    assert [r.rejected_revision for r in requests] == [None, "rev-1"]


@pytest.mark.asyncio
async def test_desktop_discovery_401_stops_looping_if_broker_keeps_rotating() -> None:
    """Even if a non-compliant Desktop broker keeps minting new revisions
    instead of answering ``unauthorized_after_refresh`` during workspace
    discovery, the app server stops after one refresh attempt.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    counter = 0

    async def endlessly_rotating_broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        nonlocal counter
        requests.append(params)
        counter += 1
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=_id_token(f"user-{counter}"),
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=f"rev-{counter}",
        )

    discovery = AsyncMock(side_effect=OidcUnauthorized("refused"))
    provider = ConnectionPlatformCredentialProvider(
        endlessly_rotating_broker,
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discovery),
    )

    result = await provider.resolve(
        PlatformCredentialTarget("https://api.mistral.ai/v1")
    )

    assert result == PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision="rev-3"
    )
    assert discovery.await_count == 2
    assert [r.rejected_revision for r in requests] == [None, "rev-1", "rev-2"]


@pytest.mark.asyncio
async def test_desktop_concurrent_401s_short_circuit_after_post_refresh_discovery_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``reject(R1)`` asks Desktop to refresh R1 -> R2 and post-refresh
    workspace discovery returns 401 (``unauthorized_after_refresh``), queued
    concurrent 401s for R1 must short-circuit with ``unauthorized_after_refresh``
    instead of repeating refresh + discovery.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    requests: list[PlatformCredentialsResolveParams] = []
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    r1_token = _id_token("alice")
    r2_token = _id_token("alice-refreshed")

    async def broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot | PlatformCredentialsUnavailable:
        requests.append(params)
        if params.rejected_revision is None:
            return PlatformCredentialsSnapshot(
                status="ready",
                kind="oidc_id_token",
                token=r1_token,
                audience=params.audience,
                expires_at=2_000_000_000_000,
                revision="rev-1",
            )
        if params.rejected_revision == "rev-1":
            refresh_started.set()
            await release_refresh.wait()
            return PlatformCredentialsSnapshot(
                status="ready",
                kind="oidc_id_token",
                token=r2_token,
                audience=params.audience,
                expires_at=2_000_000_000_000,
                revision="rev-2",
            )
        return PlatformCredentialsUnavailable(
            status="unavailable", reason="unauthorized_after_refresh"
        )

    discovery_calls = 0

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        nonlocal discovery_calls
        del audience, workspace_id
        discovery_calls += 1
        if id_token == r1_token:
            return OidcTenant("org-1", "ws-1")
        raise OidcUnauthorized("refreshed token rejected")

    provider = ConnectionPlatformCredentialProvider(
        broker, kind="oidc_id_token", tenants=OidcTenantResolver(discover)
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")
    first = await provider.resolve(target)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert first.revision == "rev-1"

    # Simulate concurrent 401s on rev-1 after discovery cache is cleared/different user.
    first_reject = asyncio.create_task(
        provider.reject(target, observed=first.identity, reason="http_unauthorized")
    )
    await asyncio.wait_for(refresh_started.wait(), 2)
    queued_rejects = [
        asyncio.create_task(
            provider.reject(target, observed=first.identity, reason="http_unauthorized")
        )
        for _ in range(3)
    ]
    await asyncio.sleep(0.01)
    release_refresh.set()

    results = await asyncio.wait_for(asyncio.gather(first_reject, *queued_rejects), 5)
    assert all(
        isinstance(r, PlatformCredentialRequired)
        and r.reason == "unauthorized_after_refresh"
        for r in results
    )
    # Only one refresh for rev-1 and one post-refresh refusal report for rev-2.
    assert [r.rejected_revision for r in requests] == [None, "rev-1", "rev-2"]
    assert discovery_calls == 2


@pytest.mark.asyncio
async def test_desktop_unauthorized_after_refresh_latches_until_invalidate() -> None:
    """When a non-compliant broker keeps minting new revisions instead of
    answering ``unauthorized_after_refresh`` itself during workspace discovery,
    the local loop guard stops subsequent ``resolve()`` calls within its
    cooldown window, and clears on ``invalidate()`` (or after the window).
    """
    requests: list[PlatformCredentialsResolveParams] = []
    counter = 0
    now = [1_000.0]

    async def endlessly_rotating_broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        nonlocal counter
        requests.append(params)
        counter += 1
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=_id_token(f"user-{counter}"),
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=f"rev-{counter}",
        )

    discovery_fail = True

    async def discover(audience: str, id_token: str, workspace_id: str) -> OidcTenant:
        del audience, id_token, workspace_id
        if discovery_fail:
            raise OidcUnauthorized("refused")
        return OidcTenant("org-1", "ws-1")

    provider = ConnectionPlatformCredentialProvider(
        endlessly_rotating_broker,
        kind="oidc_id_token",
        tenants=OidcTenantResolver(discover),
        clock=lambda: now[0],
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    first = await provider.resolve(target)
    assert isinstance(first, PlatformCredentialRequired)
    assert first.reason == "unauthorized_after_refresh"
    calls_at_latch = len(requests)

    # Subsequent resolve() calls within the cooldown short-circuit locally.
    second = await provider.resolve(target)
    assert second == first
    assert len(requests) == calls_at_latch

    # After Desktop invalidates the session (re-login), resolution resumes cleanly.
    discovery_fail = False
    provider.invalidate()
    recovered = await provider.resolve(target)
    assert isinstance(recovered, PlatformCredentialSnapshot)
    assert recovered.revision == "rev-4"


@pytest.mark.asyncio
async def test_desktop_broker_unauthorized_after_refresh_recovers_without_invalidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Desktop itself cleanly returns ``unauthorized_after_refresh``
    (which does not emit ``platformCredentials/invalidated``), the app server
    must NOT permanently wedge the session: a later ``resolve()`` still asks
    Desktop and succeeds once Desktop recovers with a new revision ``R3``,
    while stale ``reject(R1)`` still short-circuits via per-revision withholding.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("VIBE_CLI_OIDC_WORKSPACE_ID", raising=False)
    requests: list[PlatformCredentialsResolveParams] = []
    phase = ["initial"]
    token_r1 = _id_token("alice-1")
    token_r2 = _id_token("alice-2")
    token_r3 = _id_token("alice-3")

    async def desktop_broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot | PlatformCredentialsUnavailable:
        requests.append(params)
        if phase[0] == "recovered":
            return PlatformCredentialsSnapshot(
                status="ready",
                kind="oidc_id_token",
                token=token_r3,
                audience=params.audience,
                expires_at=2_000_000_000_000,
                revision="rev-3",
                organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276",
            )
        if params.rejected_revision == "rev-2":
            phase[0] = "cooldown"
            return PlatformCredentialsUnavailable(
                status="unavailable", reason="unauthorized_after_refresh"
            )
        if params.rejected_revision == "rev-1":
            return PlatformCredentialsSnapshot(
                status="ready",
                kind="oidc_id_token",
                token=token_r2,
                audience=params.audience,
                expires_at=2_000_000_000_000,
                revision="rev-2",
                organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276",
            )
        if phase[0] == "cooldown":
            return PlatformCredentialsUnavailable(
                status="unavailable", reason="unauthorized_after_refresh"
            )
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oidc_id_token",
            token=token_r1,
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision="rev-1",
            organization_id="5dd1788a-dd1b-43f5-b95c-aeb48676a276",
        )

    provider = ConnectionPlatformCredentialProvider(
        desktop_broker,
        kind="oidc_id_token",
        tenants=OidcTenantResolver(AsyncMock(side_effect=AssertionError)),
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    r1 = await provider.resolve(target)
    assert isinstance(r1, PlatformCredentialSnapshot)
    assert r1.revision == "rev-1"

    r2 = await provider.reject(target, observed=r1.identity, reason="http_unauthorized")
    assert isinstance(r2, PlatformCredentialSnapshot)
    assert r2.revision == "rev-2"

    # Refreshed token R2 is rejected: Desktop cleanly reports unauthorized_after_refresh.
    refused = await provider.reject(
        target, observed=r2.identity, reason="http_unauthorized"
    )
    assert refused == PlatformCredentialRequired(reason="unauthorized_after_refresh")

    # During Desktop's cooldown, resolve() asks Desktop and surfaces its answer.
    during_cooldown = await provider.resolve(target)
    assert during_cooldown == PlatformCredentialRequired(
        reason="unauthorized_after_refresh"
    )

    # A delayed 401 for the older R1 while R2 is withheld must never return
    # the withheld R2 snapshot as a valid replacement.
    calls_before_stale_r1 = len(requests)
    assert await provider.reject(
        target, observed=r1.identity, reason="http_unauthorized"
    ) == PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision="rev-2"
    )
    assert len(requests) == calls_before_stale_r1

    # Once Desktop's cooldown elapses / routine refresh mints R3 (no invalidate()),
    # resolve() recovers cleanly instead of staying permanently wedged.
    phase[0] = "recovered"
    recovered = await provider.resolve(target)
    assert isinstance(recovered, PlatformCredentialSnapshot)
    assert recovered.revision == "rev-3"

    # A stale reject for R2 (which was withheld) still short-circuits locally.
    calls_before = len(requests)
    assert await provider.reject(
        target, observed=r2.identity, reason="http_unauthorized"
    ) == PlatformCredentialRequired(
        reason="unauthorized_after_refresh", observed_revision="rev-2"
    )
    assert len(requests) == calls_before


@pytest.mark.asyncio
async def test_desktop_multi_audience_reject_reaches_broker_for_secondary_audience() -> (
    None
):
    """Resolving a primary audience after a secondary audience must not mask a
    genuine 401 for the secondary audience's still-current revision as stale.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    revisions_by_audience = {
        "https://api.mistral.ai": "aud-primary-rev-1",
        "https://codestral.mistral.ai": "aud-secondary-rev-1",
    }

    async def broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requests.append(params)
        if params.rejected_revision == revisions_by_audience[params.audience]:
            revisions_by_audience[params.audience] = (
                f"{revisions_by_audience[params.audience]}-refreshed"
            )
        revision = revisions_by_audience[params.audience]
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token=f"token-{revision}",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=revision,
        )

    provider = ConnectionPlatformCredentialProvider(
        broker, tenants=OidcTenantResolver()
    )
    secondary_target = PlatformCredentialTarget("https://codestral.mistral.ai/v1")
    primary_target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    secondary_initial = await provider.resolve(secondary_target)
    primary_initial = await provider.resolve(primary_target)
    assert isinstance(secondary_initial, PlatformCredentialSnapshot)
    assert isinstance(primary_initial, PlatformCredentialSnapshot)
    assert secondary_initial.revision == "aud-secondary-rev-1"
    assert primary_initial.revision == "aud-primary-rev-1"

    # Secondary audience gets a genuine 401 while primary is the most recently
    # resolved audience overall. Desktop must receive rejected_revision for the
    # secondary audience and rotate it instead of returning the old snapshot.
    rotated = await provider.reject(
        secondary_target,
        observed=secondary_initial.identity,
        reason="http_unauthorized",
    )
    assert isinstance(rotated, PlatformCredentialSnapshot)
    assert rotated.revision == "aud-secondary-rev-1-refreshed"
    assert requests[-1].audience == "https://codestral.mistral.ai"
    assert requests[-1].rejected_revision == "aud-secondary-rev-1"

    # Primary audience's own revision is untouched and a subsequent delayed 401
    # for secondary's superseded revision is answered from the cached snapshot.
    calls_before_stale = len(requests)
    stale = await provider.reject(
        secondary_target,
        observed=secondary_initial.identity,
        reason="http_unauthorized",
    )
    assert stale == rotated
    assert len(requests) == calls_before_stale


@pytest.mark.asyncio
async def test_desktop_slow_in_flight_resolve_cannot_clobber_newer_revision_on_reject() -> (
    None
):
    """A slower in-flight ``resolve()`` completing with an older revision must
    never overwrite ``_latest_snapshots_by_audience`` after a newer revision
    was minted, so a subsequent 401 for the newer revision still reaches
    Desktop and triggers a refresh.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    current_revision = ["rev-1"]
    resolve_calls = 0

    async def broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        nonlocal resolve_calls
        requests.append(params)
        if params.rejected_revision == "rev-1":
            current_revision[0] = "rev-2"
        elif params.rejected_revision == "rev-2":
            current_revision[0] = "rev-3"
        elif params.rejected_revision is None:
            resolve_calls += 1
            if resolve_calls == 2:
                # Stale in-flight resolve that observed rev-1 before rotation.
                slow_started.set()
                await release_slow.wait()
                return PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oauth_access_token",
                    token="token-rev-1",
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="rev-1",
                )
        revision = current_revision[0]
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token=f"token-{revision}",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=revision,
        )

    provider = ConnectionPlatformCredentialProvider(
        broker, tenants=OidcTenantResolver()
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    r1 = await provider.resolve(target)
    assert isinstance(r1, PlatformCredentialSnapshot)
    assert r1.revision == "rev-1"

    # Start a slow resolve that will eventually finish with rev-1.
    slow_resolve = asyncio.create_task(provider.resolve(target))
    await asyncio.wait_for(slow_started.wait(), 2)

    # Rotate rev-1 -> rev-2 while slow_resolve is still in flight.
    r2 = await provider.reject(target, observed=r1.identity, reason="http_unauthorized")
    assert isinstance(r2, PlatformCredentialSnapshot)
    assert r2.revision == "rev-2"

    # Now let the slow resolve complete with the older rev-1.
    release_slow.set()
    slow_result = await asyncio.wait_for(slow_resolve, 2)
    assert isinstance(slow_result, PlatformCredentialSnapshot)
    assert slow_result.revision == "rev-1"

    # A genuine 401 on rev-2 must reach Desktop and rotate rev-2 -> rev-3
    # instead of being misclassified as stale against the older rev-1.
    r3 = await provider.reject(target, observed=r2.identity, reason="http_unauthorized")
    assert isinstance(r3, PlatformCredentialSnapshot)
    assert r3.revision == "rev-3"
    assert [r.rejected_revision for r in requests if r.rejected_revision] == [
        "rev-1",
        "rev-2",
    ]


@pytest.mark.asyncio
async def test_desktop_fast_concurrent_resolve_during_reject_does_not_drop_new_revision() -> (
    None
):
    """If a plain ``resolve()`` starts while ``reject(rev-1)`` is refreshing
    and finishes first with ``rev-1``, the refresh completing with ``rev-2``
    must still record ``rev-2`` as latest so a subsequent 401 on ``rev-2``
    reaches Desktop and rotates to ``rev-3``.
    """
    requests: list[PlatformCredentialsResolveParams] = []
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    current_revision = ["rev-1"]

    async def broker(
        params: PlatformCredentialsResolveParams,
    ) -> PlatformCredentialsSnapshot:
        requests.append(params)
        if params.rejected_revision == "rev-1":
            refresh_started.set()
            await release_refresh.wait()
            current_revision[0] = "rev-2"
        elif params.rejected_revision == "rev-2":
            current_revision[0] = "rev-3"
        revision = current_revision[0]
        return PlatformCredentialsSnapshot(
            status="ready",
            kind="oauth_access_token",
            token=f"token-{revision}",
            audience=params.audience,
            expires_at=2_000_000_000_000,
            revision=revision,
        )

    provider = ConnectionPlatformCredentialProvider(
        broker, tenants=OidcTenantResolver()
    )
    target = PlatformCredentialTarget("https://api.mistral.ai/v1")

    r1 = await provider.resolve(target)
    assert isinstance(r1, PlatformCredentialSnapshot)
    assert r1.revision == "rev-1"

    # Start reject(rev-1) refresh, then complete a plain resolve() returning rev-1
    # while the refresh is still in flight.
    refresh_task = asyncio.create_task(
        provider.reject(target, observed=r1.identity, reason="http_unauthorized")
    )
    await asyncio.wait_for(refresh_started.wait(), 2)
    concurrent_r1 = await provider.resolve(target)
    assert isinstance(concurrent_r1, PlatformCredentialSnapshot)
    assert concurrent_r1.revision == "rev-1"

    release_refresh.set()
    r2 = await asyncio.wait_for(refresh_task, 2)
    assert isinstance(r2, PlatformCredentialSnapshot)
    assert r2.revision == "rev-2"

    # A 401 on rev-2 must reach Desktop and rotate to rev-3, while a delayed
    # 401 on superseded rev-1 returns the cached rev-2/rev-3 without hitting Desktop.
    r3 = await provider.reject(target, observed=r2.identity, reason="http_unauthorized")
    assert isinstance(r3, PlatformCredentialSnapshot)
    assert r3.revision == "rev-3"
    calls_before_stale = len(requests)
    stale = await provider.reject(
        target, observed=r1.identity, reason="http_unauthorized"
    )
    assert stale == r3
    assert len(requests) == calls_before_stale


_SERVER_AUDIENCE = "https://api.acme.example"


@pytest.mark.asyncio
async def test_desktop_id_token_reaches_the_signed_in_servers_chat_host() -> None:
    # The org config is on the server's chat host, which takes the token
    # Desktop holds for the server's API, as chat.mistral.ai does for Mistral's.
    requests: list[PlatformCredentialsResolveParams] = []
    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token, requests),
        kind="oidc_id_token",
        audience=_SERVER_AUDIENCE,
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    resolved = await provider.resolve(
        PlatformCredentialTarget("https://chat.acme.example/api/vibe/managed-config")
    )

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers["Authorization"] == f"Bearer {token}"
    assert [request.audience for request in requests] == [_SERVER_AUDIENCE]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["https://api.acme.example/v1/chat/completions", "https://chat.acme.example/x"],
    ids=["api", "chat"],
)
async def test_the_signed_in_server_is_asked_for_as_desktop_spelled_it(
    url: str,
) -> None:
    # Desktop lends its token for its exact audience string only, trailing
    # slash included.
    audience = f"{_SERVER_AUDIENCE}/"
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token(), requests),
        kind="oidc_id_token",
        audience=audience,
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    await provider.resolve(PlatformCredentialTarget(url))

    assert [request.audience for request in requests] == [audience]


@pytest.mark.asyncio
async def test_a_signed_in_server_lends_nothing_to_another_host() -> None:
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token(), requests),
        kind="oidc_id_token",
        audience=_SERVER_AUDIENCE,
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    await provider.resolve(PlatformCredentialTarget("https://console.acme.example/x"))

    # Only the server's chat host maps to its API: anything else is asked for
    # its own origin, which Desktop refuses.
    assert [request.audience for request in requests] == [
        "https://console.acme.example"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account",
    [None, ClientAccount(organization_id="org-1", workspace_id="ws-1", user_id="u-1")],
    ids=["own-channel", "account-lending"],
)
async def test_a_desktop_session_on_its_signed_in_server_calls_that_server(
    account: ClientAccount | None,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    model_catalog_server: FakeModelCatalogServer,
    config_dir: Path,
) -> None:
    """A Desktop signed in to a Private Cloud or on-prem server names its API.
    The session's model and org-config calls go to that server, and the
    shared ``config.toml``, still on Mistral's endpoints, is left as it is.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-1", "ws-1")),
    )
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_model_catalog"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    before = config_file.read_bytes()
    org_server.serve("")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    token = _id_token()
    audiences: list[str] = []

    async def broker() -> None:
        # As Desktop does: a token for its server's API, nothing else.
        async for message in client.incoming():
            if not isinstance(message, ServerRequest):
                continue
            if message.method != "platformCredentials/resolve":
                continue
            params = PlatformCredentialsResolveParams.model_validate(message.params)
            audiences.append(params.audience)
            await client.respond(
                message.id,
                PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oidc_id_token",
                    token=token,
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="desktop-id-1",
                )
                if params.audience == _SERVER_AUDIENCE
                else PlatformCredentialsUnavailable(
                    status="unavailable", reason="invalid"
                ),
            )

    broker_task: asyncio.Task[None] | None = None
    session_id: str | None = None
    try:
        await client.request(
            "initialize",
            InitializeParams(
                client_info=ClientInfo(
                    name="desktop-test", version="1", entrypoint="desktop"
                ),
                capabilities=ClientCapabilities(
                    platform_credentials=PlatformCredentialsCapability(
                        version=1, kind="oidc_id_token", audience=_SERVER_AUDIENCE
                    )
                ),
                account=account,
            ),
        )
        await client.notify("initialized")
        broker_task = asyncio.create_task(broker())

        started = validate_wire(
            SessionStartResponse,
            await client.request("session/start", SessionStartParams()),
        )
        session_id = started.state.session.id
        async with asyncio.timeout(10):
            while not model_catalog_server.api_bases:
                await asyncio.sleep(0.01)

        assert org_server.base_urls
        assert set(org_server.base_urls) == {"https://chat.acme.example"}
        assert set(model_catalog_server.api_bases) == {f"{_SERVER_AUDIENCE}/v1"}
        assert audiences
        assert set(audiences) == {_SERVER_AUDIENCE}
        assert config_file.read_bytes() == before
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


@pytest.mark.asyncio
async def test_connected_private_cloud_lends_saas_token_to_tenant_and_console_with_one_principal() -> (
    None
):
    """A Connected Private Cloud connection (signed in on auth.mistral.ai,
    moved to chat.<tenant>.dc.mistral.ai) asks Desktop for the tenant API
    audience on api.<tenant> and chat.<tenant>, keeps console.mistral.ai on
    https://api.mistral.ai, discovers the tenant once against the tenant API,
    and preserves one stable principal across both.
    """
    tenant_audience = "https://api.te-compute.dc.mistral.ai"
    requests: list[PlatformCredentialsResolveParams] = []
    discoveries: list[str] = []

    async def discover(audience: str, _token: str, _workspace_id: str) -> OidcTenant:
        discoveries.append(audience)
        return (
            OidcTenant("pc-org-1")
            if audience == tenant_audience
            else OidcTenant("saas-org-1")
        )

    token = _id_token()
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(token, requests),
        kind="oidc_id_token",
        audience=tenant_audience,
        tenants=OidcTenantResolver(discover),
    )

    api_snap = await provider.resolve(
        PlatformCredentialTarget("https://api.te-compute.dc.mistral.ai/v1/models")
    )
    chat_snap = await provider.resolve(
        PlatformCredentialTarget(
            "https://chat.te-compute.dc.mistral.ai/api/v1/code/managed-config"
        )
    )
    console_snap = await provider.resolve(
        PlatformCredentialTarget("https://console.mistral.ai/api/vibe/whoami")
    )

    assert isinstance(api_snap, PlatformCredentialSnapshot)
    assert isinstance(chat_snap, PlatformCredentialSnapshot)
    assert isinstance(console_snap, PlatformCredentialSnapshot)
    assert [request.audience for request in requests] == [
        tenant_audience,
        tenant_audience,
        "https://api.mistral.ai",
    ]
    assert discoveries == [tenant_audience]
    assert api_snap.headers["x-external-organization-id"] == "pc-org-1"
    assert console_snap.headers["x-external-organization-id"] == "pc-org-1"
    assert api_snap.principal is not None
    assert chat_snap.principal == api_snap.principal
    assert console_snap.principal == api_snap.principal
    assert provider.cached_principal() == api_snap.principal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.mistral.ai/v1/chat/completions",
        "https://api.eu.mistral.ai/v1/chat/completions",
        "https://chat.mistral.ai/api/v1/code/managed-config",
    ],
    ids=["public-api", "eu-regional-api", "public-chat"],
)
async def test_connected_private_cloud_blocks_public_mistral_api_and_chat_targets(
    base_url: str,
) -> None:
    """When signed in to a dedicated server, Mistral's public API, regional API,
    and public chat hosts fail closed without asking Desktop, even though
    Desktop still allows https://api.mistral.ai for console.mistral.ai.
    """
    tenant_audience = "https://api.te-compute.dc.mistral.ai"
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_id_token(), requests),
        kind="oidc_id_token",
        audience=tenant_audience,
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
    )

    resolved = await provider.resolve(PlatformCredentialTarget(base_url))

    assert resolved == PlatformCredentialRequired(reason="invalid")
    assert requests == []


@pytest.mark.asyncio
async def test_custom_home_server_allows_own_declared_hosts_and_blocks_prod_mistral() -> (
    None
):
    """Signing in to a custom home server (https://chat.acme.example) whose
    registration Desktop declared still reaches its own API, chat, and regional
    origins while blocking Mistral's production API and chat hosts.
    """
    audience = ACME_REGISTRATION.audience
    requests: list[PlatformCredentialsResolveParams] = []
    provider = ConnectionPlatformCredentialProvider(
        _id_token_resolver(_token_of(ACME_REGISTRATION.issuer), requests),
        kind="oidc_id_token",
        audience=audience,
        tenants=OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1"))),
        declared_aliases=aliases_from_declaration(ACME_REGISTRATION),
    )

    for allowed_url in (
        "https://api.acme.example/v1/models",
        "https://chat.acme.example/api/v1/code/managed-config",
        "https://api.eu.acme.example/v1/models",
    ):
        resolved = await provider.resolve(PlatformCredentialTarget(allowed_url))
        assert isinstance(resolved, PlatformCredentialSnapshot)
    assert [request.audience for request in requests] == [audience, audience, audience]

    requests.clear()
    for blocked_url in (
        "https://api.mistral.ai/v1/chat/completions",
        "https://chat.mistral.ai/api/v1/code/managed-config",
    ):
        resolved = await provider.resolve(PlatformCredentialTarget(blocked_url))
        assert resolved == PlatformCredentialRequired(reason="invalid")
    assert requests == []


@pytest.mark.asyncio
async def test_connected_private_cloud_worktree_naming_routes_to_tenant_api(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, tmp_path: Path
) -> None:
    """Worktree naming and the fast-model probe on a Connected Private Cloud
    session route to api.<tenant>.dc.mistral.ai/v1 rather than leaking the
    user's first prompt to Mistral's public api.mistral.ai.
    """
    tenant_audience = "https://api.te-compute.dc.mistral.ai"
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        process_services.oidc_tenants,
        "_discover",
        AsyncMock(return_value=OidcTenant("org-1", "ws-1")),
    )
    completion = FakeUtilityCompletion("pong", "repair-oauth-redirect").install(
        monkeypatch
    )
    monkeypatch.setattr(model_probe, "_probe", _REAL_PROBE)
    monkeypatch.setattr(
        model_probe.MODEL_AVAILABILITY, "_source", model_probe.CompletionProbeSource()
    )
    repo = Repo.init(tmp_path, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (tmp_path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    token = _id_token()
    audiences: list[str] = []

    async def broker() -> None:
        async for message in client.incoming():
            if not isinstance(message, ServerRequest):
                continue
            if message.method != "platformCredentials/resolve":
                continue
            params = PlatformCredentialsResolveParams.model_validate(message.params)
            audiences.append(params.audience)
            await client.respond(
                message.id,
                PlatformCredentialsSnapshot(
                    status="ready",
                    kind="oidc_id_token",
                    token=token,
                    audience=params.audience,
                    expires_at=2_000_000_000_000,
                    revision="desktop-id-1",
                )
                if params.audience in {tenant_audience, "https://api.mistral.ai"}
                else PlatformCredentialsUnavailable(
                    status="unavailable", reason="invalid"
                ),
            )

    broker_task: asyncio.Task[None] | None = None
    session_id: str | None = None
    try:
        await client.initialize(
            ClientInfo(name="desktop-test", version="1", entrypoint="desktop"),
            ClientCapabilities(
                platform_credentials=PlatformCredentialsCapability(
                    version=1, kind="oidc_id_token", audience=tenant_audience
                )
            ),
        )
        await client.notify("initialized")
        broker_task = asyncio.create_task(broker())

        started = validate_wire(
            SessionStartResponse,
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=SessionOptions(
                        cwd=str(tmp_path),
                        workspace_roots=[str(tmp_path)],
                        agent="smart-approve",
                        worktree=AutoWorktreeInput(prompt="fix the oauth redirect"),
                    )
                ),
            ),
        )
        session_id = started.state.session.id
        async with asyncio.timeout(5):
            while len(completion.requests) < 2:
                await asyncio.sleep(0.01)

        calls = {
            request.metadata.get("call_type") if request.metadata else None: request
            for request in completion.requests
        }
        assert set(calls) == {"model_probe", "worktree_title"}
        for request in calls.values():
            assert request.config.base_url == f"{tenant_audience}/v1"
            assert request.credential.headers["Authorization"] == f"Bearer {token}"
        assert set(audiences) == {tenant_audience}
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
