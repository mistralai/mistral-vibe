from __future__ import annotations

from keyring.errors import KeyringError
import pytest

from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    _api_key,
)
from vibe.utils.api_keys import (
    keyring_read_problem,
    process_keyring_reads,
    session_credentials,
)
import vibe.utils.keyring as keyring_utils


def _target() -> PlatformCredentialTarget:
    return PlatformCredentialTarget(base_url="https://api.mistral.ai/v1")


@pytest.mark.asyncio
async def test_resolves_the_current_api_key_on_every_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "first-secret")

    first = await provider.resolve(_target())
    monkeypatch.setenv("MISTRAL_API_KEY", "second-secret")
    second = await provider.resolve(_target())

    assert isinstance(first, PlatformCredentialSnapshot)
    assert isinstance(second, PlatformCredentialSnapshot)
    assert first.headers == {"Authorization": "Bearer first-secret"}
    assert second.headers == {"Authorization": "Bearer second-secret"}
    assert first.revision != second.revision


@pytest.mark.asyncio
async def test_session_credential_overrides_environment_and_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "environment-secret")
    monkeypatch.setattr(
        "vibe.utils.keyring_reads.get_api_key_from_keyring",
        lambda _env_var: "keyring-secret",
    )

    with session_credentials({"MISTRAL_API_KEY": "session-secret"}):
        resolved = await provider.resolve(_target())

    assert isinstance(resolved, PlatformCredentialSnapshot)
    assert resolved.headers == {"Authorization": "Bearer session-secret"}
    assert resolved.source == "the run's credential MISTRAL_API_KEY"


@pytest.mark.asyncio
async def test_missing_resolved_key_returns_typed_requirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_var = "ABSENT_PLATFORM_API_KEY"
    monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setattr(
        "vibe.utils.keyring_reads.get_api_key_from_keyring", lambda _env_var: None
    )

    resolved = await ApiKeyPlatformCredentialProvider(env_var).resolve(_target())

    assert resolved == PlatformCredentialRequired(reason="missing")


@pytest.mark.asyncio
async def test_fixed_empty_key_does_not_fall_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-secret")

    resolved = await ApiKeyPlatformCredentialProvider.from_api_key("").resolve(
        _target()
    )

    assert resolved == PlatformCredentialRequired(reason="missing")


@pytest.mark.asyncio
async def test_a_non_ascii_key_is_rejected_without_being_sent() -> None:
    provider = ApiKeyPlatformCredentialProvider.from_api_key("clé-secret")

    resolved = await provider.resolve(_target())

    assert isinstance(resolved, PlatformCredentialRequired)
    assert resolved.reason == "rejected"


@pytest.mark.asyncio
async def test_a_rejection_does_not_offer_a_non_ascii_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "old-secret")
    old = await provider.resolve(_target())
    assert isinstance(old, PlatformCredentialSnapshot)
    monkeypatch.setenv("MISTRAL_API_KEY", "clé-secret")

    result = await provider.reject(
        _target(), observed=old.identity, reason="http_unauthorized"
    )

    assert result == PlatformCredentialRequired(
        reason="rejected", observed_revision=old.revision
    )


@pytest.mark.asyncio
async def test_rejected_revision_stays_rejected_until_the_key_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "rejected-secret")
    initial = await provider.resolve(_target())
    assert isinstance(initial, PlatformCredentialSnapshot)

    rejected = await provider.reject(
        _target(), observed=initial.identity, reason="http_unauthorized"
    )
    repeated = await provider.resolve(_target())
    monkeypatch.setenv("MISTRAL_API_KEY", "replacement-secret")
    replacement = await provider.resolve(_target())

    assert (
        rejected
        == repeated
        == PlatformCredentialRequired(
            reason="rejected", observed_revision=initial.revision
        )
    )
    assert isinstance(replacement, PlatformCredentialSnapshot)
    assert replacement.revision != initial.revision


@pytest.mark.asyncio
async def test_stale_rejection_does_not_discard_a_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "old-secret")
    old = await provider.resolve(_target())
    assert isinstance(old, PlatformCredentialSnapshot)
    monkeypatch.setenv("MISTRAL_API_KEY", "new-secret")

    result = await provider.reject(
        _target(), observed=old.identity, reason="http_unauthorized"
    )

    assert isinstance(result, PlatformCredentialSnapshot)
    assert result.headers == {"Authorization": "Bearer new-secret"}


@pytest.mark.asyncio
async def test_rejection_from_another_namespace_does_not_reject_the_current_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
    monkeypatch.setenv("MISTRAL_API_KEY", "current-secret")
    current = await provider.resolve(_target())
    assert isinstance(current, PlatformCredentialSnapshot)

    result = await provider.reject(
        _target(),
        observed=PlatformCredentialIdentity(
            kind=current.kind,
            cache_namespace="oauth:other-connection",
            revision=current.revision,
        ),
        reason="http_unauthorized",
    )

    assert result == current
    assert await provider.resolve(_target()) == current


def test_snapshot_repr_and_mutability_do_not_expose_the_key() -> None:
    snapshot = PlatformCredentialSnapshot(
        kind="api_key",
        headers={"Authorization": "Bearer secret"},
        cache_namespace="api_key:test",
        revision="revision",
    )

    assert "secret" not in repr(snapshot)
    with pytest.raises(TypeError):
        snapshot.headers["Authorization"] = "replacement"  # type: ignore[index]


@pytest.mark.asyncio
async def test_api_key_provider_never_borrows_cli_oidc_or_falls_back_in_oidc_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In CLI OIDC mode, ``ApiKeyPlatformCredentialProvider`` returns missing
    rather than borrowing OIDC or falling back to an ambient ``MISTRAL_API_KEY``.
    """
    from tests.conftest import forget_env_value_origin
    from vibe.core.config import EnvValueOrigin, record_env_value_origin
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-api-key-must-not-be-used")
    record_env_value_origin(
        "MISTRAL_API_KEY",
        "ambient-api-key-must-not-be-used",
        EnvValueOrigin.VIBE_HOME_ENV_FILE,
    )
    try:
        provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY")
        assert provider.has_credential() is False
        assert provider.cached_principal() is None
        assert await provider.resolve(_target()) == PlatformCredentialRequired(
            reason="missing"
        )
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")


@pytest.mark.asyncio
async def test_credential_request_post_does_not_replay_on_401_and_ignores_403_and_timeout() -> (
    None
):
    """``credential_request`` reports 401 without replaying a POST, and leaves
    credentials untouched on 403, network error, and timeout.
    """
    from unittest.mock import AsyncMock

    import httpx2

    from vibe.core.platform_auth import PlatformCredentialProvider
    from vibe.core.platform_auth._mistral import credential_request

    snapshot = PlatformCredentialSnapshot(
        kind="oidc_id_token",
        headers={"Authorization": "Bearer id-token"},
        cache_namespace="oidc_id_token:cli",
        revision="rev-1",
    )
    credentials = AsyncMock(spec=PlatformCredentialProvider)
    credentials.resolve.return_value = snapshot
    credentials.reject.return_value = PlatformCredentialSnapshot(
        kind="oidc_id_token",
        headers={"Authorization": "Bearer refreshed-token"},
        cache_namespace="oidc_id_token:cli",
        revision="rev-2",
    )

    calls: list[str] = []

    def handler_401(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.headers["Authorization"])
        return httpx2.Response(401)

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler_401)
    ) as client:
        response = await credential_request(
            credentials,
            "POST",
            "https://api.mistral.ai/v1/datalake/events",
            client=client,
            json={"event": "test"},
        )
    assert response.status_code == 401
    assert calls == ["Bearer id-token"]
    credentials.reject.assert_awaited_once()

    credentials.reject.reset_mock()
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _r: httpx2.Response(403))
    ) as client:
        response = await credential_request(
            credentials,
            "POST",
            "https://api.mistral.ai/v1/datalake/events",
            client=client,
        )
    assert response.status_code == 403
    credentials.reject.assert_not_awaited()

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda _r: (_ for _ in ()).throw(httpx2.ReadTimeout("timeout"))
        )
    ) as client:
        with pytest.raises(httpx2.ReadTimeout):
            await credential_request(
                credentials,
                "POST",
                "https://api.mistral.ai/v1/datalake/events",
                client=client,
            )
    credentials.reject.assert_not_awaited()


def _keyring_that(
    monkeypatch: pytest.MonkeyPatch, *, holds: str | None = None, fails: bool = False
) -> None:
    """MISTRAL_API_KEY only in a keyring that holds ``holds``, or fails to read."""

    def read(username: str, **_: object) -> str | None:
        if fails:
            raise KeyringError("The Keychain is locked")
        return holds if username == "MISTRAL_API_KEY" else None

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", read)


def test_a_keyring_that_answered_no_key_is_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keyring_that(monkeypatch, holds=None)
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)

    assert provider.credential_presence() is False


def test_a_keyring_that_failed_to_read_cannot_tell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keyring_that(monkeypatch, fails=True)
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)

    assert provider.credential_presence() is None


def test_a_keyring_answer_gone_between_the_looks_must_be_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A keyring that fails to read; between the provider's two
        looks, a save empties the keyring cache, so the failure goes.
    *Do*: Ask whether a key is held.
    *Assert*: The second look reads the keyring again, which fails: whether
        a key is held cannot be told, never "no key".
    """
    # Prepare
    _keyring_that(monkeypatch, fails=True)
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    checks = 0

    def emptied_after_the_first_look(env_key: str) -> str | None:
        nonlocal checks
        checks += 1
        if checks == 1:
            keyring_utils.forget_api_key_in_keyring_cache(env_key)
        return keyring_read_problem(env_key)

    monkeypatch.setattr(_api_key, "keyring_read_problem", emptied_after_the_first_look)

    # Do
    presence = provider.credential_presence()

    # Assert
    assert presence is None


@pytest.mark.asyncio
async def test_a_read_a_look_started_that_lands_before_the_check_is_looked_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: On an app server's loop, a keyring that answered no key;
        right after the first look, a key is saved, which empties the cache.
    *Do*: Ask whether a key is held, while the read the second look starts
        lands before the next check.
    *Assert*: The key is found, never "no key".
    """
    # Prepare
    stored: dict[str, str] = {}

    def read(username: str, **_: object) -> str | None:
        return stored.get(username)

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", read)
    assert keyring_utils.get_api_key_from_keyring("MISTRAL_API_KEY") is None
    provider = ApiKeyPlatformCredentialProvider("MISTRAL_API_KEY", bypass_oidc=True)
    checks = 0

    def saved_then_landed(env_key: str) -> str | None:
        nonlocal checks
        checks += 1
        if checks == 1:
            stored[env_key] = "saved-meanwhile"
            keyring_utils.forget_api_key_in_keyring_cache(env_key)
        elif checks == 2:
            assert process_keyring_reads().wait_for_reads(timeout=5)
        return keyring_read_problem(env_key)

    monkeypatch.setattr(_api_key, "keyring_read_problem", saved_then_landed)

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        presence = provider.credential_presence()

    # Assert
    assert presence is True
