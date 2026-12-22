from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx2
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import SpanExportResult
from pydantic import SecretStr
import pytest

from tests.app_server._helpers import setup_client
from tests.conftest import build_test_vibe_config
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._otel import ProcessOtel
from vibe.app_server._setup_oidc import SetupOidcHandler
from vibe.core.config.otel import OtelConfig
from vibe.setup.auth import _oidc_runtime
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
)
from vibe.setup.auth._oidc_credentials import OidcCredentialStore
from vibe.setup.auth._oidc_otel import OidcOTelTransport
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.http import VibeAsyncHTTPClient


@pytest.mark.asyncio
async def test_oidc_header_rpc_uses_fresh_token_and_checks_destination(
    monkeypatch, tokens
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    handler = SetupOidcHandler()
    response = await handler.dispatch(
        "setup/oidc-headers",
        {"url": "wss://api.mistral.ai/v1/audio/transcriptions/realtime"},
    )
    assert response.model_dump()["headers"] == {
        "Authorization": f"Bearer {tokens.id_token.get_secret_value()}",
        "x-external-organization-id": "org",
    }
    with pytest.raises(RequestFailure, match="destination"):
        await handler.dispatch(
            "setup/oidc-headers", {"url": "https://attacker.example"}
        )


@pytest.mark.asyncio
async def test_oidc_header_rpc_sanitizes_unexpected_errors(monkeypatch, tokens):
    monkeypatch.setattr(
        _oidc_runtime,
        "oidc_headers",
        AsyncMock(side_effect=RuntimeError("secret-token")),
    )
    with pytest.raises(RequestFailure) as error:
        await SetupOidcHandler().dispatch(
            "setup/oidc-headers", {"url": "https://api.mistral.ai"}
        )
    assert "secret-token" not in str(error.value)


@pytest.mark.asyncio
async def test_oidc_mode_stores_a_submitted_key(monkeypatch, tokens, process_services):
    """A key stays a usable credential while OIDC is enabled.

    The marker outranks keys only once an OIDC session is stored, so storing
    one is as legitimate as the console custom domain's own persistence.
    """
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        with patch("vibe.app_server._setup.persist_api_key") as persist:
            persist.return_value = "completed"
            await client.request(
                "setup/store-credential", {"provider": "mistral", "apiKey": "key"}
            )
            persist.assert_called_once()
    finally:
        await client_transport.close()
        await server_transport.close()


def test_trace_export_swaps_each_batch_and_keeps_tenant_headers(monkeypatch, tokens):
    current = [tokens]
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: current[0].id_token.get_secret_value(),
    )
    requests = []
    original = VibeAsyncHTTPClient.__init__

    def init(self, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(
            lambda request: requests.append(request) or httpx2.Response(200)
        )
        original(self, **kwargs)

    monkeypatch.setattr(VibeAsyncHTTPClient, "__init__", init)
    # Locked OTel exporter's HTTP transport seam calls request for each batch.
    exporter = OTLPSpanExporter(
        endpoint="https://api.mistral.ai/telemetry/v1/traces",
        headers={"authorization": "Bearer stale-lowercase"},
        _transport=OidcOTelTransport(),
    )
    assert exporter.export([]) == SpanExportResult.SUCCESS
    current[0] = tokens.model_copy(update={"id_token": SecretStr("renewed-id-token")})
    assert exporter.export([]) == SpanExportResult.SUCCESS
    exporter.shutdown()
    assert [r.headers.get_list("authorization") for r in requests] == [
        [f"Bearer {tokens.id_token.get_secret_value()}"],
        ["Bearer renewed-id-token"],
    ]
    assert all(r.headers["x-external-organization-id"] == "org" for r in requests)


def test_trace_export_failure_is_nonsecret_and_never_falls_back(monkeypatch, tokens):
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: (_ for _ in ()).throw(RuntimeError("secret-token")),
    )
    result = OidcOTelTransport().request(
        "POST", "https://api.mistral.ai/telemetry/v1/traces", data=b"body"
    )
    assert result.error is not None
    assert "secret-token" not in str(result.error)
    assert result.status_code is None


@pytest.mark.asyncio
async def test_platform_credentials_track_token_and_tenant_revisions(
    monkeypatch, tokens
):
    from vibe.core.platform_auth import (
        PlatformCredentialSnapshot,
        PlatformCredentialTarget,
    )

    current = [tokens]
    monkeypatch.setattr(OidcCredentialStore, "_load", lambda self: current[0])
    monkeypatch.setattr(
        _oidc_runtime,
        "_resolve_id_token",
        lambda: current[0].id_token.get_secret_value(),
    )
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org-a")
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    target = PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")
    first = await provider.resolve(target)
    current[0] = tokens.model_copy(update={"id_token": SecretStr("renewed-token")})
    second = await provider.resolve(target)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org-b")
    third = await provider.resolve(target)
    assert isinstance(first, PlatformCredentialSnapshot)
    assert isinstance(second, PlatformCredentialSnapshot)
    assert isinstance(third, PlatformCredentialSnapshot)
    assert first.revision != second.revision
    assert second.headers["x-external-organization-id"] == "org-a"
    assert third.headers["Authorization"] == "Bearer renewed-token"
    assert third.headers["x-external-organization-id"] == "org-b"
    assert third.principal != second.principal


@pytest.mark.asyncio
async def test_connector_gateway_resolves_the_connection_credential_per_call(
    monkeypatch, tokens
):
    from unittest.mock import MagicMock

    from mistralai_vibe_local_harness.vibe import ConnectorRuntimeFailure
    from vibe.app_server import _unified_harness_backend_adapter as adapter
    from vibe.core.platform_auth import PlatformCredentialProvider

    current_provider: PlatformCredentialProvider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )
    host = MagicMock()
    context = MagicMock(
        spec=adapter.UnifiedSessionContext,
        connector_base_url="https://api.mistral.ai",
        mcp_enable_system_trust_store=True,
        mcp_client_certificate=None,
        platform_credentials=lambda _env: current_provider,
        config_orchestrator=MagicMock(config=build_test_vibe_config()),
    )
    monkeypatch.setattr(adapter, "_harness_connector_catalog", lambda value: value)
    monkeypatch.setattr(adapter, "_harness_connector_selection", lambda value: value)
    with patch.object(adapter, "HarnessConnectorGatewayClient") as gateway:
        adapter._configure_host_connectors(host, context, MagicMock(), MagicMock())
        host.configure_connectors.call_args.args[2](lambda: None)
    resolve = gateway.call_args.kwargs["headers_resolver"]
    headers = await resolve("https://api.mistral.ai/v1/connectors-gateway/c/mcp")
    assert headers["Authorization"] == f"Bearer {tokens.id_token.get_secret_value()}"
    assert headers["x-external-organization-id"] == "test-org"
    # An untrusted origin gets no credential, and the call asks for authorization.
    with pytest.raises(ConnectorRuntimeFailure) as refused:
        await resolve("https://evil.example/mcp")
    assert refused.value.code == "connector_authorization_required"
    # Switching the provider returned by the factory after setup must take
    # effect on the next call (proving per-call resolution, not capture-once).
    rebound_tokens = tokens.model_copy(update={"id_token": SecretStr("second-token")})
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "test-org")
    current_provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: rebound_tokens.id_token.get_secret_value(),
        stored_tokens=lambda: rebound_tokens,
    )
    rebound_headers = await resolve(
        "https://api.mistral.ai/v1/connectors-gateway/c/mcp"
    )
    assert rebound_headers["Authorization"] == "Bearer second-token"
    assert rebound_headers["x-external-organization-id"] == "test-org"
    # Never the gateway's own key header: the resolver always supplies one.
    assert gateway.call_args.kwargs["api_key"] == ""


def test_process_otel_selects_oidc_transport_only_for_managed_auth(monkeypatch, tokens):
    from types import SimpleNamespace

    import requests

    oidc_urls: list[str] = []
    http_reqs: list[tuple[str | None, dict[str, str]]] = []

    def fake_oidc(_self, _method, url, **_kwargs):
        oidc_urls.append(url)
        return SimpleNamespace(status_code=200, reason="OK")

    def fake_send(_self, prepared, **_kwargs):
        http_reqs.append((
            prepared.url,
            {k.lower(): v for k, v in prepared.headers.items()},
        ))
        resp = requests.Response()
        resp.status_code, resp._content = 200, b""
        return resp

    monkeypatch.setattr(OidcOTelTransport, "request", fake_oidc)
    monkeypatch.setattr(requests.Session, "send", fake_send)

    managed = ProcessOtel()
    try:
        managed.configure(OtelConfig(enable_otel=True))
        assert (facade := managed.facade) is not None
        with facade.operation("chat", span_name="managed"):
            pass
    finally:
        managed.shutdown()
    assert oidc_urls == ["https://api.mistral.ai/telemetry/v1/traces"]
    assert http_reqs == []

    custom = ProcessOtel()
    try:
        custom.configure(
            OtelConfig(enable_otel=True, otel_endpoint="https://customer.example")
        )
        assert (facade := custom.facade) is not None
        with facade.operation("chat", span_name="custom"):
            pass
    finally:
        custom.shutdown()
    assert len(oidc_urls) == 1
    assert len(http_reqs) == 1
    assert http_reqs[0][0] == "https://customer.example/v1/traces"
    assert "authorization" not in http_reqs[0][1]
