from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
import os

from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY, ProviderConfig
from vibe.core.config._defaults import (
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
)
from vibe.core.types import Backend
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


def supports_cli_oidc_provider(provider: ProviderConfig) -> bool:
    """Whether ``provider`` targets a first-party Mistral platform host that
    CLI OIDC can authenticate against (never a generic backend, custom env
    var, custom/on-prem console, or non-audience Mistral host such as regional
    or tenant endpoints).
    """
    if (
        provider.backend != Backend.MISTRAL
        or provider.api_key_env_var != DEFAULT_MISTRAL_API_ENV_KEY
        or provider.browser_auth_allow_origin_rewrite
    ):
        return False
    if provider.browser_auth_base_url and resolve_browser_auth_urls(
        provider.browser_auth_base_url, provider.browser_auth_api_base_url
    ) != (
        DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
        DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    ):
        return False
    import httpx2

    from vibe.setup.auth._cli_oidc_platform_credentials import destination_allowed
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError

    try:
        return destination_allowed(
            OidcConfig.from_env(require_flag=False), provider.api_base
        )
    except (OidcError, ValueError, httpx2.InvalidURL):
        return False


def assess_auth_state(
    provider: ProviderConfig,
    *,
    environ: Mapping[str, str] | None = None,
    process_env_had_value_before_dotenv_load: bool = False,
    oidc_session: bool | None = None,
) -> AuthState:
    env_key = provider.api_key_env_var
    if not env_key:
        return _auth_state(
            AuthStateKind.AUTH_NOT_REQUIRED, can_use_active_provider=True
        )

    if oidc_session is not None:
        # OIDC sessions live in the OS keyring and report as ``os_keyring`` so
        # existing ACP client schemas accept the status without a protocol bump.
        return _auth_state(
            AuthStateKind.OS_KEYRING if oidc_session else AuthStateKind.SIGNED_OUT,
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
    "supports_cli_oidc_provider",
]
