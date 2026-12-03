from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from vibe.setup.auth import oidc_dev
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_persisted_auth_mechanism,
    effective_cli_auth_mechanism,
    read_persisted_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_service import OidcService


@pytest.mark.asyncio
async def test_oidc_dev_clear_allowed_with_flag_off_and_explicit_shell_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag-off ``oidc_dev clear`` still clears persisted OIDC when an explicit
    shell/editor ``MISTRAL_API_KEY`` overrides the effective mechanism to
    ``api_key``.
    """
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    seen_require_flag: list[bool] = []

    async def _fake_clear() -> None:
        clear_persisted_auth_mechanism()

    service = SimpleNamespace(clear=AsyncMock(side_effect=_fake_clear))

    def _from_env(*, require_flag: bool = True) -> SimpleNamespace:
        seen_require_flag.append(require_flag)
        return service

    monkeypatch.setattr(OidcService, "from_env", _from_env)
    await oidc_dev._run("clear")

    assert seen_require_flag == [False]
    service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
async def test_oidc_dev_clear_allowed_for_legacy_unpersisted_oidc_with_flag_off_and_shell_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag-off ``oidc_dev clear`` also works for a legacy unpersisted OIDC
    session (tokens in keyring, no ``auth_mechanism.json``) when an explicit
    shell ``MISTRAL_API_KEY`` is exported.
    """
    import time

    import keyring
    from pydantic import SecretStr

    from tests.stubs.fake_keyring import FakeKeyring
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcTokens, clear_oidc_token_cache

    monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "editor-key")

    config = OidcConfig.from_env(require_flag=False)
    backend = FakeKeyring()
    backend.store[("ai.mistral.vibe.oidc", "cli-oidc:v1:tokens")] = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="user",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("id-token"),
        expires_at=time.time() + 3600,
    ).model_dump_json()
    keyring.set_keyring(backend)
    clear_oidc_token_cache()

    assert read_persisted_auth_mechanism() is None
    assert effective_cli_auth_mechanism() is AuthMechanism.API_KEY

    seen_require_flag: list[bool] = []
    service = SimpleNamespace(clear=AsyncMock())

    def _from_env(*, require_flag: bool = True) -> SimpleNamespace:
        seen_require_flag.append(require_flag)
        return service

    monkeypatch.setattr(OidcService, "from_env", _from_env)
    await oidc_dev._run("clear")

    assert seen_require_flag == [False]
    service.clear.assert_awaited_once()
    assert read_persisted_auth_mechanism() is None
