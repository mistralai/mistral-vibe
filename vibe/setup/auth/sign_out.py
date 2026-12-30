"""Shared CLI sign-out orchestration.

Clears persisted CLI authentication state across OIDC tokens (including
RFC 7009 refresh-token revocation and leftover stores), Mistral API keys in OS
keyring / ``$VIBE_HOME/.env``, ``auth_mechanism.json``, and
``whoami_cache.json``. Unrelated third-party provider keys and explicit shell
environment variables are left untouched; when a target environment variable is
still set in the shell, the result names it so the client can instruct the user
to unset it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import sys
from typing import TYPE_CHECKING

from keyring.errors import KeyringError

from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY, ProviderConfig
from vibe.core.types import Backend
from vibe.setup.auth._auth_mechanism import (
    clear_persisted_auth_mechanism,
    has_explicit_shell_api_key,
)
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcSignOutIncompleteError,
    OidcStorageError,
    bump_oidc_slot_generation,
    is_oidc_storage_disabled,
)
from vibe.setup.auth.api_key_persistence import remove_stored_api_key
from vibe.setup.auth.whoami import clear_all_cached_whoami
from vibe.utils.keyring import (
    API_KEY_KEYRING_SERVICE,
    LEGACY_API_KEY_KEYRING_SERVICES,
    SKIP_KEYRING_SIGN_OUT_ENV_VAR,
    format_keyring_manual_delete_hint,
)
from vibe.utils.platform import is_windows

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.setup.auth._oidc_service import OidcService

type OidcClearer = Callable[[], Awaitable[bool]]


class CliSignOutError(Exception):
    """Sanitized sign-out failure that never exposes credential values."""


@dataclass(frozen=True, slots=True)
class CliSignOutResult:
    """Structured outcome of a CLI sign-out."""

    signed_out: bool
    cleared_oidc: bool = False
    cleared_api_key: bool = False
    env_var_still_set: str | None = None


def _target_api_key_env_vars(active_provider: ProviderConfig | None) -> tuple[str, ...]:
    """Mistral API key env var(s) cleared by CLI sign-out.

    Always covers ``MISTRAL_API_KEY`` plus the active provider's
    ``api_key_env_var`` when the active provider uses the Mistral backend.
    Third-party provider keys (OpenAI, Anthropic, etc.) are never touched.
    """
    env_vars: list[str] = [DEFAULT_MISTRAL_API_ENV_KEY]
    if (
        active_provider is not None
        and active_provider.backend is Backend.MISTRAL
        and active_provider.api_key_env_var
        and active_provider.api_key_env_var not in env_vars
    ):
        env_vars.append(active_provider.api_key_env_var)
    return tuple(env_vars)


def _notify_changed(callback: Callable[[], None] | None) -> None:
    if callback is None:
        return
    try:
        callback()
    except Exception:
        pass


async def clear_cli_oidc_for_logout(
    *,
    service_factory: Callable[[], OidcService] | None = None,
    on_credentials_changed: Callable[[], None] | None = None,
) -> bool:
    """Clear and revoke stored CLI OIDC tokens.

    When keyring-backed OIDC storage is disabled (``VIBE_TEST_DISABLE_KEYRING=1``
    with default/keyring store), invalidates caches and returns ``False`` without
    touching the disabled slot. If OIDC env config is invalid, still clears
    locally stored tokens and invalidates caches before and after removal.
    """
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        clear_default_cli_tenant_resolver,
    )
    from vibe.setup.auth._oidc_config import OidcError
    from vibe.setup.auth._oidc_service import OidcService

    if is_oidc_storage_disabled():
        bump_oidc_slot_generation()
        clear_default_cli_tenant_resolver()
        _notify_changed(on_credentials_changed)
        return False
    try:
        service = (
            service_factory() if service_factory is not None else OidcService.from_env()
        )
    except OidcError:
        from vibe.setup.auth._oidc_service import _clear_persisted_oidc_mechanism

        bump_oidc_slot_generation()
        clear_default_cli_tenant_resolver()
        _notify_changed(on_credentials_changed)
        incomplete: OidcSignOutIncompleteError | None = None
        taken: list[OidcTokens] = []
        try:
            try:
                taken = await OidcCredentialStore().take_all()
            except OidcSignOutIncompleteError as exc:
                incomplete, taken = exc, exc.taken
            await asyncio.to_thread(_clear_persisted_oidc_mechanism)
        finally:
            clear_default_cli_tenant_resolver()
            _notify_changed(on_credentials_changed)
        if incomplete is not None:
            raise incomplete
        return bool(taken)
    return await service.clear_session()


async def sign_out_cli(
    *,
    active_provider: ProviderConfig | None = None,
    clear_oidc: OidcClearer | None = None,
) -> CliSignOutResult:
    """Clear all persisted Mistral CLI credentials and report what changed."""
    env_vars = _target_api_key_env_vars(active_provider)
    explicit_shell_vars = {
        env_var for env_var in env_vars if has_explicit_shell_api_key(env_var)
    }

    errors: list[str] = []
    cleared_oidc = False
    oidc_clearer = clear_oidc or clear_cli_oidc_for_logout
    try:
        cleared_oidc = await oidc_clearer()
    except OidcStorageError as exc:
        errors.append(str(exc))

    cleared_api_key = False
    for env_var in env_vars:
        try:
            # Never touches the process environment: a shell export stays
            # and is named below so the user can unset it.
            removed = await asyncio.to_thread(
                remove_stored_api_key, env_var, ignore_keyring_errors_on_skip_flag=True
            )
            cleared_api_key = cleared_api_key or removed
        except KeyringError:
            if any(SKIP_KEYRING_SIGN_OUT_ENV_VAR in err for err in errors):
                errors.append(f"Could not remove stored {env_var} credentials")
            else:
                delete_hint = format_keyring_manual_delete_hint(
                    API_KEY_KEYRING_SERVICE,
                    legacy_services=LEGACY_API_KEY_KEYRING_SERVICES,
                    platform=sys.platform,
                    windows=is_windows(),
                )
                errors.append(
                    f"Could not remove stored {env_var} credentials from OS keyring "
                    f"(run once with {SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1 to clear local "
                    "files when the keyring remains inaccessible; the keyring copy "
                    "will not be removed and will sign you back in once the keyring "
                    f"works again unless deleted in {delete_hint})"
                )
        except (OSError, ValueError):
            errors.append(f"Could not remove stored {env_var} credentials")

    await asyncio.to_thread(clear_persisted_auth_mechanism)
    await asyncio.to_thread(clear_all_cached_whoami)

    if errors:
        raise CliSignOutError("; ".join(errors))

    env_var_still_set: str | None = None
    if (
        active_provider is not None
        and active_provider.api_key_env_var in explicit_shell_vars
    ):
        env_var_still_set = active_provider.api_key_env_var
    elif DEFAULT_MISTRAL_API_ENV_KEY in explicit_shell_vars:
        env_var_still_set = DEFAULT_MISTRAL_API_ENV_KEY

    return CliSignOutResult(
        signed_out=cleared_oidc or cleared_api_key,
        cleared_oidc=cleared_oidc,
        cleared_api_key=cleared_api_key,
        env_var_still_set=env_var_still_set,
    )


__all__ = [
    "CliSignOutError",
    "CliSignOutResult",
    "OidcClearer",
    "clear_cli_oidc_for_logout",
    "sign_out_cli",
]
