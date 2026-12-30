from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
import os

from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY, ProviderConfig
from vibe.core.config._defaults import DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL
from vibe.setup.auth.onboarding_context import resolve_browser_auth_urls
from vibe.utils.api_keys import ApiKeySource, api_key_sources, env_file_value
from vibe.utils.keyring import get_api_key_from_keyring


class AuthStateKind(StrEnum):
    SIGNED_OUT = auto()
    AUTH_NOT_REQUIRED = auto()
    OS_KEYRING = auto()
    VIBE_HOME_ENV_FILE = auto()
    PROCESS_ENV = auto()
    UNSUPPORTED_PROVIDER = auto()
    CLI_OIDC = auto()


@dataclass(frozen=True, slots=True)
class AuthState:
    kind: AuthStateKind
    can_use_active_provider: bool
    sign_out_available: bool
    env_key: str | None


# The state each first source reports, and whether sign-out can clear it: a
# key the parent shell exports is the user's, a key setup holds in this
# process is forgotten by sign-out. The wire has no kind for a held key.
_STATE_OF_SOURCE: dict[ApiKeySource, tuple[AuthStateKind, bool]] = {
    ApiKeySource.ENVIRONMENT: (AuthStateKind.PROCESS_ENV, False),
    ApiKeySource.HELD: (AuthStateKind.PROCESS_ENV, True),
    ApiKeySource.ENV_FILE: (AuthStateKind.VIBE_HOME_ENV_FILE, True),
    ApiKeySource.KEYRING: (AuthStateKind.OS_KEYRING, True),
}


def _supports_vibe_owned_sign_out(provider: ProviderConfig) -> bool:
    return provider.api_key_env_var == DEFAULT_MISTRAL_API_ENV_KEY


def _auth_state(
    kind: AuthStateKind,
    *,
    can_use_active_provider: bool,
    sign_out_available: bool = False,
    env_key: str | None = None,
) -> AuthState:
    return AuthState(
        kind=kind,
        can_use_active_provider=can_use_active_provider,
        sign_out_available=sign_out_available,
        env_key=env_key,
    )


def is_default_mistral_browser_auth_urls(
    browser_auth_base_url: str, browser_auth_api_base_url: str | None
) -> bool:
    """Whether browser auth URLs target the unsplit default public Mistral
    console (``https://console.mistral.ai`` + ``/api``), normalized for case
    and default port ``:443``.
    """
    from urllib.parse import urlsplit

    from vibe.setup.auth._oidc_config import normalized_origin

    base_url, api_base_url = resolve_browser_auth_urls(
        browser_auth_base_url, browser_auth_api_base_url
    )
    default_origin = normalized_origin(DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL)
    if normalized_origin(base_url) != default_origin:
        return False
    parsed_api = urlsplit(api_base_url)
    return (
        normalized_origin(api_base_url, bare_origin=False) == default_origin
        and parsed_api.path.rstrip("/") == "/api"
        and not parsed_api.query
        and not parsed_api.fragment
    )


def targets_default_mistral_console(provider: ProviderConfig) -> bool:
    """Whether ``provider`` targets the unsplit default public Mistral console."""
    return (
        not provider.browser_auth_allow_origin_rewrite
        and provider.browser_auth_base_url is not None
        and is_default_mistral_browser_auth_urls(
            provider.browser_auth_base_url, provider.browser_auth_api_base_url
        )
    )


def _has_cli_oidc_provider_shape(provider: ProviderConfig) -> bool:
    """Whether ``provider`` is a first-party Mistral provider using the Mistral
    connection credential, default API key variable, and default Mistral console
    URLs.
    """
    if (
        not provider.uses_mistral_connection
        or provider.api_key_env_var != DEFAULT_MISTRAL_API_ENV_KEY
        or provider.browser_auth_allow_origin_rewrite
    ):
        return False
    return not (
        provider.browser_auth_base_url
        and not is_default_mistral_browser_auth_urls(
            provider.browser_auth_base_url, provider.browser_auth_api_base_url
        )
    )


def supports_cli_oidc_provider(provider: ProviderConfig) -> bool:
    """Whether ``provider`` targets a first-party Mistral platform host that
    CLI OIDC can authenticate against (never a generic backend, custom env
    var, custom/on-prem console, or unsupported regional/tenant endpoint).
    """
    if not _has_cli_oidc_provider_shape(provider):
        return False
    from vibe.setup.auth._cli_oidc_platform_credentials import destination_allowed
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError

    try:
        return destination_allowed(OidcConfig.from_env(), provider.api_base)
    except (OidcError, ValueError):
        return False


def is_persisted_cli_oidc_provider(provider: ProviderConfig) -> bool:
    """Whether ``provider`` is an OIDC-supported Mistral platform provider
    whose persisted CLI auth mechanism is OIDC.
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
    )

    return (
        provider.uses_mistral_connection
        and read_persisted_auth_mechanism() is AuthMechanism.OIDC
        and supports_cli_oidc_provider(provider)
    )


def _targets_default_cli_oidc_destination(provider: ProviderConfig) -> bool:
    """Whether ``provider`` targets the default Mistral OIDC audience, one of
    its registered regional API origins, or one of its registered web origins
    (independent of ``VIBE_CLI_OIDC_*`` env overrides that may be invalid).
    """
    from vibe.setup.auth._cli_oidc_platform_credentials import destination_allowed
    from vibe.setup.auth._oidc_config import (
        _CLI_REGISTRATIONS,
        _DEFAULT_ISSUER,
        OidcConfig,
    )

    registration = _CLI_REGISTRATIONS[_DEFAULT_ISSUER]
    default_config = OidcConfig(
        issuer=_DEFAULT_ISSUER,
        client_id=registration.client_id,
        audience=registration.audience,
        redirect_uri="http://127.0.0.1:8766/callback",
    )
    try:
        return destination_allowed(default_config, provider.api_base)
    except ValueError:
        return False


def _is_persisted_default_cli_oidc_provider(provider: ProviderConfig) -> bool:
    """Whether ``provider`` is a persisted CLI OIDC provider targeting the
    default Mistral OIDC destination (independent of ``VIBE_CLI_OIDC_*`` env
    overrides).
    """
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        read_persisted_auth_mechanism,
    )

    return (
        provider.uses_mistral_connection
        and read_persisted_auth_mechanism() is AuthMechanism.OIDC
        and _has_cli_oidc_provider_shape(provider)
        and _targets_default_cli_oidc_destination(provider)
    )


def require_cli_oidc_tokens(
    provider: ProviderConfig,
    env_key: str,
    *,
    read_tokens: Callable[[], object | None] | None = None,
) -> None:
    """Require stored CLI OIDC tokens for ``provider``, distinguishing an
    unreadable credential store and invalid OIDC configuration from an expired
    or missing CLI OIDC sign-in.
    """
    from vibe.core.config.models import MissingAPIKeyError
    from vibe.setup.auth._auth_mechanism import is_shell_api_key_ignored
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth._oidc_credentials import OidcStorageError
    from vibe.setup.auth._oidc_runtime import read_stored_oidc_tokens

    reader = read_tokens or read_stored_oidc_tokens
    try:
        stored = reader()
    except OidcStorageError as exc:
        if is_persisted_cli_oidc_provider(provider):
            raise MissingAPIKeyError(
                env_key,
                provider.name,
                oidc_unreadable=str(exc) or type(exc).__name__,
                shell_api_key_ignored=is_shell_api_key_ignored(env_key),
            ) from exc
        raise MissingAPIKeyError(env_key, provider.name) from exc
    except OidcError as exc:
        if is_persisted_cli_oidc_provider(provider):
            raise MissingAPIKeyError(
                env_key,
                provider.name,
                oidc_config_error=str(exc) or type(exc).__name__,
                shell_api_key_ignored=is_shell_api_key_ignored(env_key),
            ) from exc
        config_invalid = False
        try:
            OidcConfig.from_env()
        except OidcError:
            config_invalid = True
        if config_invalid and _is_persisted_default_cli_oidc_provider(provider):
            raise MissingAPIKeyError(
                env_key,
                provider.name,
                oidc_config_error=str(exc) or type(exc).__name__,
                shell_api_key_ignored=is_shell_api_key_ignored(env_key),
            ) from exc
        raise MissingAPIKeyError(env_key, provider.name) from exc
    if stored is not None:
        return
    oidc_expired = is_persisted_cli_oidc_provider(provider)
    raise MissingAPIKeyError(
        env_key,
        provider.name,
        oidc_expired=oidc_expired,
        shell_api_key_ignored=oidc_expired and is_shell_api_key_ignored(env_key),
    )


def assess_auth_state(
    provider: ProviderConfig,
    *,
    environ: Mapping[str, str] | None = None,
    process_env_had_value_before_dotenv_load: bool = False,
    oidc_session: bool | None = None,
) -> AuthState:
    env_key = provider.api_key_env_var
    if not env_key or provider.uses_credential_command:
        return _auth_state(
            AuthStateKind.AUTH_NOT_REQUIRED, can_use_active_provider=True
        )

    if oidc_session is not None:
        return _auth_state(
            AuthStateKind.CLI_OIDC if oidc_session else AuthStateKind.SIGNED_OUT,
            can_use_active_provider=oidc_session,
            sign_out_available=oidc_session,
            env_key=env_key,
        )

    resolved_environ = environ if environ is not None else os.environ
    # The source resolution sends: the state names it.
    active = next(
        api_key_sources(
            env_key,
            environ=resolved_environ,
            env_file=lambda: env_file_value(env_key, resolved_environ),
            keyring=lambda: get_api_key_from_keyring(env_key),
        ),
        None,
    )
    if active is None:
        return _auth_state(
            AuthStateKind.SIGNED_OUT, can_use_active_provider=False, env_key=env_key
        )

    if not _supports_vibe_owned_sign_out(provider):
        return _auth_state(
            AuthStateKind.UNSUPPORTED_PROVIDER,
            can_use_active_provider=True,
            env_key=env_key,
        )

    if process_env_had_value_before_dotenv_load:
        kind, sign_out_available = AuthStateKind.PROCESS_ENV, False
    else:
        kind, sign_out_available = _STATE_OF_SOURCE[active[0]]
    return _auth_state(
        kind,
        can_use_active_provider=True,
        sign_out_available=sign_out_available,
        env_key=env_key,
    )


__all__ = [
    "AuthState",
    "AuthStateKind",
    "assess_auth_state",
    "is_default_mistral_browser_auth_urls",
    "is_persisted_cli_oidc_provider",
    "require_cli_oidc_tokens",
    "supports_cli_oidc_provider",
    "targets_default_mistral_console",
]
