from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import keyring
import pytest

from tests.app_server._helpers import setup_client
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._setup_oidc import SetupOidcHandler
from vibe.app_server.protocol import SetupStatusResponse
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils.oidc_marker import OIDC_API_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["start", "poll", "cancel", "probe", "clear"])
async def test_disabled_oidc_never_constructs_service(monkeypatch, method):
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.setattr(OidcService, "from_env", lambda: pytest.fail("OIDC was loaded"))
    with pytest.raises(RequestFailure, match="disabled"):
        await SetupOidcHandler().dispatch(f"setup/oidc-{method}", {})


@pytest.mark.asyncio
async def test_oidc_rpc_projects_only_nonsecret_results(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    attempt = SimpleNamespace(
        attempt_id="attempt",
        authorization_url="https://issuer.example/authorize",
        status="completed",
        detail=None,
    )
    service = SimpleNamespace(
        start=AsyncMock(return_value=attempt),
        poll=lambda _: attempt,
        cancel=AsyncMock(),
        probe=AsyncMock(return_value={"issuer": "issuer", "subject": "user"}),
        clear=AsyncMock(),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    assert (await handler.dispatch("setup/oidc-start", {})).model_dump() == {
        "attemptId": "attempt"
    }
    assert (
        await handler.dispatch("setup/oidc-poll", {"attemptId": "attempt"})
    ).model_dump() == {
        "status": "completed",
        "authorizationUrl": "https://issuer.example/authorize",
        "detail": None,
    }
    assert (await handler.dispatch("setup/oidc-probe", {})).model_dump() == {
        "issuer": "issuer",
        "subject": "user",
    }
    await handler.dispatch("setup/oidc-clear", {})
    service.clear.assert_awaited_once()


@pytest.mark.asyncio
async def test_oidc_rpc_returns_id_then_polls_sanitized_initialization_failure(
    monkeypatch,
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "public-client")
    service = OidcService.from_env()

    def failing_session():
        raise ValueError("secret-token")

    monkeypatch.setattr(service.client, "session", failing_session)
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler()
    started = (await handler.dispatch("setup/oidc-start", {})).model_dump()
    assert set(started) == {"attemptId"}
    attempt_id = started["attemptId"]
    assert isinstance(attempt_id, str) and attempt_id
    assert (
        await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
    ).model_dump() == {"status": "waiting", "authorizationUrl": None, "detail": None}
    attempt = service.poll(attempt_id)
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 1)
    polled = (
        await handler.dispatch("setup/oidc-poll", {"attemptId": attempt_id})
    ).model_dump()
    assert polled["status"] == "failed"
    assert polled["authorizationUrl"] is None
    assert polled["detail"] is not None
    assert "secret-token" not in str(polled)


@pytest.mark.asyncio
async def test_setup_status_flag_does_not_replace_api_key_presence(
    monkeypatch, process_services: ProcessServices
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
        assert status.oidc_enabled is True
        assert status.allow_mistral_api_key_setup is False
        assert status.has_api_key is False
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_allows_mistral_api_key_setup_when_api_key_persisted_under_flag(
    monkeypatch, process_services: ProcessServices
):
    """When ``api_key`` is persisted and ``VIBE_CLI_OIDC_ENABLED=true``,
    ``setup/status`` reports ``allowMistralApiKeySetup=True`` so the wizard
    does not block API-key submission client-side while the server allows it.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert raw["oidcEnabled"] is True
        assert raw["allowMistralApiKeySetup"] is True
        status = validate_wire(SetupStatusResponse, raw)
        assert status.allow_mistral_api_key_setup is True
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_omits_allow_mistral_api_key_setup_when_flag_off(
    monkeypatch, process_services: ProcessServices
):
    """When ``VIBE_CLI_OIDC_ENABLED`` is off, ``allowMistralApiKeySetup`` is
    omitted on the wire so the default wire shape stays backward compatible.
    """
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        raw = await client.request("setup/status", {})
        assert "allowMistralApiKeySetup" not in raw
        status = validate_wire(SetupStatusResponse, raw)
        assert status.allow_mistral_api_key_setup is None
    finally:
        await client_transport.close()
        await server_transport.close()


@pytest.mark.asyncio
async def test_setup_status_reports_the_cli_oidc_session_over_a_keyring_key(
    monkeypatch, process_services: ProcessServices
):
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-api-key"
    )
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.read_stored_oidc_credential",
        lambda: OIDC_API_KEY,
    )
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = validate_wire(
            SetupStatusResponse, await client.request("setup/status", {})
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert status.active_credential_source is ProviderCredentialSourceKind.CLI_OIDC


@pytest.mark.asyncio
async def test_oidc_clear_allowed_when_persisted_oidc_and_flag_turned_off(monkeypatch):
    """A signed-in OIDC user can still sign out via ``setup/oidc-clear`` after
    a rollout flag rollback, and clearing removes the persisted mechanism.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    cleared = []

    async def fake_clear() -> None:
        from vibe.setup.auth._auth_mechanism import clear_persisted_auth_mechanism

        cleared.append(True)
        clear_persisted_auth_mechanism()

    service = SimpleNamespace(
        start=AsyncMock(),
        poll=lambda _: None,
        cancel=AsyncMock(),
        probe=AsyncMock(),
        clear=AsyncMock(side_effect=fake_clear),
    )
    monkeypatch.setattr(OidcService, "from_env", lambda **kwargs: service)
    handler = SetupOidcHandler()
    await handler.dispatch("setup/oidc-clear", {})
    assert cleared == [True]
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_works_with_flag_off_and_clears_mechanism(monkeypatch):
    """``OidcService.clear()`` removes tokens and ``auth_mechanism.json`` even
    when ``VIBE_CLI_OIDC_ENABLED`` has been turned off.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)

    class _EmptyStore(OidcCredentialStore):
        async def take(self) -> None:
            return None

    service = OidcService(
        OidcClient(OidcConfig.from_env(require_flag=False)),
        _EmptyStore(),
        require_flag=True,
    )
    await service.clear()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_service_clear_preserves_persisted_api_key_mechanism(monkeypatch):
    """Running OIDC clear while persisted mechanism is ``api_key`` must not
    wipe the user's API-key choice.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore

    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    class _EmptyStore(OidcCredentialStore):
        async def take(self) -> None:
            return None

    service = OidcService(
        OidcClient(OidcConfig.from_env(require_flag=False)),
        _EmptyStore(),
        require_flag=True,
    )
    await service.clear()
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY


@pytest.mark.asyncio
async def test_oidc_login_completes_even_if_persisting_mechanism_raises_os_error(
    monkeypatch,
):
    """An unwritable ``$VIBE_HOME`` must not fail an OIDC login after tokens
    were saved to keyring.
    """
    from vibe.setup.auth import _oidc_service

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    def _fail_write(*args: object, **kwargs: object) -> None:
        raise PermissionError("read-only VIBE_HOME")

    monkeypatch.setattr(_oidc_service, "write_persisted_auth_mechanism", _fail_write)

    from urllib.parse import parse_qs, urlencode, urlsplit

    from authlib.integrations.httpx_client import AsyncOAuth2Client
    import httpx2
    from joserfc.jwk import RSAKey

    from tests.setup.auth.test_oidc_flow import FakeCallback, FakeIssuer, FakeStore
    from vibe.setup.auth import _oidc_client
    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig

    key = RSAKey.generate_key(2048, parameters={"kid": "issuer-key"})
    issuer = FakeIssuer(key)
    callbacks: list[FakeCallback] = []
    monkeypatch.setattr(
        _oidc_client,
        "AsyncOAuth2Client",
        lambda **kwargs: AsyncOAuth2Client(
            transport=httpx2.MockTransport(issuer.reply), **kwargs
        ),
    )
    monkeypatch.setattr(
        _oidc_service,
        "OidcCallback",
        lambda uri, state: callbacks.append(c := FakeCallback(uri, state)) or c,
    )
    store = FakeStore()
    config = OidcConfig(
        "https://issuer.example",
        "vibe-public-cli",
        "https://api.example",
        "http://127.0.0.1:8766/callback",
    )
    service = OidcService(OidcClient(config), store)
    attempt = await service.start()
    while attempt.authorization_url is None:
        await asyncio.sleep(0)
    issuer.authorization = parse_qs(urlsplit(attempt.authorization_url).query)
    callback = callbacks[-1]
    callback.result.set_result(
        f"{callback.redirect_uri}?"
        + urlencode({"code": "authorization-code-secret", "state": callback.state})
    )
    assert attempt.task is not None
    await asyncio.wait_for(attempt.task, 2)
    assert attempt.status == "completed"
    assert await store.load() is not None


@pytest.mark.asyncio
async def test_store_credential_cancels_in_flight_oidc_attempt_and_poll_rebinds_once(
    monkeypatch, process_services
):
    """Storing an API key cancels any in-flight OIDC attempt on the connection,
    and repeated polls of an already-completed attempt do not overwrite a later
    API-key rebind.
    """
    from vibe.app_server._setup_oidc import SetupOidcHandler
    from vibe.setup.auth._auth_mechanism import AuthMechanism
    from vibe.setup.auth._oidc_service import OidcAttempt

    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")

    rebinds: list[AuthMechanism] = []
    cancelled: list[str | None] = []
    attempt = OidcAttempt(attempt_id="attempt-1", status="completed")

    class _FakeService:
        on_attempt_done = None
        on_attempt_started = None

        def poll(self, attempt_id: str) -> OidcAttempt:
            assert attempt_id == "attempt-1"
            return attempt

        async def cancel(self, attempt_id: str | None = None) -> None:
            cancelled.append(attempt_id)

    handler = SetupOidcHandler(on_auth_mechanism_selected=rebinds.append)
    handler._service = _FakeService()  # type: ignore[assignment]

    # First poll rebinds once; a subsequent poll of the same attempt does not.
    await handler.dispatch("setup/oidc-poll", {"attemptId": "attempt-1"})
    await handler.dispatch("setup/oidc-poll", {"attemptId": "attempt-1"})
    assert rebinds == [AuthMechanism.OIDC]

    # Cancelling in-flight OIDC (as setup/store-credential does) delegates to service.cancel.
    await handler.cancel_in_flight()
    assert cancelled == [None]


@pytest.mark.asyncio
async def test_cancel_during_oidc_mechanism_persist_waits_for_worker_thread(
    monkeypatch,
):
    """Cancelling an OIDC attempt while ``write_persisted_auth_mechanism`` is
    in flight must wait for that worker thread to finish before returning, so
    a subsequent API-key write cannot be clobbered by a late OIDC write.
    """
    import threading

    from vibe.setup.auth import _oidc_service
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    entered = threading.Event()
    release = threading.Event()
    original_write = write_persisted_auth_mechanism

    def _blocking_write(mechanism: AuthMechanism, **kwargs: object) -> None:
        if mechanism is AuthMechanism.OIDC:
            entered.set()
            assert release.wait(timeout=5)
        original_write(mechanism, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        _oidc_service, "write_persisted_auth_mechanism", _blocking_write
    )

    persist_task = asyncio.create_task(
        _oidc_service._persist_oidc_mechanism_on_complete()
    )
    await asyncio.to_thread(entered.wait, 5)
    assert entered.is_set()

    persist_task.cancel()
    await asyncio.sleep(0.02)
    # Must still be waiting for the worker thread rather than returning early.
    assert not persist_task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await persist_task

    # Now a subsequent API-key write cannot be overwritten by the finished OIDC thread.
    original_write(AuthMechanism.API_KEY)
    assert read_persisted_auth_mechanism() is AuthMechanism.API_KEY


@pytest.mark.asyncio
async def test_setup_oidc_clear_wires_invalidation_hook_into_service(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "public-client")
    invalidations: list[str] = []

    service = OidcService.from_env()

    async def fake_take():
        invalidations.append("take")
        return None

    monkeypatch.setattr(service.store, "take", fake_take)
    monkeypatch.setattr(OidcService, "from_env", lambda: service)
    handler = SetupOidcHandler(
        on_credentials_changed=lambda: invalidations.append("invalidate")
    )

    await handler.dispatch("setup/oidc-clear", {})

    # Invalidated both before taking storage and again once take() finishes.
    assert invalidations == ["invalidate", "take", "invalidate"]
