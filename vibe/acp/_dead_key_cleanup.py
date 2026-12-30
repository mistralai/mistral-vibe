"""Fail-closed dead legacy Vibe API-key cleanup after ACP OIDC sign-in."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import hashlib
import hmac
import os
import stat

from keyring.errors import KeyringError

from vibe.core.config import ProviderConfig
from vibe.core.config._defaults import (
    DEFAULT_CONSOLE_BASE_URL,
    DEFAULT_MISTRAL_API_BASE,
    DEFAULT_MISTRAL_API_ENV_KEY,
    DEFAULT_MISTRAL_SERVER_URL,
    DEFAULT_VIBE_BASE_URL,
)
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    env_auth_mechanism_override,
    has_explicit_shell_api_key,
    read_persisted_auth_mechanism_with_source,
)
from vibe.setup.auth.auth_state import supports_cli_oidc_provider
from vibe.setup.auth.delegated_browser_sign_in import is_same_tenant
from vibe.setup.auth.onboarding_context import OnboardingContext

type OidcCustomerIdFetcher = Callable[[], Awaitable[str | None]]

_OIDC_ACCOUNT_CHECK_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class DeadKeyCleanupContext:
    provider: ProviderConfig
    principal: str
    key_fingerprint: bytes
    expected_customer_id: str | None
    was_reauth_after_401: bool


def api_key_fingerprint(api_key: str) -> bytes:
    """Return the SHA-256 digest of ``api_key`` without retaining plaintext."""
    return hashlib.sha256(api_key.encode("utf-8", "surrogateescape")).digest()


def _is_default_public_mistral_saas_context(
    context: OnboardingContext, target_provider: ProviderConfig
) -> bool:
    provider = context.provider
    return (
        context.pinned_console_url is None
        and is_same_tenant(target_provider, provider)
        and provider.uses_mistral_connection
        and provider.api_key_env_var == DEFAULT_MISTRAL_API_ENV_KEY
        and not provider.preserve_api_base
        and supports_cli_oidc_provider(provider)
        and bool(provider.browser_auth_base_url)
        and provider.api_base.rstrip("/") == DEFAULT_MISTRAL_API_BASE
        and context.console_base_url.rstrip("/") == DEFAULT_CONSOLE_BASE_URL
        and (
            context.vibe_base_url is None
            or context.vibe_base_url.rstrip("/") == DEFAULT_VIBE_BASE_URL
        )
    )


def _passes_environment_guards(
    context: OnboardingContext,
    target_provider: ProviderConfig,
    *,
    initial_environment: Mapping[str, str],
    uses_oidc: bool,
) -> bool:
    if not _is_default_public_mistral_saas_context(context, target_provider):
        return False
    if (
        env_auth_mechanism_override(initial_environment) is AuthMechanism.API_KEY
        or env_auth_mechanism_override() is AuthMechanism.API_KEY
    ):
        return False
    if bool((initial_environment.get(DEFAULT_MISTRAL_API_ENV_KEY) or "").strip()):
        return False
    if has_explicit_shell_api_key(DEFAULT_MISTRAL_API_ENV_KEY):
        return False
    return not uses_oidc


def _has_public_oidc_audience() -> bool:
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError

    try:
        oidc_config = OidcConfig.from_env()
    except OidcError:
        return False
    return oidc_config.audience.rstrip("/") == DEFAULT_MISTRAL_SERVER_URL


def _read_regular_env_file_value(env_key: str) -> str | None:
    """Fresh, uncached read of ``env_key`` from ``$VIBE_HOME/.env`` if regular file.

    Returns ``None`` when the file is missing or does not contain a non-empty
    value for ``env_key``. Raises ``OSError`` or ``ValueError`` for symlinks,
    non-regular files, or unreadable files so callers fail closed.
    """
    from dotenv import dotenv_values

    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.env_names import lookup

    path = GLOBAL_ENV_FILE.path
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise OSError(f"Refusing to read non-regular env file: {path}")
    values = dotenv_values(path)
    value = lookup(values, env_key)
    return value or None


def _active_durable_api_key_identity(
    env_key: str = DEFAULT_MISTRAL_API_ENV_KEY,
) -> tuple[str, bytes] | None:
    """Return ``(principal, sha256_fingerprint)`` of the active durable key.

    Performs fresh, uncached reads in credential resolution precedence order
    (session / shell environment / held in-process key → ``$VIBE_HOME/.env`` →
    current OS keyring service → legacy OS keyring services).

    Fails closed (returns ``None``) if:
    - a session, shell environment, or held in-process key shadows durable storage,
    - ``$VIBE_HOME/.env`` is a symlink, non-regular file, or unreadable,
    - an OS keyring service cannot be inspected (``KeyringError``), or
    - no key exists in durable storage.
    """
    from vibe.core.platform_auth._api_key import api_key_principal
    from vibe.utils.api_keys import (
        environment_api_key,
        has_session_credential,
        held_process_api_key,
    )
    from vibe.utils.keyring import (
        API_KEY_KEYRING_SERVICE,
        LEGACY_API_KEY_KEYRING_SERVICES,
        read_api_key_from_keyring_service,
    )

    if (
        has_session_credential(env_key)
        or environment_api_key(env_key) is not None
        or held_process_api_key(env_key) is not None
    ):
        return None
    try:
        env_val = _read_regular_env_file_value(env_key)
    except (OSError, ValueError):
        return None
    if env_val is not None:
        return api_key_principal(env_val), api_key_fingerprint(env_val)
    for service in (API_KEY_KEYRING_SERVICE, *LEGACY_API_KEY_KEYRING_SERVICES):
        try:
            keyring_val = read_api_key_from_keyring_service(service, env_key)
        except KeyringError:
            return None
        if keyring_val:
            return api_key_principal(keyring_val), api_key_fingerprint(keyring_val)
    return None


def _capture_rejected_api_key_fingerprint_sync() -> bytes | None:
    if not _has_public_oidc_audience():
        return None
    identity = _active_durable_api_key_identity(DEFAULT_MISTRAL_API_ENV_KEY)
    return identity[1] if identity is not None else None


async def capture_rejected_api_key_fingerprint(
    context: OnboardingContext,
    *,
    initial_environment: Mapping[str, str],
    uses_oidc: bool,
) -> bytes | None:
    """Capture the SHA-256 fingerprint of the active durable key that got 401.

    Returns ``None`` (fail closed) whenever the rejected key cannot be
    unambiguously identified in local durable storage.
    """
    if not _passes_environment_guards(
        context,
        context.provider,
        initial_environment=initial_environment,
        uses_oidc=uses_oidc,
    ):
        return None
    return await asyncio.to_thread(_capture_rejected_api_key_fingerprint_sync)


def _inspect_stored_legacy_vibe_key(
    provider: ProviderConfig,
    *,
    was_reauth_after_401: bool,
    rejected_key_fingerprint: bytes | None,
) -> DeadKeyCleanupContext | None:
    from vibe.setup.auth._oidc_recovery import _is_eligible_stored_api_key_metadata
    from vibe.setup.auth.whoami import (
        load_api_key_scope,
        load_cached_whoami,
        load_stale_whoami_api_key_scope,
    )

    if (
        not was_reauth_after_401
        or rejected_key_fingerprint is None
        or not _has_public_oidc_audience()
    ):
        return None
    identity = _active_durable_api_key_identity(DEFAULT_MISTRAL_API_ENV_KEY)
    if identity is None or not hmac.compare_digest(
        identity[1], rejected_key_fingerprint
    ):
        return None
    principal = identity[0]
    cached_whoami = load_cached_whoami(principal)
    metadata = (
        cached_whoami
        or load_api_key_scope(principal)
        or load_stale_whoami_api_key_scope(principal)
    )
    if not _is_eligible_stored_api_key_metadata(metadata):
        return None
    if cached_whoami is not None:
        # When live cached whoami is still present, require an explicit
        # customer_id for account-ownership verification; fail closed if
        # absent rather than treating it as a 401-cleared cache.
        expected_customer_id = (cached_whoami.customer_id or "").strip() or None
        if expected_customer_id is None:
            return None
    else:
        expected_customer_id = None
    return DeadKeyCleanupContext(
        provider=provider,
        principal=principal,
        key_fingerprint=rejected_key_fingerprint,
        expected_customer_id=expected_customer_id,
        was_reauth_after_401=True,
    )


async def inspect_dead_legacy_api_key(
    context: OnboardingContext,
    target_provider: ProviderConfig,
    *,
    initial_environment: Mapping[str, str],
    uses_oidc: bool,
    was_reauth_after_401: bool,
    rejected_key_fingerprint: bytes | None,
) -> DeadKeyCleanupContext | None:
    """Capture cleanup metadata before OIDC sign-in if every fail-closed guard passes."""
    if not was_reauth_after_401 or rejected_key_fingerprint is None:
        return None
    if not _passes_environment_guards(
        context,
        target_provider,
        initial_environment=initial_environment,
        uses_oidc=uses_oidc,
    ):
        return None
    return await asyncio.to_thread(
        _inspect_stored_legacy_vibe_key,
        context.provider,
        was_reauth_after_401=was_reauth_after_401,
        rejected_key_fingerprint=rejected_key_fingerprint,
    )


async def default_fetch_oidc_customer_id() -> str | None:
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
        default_cli_tenant_resolver,
    )
    from vibe.setup.auth.whoami import (
        AccountGatewayForbidden,
        AccountGatewayUnauthorized,
        AccountGatewayUnavailable,
        HttpAccountGateway,
    )

    credentials = CliOidcPlatformCredentialProvider(default_cli_tenant_resolver())
    gateway = HttpAccountGateway()
    try:
        whoami = await gateway.read(
            base_url=DEFAULT_CONSOLE_BASE_URL,
            credentials=credentials,
            timeout=_OIDC_ACCOUNT_CHECK_TIMEOUT_SECONDS,
        )
    except (
        AccountGatewayForbidden,
        AccountGatewayUnauthorized,
        AccountGatewayUnavailable,
    ):
        return None
    except Exception:
        return None
    return whoami.customer_id


async def _oidc_customer_matches(
    expected_customer_id: str, fetch_oidc_customer_id: OidcCustomerIdFetcher
) -> bool:
    try:
        actual_raw = await fetch_oidc_customer_id()
    except Exception as exc:
        logger.warning(
            "Skipping local %s removal after ACP OIDC sign-in: "
            "failed to verify OIDC account (%s)",
            DEFAULT_MISTRAL_API_ENV_KEY,
            type(exc).__name__,
        )
        return False
    actual = (actual_raw or "").strip()
    if not actual or actual != expected_customer_id:
        logger.warning(
            "Skipping local %s removal after ACP OIDC sign-in: "
            "account ownership could not be matched",
            DEFAULT_MISTRAL_API_ENV_KEY,
        )
        return False
    return True


def _remove_matching_api_key_from_env_file(
    env_key: str, expected_fingerprint: bytes
) -> bool:
    from dotenv import dotenv_values, unset_key

    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.env_names import names_ignore_case

    path = GLOBAL_ENV_FILE.path
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        logger.warning(
            "Skipping API key removal from %s: path is not a regular file", path
        )
        return False
    values = dotenv_values(path)
    ignore_case = names_ignore_case()
    folded_target = env_key.casefold()
    matched_keys = [
        key
        for key, value in values.items()
        if (key.casefold() == folded_target if ignore_case else key == env_key)
        and value
        and hmac.compare_digest(api_key_fingerprint(value), expected_fingerprint)
    ]
    if not matched_keys:
        return False
    for key in matched_keys:
        unset_key(path, key)
    return True


def _any_store_holds_fingerprint(env_key: str, expected_fingerprint: bytes) -> bool:
    from vibe.utils.keyring import (
        API_KEY_KEYRING_SERVICE,
        LEGACY_API_KEY_KEYRING_SERVICES,
        read_api_key_from_keyring_service,
    )

    try:
        env_val = _read_regular_env_file_value(env_key)
    except (OSError, ValueError):
        return True
    if env_val is not None and hmac.compare_digest(
        api_key_fingerprint(env_val), expected_fingerprint
    ):
        return True
    for service in (API_KEY_KEYRING_SERVICE, *LEGACY_API_KEY_KEYRING_SERVICES):
        try:
            keyring_val = read_api_key_from_keyring_service(service, env_key)
        except KeyringError:
            return True
        if keyring_val and hmac.compare_digest(
            api_key_fingerprint(keyring_val), expected_fingerprint
        ):
            return True
    return False


def _remove_matching_dead_api_key(
    env_key: str, expected_fingerprint: bytes
) -> tuple[bool, bool]:
    """Re-verify the rejected key immediately before deleting matching entries.

    Returns ``(attempted, still_present)``. When the active durable key no
    longer matches ``expected_fingerprint`` (e.g. replaced during async account
    lookup), returns ``(False, False)`` without modifying any store. Otherwise
    deletes ONLY individual store entries (``$VIBE_HOME/.env`` and each OS
    keyring service separately) whose fresh value matches
    ``expected_fingerprint``.
    """
    from vibe.utils.api_keys import forget_keyring_api_key_for_children
    from vibe.utils.keyring import delete_matching_api_key_from_keyring

    active = _active_durable_api_key_identity(env_key)
    if active is None or not hmac.compare_digest(active[1], expected_fingerprint):
        return False, False

    keyring_error: KeyringError | None = None
    removed_keyring = False
    try:
        removed_keyring = delete_matching_api_key_from_keyring(
            env_key, expected_fingerprint
        )
    except KeyringError as exc:
        keyring_error = exc
    if removed_keyring:
        forget_keyring_api_key_for_children(env_key)

    env_error: Exception | None = None
    try:
        _remove_matching_api_key_from_env_file(env_key, expected_fingerprint)
    except (OSError, ValueError) as exc:
        env_error = exc

    if keyring_error is not None:
        logger.warning(
            "Could not remove legacy stored %s from OS keyring after ACP OIDC sign-in: %s",
            env_key,
            keyring_error,
        )
    if env_error is not None:
        logger.warning(
            "Could not remove legacy stored %s from env file after ACP OIDC sign-in: %s",
            env_key,
            env_error,
        )

    still_present = (
        keyring_error is not None
        or env_error is not None
        or _any_store_holds_fingerprint(env_key, expected_fingerprint)
    )
    return True, still_present


def _clear_removed_api_key_caches(principal: str, *, clear_scope: bool) -> None:
    from vibe.setup.auth.whoami import clear_api_key_scope, clear_cached_whoami

    try:
        clear_cached_whoami(principal)
        if clear_scope:
            clear_api_key_scope(principal)
    except Exception:
        logger.debug(
            "Could not clear legacy whoami/scope cache after ACP OIDC sign-in",
            exc_info=True,
        )


async def maybe_cleanup_dead_api_key(
    cleanup: DeadKeyCleanupContext | None,
    *,
    fetch_oidc_customer_id: OidcCustomerIdFetcher,
) -> None:
    """Best-effort fail-closed removal of a confirmed dead legacy Vibe API key."""
    if cleanup is None or not cleanup.was_reauth_after_401:
        return
    persisted = await asyncio.to_thread(read_persisted_auth_mechanism_with_source)
    if persisted is None or persisted.mechanism is not AuthMechanism.OIDC:
        return
    env_key = cleanup.provider.api_key_env_var
    active = await asyncio.to_thread(_active_durable_api_key_identity, env_key)
    if active is None or not hmac.compare_digest(active[1], cleanup.key_fingerprint):
        return
    if cleanup.expected_customer_id is not None:
        if not await _oidc_customer_matches(
            cleanup.expected_customer_id, fetch_oidc_customer_id
        ):
            return
    attempted, still_present = await asyncio.to_thread(
        _remove_matching_dead_api_key, env_key, cleanup.key_fingerprint
    )
    if not attempted:
        return
    await asyncio.to_thread(
        _clear_removed_api_key_caches, cleanup.principal, clear_scope=not still_present
    )
