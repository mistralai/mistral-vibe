"""``ProviderCredentialService``: the Vibe side of the Harness credential port."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import PropertyMock, patch

import keyring
from keyring.errors import KeyringError
import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config import ModelConfig, ProviderConfig, VibeConfigSchema
from vibe.utils.api_keys import ApiKeyOrigin, ApiKeySource
import vibe.utils.keyring as keyring_utils
import vibe.utils.keyring_reads as keyring_reads

if TYPE_CHECKING:
    from vibe.core.config.orchestrator import ConfigOrchestrator

pytest.importorskip("mistralai_vibe_local_harness.vibe")

# Both imports sit below the skip because both reach the Harness credential
# port at module scope -- the service implements it, so importing the service
# is importing it. `mistralai-vibe-local-harness` is an optional extra, and an
# environment without it must skip this module rather than fail to collect it.
from mistralai_vibe_local_harness.vibe import (
    ProviderAuthRequired,
    ProviderCredentialSnapshot,
    invalid_api_key_message,
)
from mistralai_vibe_local_harness.vibe.adapters.generic import _vertex as local_vertex
from mistralai_vibe_local_harness.vibe.adapters.generic._vertex import (
    VertexAnthropicAdapter,
)
from mistralai_vibe_local_harness.vibe.completion_profile import ANTHROPIC_VERSION
from vibe.app_server._provider_credentials import ProviderCredentialService
from vibe.app_server._vertex_credentials import VERTEX_CREDENTIALS, VertexCredentials
from vibe.core.platform_auth import UNAUTHORIZED_AFTER_REFRESH_MESSAGE
from vibe.core.platform_auth._mistral import api_key_credentials


def _provider(name: str, *, api_style: str = "openai", **kwargs: Any) -> ProviderConfig:
    kwargs.setdefault("api_key_env_var", f"{name.upper()}_KEY")
    return ProviderConfig(
        name=name, api_base=f"https://{name}.example/v1", api_style=api_style, **kwargs
    )


def _vertex_provider() -> ProviderConfig:
    # No key environment variable: Vertex mints a Google ADC token and ignores
    # whatever is configured.
    return _provider(
        "vertex",
        api_style="vertex-anthropic",
        api_key_env_var="",
        project_id="a-project",
        region="us-central1",
    )


def _config(
    *providers: ProviderConfig, active: str | None = None, **kwargs: Any
) -> VibeConfigSchema:
    models = [
        ModelConfig(
            name=f"{provider.name}-model",
            provider=provider.name,
            alias=f"{provider.name}-model",
        )
        for provider in providers
    ]
    return build_test_vibe_config(
        providers=list(providers),
        models=models,
        active_model=f"{active or providers[0].name}-model",
        **kwargs,
    )


def _orchestrator(config: VibeConfigSchema) -> ConfigOrchestrator[VibeConfigSchema]:
    return FakeConfigOrchestrator(config)


@pytest.fixture(autouse=True)
def _provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMARY_KEY", "primary-secret")
    monkeypatch.setenv("SECONDARY_KEY", "secondary-secret")


@pytest.mark.asyncio
async def test_resolution_reads_the_orchestrator_on_every_call() -> None:
    """*Prepare*: Two configured providers, the first one active.
    *Do*: Resolve, switch the active model, resolve again.
    *Assert*: The second resolution carries the second provider's key.
    """
    # Prepare
    orchestrator = _orchestrator(
        _config(_provider("primary"), _provider("secondary"), active="primary")
    )
    service = ProviderCredentialService(orchestrator)

    # Do
    before = await service.resolve()
    await orchestrator.set_field("/active_model", "secondary-model")
    after = await service.resolve()

    # Assert
    assert isinstance(before, ProviderCredentialSnapshot)
    assert isinstance(after, ProviderCredentialSnapshot)
    assert before.token == "primary-secret"
    assert after.token == "secondary-secret"
    # A session opened against one provider must not keep speaking to it after
    # ``/config`` switches models mid-session.
    assert before.revision != after.revision


@pytest.mark.asyncio
async def test_a_utility_route_keeps_its_providers_key_after_a_switch() -> None:
    """The route's endpoint is fixed at derivation; its key must not follow the
    live selection to another provider.
    """
    from vibe.app_server._runtime import _named_provider

    orchestrator = _orchestrator(
        _config(_provider("primary"), _provider("secondary"), active="primary")
    )
    service = ProviderCredentialService(
        orchestrator, select_provider=_named_provider("primary")
    )

    await orchestrator.set_field("/active_model", "secondary-model")
    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "primary-secret"


def test_a_utility_routes_provider_gone_from_config_raises() -> None:
    from vibe.app_server._runtime import _named_provider

    select = _named_provider("removed")

    with pytest.raises(ValueError, match="no longer configured"):
        select(_config(_provider("primary"), active="primary"))


@pytest.mark.asyncio
async def test_select_provider_resolves_a_non_active_provider() -> None:
    """*Prepare*: Two providers, the first active; a service bound to the second.
    *Do*: Resolve.
    *Assert*: The second provider's key is returned, not the active one's.

    Background title generation uses this to run on the Mistral utility provider
    while the session's active provider is something else.
    """
    orchestrator = _orchestrator(
        _config(_provider("primary"), _provider("secondary"), active="primary")
    )
    service = ProviderCredentialService(
        orchestrator,
        select_provider=lambda config: next(
            provider for provider in config.providers if provider.name == "secondary"
        ),
    )

    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "secondary-secret"


@pytest.mark.asyncio
async def test_a_missing_key_is_a_state_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider whose key environment variable is unset.
    *Do*: Resolve.
    *Assert*: An authorization-required state naming the provider and variable.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    # Unset after the config is built: the schema itself refuses to validate a
    # provider whose key is missing, which is the session-open path, not this one.
    monkeypatch.delenv("PRIMARY_KEY")

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert result.provider == "primary"
    assert "PRIMARY_KEY" in result.message


@pytest.mark.asyncio
async def test_an_unreadable_keyring_is_named_instead_of_a_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    monkeypatch.delenv("PRIMARY_KEY")

    def _locked(service_name: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked)

    result = await service.resolve()

    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "Can't read PRIMARY_KEY from the system keyring" in result.message
    assert "keychain locked" in result.message
    assert "Missing PRIMARY_KEY" not in result.message


@pytest.mark.asyncio
async def test_a_turn_after_the_keyring_is_unlocked_reads_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    monkeypatch.delenv("PRIMARY_KEY")
    elapsed = [0.0]
    real_monotonic = keyring_utils.time.monotonic
    monkeypatch.setattr(
        keyring_utils.time, "monotonic", lambda: real_monotonic() + elapsed[0]
    )
    locked = True

    def _get(service_name: str, username: str) -> str | None:
        if locked:
            raise KeyringError("keychain locked")
        return "unlocked-key"

    monkeypatch.setattr(keyring, "get_password", _get)
    assert isinstance(await service.resolve(), ProviderAuthRequired)

    locked = False
    elapsed[0] = keyring_utils.READ_FAILURE_TTL_SECONDS

    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert keyring_utils.keyring_read_failure("PRIMARY_KEY") is None


@pytest.mark.asyncio
async def test_a_provider_without_a_key_requirement_resolves_empty_credentials() -> (
    None
):
    """A keyless local provider resolves without asking the client to sign in."""
    provider = _provider("local", api_key_env_var="")
    service = ProviderCredentialService(_orchestrator(_config(provider)))

    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token is None
    assert dict(result.headers) == {}
    assert result.api_key_source is None


@pytest.mark.asyncio
async def test_a_rejected_credential_is_not_offered_again() -> None:
    """*Prepare*: A resolved credential the provider then refuses.
    *Do*: Report the rejection and resolve again.
    *Assert*: The same material is withheld rather than re-sent.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)

    # Do
    await service.reject(
        observed_revision=resolved.revision, reason="http_unauthorized"
    )
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"
    assert result.provider == "primary"
    # Nothing recoverable about the key itself reaches the client.
    assert "primary-secret" not in result.message


@pytest.mark.asyncio
async def test_a_replaced_credential_clears_the_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A rejected credential.
    *Do*: Re-export the environment variable with new material and resolve.
    *Assert*: The new key is offered without reopening the session.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    await service.reject(
        observed_revision=resolved.revision, reason="http_unauthorized"
    )

    # Do
    monkeypatch.setenv("PRIMARY_KEY", "repaired-secret")
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "repaired-secret"


@pytest.mark.asyncio
async def test_a_stale_rejection_does_not_discard_fresh_material(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A credential resolved before the user replaced it.
    *Do*: Report the rejection of the superseded revision, then resolve.
    *Assert*: The replacement survives — a late 401 cannot revoke it.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    in_flight = await service.resolve()
    assert isinstance(in_flight, ProviderCredentialSnapshot)
    monkeypatch.setenv("PRIMARY_KEY", "repaired-secret")

    # Do
    await service.reject(
        observed_revision=in_flight.revision, reason="http_unauthorized"
    )
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "repaired-secret"


@pytest.mark.asyncio
async def test_a_client_key_refused_after_its_request_is_not_offered_again() -> None:
    """*Prepare*: A shared server whose process exports its own key, and a
      session of a client with another key, resolved outside its requests as
      model calls are.
    *Do*: Report a 401 for the client's key, outside its requests too, and
      resolve again.
    *Assert*: The client's key is withheld, never taken as replaced by the
      process's.
    """
    from vibe.utils.session_environment import SessionEnvironment

    # Prepare
    service = ProviderCredentialService(
        _orchestrator(_config(_provider("primary"))),
        environment=SessionEnvironment.from_client({"PRIMARY_KEY": "client-secret"}),
    )
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.token == "client-secret"

    # Do
    await service.reject(
        observed_revision=resolved.revision, reason="http_unauthorized"
    )
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"


@pytest.fixture(autouse=True)
def _local_vertex_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restores the local runtime's Vertex credential, which the service
    points at its own once the adapter is loaded.
    """
    monkeypatch.setattr(
        local_vertex, "VERTEX_CREDENTIALS", local_vertex.VERTEX_CREDENTIALS
    )


@pytest.mark.asyncio
async def test_a_vertex_rejection_drops_the_shared_google_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Vertex provider whose process-wide credential is minted,
        with the local runtime's Vertex adapter loaded.
    *Do*: Report a rejection of the minted token.
    *Assert*: The shared credential is cleared so the next call re-mints, and
        the local adapter sends that same credential: one token per process.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))
    monkeypatch.setattr(VERTEX_CREDENTIALS, "_credentials", object())
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()
        assert isinstance(resolved, ProviderCredentialSnapshot)

        # Do
        await service.reject(
            observed_revision=resolved.revision, reason="http_unauthorized"
        )

    # Assert
    assert VertexAnthropicAdapter().credentials is VERTEX_CREDENTIALS
    assert VERTEX_CREDENTIALS._credentials is None


@pytest.mark.asyncio
async def test_vertex_auth_error_maps_transient_failures_to_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.auth.exceptions import DefaultCredentialsError, TransportError

    from vibe.app_server import _vertex_credentials

    svc = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))
    for exc, reason in (
        (TransportError("net"), "unavailable"),
        (DefaultCredentialsError("none"), "missing"),
    ):
        monkeypatch.setattr(
            _vertex_credentials,
            "vertex_access_token",
            lambda e=exc: (_ for _ in ()).throw(e),
        )
        res = await svc.resolve()
        assert isinstance(res, ProviderAuthRequired) and res.reason == reason


@pytest.mark.asyncio
async def test_a_vertex_credential_needs_no_local_runtime_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A process that never ran a local Session's Vertex call.
    *Do*: Resolve a Vertex credential and report it rejected, as a target
        Session does.
    *Assert*: The local runtime's Vertex adapter is never imported.
    """
    # Prepare
    adapter = local_vertex.__name__
    monkeypatch.delitem(sys.modules, adapter)
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))

    # Do
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()
        assert isinstance(resolved, ProviderCredentialSnapshot)
        await service.reject(
            observed_revision=resolved.revision, reason="http_unauthorized"
        )

    # Assert
    assert adapter not in sys.modules


@pytest.mark.asyncio
async def test_a_refused_request_keeps_the_credential() -> None:
    """*Prepare*: A resolved API key the provider then refuses with a 403.
    *Do*: Report the refusal and resolve again.
    *Assert*: The same key is offered again: a 403 refuses the account or the
      request, so another model or request may pass with it.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_forbidden")
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.revision == sent.revision


@pytest.mark.asyncio
async def test_a_refused_request_keeps_the_vertex_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Vertex provider whose process-wide credential is minted.
    *Do*: Report a 403 for the minted token.
    *Assert*: The shared credential is kept: a new token cannot lift a refusal
      of the project or the request.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))
    minted = object()
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()
        assert isinstance(resolved, ProviderCredentialSnapshot)
        monkeypatch.setattr(VERTEX_CREDENTIALS, "_credentials", minted)

        # Do
        await service.reject(
            observed_revision=resolved.revision, reason="http_forbidden"
        )

    # Assert
    assert VERTEX_CREDENTIALS._credentials is minted


@pytest.mark.asyncio
async def test_resolution_never_raises() -> None:
    """*Prepare*: A provider whose credential lookup raises.
    *Do*: Resolve.
    *Assert*: The failure arrives as a state, not as an exception.

    An exception here would reach the Harness action executor and fail the turn
    with an untyped error instead of the "sign in" state a client can act on.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))

    # Do
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        side_effect=RuntimeError("no application default credentials"),
    ):
        result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert result.provider == "vertex"


@pytest.mark.asyncio
async def test_an_unresolvable_active_model_is_reported_not_raised() -> None:
    """*Prepare*: A config whose active model names an absent provider.
    *Do*: Resolve.
    *Assert*: An authorization-required state carrying the config's own message.
    """
    # Prepare
    config = _config(_provider("primary"))
    config.providers.clear()
    service = ProviderCredentialService(_orchestrator(config))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "not found in configuration" in result.message


@pytest.mark.asyncio
async def test_a_credential_says_which_source_it_came_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider key in the environment, then only in the keyring.
    *Do*: Resolve each.
    *Assert*: The snapshot names the source that answered.

    The variable keys both sources, so it alone cannot say which one did. The
    Harness cannot read Vibe's config, and this is what it puts in the message
    a refused credential produces.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))

    # Do
    from_env = await service.resolve()
    monkeypatch.delenv("PRIMARY_KEY")
    monkeypatch.setattr(
        keyring_reads, "get_api_key_from_keyring", lambda _key: "from-the-keyring"
    )
    from_keyring = await service.resolve()

    # Assert
    assert isinstance(from_env, ProviderCredentialSnapshot)
    assert isinstance(from_keyring, ProviderCredentialSnapshot)
    assert from_env.api_key_source == "env var PRIMARY_KEY"
    assert from_keyring.api_key_source == "the keyring"


@pytest.mark.asyncio
async def test_each_session_resolves_its_own_credentials_before_the_process_key() -> (
    None
):
    """*Prepare*: Three services on one config: two with credentials of their
    own for the provider's variable, one without.
    *Do*: Resolve all three at once.
    *Assert*: Each with credentials sends its own, named as the run's; the
    other sends the process's key.
    """
    # Prepare
    orchestrator = _orchestrator(_config(_provider("primary")))
    first = ProviderCredentialService(
        orchestrator, credentials={"PRIMARY_KEY": "run-a-secret"}
    )
    second = ProviderCredentialService(
        orchestrator, credentials={"PRIMARY_KEY": "run-b-secret"}
    )
    plain = ProviderCredentialService(orchestrator)

    # Do
    results = await asyncio.gather(first.resolve(), second.resolve(), plain.resolve())

    # Assert
    assert all(isinstance(result, ProviderCredentialSnapshot) for result in results)
    tokens = [cast(ProviderCredentialSnapshot, result).token for result in results]
    assert tokens == ["run-a-secret", "run-b-secret", "primary-secret"]
    first_result = cast(ProviderCredentialSnapshot, results[0])
    assert first_result.api_key_source == "the run's credential PRIMARY_KEY"


@pytest.mark.asyncio
async def test_the_revision_carries_nothing_of_the_credential() -> None:
    """*Prepare*: A resolved credential.
    *Do*: Read its revision.
    *Assert*: It names the provider and a digest, and never the key.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    provider, _, digest = resolved.revision.partition(":")
    assert provider == "primary"
    assert len(digest) == 16
    assert "primary-secret" not in resolved.revision
    # Nor through the default repr, which is what a traceback prints.
    assert "primary-secret" not in repr(resolved)


@pytest.mark.parametrize(
    ("api_style", "expected"),
    [
        ("openai", {"Authorization": "Bearer primary-secret"}),
        ("openai-responses", {"Authorization": "Bearer primary-secret"}),
        ("reasoning", {"Authorization": "Bearer primary-secret"}),
        (
            "anthropic",
            {"x-api-key": "primary-secret", "anthropic-version": ANTHROPIC_VERSION},
        ),
    ],
)
@pytest.mark.asyncio
async def test_headers_follow_each_api_style(
    api_style: str, expected: dict[str, str]
) -> None:
    """*Prepare*: One provider per ``api_style``.
    *Do*: Resolve a credential.
    *Assert*: The credential headers are the ones that style's API expects.
    """
    # Prepare
    provider = _provider("primary", api_style=api_style)
    service = ProviderCredentialService(_orchestrator(_config(provider)))

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert dict(resolved.headers) == expected


@pytest.mark.asyncio
async def test_vertex_headers_carry_the_minted_token() -> None:
    """*Prepare*: A Vertex provider and a pinned Google ADC token.
    *Do*: Resolve a credential.
    *Assert*: The token goes out as a bearer header, and nothing else.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))

    # Do
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert dict(resolved.headers) == {"Authorization": "Bearer adc-token"}


@pytest.mark.parametrize(
    ("api_key_origin", "sentence"),
    [
        (None, "Invalid API key. Please check your API key and try again."),
        (
            ApiKeyOrigin(ApiKeySource.ENVIRONMENT, "PRIMARY_API_KEY"),
            "Invalid API key (from env var PRIMARY_API_KEY). "
            "Please check your API key and try again.",
        ),
    ],
)
def test_the_unauthorized_message_names_the_key_source(
    api_key_origin: ApiKeyOrigin | None, sentence: str
) -> None:
    """*Prepare*: A credential origin, or none.
    *Do*: Read the message the Harness returns for a rejected credential.
    *Assert*: It is the user-facing sentence, naming the source when known.
    """
    # Prepare
    described = api_key_origin.describe() if api_key_origin else None

    # Do
    message = invalid_api_key_message(described)

    # Assert
    assert message == sentence


class _ConnectionToken:
    """A connection's first-party credential (a CLI or Desktop user token)."""

    def __init__(
        self,
        *,
        signed_in: bool = True,
        rotates: bool = False,
        reason: str = "reauthentication_required",
    ) -> None:
        self.signed_in = signed_in
        # Why a signed-out connection has no token.
        self.reason = reason
        # Whether the owner (Desktop) issues a new token when told of a 401.
        self.rotates = rotates
        self.revision = "revision-of-user-id-token"
        self.rejected: list[Any] = []
        self.env_vars: list[str] = []

    def __call__(self, env_var: str) -> _ConnectionToken:
        self.env_vars.append(env_var)
        return self

    async def resolve(self, target: Any) -> Any:
        from vibe.core.platform_auth import (
            PlatformCredentialRequired,
            PlatformCredentialSnapshot,
        )

        if not self.signed_in:
            return PlatformCredentialRequired(reason=self.reason)  # type: ignore[arg-type]
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={
                "Authorization": "Bearer user-id-token",
                "x-external-organization-id": "org",
            },
            cache_namespace="oidc_id_token:test",
            revision=self.revision,
            source="the connection",
            principal="oidc:v1:user",
        )

    async def reject(self, target: Any, *, observed: Any, **_: Any) -> Any:
        self.rejected.append(observed)
        if self.rotates:
            self.revision = "revision-of-a-fresh-user-id-token"
        return await self.resolve(target)


def _service(
    monkeypatch: pytest.MonkeyPatch,
    connection: _ConnectionToken,
    *,
    providers: list[dict[str, Any]] | None = None,
    run_keys: dict[str, str] | None = None,
) -> ProviderCredentialService:
    monkeypatch.setenv("MISTRAL_API_KEY", "process-api-key")
    config = (
        build_test_vibe_config(providers=providers)
        if providers
        else build_test_vibe_config()
    )
    return ProviderCredentialService(
        cast("ConfigOrchestrator[VibeConfigSchema]", FakeConfigOrchestrator(config)),
        credentials=run_keys,
        platform_credentials=connection,
    )


@pytest.mark.asyncio
async def test_mistral_models_use_the_connection_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ConnectionToken()
    resolved = await _service(monkeypatch, connection).resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.headers["Authorization"] == "Bearer user-id-token"
    assert resolved.headers["x-external-organization-id"] == "org"
    assert resolved.follow_redirects is False
    assert "user-id-token" not in resolved.revision
    assert connection.env_vars == ["MISTRAL_API_KEY"]


@pytest.mark.asyncio
async def test_a_signed_out_connection_never_falls_back_to_an_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = await _service(monkeypatch, _ConnectionToken(signed_in=False)).resolve()
    assert isinstance(resolved, ProviderAuthRequired)
    assert "API_KEY" not in resolved.message


@pytest.mark.parametrize(
    ("reason", "expected_reason", "hint"),
    [
        ("reauthentication_required", "expired", "Sign in again"),
        ("expired", "expired", "Sign in again"),
        ("rejected", "rejected", "Sign in again"),
        ("invalid", "missing", "Sign in again"),
        ("missing", "missing", "Sign in"),
        ("transient", "unavailable", "retry in a moment"),
        ("credential_unavailable", "missing", "Sign in to Vibe Desktop and retry"),
    ],
)
@pytest.mark.asyncio
async def test_a_connection_without_a_token_asks_to_sign_in_not_for_a_key(
    monkeypatch: pytest.MonkeyPatch, reason: str, expected_reason: str, hint: str
) -> None:
    """*Prepare*: A signed-in connection whose token cannot be used, for each
      reason the credential reports.
    *Do*: Resolve the model credential.
    *Assert*: The user is told to sign in (or retry), never to set an API key.
    """
    # Prepare
    service = _service(monkeypatch, _ConnectionToken(signed_in=False, reason=reason))

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == expected_reason
    assert hint in resolved.message
    assert "API_KEY" not in resolved.message
    assert "API key" not in resolved.message


@pytest.mark.parametrize(
    ("reason", "expected_reason", "expected_message"),
    [
        (
            "transient",
            "unavailable",
            "Your Mistral sign-in couldn't be checked right now (the computer may "
            "be asleep or offline). Nothing was sent to the model; retry in a "
            "moment.",
        ),
        (
            "reauthentication_required",
            "expired",
            "Your Mistral sign-in has expired. Sign in again and retry.",
        ),
        (
            "expired",
            "expired",
            "Your Mistral sign-in has expired. Sign in again and retry.",
        ),
        (
            "rejected",
            "rejected",
            "Your Mistral sign-in was rejected. Sign in again and retry.",
        ),
        (
            "invalid",
            "missing",
            "Your Mistral sign-in cannot be used for https://api.mistral.ai/v1. "
            "Sign in again and retry.",
        ),
        ("missing", "missing", "You are not signed in to Mistral. Sign in and retry."),
        ("unauthorized_after_refresh", "rejected", UNAUTHORIZED_AFTER_REFRESH_MESSAGE),
    ],
)
@pytest.mark.asyncio
async def test_only_an_unchecked_sign_in_reads_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    expected_reason: str,
    expected_message: str,
) -> None:
    """*Prepare*: A signed-in connection whose token cannot be used, for each
      reason the credential reports.
    *Do*: Resolve the model credential.
    *Assert*: Only a sign-in that could not be checked reads as ``unavailable``,
      which the Harness waits for; every other reason keeps its reason and
      message.
    """
    # Prepare
    service = _service(monkeypatch, _ConnectionToken(signed_in=False, reason=reason))

    # Do
    resolved = await service.resolve()

    # Assert
    assert resolved == ProviderAuthRequired(
        reason=expected_reason,  # type: ignore[arg-type]
        provider="mistral",
        message=expected_message,
    )


@pytest.mark.asyncio
async def test_an_api_key_connection_without_a_key_still_asks_for_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An API-key connection and no key anywhere.
    *Do*: Resolve the model credential.
    *Assert*: The message names the missing key, as before.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=api_key_credentials,
    )

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "missing"
    assert "MISTRAL_API_KEY" in resolved.message


@pytest.mark.asyncio
async def test_a_rejected_api_key_connection_asks_to_update_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An API-key connection whose key the model refused (401).
    *Do*: Resolve the model credential again.
    *Assert*: The user sees the invalid API key message naming its source, not
      that it is missing.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "refused-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=api_key_credentials,
    )
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "rejected"
    assert resolved.message == invalid_api_key_message("env var MISTRAL_API_KEY")


@pytest.mark.asyncio
async def test_a_third_party_provider_keeps_its_own_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    connection = _ConnectionToken()
    service = _service(
        monkeypatch,
        connection,
        providers=[
            {
                "name": "other",
                "api_base": "https://other.example/v1",
                "api_key_env_var": "OTHER_API_KEY",
                "api_style": "openai",
                "backend": "generic",
            }
        ],
    )
    monkeypatch.setattr(
        VibeConfigSchema, "get_active_provider", lambda self: self.providers[0]
    )
    service._select_provider = lambda config: config.providers[0]
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.headers == {"Authorization": "Bearer other-key"}
    assert connection.env_vars == []


@pytest.mark.asyncio
async def test_a_conflicting_run_key_is_rejected_in_oidc_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Mistral connection configured with an OIDC user token and
      a per-run MISTRAL_API_KEY override.
    *Do*: Resolve the active provider's credential.
    *Assert*: The conflicting configuration fails clearly before any request
      is sent, never silently ignoring the key or switching to API-key mode.
    """
    connection = _ConnectionToken()
    resolved = await _service(
        monkeypatch, connection, run_keys={"MISTRAL_API_KEY": "run-key"}
    ).resolve()
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "rejected"
    assert resolved.provider == "mistral"
    assert "Conflicting authentication configuration" in resolved.message
    assert "MISTRAL_API_KEY" in resolved.message
    assert "run-key" not in resolved.message


@pytest.mark.asyncio
async def test_a_runs_own_key_wins_on_an_api_key_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "process-api-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        credentials={"MISTRAL_API_KEY": "run-key"},
        platform_credentials=api_key_credentials,
    )
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.headers == {"Authorization": "Bearer run-key"}


@pytest.mark.asyncio
async def test_a_third_party_run_key_remains_independent_in_oidc_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTHER_API_KEY", raising=False)
    connection = _ConnectionToken()
    service = _service(
        monkeypatch,
        connection,
        providers=[
            {
                "name": "other",
                "api_base": "https://other.example/v1",
                "api_key_env_var": "OTHER_API_KEY",
                "api_style": "openai",
                "backend": "generic",
            }
        ],
        run_keys={"OTHER_API_KEY": "third-party-run-key"},
    )
    service._select_provider = lambda config: config.providers[0]
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.headers == {"Authorization": "Bearer third-party-run-key"}
    assert connection.env_vars == []


@pytest.mark.asyncio
async def test_an_oidc_connection_still_uses_its_token_when_mistral_env_var_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty ``api_key_env_var`` on a Mistral-hosted provider does not
    bypass the connection's bound OIDC token.
    """
    connection = _ConnectionToken()
    service = _service(
        monkeypatch,
        connection,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "",
                "backend": "mistral",
            }
        ],
    )
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.headers["Authorization"] == "Bearer user-id-token"
    assert connection.env_vars == [""]


@pytest.mark.asyncio
async def test_keyless_self_hosted_mistral_backend_sends_no_auth_in_oidc_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom ``backend="mistral"`` provider with an empty
    ``api_key_env_var`` pointing to a non-Mistral self-hosted endpoint stays
    keyless instead of failing with an invalid OIDC destination.
    """
    connection = _ConnectionToken()
    service = _service(
        monkeypatch,
        connection,
        providers=[
            {
                "name": "self-hosted",
                "api_base": "http://127.0.0.1:8000/v1",
                "api_key_env_var": "",
                "backend": "mistral",
            }
        ],
    )
    service._select_provider = lambda config: config.providers[0]
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.token is None
    assert dict(resolved.headers) == {}
    assert resolved.api_key_source is None
    assert connection.env_vars == []

    # Utility credentials and ``_connection_uses_cli_oidc`` agree that this
    # self-hosted keyless provider does not use the OIDC sign-in.
    from vibe.app_server._unified_harness_backend_adapter import (
        _connection_uses_cli_oidc,
    )
    from vibe.core.llm.utility_credentials import UtilityCredentials, sends_sign_in
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    cli_oidc = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    config = service._orchestrator.config
    provider = config.providers[0]
    utility = UtilityCredentials(
        platform=lambda _env: cli_oidc, for_provider=lambda _name: service
    )
    assert sends_sign_in(provider, utility) is False
    from vibe.core.config import ModelConfig

    config_with_local = build_test_vibe_config(
        providers=[provider],
        models=[ModelConfig(name="local-model", provider="self-hosted", alias="local")],
        active_model="local",
    )
    assert _connection_uses_cli_oidc(config_with_local, lambda _env: cli_oidc) is False


@pytest.mark.asyncio
async def test_explicit_shell_mistral_key_overrides_persisted_oidc_and_run_keys_still_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit shell/editor ``MISTRAL_API_KEY=...`` overrides persisted OIDC
    for a CLI/ACP connection without mutating ``auth_mechanism.json``, while
    leftover ``.env`` keys stay on OIDC, Desktop stays on Desktop OIDC, and
    explicit per-run ``credentials`` still conflict on an OIDC connection.
    """
    import time

    from pydantic import SecretStr

    from tests.conftest import forget_env_value_origin
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._credential_selection import ConnectionCredentialSelection
    from vibe.core.config import EnvValueOrigin, record_env_value_origin
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setenv("VIBE_CLI_OIDC_ORGANIZATION_ID", "org")
    config = OidcConfig.from_env()
    tokens = OidcTokens(
        issuer=config.issuer,
        client_id=config.client_id,
        audience=config.audience,
        subject="user",
        access_token=SecretStr("access"),
        refresh_token=SecretStr("refresh"),
        id_token=SecretStr("cli-id-token"),
        expires_at=time.time() + 3600,
    )
    cli_oidc = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: "cli-id-token",
        stored_tokens=lambda: tokens,
    )

    # 1. Explicit shell/editor MISTRAL_API_KEY overrides persisted OIDC on
    #    connection init and resolves using that key without mutating disk.
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key-secret")
    acp_selection = ConnectionCredentialSelection(
        client=ClientInfo(name="zed", version="1", entrypoint="acp"),
        connection=None,
        tenants=OidcTenantResolver(),
    )
    override_service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=acp_selection,
    )
    override_resolved = await override_service.resolve()
    assert isinstance(override_resolved, ProviderCredentialSnapshot)
    assert override_resolved.headers["Authorization"] == "Bearer shell-key-secret"
    assert override_resolved.api_key_source == "env var MISTRAL_API_KEY"
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    # 2. An explicitly OIDC-bound CLI provider ignores ambient shell env,
    #    while an explicit per-run MISTRAL_API_KEY override still conflicts.
    oidc_service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=lambda _env: cli_oidc,
    )
    bound_resolved = await oidc_service.resolve()
    assert isinstance(bound_resolved, ProviderCredentialSnapshot)
    assert bound_resolved.headers["Authorization"] == "Bearer cli-id-token"

    run_conflict_service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        credentials={"MISTRAL_API_KEY": "per-run-secret"},
        platform_credentials=lambda _env: cli_oidc,
    )
    conflict = await run_conflict_service.resolve()
    assert isinstance(conflict, ProviderAuthRequired)
    assert conflict.reason == "rejected"
    assert "Conflicting authentication configuration" in conflict.message
    assert "MISTRAL_API_KEY" in conflict.message
    assert "per-run-secret" not in conflict.message

    # 3. Leftover ~/.vibe/.env key (origin VIBE_HOME_ENV_FILE) stays OIDC.
    record_env_value_origin(
        "MISTRAL_API_KEY", "shell-key-secret", EnvValueOrigin.VIBE_HOME_ENV_FILE
    )
    try:
        dotenv_selection = ConnectionCredentialSelection(
            client=ClientInfo(name="cli", version="1", entrypoint="cli"),
            connection=None,
            tenants=OidcTenantResolver(),
        )
        assert dotenv_selection.cli_mechanism is AuthMechanism.OIDC
        resolved = await oidc_service.resolve()
        assert isinstance(resolved, ProviderCredentialSnapshot)
        assert resolved.headers["Authorization"] == "Bearer cli-id-token"
    finally:
        forget_env_value_origin("MISTRAL_API_KEY")

    # 4. Desktop OIDC connection ignores shell MISTRAL_API_KEY.
    desktop_service = _service(monkeypatch, _ConnectionToken())
    desktop_resolved = await desktop_service.resolve()
    assert isinstance(desktop_resolved, ProviderCredentialSnapshot)
    assert desktop_resolved.headers["Authorization"] == "Bearer user-id-token"


@pytest.mark.asyncio
async def test_api_key_utility_credentials_ignore_global_oidc_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API-key-bound connection's ``UtilityCredentials`` stays on API-key
    mode even after another CLI switches global auth to OIDC.
    """
    from vibe.app_server._connection_protocol import ClientInfo
    from vibe.app_server._credential_selection import (
        AuthMechanism,
        ConnectionCredentialSelection,
    )
    from vibe.core.llm.utility_credentials import (
        UtilityCredentials,
        credential_identity,
        holds_credential,
    )
    from vibe.setup.auth._auth_mechanism import write_persisted_auth_mechanism
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    monkeypatch.setenv("MISTRAL_API_KEY", "connection-api-key")
    selection = ConnectionCredentialSelection(
        client=ClientInfo(name="cli", version="1", entrypoint="cli"),
        connection=None,
        tenants=OidcTenantResolver(),
        cli_mechanism=AuthMechanism.API_KEY,
    )
    # Another CLI switches persisted auth to OIDC.
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    monkeypatch.setattr(
        "vibe.setup.auth._oidc_runtime.read_stored_oidc_tokens", lambda: object()
    )

    provider = build_test_vibe_config().get_active_provider()
    utility = UtilityCredentials(
        platform=selection,
        for_provider=lambda _name: ProviderCredentialService(
            cast(
                "ConfigOrchestrator[VibeConfigSchema]",
                FakeConfigOrchestrator(build_test_vibe_config()),
            ),
            platform_credentials=selection,
        ),
    )

    assert holds_credential(provider, utility) is True
    assert credential_identity(provider, utility) == "connection-api-key"

    monkeypatch.delenv("MISTRAL_API_KEY")
    assert holds_credential(provider, utility) is False
    assert credential_identity(provider, utility) == ""


@pytest.mark.asyncio
async def test_a_rejected_connection_token_is_reported_to_its_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ConnectionToken(rotates=True)
    service = _service(monkeypatch, connection)
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    result = await service.resolve()

    assert [observed.revision for observed in connection.rejected] == [
        "revision-of-user-id-token"
    ]
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.revision != sent.revision


@pytest.mark.asyncio
async def test_a_refused_request_keeps_the_connection_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A signed-in connection whose token the provider refuses
      with a 403.
    *Do*: Report the refusal and resolve again.
    *Assert*: Desktop is not told, and the same token is offered again.
    """
    # Prepare
    connection = _ConnectionToken(rotates=True)
    service = _service(monkeypatch, connection)
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_forbidden")
    result = await service.resolve()

    # Assert
    assert connection.rejected == []
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.revision == sent.revision


@pytest.mark.asyncio
async def test_a_connection_token_its_owner_keeps_is_withheld_with_a_sign_in_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _ConnectionToken()
    service = _service(monkeypatch, connection)
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    result = await service.resolve()

    assert len(connection.rejected) == 1
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"
    assert "Sign in again" in result.message
    assert "API key" not in result.message


@pytest.mark.asyncio
async def test_a_signed_out_connection_asks_to_sign_in_not_for_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = await _service(monkeypatch, _ConnectionToken(signed_in=False)).resolve()
    assert isinstance(resolved, ProviderAuthRequired)
    assert "Sign in" in resolved.message
    assert "MISTRAL_API_KEY" not in resolved.message


@pytest.mark.asyncio
async def test_a_connection_token_refused_after_a_refresh_asks_to_update_or_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A connection whose owner already refreshed the token once.
    *Do*: The model refuses the refreshed token (401), then the next turn
      resolves the credential.
    *Assert*: The next turn says to update Vibe or sign in again.
    """
    from vibe.core.platform_auth import (
        UNAUTHORIZED_AFTER_REFRESH_MESSAGE,
        PlatformCredentialRequired,
    )

    # Prepare
    connection = _ConnectionToken()
    service = _service(monkeypatch, connection)
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    async def refused_after_refresh(target: Any, *, observed: Any, **_: Any) -> Any:
        connection.rejected.append(observed)
        return PlatformCredentialRequired(
            reason="unauthorized_after_refresh", observed_revision=observed.revision
        )

    connection.reject = refused_after_refresh  # type: ignore[method-assign]

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"
    assert result.message == UNAUTHORIZED_AFTER_REFRESH_MESSAGE


@pytest.mark.asyncio
async def test_a_connection_reporting_unauthorized_after_refresh_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.platform_auth import UNAUTHORIZED_AFTER_REFRESH_MESSAGE

    service = _service(
        monkeypatch,
        _ConnectionToken(signed_in=False, reason="unauthorized_after_refresh"),
    )

    resolved = await service.resolve()

    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.message == UNAUTHORIZED_AFTER_REFRESH_MESSAGE


@pytest.mark.asyncio
async def test_delayed_401_reports_to_exact_original_owner_after_owner_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the credential factory switches owners after a snapshot was issued,
    a delayed 401 for the first snapshot must still report to the original owner
    (never to the new owner) and must not withhold the new owner's credential.
    """
    owner_a = _ConnectionToken()
    owner_a.revision = "rev-from-owner-a"
    owner_b = _ConnectionToken()
    owner_b.revision = "rev-from-owner-b"
    active_owner = [owner_a]

    def factory(env_var: str) -> Any:
        active_owner[0].env_vars.append(env_var)
        return active_owner[0]

    monkeypatch.setenv("MISTRAL_API_KEY", "process-api-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=factory,
    )

    first = await service.resolve()
    assert isinstance(first, ProviderCredentialSnapshot)
    active_owner[0] = owner_b
    second = await service.resolve()
    assert isinstance(second, ProviderCredentialSnapshot)
    assert second.revision != first.revision

    # Delayed 401 for ``first`` arrives after owner_b issued ``second``.
    await service.reject(observed_revision=first.revision, reason="http_unauthorized")

    assert [obs.revision for obs in owner_a.rejected] == ["rev-from-owner-a"]
    assert owner_b.rejected == []
    # The newer snapshot from owner_b must still resolve cleanly.
    still_valid = await service.resolve()
    assert isinstance(still_valid, ProviderCredentialSnapshot)
    assert still_valid.revision == second.revision


@pytest.mark.asyncio
async def test_delayed_401_for_older_revision_after_rotation_does_not_withhold_new_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A delayed 401 for revision 1 after revision 2 was already issued must
    not withhold revision 2 or trigger a refresh of revision 2, and must not
    emit the active-credential rejection info log.
    """
    connection = _ConnectionToken(rotates=False)
    connection.revision = "rev-1"
    service = _service(monkeypatch, connection)

    first = await service.resolve()
    assert isinstance(first, ProviderCredentialSnapshot)
    connection.revision = "rev-2"
    second = await service.resolve()
    assert isinstance(second, ProviderCredentialSnapshot)
    assert second.revision != first.revision

    with caplog.at_level("INFO"):
        await service.reject(
            observed_revision=first.revision, reason="http_unauthorized"
        )

    assert [obs.revision for obs in connection.rejected] == ["rev-1"]
    assert "rejected the active credential" not in caplog.text
    current = await service.resolve()
    assert isinstance(current, ProviderCredentialSnapshot)
    assert current.revision == second.revision


@pytest.mark.asyncio
async def test_provider_service_rejection_never_falls_back_to_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when MISTRAL_API_KEY is present in the environment, a rejected
    connection OIDC token never silently falls back to that API key.
    """
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-api-key-must-not-be-used")
    connection = _ConnectionToken(rotates=False)
    service = _service(monkeypatch, connection)

    first = await service.resolve()
    assert isinstance(first, ProviderCredentialSnapshot)
    await service.reject(observed_revision=first.revision, reason="http_unauthorized")

    resolved = await service.resolve()
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "rejected"
    assert "ambient-api-key-must-not-be-used" not in resolved.message
    assert "API key" not in resolved.message


@pytest.mark.asyncio
async def test_transient_platform_reject_does_not_withhold_revision_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.platform_auth import PlatformCredentialRequired

    # A platform credential owner (such as a Desktop connection or lender) that
    # answers ``transient`` to ``reject()`` could not process the 401 right now;
    # the service must not permanently withhold that revision in ``_rejected``.
    connection = _ConnectionToken(rotates=False)
    service = _service(monkeypatch, connection)
    first = await service.resolve()
    assert isinstance(first, ProviderCredentialSnapshot)

    async def transient_reject(target: Any, *, observed: Any, **_: Any) -> Any:
        del target
        connection.rejected.append(observed)
        return PlatformCredentialRequired(reason="transient")

    connection.reject = transient_reject  # type: ignore[method-assign]

    await service.reject(observed_revision=first.revision, reason="http_unauthorized")

    # Once the owner answers again, the revision is not locally trapped in
    # ``rejected``.
    after = await service.resolve()
    assert isinstance(after, ProviderCredentialSnapshot)
    assert after.revision == first.revision


@pytest.mark.asyncio
async def test_cli_oidc_transient_refresh_after_401_is_unavailable_then_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A mid-turn 401 whose OIDC refresh fails transiently (sleep / offline)
    # surfaces as unavailable (CREDENTIAL_UNAVAILABLE / retryable -31009) while
    # offline and recovers once online, never wedging in rejected.
    from unittest.mock import AsyncMock

    from pydantic import SecretStr

    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_config import OidcError
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver

    initial = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        subject="user-1",
        access_token=SecretStr("access-1"),
        refresh_token=SecretStr("refresh-1"),
        id_token=SecretStr("id-token-1"),
        expires_at=4_000_000_000.0,
        id_token_expires_at=4_000_000_000.0,
        session_id="session-1",
    )
    current = [initial]
    offline = [True]
    now = [100.0]

    def refresh(_rejected_revision: str) -> str:
        if offline[0]:
            raise OidcError(
                "OIDC credential resolution temporarily unavailable; retry later",
                reason="network_error",
            )
        refreshed = initial.model_copy(
            update={
                "id_token": SecretStr("id-token-2"),
                "access_token": SecretStr("access-2"),
            }
        )
        current[0] = refreshed
        return refreshed.id_token.get_secret_value()

    oidc_provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=lambda: current[0].id_token.get_secret_value(),
        refresh_id_token=refresh,
        stored_tokens=lambda: current[0],
        clock=lambda: now[0],
    )
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=lambda _env_var: oidc_provider,
    )

    first = await service.resolve()
    assert isinstance(first, ProviderCredentialSnapshot)
    assert first.token == "id-token-1"

    await service.reject(observed_revision=first.revision, reason="http_unauthorized")

    while_offline = await service.resolve()
    assert isinstance(while_offline, ProviderAuthRequired)
    assert while_offline.reason == "unavailable"

    offline[0] = False
    now[0] += 10.0
    recovered = await service.resolve()
    assert isinstance(recovered, ProviderCredentialSnapshot)
    assert recovered.token == "id-token-2"


@pytest.mark.asyncio
async def test_a_non_ascii_api_key_asks_to_update_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

    monkeypatch.setenv("MISTRAL_API_KEY", "clé-secret")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=lambda env_var: ApiKeyPlatformCredentialProvider(
            env_var, bypass_oidc=True
        ),
    )

    resolved = await service.resolve()

    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "rejected"
    assert "Update the API key" in resolved.message


@pytest.mark.asyncio
async def test_non_mistral_provider_reusing_mistral_env_var_ignores_cli_oidc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.config import ModelConfig, ProviderConfig
    from vibe.core.types import Backend

    monkeypatch.setenv("MISTRAL_API_KEY", "proxy-api-key")
    config = build_test_vibe_config(
        providers=[
            ProviderConfig(
                name="generic-proxy",
                api_base="https://proxy.acme.internal/v1",
                api_key_env_var="MISTRAL_API_KEY",
                backend=Backend.GENERIC,
            )
        ],
        models=[
            ModelConfig(
                name="proxy-model", provider="generic-proxy", alias="proxy-model"
            )
        ],
        active_model="proxy-model",
    )
    service = ProviderCredentialService(
        cast("ConfigOrchestrator[VibeConfigSchema]", FakeConfigOrchestrator(config))
    )

    resolved = await service.resolve()

    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.token == "proxy-api-key"


@pytest.mark.parametrize(
    ("reason", "expected_reason", "expected_message"),
    [
        (
            "reauthentication_required",
            "expired",
            "Your Mistral sign-in has expired. Run `vibe --setup` to sign in again, "
            "then retry (or export MISTRAL_API_KEY in the environment for unattended "
            "runs).",
        ),
        (
            "expired",
            "expired",
            "Your Mistral sign-in has expired. Run `vibe --setup` to sign in again, "
            "then retry (or export MISTRAL_API_KEY in the environment for unattended "
            "runs).",
        ),
        (
            "rejected",
            "rejected",
            "Your Mistral sign-in was rejected. Run `vibe --setup` to sign in again, "
            "then retry.",
        ),
        (
            "missing",
            "missing",
            "You are not signed in to Mistral. Run `vibe --setup` to sign in, then "
            "retry.",
        ),
        (
            "invalid",
            "missing",
            "Your Mistral sign-in cannot be used for https://api.mistral.ai/v1. "
            "Run `vibe --setup` to configure an API key or set MISTRAL_API_KEY, "
            "then retry.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_cli_oidc_auth_required_messages_point_to_vibe_setup(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    expected_reason: str,
    expected_message: str,
) -> None:
    """CLI OIDC auth failures tell CLI users how to recover (``vibe --setup``),
    while Desktop connection credentials keep their Desktop-neutral wording.
    """
    from vibe.core.platform_auth import (
        PlatformCredentialRequired,
        PlatformCredentialTarget,
    )
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    cli_oidc = CliOidcPlatformCredentialProvider(OidcTenantResolver())

    async def _require(target: PlatformCredentialTarget) -> PlatformCredentialRequired:
        del target
        return PlatformCredentialRequired(reason=reason)  # type: ignore[arg-type]

    monkeypatch.setattr(cli_oidc, "resolve", _require)
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=lambda _env_var: cli_oidc,
    )

    resolved = await service.resolve()

    assert resolved == ProviderAuthRequired(
        reason=expected_reason,  # type: ignore[arg-type]
        provider="mistral",
        message=expected_message,
    )


@pytest.mark.parametrize(
    "api_base", ["https://api.eu.mistral.ai/v1", "https://api.us.mistral.ai/v1"]
)
@pytest.mark.asyncio
async def test_cli_oidc_existing_user_switching_to_regional_host_resolves_token(
    api_base: str,
) -> None:
    """An existing CLI OIDC user switching ``api_base`` to a supported
    regional host resolves their stored OIDC ID token and tenant headers
    without needing to re-authenticate.
    """
    from pydantic import SecretStr

    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_credentials import OidcTenant as StoredTenant, OidcTokens
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    tokens = OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        access_token=SecretStr("access-token"),
        refresh_token=SecretStr("refresh-token"),
        id_token=SecretStr("regional-id-token"),
        expires_at=9_999_999_999.0,
        subject="user-1",
        tenant=StoredTenant(
            selection="", organization_id="org-regional", workspace_id=""
        ),
    )
    config = build_test_vibe_config()
    updated_providers = [
        p.model_copy(update={"api_base": api_base}) if p.name == "mistral" else p
        for p in config.providers
    ]
    config = config.model_copy(update={"providers": updated_providers})
    cli_oidc = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(),
        id_token=lambda: tokens.id_token.get_secret_value(),
        stored_tokens=lambda: tokens,
    )
    service = ProviderCredentialService(
        cast("ConfigOrchestrator[VibeConfigSchema]", FakeConfigOrchestrator(config)),
        platform_credentials=lambda _env_var: cli_oidc,
    )

    resolved = await service.resolve()

    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.token == "regional-id-token"
    assert resolved.headers == {
        "Authorization": "Bearer regional-id-token",
        "x-external-organization-id": "org-regional",
    }


@pytest.mark.parametrize(
    "api_base", ["https://api.ap.mistral.ai/v1", "https://proxy.custom.example/v1"]
)
@pytest.mark.asyncio
async def test_cli_oidc_disallowed_host_points_to_setup_or_api_key_env_var(
    api_base: str,
) -> None:
    """When an existing CLI OIDC user switches ``api_base`` to a host that does
    not accept CLI OIDC ID tokens, the error directs them to ``vibe --setup``
    or ``MISTRAL_API_KEY`` instead of suggesting to sign in again.
    """
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    config = build_test_vibe_config()
    updated_providers = [
        p.model_copy(update={"api_base": api_base}) if p.name == "mistral" else p
        for p in config.providers
    ]
    config = config.model_copy(update={"providers": updated_providers})
    cli_oidc = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    service = ProviderCredentialService(
        cast("ConfigOrchestrator[VibeConfigSchema]", FakeConfigOrchestrator(config)),
        platform_credentials=lambda _env_var: cli_oidc,
    )

    resolved = await service.resolve()

    assert resolved == ProviderAuthRequired(
        reason="missing",
        provider="mistral",
        message=(
            f"Your Mistral sign-in cannot be used for {api_base}. "
            "Run `vibe --setup` to configure an API key or set MISTRAL_API_KEY, "
            "then retry."
        ),
    )


@pytest.mark.asyncio
async def test_desktop_invalid_host_keeps_desktop_neutral_wording() -> None:
    """Non-CLI (Desktop) OIDC ``invalid`` failures keep Desktop-neutral wording
    instead of telling Desktop users to run ``vibe --setup``.
    """
    from typing import Literal

    from vibe.core.platform_auth import (
        PlatformCredentialIdentity,
        PlatformCredentialRequired,
        PlatformCredentialResult,
        PlatformCredentialTarget,
    )

    class _InvalidDesktopProvider:
        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            return PlatformCredentialRequired(reason="invalid")

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: Literal["http_unauthorized"],
        ) -> PlatformCredentialResult:
            del target, observed, reason
            return PlatformCredentialRequired(reason="invalid")

    config = build_test_vibe_config()
    updated_providers = [
        p.model_copy(update={"api_base": "https://api.ap.mistral.ai/v1"})
        if p.name == "mistral"
        else p
        for p in config.providers
    ]
    config = config.model_copy(update={"providers": updated_providers})
    desktop = _InvalidDesktopProvider()
    service = ProviderCredentialService(
        cast("ConfigOrchestrator[VibeConfigSchema]", FakeConfigOrchestrator(config)),
        platform_credentials=lambda _env_var: desktop,
    )

    resolved = await service.resolve()

    assert resolved == ProviderAuthRequired(
        reason="missing",
        provider="mistral",
        message=(
            "Your Mistral sign-in cannot be used for https://api.ap.mistral.ai/v1. "
            "Sign in again and retry."
        ),
    )


async def _run_completion_against_response(
    monkeypatch: pytest.MonkeyPatch,
    service: ProviderCredentialService,
    response: Any,
    *,
    backend: str = "mistral",
    provider: str = "mistral",
    model: str = "chat-model",
    api_style: str = "openai",
    base_url: str = "",
    region: str = "",
) -> Any:
    import httpx2

    from mistralai_vibe_local_harness.protocol import (
        RustLLMCallAction,
        RustModelInputUpdate,
        RustModelMessageReplace,
        RustModelToolCatalogReplace,
    )
    from mistralai_vibe_local_harness.vibe._completion import execute_completion
    from mistralai_vibe_local_harness.vibe._runtime_config import (
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
    )

    async def respond(request: httpx2.Request) -> httpx2.Response:
        return cast(
            "httpx2.Response", response(request) if callable(response) else response
        )

    monkeypatch.setattr(
        httpx2, "AsyncHTTPTransport", lambda **_: httpx2.MockTransport(respond)
    )
    action = RustLLMCallAction(
        action_id="completion-1",
        turn_id="turn-1",
        purpose="agent",
        iteration=0,
        max_iterations=1,
        model_input=RustModelInputUpdate(
            messages=RustModelMessageReplace(messages=[]),
            tool_catalog=RustModelToolCatalogReplace(tools=[]),
        ),
    )
    config = LocalRuntimeAdapterConfig(
        backend=backend,
        provider=provider,
        api_style=api_style,
        base_url=base_url,
        region=region,
        credentials=service,
        active_model=LocalModelRoute(model=model),
        credential_wait_s=0.0,
    )
    return await execute_completion(action, [], [], config)


def _unauthorized_response(correlation_id: str = "corr-401") -> Any:
    import httpx2

    return httpx2.Response(
        401,
        json={"message": "Unauthorized"},
        headers={"mistral-correlation-id": correlation_id},
    )


def _cli_oidc_tokens(id_token: str = "fresh-id-token") -> Any:
    from pydantic import SecretStr

    from vibe.setup.auth._oidc_credentials import OidcTokens

    return OidcTokens(
        issuer="https://auth.mistral.ai",
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        subject="user-1",
        access_token=SecretStr("access-1"),
        refresh_token=SecretStr("refresh-1"),
        id_token=SecretStr(id_token),
        expires_at=4_000_000_000.0,
        id_token_expires_at=4_000_000_000.0,
        session_id="session-1",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clear_on_refresh_failure", "expected_reason", "expected_message"),
    [
        pytest.param(
            True,
            "expired",
            (
                "Your Mistral sign-in has expired. Run `vibe --setup` to sign in "
                "again, then retry (or export MISTRAL_API_KEY in the environment "
                "for unattended runs)."
            ),
            id="invalid-grant-clears-tokens",
        ),
        pytest.param(
            False,
            "rejected",
            (
                "Your Mistral sign-in was rejected. "
                "Run `vibe --setup` to sign in again, then retry."
            ),
            id="non-transient-refresh-failure-withheld",
        ),
    ],
)
async def test_cli_oidc_mid_turn_401_surfaces_oidc_message_not_invalid_api_key(
    monkeypatch: pytest.MonkeyPatch,
    clear_on_refresh_failure: bool,
    expected_reason: str,
    expected_message: str,
) -> None:
    """*Prepare*: A locally fresh CLI OIDC session whose completion call hits
      HTTP 401 mid-turn and whose refresh fails with a permanent OIDC error.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The surfaced failure carries ``model_unauthorized``, is not
      retryable, preserves HTTP 401 diagnostics, and uses the CLI OIDC message
      instead of ``Invalid API key``.
    """
    from unittest.mock import AsyncMock

    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent
    from vibe.acp.exceptions import UNAUTHENTICATED, from_public_error
    from vibe.app_server.models import PublicError, TurnErrorCode
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_config import OidcError
    from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver

    # Prepare
    stored: list[Any] = [_cli_oidc_tokens()]

    def resolve_id_token() -> str:
        if stored[0] is None:
            raise OidcError("OIDC credentials are not available; run login")
        return stored[0].id_token.get_secret_value()

    def refresh_id_token(_rejected_revision: str) -> str:
        if clear_on_refresh_failure:
            stored[0] = None
        raise OidcError("OIDC re-login required: refresh token rejected")

    oidc_provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=resolve_id_token,
        refresh_id_token=refresh_id_token,
        stored_tokens=lambda: stored[0],
    )
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=lambda _env_var: oidc_provider,
    )

    # Do
    event = await _run_completion_against_response(
        monkeypatch, service, _unauthorized_response()
    )

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert event.error.message == expected_message
    assert "Invalid API key" not in event.error.message
    assert isinstance(event.error.details, dict)
    assert event.error.details["provider"] == "mistral"
    assert event.error.details["reason"] == expected_reason
    assert event.error.details["httpStatus"] == 401
    assert event.error.details["correlationId"] == "corr-401"
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == expected_message


@pytest.mark.asyncio
async def test_cli_oidc_mid_turn_401_after_refresh_surfaces_unauthorized_after_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A CLI OIDC session whose first completion hits HTTP 401,
      refreshes to a new ID token, and hits HTTP 401 again on the replay.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure surfaces ``UNAUTHORIZED_AFTER_REFRESH_MESSAGE`` on
      this turn (never ``Invalid API key``) with ACP ``-32000``.
    """
    from unittest.mock import AsyncMock

    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent
    from vibe.acp.exceptions import UNAUTHENTICATED, from_public_error
    from vibe.app_server.models import PublicError, TurnErrorCode
    from vibe.core.platform_auth import UNAUTHORIZED_AFTER_REFRESH_MESSAGE
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenant, OidcTenantResolver

    # Prepare
    stored: list[Any] = [_cli_oidc_tokens("id-token-1")]

    def resolve_id_token() -> str:
        return stored[0].id_token.get_secret_value()

    def refresh_id_token(_rejected_revision: str) -> str:
        stored[0] = _cli_oidc_tokens("id-token-2")
        return "id-token-2"

    oidc_provider = CliOidcPlatformCredentialProvider(
        OidcTenantResolver(AsyncMock(return_value=OidcTenant("org-1", "ws-1"))),
        id_token=resolve_id_token,
        refresh_id_token=refresh_id_token,
        stored_tokens=lambda: stored[0],
    )
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=lambda _env_var: oidc_provider,
    )
    seen_tokens: list[str] = []

    def respond(request: Any) -> Any:
        seen_tokens.append(
            request.headers.get("authorization", "").removeprefix("Bearer ")
        )
        return _unauthorized_response(f"corr-{len(seen_tokens)}")

    # Do
    event = await _run_completion_against_response(monkeypatch, service, respond)

    # Assert
    assert seen_tokens == ["id-token-1", "id-token-2"]
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert event.error.message == UNAUTHORIZED_AFTER_REFRESH_MESSAGE
    assert "Invalid API key" not in event.error.message
    assert isinstance(event.error.details, dict)
    assert event.error.details["provider"] == "mistral"
    assert event.error.details["reason"] == "rejected"
    assert event.error.details["httpStatus"] == 401
    assert event.error.details["correlationId"] == "corr-2"
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == UNAUTHORIZED_AFTER_REFRESH_MESSAGE


@pytest.mark.asyncio
async def test_plain_api_key_mid_turn_401_keeps_invalid_api_key_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A plain Mistral API key from the environment whose completion
      call hits HTTP 401 mid-turn.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure keeps the exact ``Invalid API key (from env var
      MISTRAL_API_KEY)`` wording, preserved HTTP diagnostics, non-retryable
      ``model_unauthorized`` code, and ACP ``-32000`` error mapping.
    """
    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent
    from vibe.acp.exceptions import UNAUTHENTICATED, from_public_error
    from vibe.app_server.models import PublicError, TurnErrorCode

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "bad-api-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[VibeConfigSchema]",
            FakeConfigOrchestrator(build_test_vibe_config()),
        ),
        platform_credentials=api_key_credentials,
    )

    # Do
    event = await _run_completion_against_response(
        monkeypatch, service, _unauthorized_response()
    )

    # Assert
    expected = invalid_api_key_message("env var MISTRAL_API_KEY")
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert event.error.message == expected
    assert isinstance(event.error.details, dict)
    assert event.error.details["httpStatus"] == 401
    assert event.error.details["correlationId"] == "corr-401"
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected_code", "expected_retryable", "expected_acp_code"),
    [
        ("expired", "model_unauthorized", False, -32000),
        ("reauthentication_required", "model_unauthorized", False, -32000),
        ("rejected", "model_unauthorized", False, -32000),
        ("unauthorized_after_refresh", "model_unauthorized", False, -32000),
        ("invalid", "model_unauthorized", False, -32000),
        ("missing", "model_unauthorized", False, -32000),
        ("credential_unavailable", "model_unauthorized", False, -32000),
        ("transient", "model_credential_unavailable", True, -31009),
    ],
)
async def test_desktop_oidc_mid_turn_401_surfaces_sign_in_message_for_all_reasons(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    expected_code: str,
    expected_retryable: bool,
    expected_acp_code: int,
) -> None:
    """*Prepare*: A Desktop OIDC session whose completion call hits HTTP 401
      mid-turn and whose owner answers each ``PlatformCredentialRequired``
      reason on rejection/re-resolution.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: Every reason surfaces the owner's sign-in message (never
      ``Invalid API key``) with the expected code, retryability, and ACP code.
    """
    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent
    from vibe.acp.exceptions import from_public_error
    from vibe.app_server.models import PublicError, TurnErrorCode

    # Prepare
    connection = _ConnectionToken(signed_in=True, reason=reason)

    async def reject_and_sign_out(target: Any, *, observed: Any, **_: Any) -> Any:
        connection.rejected.append(observed)
        connection.signed_in = False
        return await connection.resolve(target)

    monkeypatch.setattr(connection, "reject", reject_and_sign_out)
    service = _service(monkeypatch, connection)

    # Do
    event = await _run_completion_against_response(
        monkeypatch, service, _unauthorized_response()
    )

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == expected_code
    assert event.error.retryable is expected_retryable
    assert "Invalid API key" not in event.error.message
    turn_error_code = (
        TurnErrorCode.CREDENTIAL_UNAVAILABLE
        if expected_code == "model_credential_unavailable"
        else TurnErrorCode.INVALID_API_KEY
    )
    acp_error = from_public_error(
        PublicError(
            code=turn_error_code,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == expected_acp_code
    assert str(acp_error) == event.error.message


@pytest.mark.asyncio
async def test_generic_provider_api_key_mid_turn_401_keeps_invalid_api_key_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A third-party provider using a plain API key from the
      environment whose completion call hits HTTP 401 mid-turn.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure keeps the exact ``Invalid API key (from env var
      PRIMARY_KEY)`` wording.
    """
    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent

    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))

    # Do
    event = await _run_completion_against_response(
        monkeypatch,
        service,
        _unauthorized_response(),
        backend="generic",
        provider="primary",
        model="primary-model",
    )

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert event.error.message == invalid_api_key_message("env var PRIMARY_KEY")


@pytest.mark.asyncio
async def test_credential_command_repeating_refused_token_mid_turn_surfaces_command_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """*Prepare*: A provider configured with a ``credential_command`` that
      prints the same refused token again after HTTP 401.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure surfaces the credential-command rejection wording
      rather than ``Invalid API key``.
    """
    import sys

    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent
    from vibe.app_server._credential_command import CREDENTIAL_COMMANDS

    # Prepare
    command = [sys.executable, "-c", "print('same-token')", str(tmp_path)]
    provider = _provider("gateway", api_key_env_var="", credential_command=command)
    service = ProviderCredentialService(_orchestrator(_config(provider)))

    try:
        # Do
        event = await _run_completion_against_response(
            monkeypatch,
            service,
            _unauthorized_response(),
            backend="generic",
            provider="gateway",
            model="gateway-model",
        )
    finally:
        CREDENTIAL_COMMANDS.invalidate(command)

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert "credential command" in event.error.message
    assert "Invalid API key" not in event.error.message


@pytest.mark.asyncio
async def test_aws_bedrock_env_mid_turn_expired_token_403_surfaces_aws_message_and_acp_auth_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Bedrock provider using AWS environment variables whose
      completion call hits AWS HTTP 403 ``ExpiredTokenException`` mid-turn.
    *Do*: Execute a completion action through ``mistralai_vibe_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure surfaces the AWS credentials wording (never
      ``Invalid API key``) and still maps to ACP ``-32000`` (not forbidden).
    """
    import httpx2

    from mistralai_vibe_local_harness.protocol import RustCompletionFailedEvent
    from vibe.acp.exceptions import UNAUTHENTICATED, from_public_error
    from vibe.app_server.models import PublicError, TurnErrorCode

    # Prepare
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-example")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    provider = ProviderConfig(
        name="bedrock",
        api_key_env_var="",
        api_style="bedrock-anthropic",
        api_base="https://bedrock-runtime.eu-west-3.amazonaws.com/anthropic",
        region="eu-west-3",
    )
    service = ProviderCredentialService(_orchestrator(_config(provider)))
    aws_403 = httpx2.Response(
        403,
        headers={
            "x-amzn-ErrorType": (
                "ExpiredTokenException:"
                "http://internal.amazon.com/coral/com.amazon.coral.service/"
            )
        },
        json={"message": "The security token included in the request is expired"},
    )

    # Do
    event = await _run_completion_against_response(
        monkeypatch,
        service,
        aws_403,
        backend="generic",
        provider="bedrock",
        model="anthropic.claude-3-5-sonnet",
        api_style="bedrock-anthropic",
        base_url="https://bedrock-runtime.eu-west-3.amazonaws.com/anthropic",
        region="eu-west-3",
    )

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert "AWS_ACCESS_KEY_ID" in event.error.message
    assert "Invalid API key" not in event.error.message
    assert isinstance(event.error.details, dict)
    assert event.error.details["reason"] == "rejected"
    assert event.error.details["httpStatus"] == 403
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == event.error.message
