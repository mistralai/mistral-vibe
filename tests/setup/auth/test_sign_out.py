from __future__ import annotations

import json
import os
from pathlib import Path
import time

from dotenv import dotenv_values, set_key
import httpx
import keyring
import keyring.backends.null
from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import SecretStr
import pytest
import respx

from vibe.core.config import (
    DEFAULT_PROVIDERS,
    ProviderConfig,
    load_dotenv_values,
    vibe_schema,
)
from vibe.core.paths import AUTH_MECHANISM_FILE, GLOBAL_ENV_FILE, WHOAMI_CACHE_FILE
from vibe.core.types import Backend
from vibe.setup.auth import _oidc_credentials
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_auth_mechanism_cache,
    read_persisted_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcTokens,
    clear_oidc_token_cache,
)
from vibe.setup.auth.sign_out import CliSignOutError, sign_out_cli
from vibe.utils.api_keys import (
    child_process_environ,
    held_process_api_key,
    hold_process_api_key,
)
from vibe.utils.keyring import clear_api_key_keyring_cache
from vibe.utils.token_store import reset_token_store_state


def _unset_until_teardown(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Unset ``name`` and restore it at teardown, even after
    ``load_dotenv_values`` sets it: sign-out never writes the process
    environment back.
    """
    monkeypatch.setenv(name, "")
    monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _reset_caches():
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    clear_api_key_keyring_cache()
    clear_oidc_token_cache()
    clear_auth_mechanism_cache()
    reset_token_store_state()
    yield
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    clear_api_key_keyring_cache()
    clear_oidc_token_cache()
    clear_auth_mechanism_cache()
    reset_token_store_state()


def _oidc_tokens(
    *,
    issuer: str = "https://issuer.example",
    client_id: str = "vibe-cli",
    audience: str = "https://api.mistral.ai",
    refresh_token: str = "rt-secret-value",
) -> OidcTokens:
    return OidcTokens(
        issuer=issuer,
        client_id=client_id,
        audience=audience,
        subject="user-123",
        access_token=SecretStr("at-secret-value"),
        refresh_token=SecretStr(refresh_token),
        id_token=SecretStr("id-secret-value"),
        expires_at=time.time() + 3600,
        session_id="sess-1",
    )


def _mock_oidc_revocation(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get("https://issuer.example/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": "https://issuer.example",
                "authorization_endpoint": "https://issuer.example/authorize",
                "token_endpoint": "https://issuer.example/token",
                "jwks_uri": "https://issuer.example/jwks",
                "revocation_endpoint": "https://issuer.example/revoke",
            },
        )
    )
    return respx_mock.post("https://issuer.example/revoke").mock(
        return_value=httpx.Response(200)
    )


def _seed_whoami_cache() -> Path:
    WHOAMI_CACHE_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    WHOAMI_CACHE_FILE.path.write_text(json.dumps({"principal": {"format": 3}}))
    return WHOAMI_CACHE_FILE.path


@pytest.mark.asyncio
@pytest.mark.parametrize("token_store", ["file", "memory"])
async def test_sign_out_clears_and_revokes_oidc_in_file_or_memory_store(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter, token_store: str
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", token_store)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")

    revoke_route = _mock_oidc_revocation(respx_mock)
    store = OidcCredentialStore()
    await store.save(_oidc_tokens())
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()

    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert result.cleared_api_key is False
    assert result.env_var_still_set is None
    assert revoke_route.called
    assert await store.reload() is None
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert read_persisted_auth_mechanism() is None
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_sign_out_clears_oidc_from_keyring_and_leftover_file(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")

    keyring_data: dict[tuple[str, str], str] = {}

    def _get(service: str, username: str) -> str | None:
        return keyring_data.get((service, username))

    def _set(service: str, username: str, secret: str) -> None:
        keyring_data[(service, username)] = secret

    def _delete(service: str, username: str) -> None:
        if (service, username) not in keyring_data:
            raise PasswordDeleteError()
        del keyring_data[(service, username)]

    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)

    # Seed a leftover file-store session first, then a keyring session.
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    await OidcCredentialStore().save(_oidc_tokens(refresh_token="rt-file"))
    monkeypatch.setenv("VIBE_TOKEN_STORE", "keyring")
    await OidcCredentialStore().save(_oidc_tokens(refresh_token="rt-keyring"))
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()

    revoke_route = _mock_oidc_revocation(respx_mock)

    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert revoke_route.call_count == 2
    assert keyring_data == {}
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_windows_sign_out_revokes_the_session_but_fails_while_a_keyring_leftover_stays(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")
    leftover_slot = ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")
    keyring_data: dict[tuple[str, str], str] = {}
    broken: set[tuple[str, str]] = set()

    def _get(service: str, username: str) -> str | None:
        if (service, username) in broken:
            raise KeyringError("Credential Manager is unavailable")
        return keyring_data.get((service, username))

    def _set(service: str, username: str, secret: str) -> None:
        keyring_data[(service, username)] = secret

    def _delete(service: str, username: str) -> None:
        if (service, username) in broken:
            raise KeyringError("Credential Manager is unavailable")
        if (service, username) not in keyring_data:
            raise PasswordDeleteError()
        del keyring_data[(service, username)]

    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr("vibe.setup.auth._oidc_credentials.is_windows", lambda: True)
    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)
    store = OidcCredentialStore()
    await store.save(_oidc_tokens(refresh_token="rt-signed-in"))
    leftover = _oidc_tokens(refresh_token="rt-leftover").model_copy(
        update={"session_id": "sess-2"}
    )
    keyring_data[leftover_slot] = leftover.model_dump_json()
    revoke_route = _mock_oidc_revocation(respx_mock)

    broken.add(leftover_slot)
    with pytest.raises(CliSignOutError):
        await sign_out_cli()
    assert revoke_route.call_count == 1
    assert b"rt-signed-in" in revoke_route.calls[0].request.content

    broken.clear()
    clear_oidc_token_cache()
    assert await store.load() is None
    result = await sign_out_cli()

    assert result.cleared_oidc is True
    assert revoke_route.call_count == 2
    assert b"rt-leftover" in revoke_route.calls[1].request.content
    assert await store.reload() is None


@pytest.mark.asyncio
async def test_windows_sign_out_flaky_keyring_read_revokes_primary_keeps_legacy_and_recovers_on_retry(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")
    leftover_slot = ("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")
    keyring_data: dict[tuple[str, str], str] = {}
    failed_once = False

    def _flaky_get(service: str, username: str) -> str | None:
        nonlocal failed_once
        if (service, username) == leftover_slot and not failed_once:
            failed_once = True
            raise KeyringError("transient Credential Manager read error")
        return keyring_data.get((service, username))

    def _set(service: str, username: str, secret: str) -> None:
        keyring_data[(service, username)] = secret

    def _delete(service: str, username: str) -> None:
        if (service, username) not in keyring_data:
            raise PasswordDeleteError()
        del keyring_data[(service, username)]

    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr("vibe.setup.auth._oidc_credentials.is_windows", lambda: True)
    monkeypatch.setattr(keyring, "get_password", _flaky_get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)

    store = OidcCredentialStore()
    await store.save(_oidc_tokens(refresh_token="rt1"))
    legacy = _oidc_tokens(refresh_token="rt2").model_copy(
        update={"session_id": "sess-2"}
    )
    keyring_data[leftover_slot] = legacy.model_dump_json()
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()
    revoke_route = _mock_oidc_revocation(respx_mock)

    with pytest.raises(CliSignOutError):
        await sign_out_cli()

    marker = _oidc_credentials._sign_out_pending_path()
    assert revoke_route.call_count == 1
    assert b"rt1" in revoke_route.calls[0].request.content
    assert leftover_slot in keyring_data
    assert marker.is_file()
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()

    clear_oidc_token_cache()
    assert await store.load() is None

    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert revoke_route.call_count == 2
    assert b"rt2" in revoke_route.calls[1].request.content
    assert leftover_slot not in keyring_data
    assert not marker.exists()
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_sign_out_clears_stored_api_key_in_env_file_and_preserves_third_party(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_until_teardown(monkeypatch, "MISTRAL_API_KEY")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-mistral-stored")
    set_key(GLOBAL_ENV_FILE.path, "OPENAI_API_KEY", "sk-openai-keep")
    load_dotenv_values(env_path=GLOBAL_ENV_FILE.path)
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    whoami_file = _seed_whoami_cache()

    third_party = ProviderConfig(
        name="openai",
        api_base="https://api.openai.com/v1",
        api_key_env_var="OPENAI_API_KEY",
        backend=Backend.GENERIC,
    )
    result = await sign_out_cli(active_provider=third_party)

    assert result.signed_out is True
    assert result.cleared_oidc is False
    assert result.cleared_api_key is True
    assert result.env_var_still_set is None
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert dotenv_values(GLOBAL_ENV_FILE.path).get("OPENAI_API_KEY") == "sk-openai-keep"
    assert "MISTRAL_API_KEY" not in child_process_environ()
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_sign_out_forgets_a_key_setup_only_holds_in_this_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A save_error key: nothing could persist it, so only the process holds it.
    _unset_until_teardown(monkeypatch, "MISTRAL_API_KEY")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    hold_process_api_key("MISTRAL_API_KEY", "sk-held-only")

    result = await sign_out_cli(active_provider=DEFAULT_PROVIDERS[0])

    assert result.signed_out is True
    assert result.cleared_api_key is True
    assert held_process_api_key("MISTRAL_API_KEY") is None


@pytest.mark.asyncio
async def test_sign_out_clears_stored_api_key_in_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")

    keyring_data: dict[tuple[str, str], str] = {
        ("ai.mistral.vibe", "MISTRAL_API_KEY"): "sk-keyring-stored"
    }

    def _get(service: str, username: str) -> str | None:
        return keyring_data.get((service, username))

    def _delete(service: str, username: str) -> None:
        if (service, username) not in keyring_data:
            raise PasswordDeleteError()
        del keyring_data[(service, username)]

    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "delete_password", _delete)
    # A key read from the keyring is held in memory, never in the environment.
    hold_process_api_key("MISTRAL_API_KEY", "sk-keyring-stored")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    whoami_file = _seed_whoami_cache()

    result = await sign_out_cli(active_provider=DEFAULT_PROVIDERS[0])

    assert result.signed_out is True
    assert result.cleared_api_key is True
    assert held_process_api_key("MISTRAL_API_KEY") is None
    assert result.cleared_oidc is False
    assert result.env_var_still_set is None
    assert keyring_data == {}
    assert "MISTRAL_API_KEY" not in os.environ
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_sign_out_reports_explicit_shell_env_and_clears_persisted_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("MISTRAL_API_KEY", "sk-from-shell")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-in-dotenv")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    whoami_file = _seed_whoami_cache()

    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_api_key is True
    assert result.env_var_still_set == "MISTRAL_API_KEY"
    # Shell process env is preserved; persisted files are removed.
    assert os.environ.get("MISTRAL_API_KEY") == "sk-from-shell"
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_sign_out_reports_explicit_shell_env_only_as_not_signed_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("MISTRAL_API_KEY", "sk-from-shell")

    result = await sign_out_cli()

    assert result.signed_out is False
    assert result.cleared_oidc is False
    assert result.cleared_api_key is False
    assert result.env_var_still_set == "MISTRAL_API_KEY"
    assert os.environ.get("MISTRAL_API_KEY") == "sk-from-shell"


@pytest.mark.asyncio
async def test_sign_out_when_already_signed_out_is_clean_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    result = await sign_out_cli()

    assert result.signed_out is False
    assert result.cleared_oidc is False
    assert result.cleared_api_key is False
    assert result.env_var_still_set is None


@pytest.mark.asyncio
async def test_sign_out_sanitizes_keyring_failure_and_still_clears_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: False
    )

    def _boom(service: str, username: str) -> None:
        raise KeyringError("locked secret-token-xyz")

    monkeypatch.setattr(keyring, "delete_password", _boom)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-dotenv")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    whoami_file = _seed_whoami_cache()

    with pytest.raises(CliSignOutError) as exc_info:
        await sign_out_cli()

    err_msg = str(exc_info.value)
    assert "secret-token-xyz" not in err_msg
    assert "VIBE_SKIP_KEYRING_SIGN_OUT=1" in err_msg
    assert "will not be removed" in err_msg
    assert "will sign you back in once the keyring works again" in err_msg
    assert "ai.mistral.vibe" in err_msg
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_sign_out_clears_custom_mistral_provider_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    _unset_until_teardown(monkeypatch, "ACME_MISTRAL_KEY")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "ACME_MISTRAL_KEY", "sk-acme")
    load_dotenv_values(env_path=GLOBAL_ENV_FILE.path)

    custom_mistral = ProviderConfig(
        name="acme-mistral",
        api_base="https://api.acme.internal/v1",
        api_key_env_var="ACME_MISTRAL_KEY",
        backend=Backend.MISTRAL,
    )
    result = await sign_out_cli(active_provider=custom_mistral)

    assert result.signed_out is True
    assert result.cleared_api_key is True
    assert result.env_var_still_set is None
    assert "ACME_MISTRAL_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert "ACME_MISTRAL_KEY" not in child_process_environ()


@pytest.mark.asyncio
async def test_sign_out_clears_local_oidc_tokens_when_revocation_is_offline(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")

    respx_mock.get("https://issuer.example/.well-known/openid-configuration").mock(
        side_effect=httpx.ConnectError("offline")
    )
    store = OidcCredentialStore()
    await store.save(_oidc_tokens())
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()

    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert await store.reload() is None
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
async def test_sign_out_clears_local_oidc_tokens_when_oidc_env_config_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "not-a-valid-url")

    store = OidcCredentialStore()
    await store.save(_oidc_tokens())
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert await store.reload() is None
    assert not AUTH_MECHANISM_FILE.path.exists()


@pytest.mark.asyncio
async def test_sign_out_with_null_keyring_backend_reports_already_signed_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "memory")
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr(keyring, "get_keyring", lambda: keyring.backends.null.Keyring())

    result = await sign_out_cli()

    assert result.signed_out is False
    assert result.cleared_api_key is False
    assert result.cleared_oidc is False
    assert result.env_var_still_set is None


@pytest.mark.asyncio
async def test_sign_out_does_not_report_blank_dotenv_key_or_rewrite_unrelated_dotenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("OPENAI_API_KEY=sk-keep\nMISTRAL_API_KEY=   \n")

    result = await sign_out_cli()

    assert result.signed_out is False
    assert result.cleared_api_key is False
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert dotenv_values(GLOBAL_ENV_FILE.path).get("OPENAI_API_KEY") == "sk-keep"


@pytest.mark.asyncio
async def test_sign_out_cli_succeeds_with_skip_keyring_sign_out_when_keyring_broken(
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from vibe.utils.keyring import SKIP_KEYRING_SIGN_OUT_ENV_VAR

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_TOKEN_STORE", "file")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )

    def _broken(*_args: object) -> None:
        raise KeyringError("Secret Service permanently unavailable")

    monkeypatch.setattr(keyring, "get_password", _broken)
    monkeypatch.setattr(keyring, "set_password", _broken)
    monkeypatch.setattr(keyring, "delete_password", _broken)

    revoke_route = _mock_oidc_revocation(respx_mock)
    store = OidcCredentialStore()
    await store.save(_oidc_tokens())
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-dotenv")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()

    # Without VIBE_SKIP_KEYRING_SIGN_OUT, sign-out fails closed and names the
    # override, keyring survival caveat, and manual deletion path.
    with pytest.raises(CliSignOutError) as exc_info:
        await sign_out_cli()
    err_msg = str(exc_info.value)
    assert f"{SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in err_msg
    assert "will not be removed or revoked" in err_msg
    assert "will sign you back in once the keyring works again" in err_msg
    assert revoke_route.call_count == 1
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()

    # Re-seed local state and retry with VIBE_SKIP_KEYRING_SIGN_OUT=1: logs a
    # warning on the failed keyring cleanup and completes local sign-out cleanly.
    await store.save(_oidc_tokens())
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-dotenv")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

    with caplog.at_level(logging.WARNING):
        result = await sign_out_cli()
    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert result.cleared_api_key is True
    assert revoke_route.call_count == 2
    assert await store.reload() is None
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        and "was not removed" in record.getMessage()
        and "will sign you back in once the keyring works again" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_sign_out_cli_skip_keyring_flag_still_clears_working_keyring(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    """With a working OS keyring, ``VIBE_SKIP_KEYRING_SIGN_OUT=1`` must NOT skip
    reading, revoking, or deleting keyring OIDC tokens or keyring API keys.
    """
    import keyring

    from vibe.utils.keyring import (
        SKIP_KEYRING_SIGN_OUT_ENV_VAR,
        get_api_key_from_keyring,
        set_api_key_in_keyring,
    )

    stored: dict[tuple[str, str], str] = {}

    def _get(service: str, username: str) -> str | None:
        return stored.get((service, username))

    def _set(service: str, username: str, password: str) -> None:
        stored[(service, username)] = password

    def _delete(service: str, username: str) -> None:
        if (service, username) not in stored:
            from keyring.errors import PasswordDeleteError

            raise PasswordDeleteError("missing")
        del stored[(service, username)]

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv("VIBE_TOKEN_STORE", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")
    monkeypatch.setattr("vibe.setup.auth._oidc_credentials.sys.platform", "linux")
    monkeypatch.setattr("vibe.setup.auth._oidc_credentials.is_windows", lambda: False)
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: True)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_credentials.has_keyring_backend", lambda: True
    )
    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", _set)
    monkeypatch.setattr(keyring, "delete_password", _delete)

    revoke_route = _mock_oidc_revocation(respx_mock)
    store = OidcCredentialStore()
    await store.save(_oidc_tokens())
    set_api_key_in_keyring("MISTRAL_API_KEY", "sk-keyring")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    whoami_file = _seed_whoami_cache()

    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    result = await sign_out_cli()

    assert result.signed_out is True
    assert result.cleared_oidc is True
    assert result.cleared_api_key is True
    assert revoke_route.call_count == 1
    assert await store.reload() is None
    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert stored == {}
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("token_store", [None, "keyring"], ids=["auto", "keyring"])
async def test_sign_out_cli_fails_closed_on_keyringrc_permission_error(
    monkeypatch: pytest.MonkeyPatch, token_store: str | None
) -> None:
    """Broken ``keyringrc.cfg`` must fail closed during sign-out (pointing to
    ``VIBE_SKIP_KEYRING_SIGN_OUT=1``) without leaking the config path, and
    succeed when retried with ``VIBE_SKIP_KEYRING_SIGN_OUT=1``.
    """
    import errno

    from vibe.utils.keyring import SKIP_KEYRING_SIGN_OUT_ENV_VAR

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.delenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, raising=False)
    if token_store is None:
        monkeypatch.delenv("VIBE_TOKEN_STORE", raising=False)
    else:
        monkeypatch.setenv("VIBE_TOKEN_STORE", token_store)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "vibe-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.mistral.ai")
    monkeypatch.setattr("vibe.utils.keyring._should_use_macos_security", lambda: False)

    def _broken_keyringrc() -> object:
        raise PermissionError(
            errno.EACCES,
            "Permission denied",
            "/home/user/.config/python_keyring/keyringrc.cfg",
        )

    monkeypatch.setattr(keyring, "get_keyring", _broken_keyringrc)

    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-dotenv")
    write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    whoami_file = _seed_whoami_cache()

    with pytest.raises(CliSignOutError) as exc_info:
        await sign_out_cli()
    err_msg = str(exc_info.value)
    assert f"{SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in err_msg
    assert "keyringrc.cfg" not in err_msg
    assert "Permission denied" not in err_msg
    if token_store == "keyring":
        assert "Could not remove OIDC credentials from keyring" in err_msg
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert not whoami_file.exists()

    # Retrying with VIBE_SKIP_KEYRING_SIGN_OUT=1 completes local sign-out.
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-dotenv")
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    result = await sign_out_cli()
    assert result.signed_out is True
    assert result.cleared_api_key is True
    assert "MISTRAL_API_KEY" not in dotenv_values(GLOBAL_ENV_FILE.path)


@pytest.mark.asyncio
async def test_clear_cli_oidc_for_logout_invalid_config_preserves_mechanism_on_storage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When OIDC config is invalid and ``take_all()`` fails before deleting
    primary tokens (``OidcStorageError``), ``auth_mechanism.json`` must remain
    intact. When primary tokens *were* deleted (``OidcSignOutIncompleteError``),
    the persisted OIDC mechanism is cleared and the incomplete error re-raised.
    """
    from vibe.setup.auth._auth_mechanism import read_persisted_auth_mechanism
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcSignOutIncompleteError,
        OidcStorageError,
    )
    from vibe.setup.auth.sign_out import clear_cli_oidc_for_logout

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "http://insecure.example")
    write_persisted_auth_mechanism(AuthMechanism.OIDC)

    async def fail_storage(_self: OidcCredentialStore) -> list[object]:
        raise OidcStorageError("keyring locked")

    monkeypatch.setattr(OidcCredentialStore, "take_all", fail_storage)
    with pytest.raises(OidcStorageError):
        await clear_cli_oidc_for_logout()
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    async def fail_incomplete(_self: OidcCredentialStore) -> list[object]:
        raise OidcSignOutIncompleteError([], "leftover keyring entry failed")

    monkeypatch.setattr(OidcCredentialStore, "take_all", fail_incomplete)
    with pytest.raises(OidcSignOutIncompleteError):
        await clear_cli_oidc_for_logout()
    assert read_persisted_auth_mechanism() is None
