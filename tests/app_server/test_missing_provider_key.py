"""A model whose provider key is missing, and storing that key from a picker."""

from __future__ import annotations

from collections.abc import Iterator
import logging
import os
from pathlib import Path

import keyring
from keyring.errors import KeyringError
import pytest

from tests.stubs.process_services import FakeOrgConfigServer
from vibe.app_server._model import validate_wire
from vibe.app_server._org_config_service import OrgConfigService
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._projection import _missing_api_key
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.config import MissingApiKeyView
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    ConfigReadResponse,
    ProtocolErrorCode,
    SessionOptions,
    SetupLoadCredentialParams,
    SetupStoreCredentialParams,
    SetupStoreCredentialResponse,
)
from vibe.app_server.session import AppServerSession
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import VibeConfigSchema
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.utils.api_keys import resolve_api_key
from vibe.utils.keyring import clear_api_key_keyring_cache

_GATEWAY_ADMIN_CONFIG = """
[[providers]]
name = "gateway"
api_base = "https://gateway.example/v1"
api_key_env_var = "GATEWAY_TEST_KEY"
api_style = "openai"
backend = "generic"

[[models]]
alias = "gateway-model"
name = "gateway/model"
provider = "gateway"
display_name = "Gateway Model"
"""


async def _connect(process: HarnessProcess) -> AppServerClient:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    await client.initialize(ClientInfo(name="missing-key-test", version="1"))
    await client.notify("initialized")
    return client


async def _missing_keys(client: AppServerClient) -> dict[str, MissingApiKeyView | None]:
    read = validate_wire(ConfigReadResponse, await client.request("config/read", {}))
    return {model.alias: model.missing_api_key for model in read.config.models}


async def _store(
    client: AppServerClient, *, cwd: str | None
) -> SetupStoreCredentialResponse:
    return validate_wire(
        SetupStoreCredentialResponse,
        await client.request(
            "setup/store-credential",
            SetupStoreCredentialParams(
                provider="gateway", api_key="gateway-secret", cwd=cwd
            ),
        ),
    )


@pytest.fixture
def stored_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str]]]:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.delenv("GATEWAY_TEST_KEY", raising=False)
    written: list[tuple[str, str]] = []
    monkeypatch.setattr(keyring, "get_password", lambda _service, _user: None)
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda _service, user, password: written.append((user, password)),
    )
    clear_api_key_keyring_cache()
    yield written
    clear_api_key_keyring_cache()


async def _hold_admin_config(
    process_services: ProcessServices, org_server: FakeOrgConfigServer
) -> None:
    key = OrgConfigService.key_for_config(VibeConfigSchema())
    assert key is not None
    org_server.serve(_GATEWAY_ADMIN_CONFIG)
    await process_services.org_config.refresh(key)


@pytest.mark.asyncio
async def test_a_key_stored_for_an_admin_provider_clears_its_missing_mark(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    stored_keys: list[tuple[str, str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await _hold_admin_config(process_services, org_server)
    process = HarnessProcess(services=process_services)
    client = await _connect(process)
    try:
        before = await _missing_keys(client)
        response = await _store(client, cwd=str(tmp_path))
        after = await _missing_keys(client)
    finally:
        await client.close()
        await process.close()

    assert before["gateway-model"] == MissingApiKeyView(
        provider="gateway", env_var="GATEWAY_TEST_KEY"
    )
    # Mistral models send the connection's credential: never marked.
    assert all(
        missing is None for alias, missing in before.items() if alias != "gateway-model"
    )
    assert response.outcome == "completed"
    assert stored_keys == [("GATEWAY_TEST_KEY", "gateway-secret")]
    # Resolution reads the store; the process environment is never written.
    assert resolve_api_key("GATEWAY_TEST_KEY") == "gateway-secret"
    assert "GATEWAY_TEST_KEY" not in os.environ
    assert after["gateway-model"] is None
    assert "gateway-secret" not in response.model_dump_json()
    assert "gateway-secret" not in caplog.text


@pytest.mark.asyncio
async def test_without_a_directory_an_admin_provider_resolves_like_the_picker(
    config_dir: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    stored_keys: list[tuple[str, str]],
) -> None:
    """A project with no folder lists the host's models, admin ones included."""
    await _hold_admin_config(process_services, org_server)
    process = HarnessProcess(services=process_services)
    client = await _connect(process)
    try:
        response = await _store(client, cwd=None)
    finally:
        await client.close()
        await process.close()

    assert response.outcome == "completed"
    assert stored_keys == [("GATEWAY_TEST_KEY", "gateway-secret")]


@pytest.mark.asyncio
async def test_an_unknown_provider_is_still_rejected(
    config_dir: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    stored_keys: list[tuple[str, str]],
) -> None:
    process = HarnessProcess(services=process_services)
    client = await _connect(process)
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await _store(client, cwd=None)
    finally:
        await client.close()
        await process.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert stored_keys == []


@pytest.mark.asyncio
async def test_loading_a_key_another_process_stored_writes_nothing(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    stored_keys: list[tuple[str, str]],
) -> None:
    await _hold_admin_config(process_services, org_server)
    process = HarnessProcess(services=process_services)
    client = await _connect(process)
    try:
        response = validate_wire(
            SetupStoreCredentialResponse,
            await client.request(
                "setup/load-credential",
                SetupLoadCredentialParams(
                    provider="gateway", api_key="gateway-secret", cwd=str(tmp_path)
                ),
            ),
        )
        after = await _missing_keys(client)
    finally:
        await client.close()
        await process.close()

    assert response.outcome == "completed"
    assert stored_keys == []
    assert not GLOBAL_ENV_FILE.path.exists()
    # Held in this process's memory, never in its environment.
    assert resolve_api_key("GATEWAY_TEST_KEY") == "gateway-secret"
    assert "GATEWAY_TEST_KEY" not in os.environ
    assert after["gateway-model"] is None


@pytest.mark.asyncio
async def test_a_key_is_stored_while_a_session_is_attached(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    stored_keys: list[tuple[str, str]],
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    await _hold_admin_config(process_services, org_server)
    process = HarnessProcess(services=process_services)
    session_client, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    rpc = AppServerClient(session_client, run_peer=harness.serve)
    session = await AppServerSession.start(
        rpc,
        client_info=ClientInfo(name="missing-key-test", version="1"),
        capabilities=ClientCapabilities(),
        session_options=SessionOptions(cwd=str(tmp_path)),
    )
    try:
        response = await _store(rpc, cwd=str(tmp_path))
        read = validate_wire(
            ConfigReadResponse,
            await rpc.request("config/read", {"sessionId": session.session_id}),
        )
    finally:
        await session.close()
        await process.close()

    assert response.outcome == "completed"
    assert stored_keys == [("GATEWAY_TEST_KEY", "gateway-secret")]
    gateway = next(m for m in read.config.models if m.alias == "gateway-model")
    assert gateway.missing_api_key is None


_GENERIC_PROVIDER = {
    "name": "custom",
    "api_base": "https://custom.example/v1",
    "api_key_env_var": "CUSTOM_TEST_KEY",
    "api_style": "openai",
    "backend": "generic",
}


@pytest.mark.parametrize(
    ("provider", "marked"),
    [
        pytest.param(_GENERIC_PROVIDER, True, id="generic"),
        pytest.param({**_GENERIC_PROVIDER, "backend": "mistral"}, False, id="mistral"),
        pytest.param(
            {**_GENERIC_PROVIDER, "api_style": "vertex-anthropic"}, False, id="vertex"
        ),
        pytest.param(
            {**_GENERIC_PROVIDER, "credential_command": ["print-token"]},
            False,
            id="credential-command",
        ),
        pytest.param(
            {**_GENERIC_PROVIDER, "api_key_env_var": ""}, False, id="no-variable"
        ),
    ],
)
def test_only_a_provider_a_typed_key_would_fix_is_marked(
    monkeypatch: pytest.MonkeyPatch, provider: dict[str, object], marked: bool
) -> None:
    monkeypatch.delenv("CUSTOM_TEST_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda _service, _user: None)
    clear_api_key_keyring_cache()
    config = VibeConfigSchema.model_validate({
        "providers": [provider],
        "models": [
            {"alias": "custom-model", "name": "custom/model", "provider": "custom"}
        ],
    })

    missing = _missing_api_key(config, config.models["custom-model"])

    expected = MissingApiKeyView(provider="custom", env_var="CUSTOM_TEST_KEY")
    assert missing == (expected if marked else None)


def test_a_key_the_keyring_could_not_read_is_not_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_TEST_KEY", raising=False)

    def _locked(_service: str, _user: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked)
    clear_api_key_keyring_cache()
    config = VibeConfigSchema.model_validate({
        "providers": [_GENERIC_PROVIDER],
        "models": [
            {"alias": "custom-model", "name": "custom/model", "provider": "custom"}
        ],
    })

    assert _missing_api_key(config, config.models["custom-model"]) is None
