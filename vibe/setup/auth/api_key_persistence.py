from __future__ import annotations

from dataclasses import dataclass
import os
import stat
import sys

from dotenv import dotenv_values, set_key, unset_key
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError

from vibe.core.config import DEFAULT_PROVIDERS, ProviderConfig, VibeConfigSchema
from vibe.core.config.default_orchestrator import build_default_orchestrator
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.platform_auth._api_key import api_key_principal
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.telemetry.types import LaunchContext
from vibe.core.types import Backend
from vibe.core.utils.concurrency import run_sync
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth.onboarding_context import without_console_sign_in_urls
from vibe.setup.auth.whoami import clear_api_key_scope_if_different
from vibe.utils.api_keys import (
    forget_keyring_api_key_for_children,
    hold_process_api_key,
    note_api_key_saved_to_env_file,
    note_api_key_saved_to_keyring,
    release_process_api_key,
)
from vibe.utils.env_names import lookup
from vibe.utils.keyring import (
    API_KEY_KEYRING_SERVICE,
    LEGACY_API_KEY_KEYRING_SERVICES,
    SKIP_KEYRING_SIGN_OUT_ENV_VAR,
    delete_api_key_from_keyring,
    forget_api_key_in_keyring_cache,
    format_keyring_manual_delete_hint,
    is_keyring_disabled,
    is_keyring_sign_out_skipped,
    set_api_key_in_keyring,
)
from vibe.utils.platform import is_windows

_GROUP_OTHER = 0o077


def _save_api_key_to_env_file(env_key: str, api_key: str) -> None:
    path = GLOBAL_ENV_FILE.path
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to write API key to non-regular file: {path}")
    # python-dotenv creates the file at the umask default, so pre-create it
    # owner-only; a pre-existing permissive copy is tightened before the write
    # (so it never briefly holds the new key world-readable) and again after.
    path.touch(mode=0o600, exist_ok=True)
    _restrict_env_file_permissions()
    set_key(path, env_key, api_key)
    _restrict_env_file_permissions()


def _is_non_regular_or_unstatable_env_file() -> bool:
    """Whether ``$VIBE_HOME/.env`` exists as a symlink/non-regular file or could
    not be stat'd, meaning cleanup skipped it and a stale copy may still shadow
    a newly saved keyring key.
    """
    try:
        st = os.lstat(GLOBAL_ENV_FILE.path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)


def has_unremovable_env_file_api_key(env_key: str) -> bool:
    """Whether ``$VIBE_HOME/.env`` was intentionally left untouched by
    ``remove_stored_api_key`` and may still supply ``env_key``.

    Never opens FIFOs or other non-regular files. Fails closed (returns
    ``True``) when an existing symlink/non-regular file or unreadable target
    cannot be verified to lack ``env_key``.
    """
    path = GLOBAL_ENV_FILE.path
    try:
        link_st = os.lstat(path)
        if stat.S_ISREG(link_st.st_mode):
            return False
        if not stat.S_ISLNK(link_st.st_mode):
            return True
        target_st = os.stat(path)
        if not stat.S_ISREG(target_st.st_mode):
            return True
        values = dotenv_values(path)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return bool((lookup(values, env_key) or "").strip())


def _restrict_env_file_permissions() -> None:
    """Keep the plaintext ``.env`` fallback owner-only (create-or-tighten 0600).

    The directory itself is already covered by ``bootstrap_vibe_home``'s 0700;
    this closes the file-mode gap python-dotenv's umask default leaves open.
    """
    if is_windows():
        return
    path = GLOBAL_ENV_FILE.path
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return
        mode = stat.S_IMODE(st.st_mode)
        if mode & _GROUP_OTHER:
            os.chmod(path, mode & ~_GROUP_OTHER)
    except OSError as err:
        logger.warning("Could not restrict .env file permissions: %s", err)


def _remove_api_key_from_env_file(env_key: str) -> bool:
    path = GLOBAL_ENV_FILE.path
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as err:
        logger.warning(
            "Skipping API key removal from %s: could not stat file (%s)", path, err
        )
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        logger.warning(
            "Skipping API key removal from %s: path is not a regular file", path
        )
        return False
    values = dotenv_values(path)
    if env_key not in values:
        return False
    existed = bool((values.get(env_key) or "").strip())
    unset_key(path, env_key)
    return existed


def _get_mistral_provider() -> ProviderConfig:
    return next(
        provider for provider in DEFAULT_PROVIDERS if provider.name == "mistral"
    )


def resolve_api_key_provider(provider: ProviderConfig) -> ProviderConfig:
    if provider.api_key_env_var:
        return provider
    return _get_mistral_provider()


async def apply_provider_to_config(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    provider: ProviderConfig,
    *,
    reason: str = "onboarding",
) -> bool:
    # Sign-in URLs that only come from console_base_url are left out, so they
    # keep following it.
    config = orchestrator.config
    configured = next((p for p in config.providers if p.name == provider.name), None)
    provider = without_console_sign_in_urls(
        provider, configured, config.console_base_url
    )
    # exclude_defaults avoids pinning today's field defaults (api_style,
    # reasoning_field_name, empty project_id/region, extra_headers) into config.toml.
    payload = provider.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    failures = await orchestrator.upsert_field(
        "/providers", key_field="name", value=payload, reason=reason
    )
    if failures:
        for failure in failures:
            logger.error(
                "Failed to persist provider to config name=%s",
                provider.name,
                exc_info=failure,
            )
        return False
    return True


async def apply_console_base_url(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    console_base_url: str,
    *,
    reason: str = "onboarding",
) -> bool:
    failures = await orchestrator.set_field(
        "/console_base_url", console_base_url, reason=reason
    )
    if failures:
        for failure in failures:
            logger.error(
                "Failed to persist console_base_url to config", exc_info=failure
            )
        return False
    return True


async def apply_vibe_base_url(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    vibe_base_url: str,
    *,
    reason: str = "onboarding",
) -> bool:
    failures = await orchestrator.set_field(
        "/vibe_base_url", vibe_base_url, reason=reason
    )
    if failures:
        for failure in failures:
            logger.error("Failed to persist vibe_base_url to config", exc_info=failure)
        return False
    return True


@dataclass(frozen=True, slots=True)
class ProviderCredentialsPersistRequest:
    """One batch of provider-related config writes.

    ``console_base_url`` / ``vibe_base_url`` are ``None`` when the caller has
    no drift to persist for that field — the default persister leaves them
    untouched rather than writing the current value back.
    """

    provider: ProviderConfig
    console_base_url: str | None = None
    vibe_base_url: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderCredentialsPersistResult:
    """Per-field outcome of a batched persist call.

    ``None`` means "not requested" (caller passed ``None`` on the request);
    ``True``/``False`` means "attempted, succeeded/failed".
    """

    provider: bool
    console_base_url: bool | None = None
    vibe_base_url: bool | None = None

    @property
    def all_requested_succeeded(self) -> bool:
        return (
            self.provider
            and self.console_base_url is not False
            and self.vibe_base_url is not False
        )

    def first_failure(self) -> str | None:
        if not self.provider:
            return "provider"
        if self.console_base_url is False:
            return "console_base_url"
        if self.vibe_base_url is False:
            return "vibe_base_url"
        return None


def persist_provider_to_config(provider: ProviderConfig) -> bool:
    """Sync wrapper around ``apply_provider_to_config`` for legacy callers.

    Production code should prefer :func:`persist_provider_credentials`, which
    batches multiple field writes against a single orchestrator.
    """
    orchestrator = run_sync(build_default_orchestrator())
    return run_sync(apply_provider_to_config(orchestrator, provider))


async def persist_provider_credentials(
    request: ProviderCredentialsPersistRequest, *, reason: str = "onboarding"
) -> ProviderCredentialsPersistResult:
    """Persist provider + optional console/vibe URLs against a single orchestrator.

    Writes run sequentially against one orchestrator instance so we don't pay
    three separate config-build round-trips. Partial failure is reported per
    field so callers can tell the user which pieces of state did/didn't land.
    """
    orchestrator = await build_default_orchestrator()
    provider_ok = await apply_provider_to_config(
        orchestrator, request.provider, reason=reason
    )
    console_ok: bool | None = None
    if request.console_base_url is not None:
        console_ok = await apply_console_base_url(
            orchestrator, request.console_base_url, reason=reason
        )
    vibe_ok: bool | None = None
    if request.vibe_base_url is not None:
        vibe_ok = await apply_vibe_base_url(
            orchestrator, request.vibe_base_url, reason=reason
        )
    return ProviderCredentialsPersistResult(
        provider=provider_ok, console_base_url=console_ok, vibe_base_url=vibe_ok
    )


def persist_api_key(
    provider: ProviderConfig,
    api_key: str,
    *,
    launch_context: LaunchContext | None = None,
    custom_domain: bool = False,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    persist_cli_auth_mechanism: bool = True,
) -> str:
    """Store ``api_key`` in the keyring, else in ``$VIBE_HOME/.env``.

    Never writes the process environment: credential resolution reads the
    stores, so every connection of the process uses the new key at its next
    model call. Commands get it at once (``child_process_environ``), as when
    this wrote the process environment, unless the shell exports the
    variable.
    """
    env_key = provider.api_key_env_var
    if not env_key:
        return "env_var_error:<empty>"
    if not _is_env_var_name(env_key):
        return f"env_var_error:{env_key}"
    release_process_api_key(env_key)
    try:
        set_api_key_in_keyring(env_key, api_key)
    except KeyringError:
        try:
            _save_api_key_to_env_file(env_key, api_key)
        except (OSError, ValueError) as err:
            # Nothing persisted, so the key lasts as long as this process;
            # /status reports it as the process environment.
            hold_process_api_key(env_key, api_key)
            return f"save_error:{err}"
        note_api_key_saved_to_env_file(env_key)
    else:
        note_api_key_saved_to_keyring(env_key, api_key)
        # The key is safely stored in the keyring; drop any stale plaintext copy.
        try:
            removed_env_file = _remove_api_key_from_env_file(env_key)
        except (OSError, ValueError) as err:
            logger.error(
                "Failed to remove stale plaintext API key from env file", exc_info=err
            )
            # Resolution reads .env before the keyring: hold the new key so the
            # stale copy does not shadow it in this process.
            hold_process_api_key(env_key, api_key)
        else:
            if not removed_env_file and _is_non_regular_or_unstatable_env_file():
                # Cleanup intentionally skipped a symlink/non-regular .env (or
                # could not stat it): hold the new key so a stale copy read
                # through a symlinked .env does not shadow it in this process.
                hold_process_api_key(env_key, api_key)
    if provider.backend == Backend.MISTRAL:
        is_first_party_mistral_key = (
            not provider.api_key_env_var
            or provider.api_key_env_var == "MISTRAL_API_KEY"
        )
        if is_first_party_mistral_key:
            clear_api_key_scope_if_different(api_key_principal(api_key))
        if is_first_party_mistral_key and persist_cli_auth_mechanism:
            # Persist the user's explicit choice of API-key authentication for
            # first-party Mistral so restarts and rollout-flag flips keep it.
            # Custom-env-var gateways, third-party providers, and non-CLI
            # connections remain independent.
            try:
                write_persisted_auth_mechanism(AuthMechanism.API_KEY)
            except OSError as err:
                logger.warning(
                    "Could not persist API-key authentication mechanism: %s", err
                )
        try:
            config_orchestrator = orchestrator or run_sync(build_default_orchestrator())
            telemetry = TelemetryClient(
                config_getter=lambda: config_orchestrator.config,
                launch_context=launch_context,
                credentials=(
                    (
                        lambda env_var: ApiKeyPlatformCredentialProvider(
                            env_var, bypass_oidc=True, mechanism_source="explicit"
                        )
                    )
                    if is_first_party_mistral_key
                    else None
                ),
            )
            telemetry.send_onboarding_api_key_added(custom_domain=custom_domain)
        except Exception:
            pass
    return "completed"


def load_api_key(provider: ProviderConfig, api_key: str) -> str:
    """Make a key another process already stored usable in this one.

    Nothing is written: writing the keyring again from several processes at
    once can fail and fall back to a plaintext copy in the ``.env`` file, and
    the process environment would reach every connection and command of the
    process. The key is held in this process's memory instead
    (``hold_process_api_key``) until setup stores or removes it again; a key
    the parent environment exports keeps priority over it. Commands started
    after it get it (``child_process_environ``). Returns the same outcomes as
    ``persist_api_key``.
    """
    env_key = provider.api_key_env_var
    if not env_key:
        return "env_var_error:<empty>"
    if not _is_env_var_name(env_key):
        return f"env_var_error:{env_key}"
    hold_process_api_key(env_key, api_key)
    return "completed"


def _is_env_var_name(name: str) -> bool:
    """Whether ``name`` can name an environment variable, as ``os.putenv``
    requires: commands and other tools read the key under that name.
    """
    return "=" not in name and "\0" not in name


def remove_stored_api_key(
    env_key: str, *, ignore_keyring_errors_on_skip_flag: bool = False
) -> bool:
    """Remove ``env_key`` from OS keyring and ``$VIBE_HOME/.env``, and forget
    the copies setup keeps in this process (the key it holds, and the copies
    for children). Never writes the process
    environment: a key the parent shell exports stays, as it is the user's.

    When ``ignore_keyring_errors_on_skip_flag`` is ``True`` (sign-out only) and
    ``VIBE_SKIP_KEYRING_SIGN_OUT`` is set, keyring deletion is still attempted
    first; only a failed keyring delete is downgraded to a warning so local
    sign-out can finish when the OS keyring stays inaccessible.

    Returns ``True`` when at least one copy (keyring, ``.env``, or the one
    setup held in this process) was removed: a held key is the active
    credential, so forgetting it signs out.
    """
    if not env_key:
        raise ValueError("Cannot remove API key without an environment variable name")
    keyring_error: KeyringError | None = None
    removed_keyring = False
    keyring_disabled = is_keyring_disabled()

    try:
        delete_api_key_from_keyring(env_key)
    except (NoKeyringError, PasswordDeleteError):
        # No keyring backend, or nothing stored to remove: both are no-ops for sign-out.
        pass
    except KeyringError as exc:
        if ignore_keyring_errors_on_skip_flag and is_keyring_sign_out_skipped():
            logger.warning(
                "Could not remove %s from OS keyring during sign-out; "
                "continuing because %s is set. The keyring copy was not "
                "removed and will sign you back in once the keyring works "
                "again; delete it manually in %s.",
                env_key,
                SKIP_KEYRING_SIGN_OUT_ENV_VAR,
                format_keyring_manual_delete_hint(
                    API_KEY_KEYRING_SERVICE,
                    legacy_services=LEGACY_API_KEY_KEYRING_SERVICES,
                    platform=sys.platform,
                    windows=is_windows(),
                ),
            )
            forget_api_key_in_keyring_cache(env_key)
        else:
            # Deletion was attempted but failed: still clear the other copies, then
            # surface the failure so sign-out does not look successful while the
            # credential is still in the keyring.
            keyring_error = exc
    else:
        removed_keyring = not keyring_disabled
    # Even when ``.env`` below cannot be read: the keyring no longer holds it.
    forget_keyring_api_key_for_children(env_key)

    removed_env_file = _remove_api_key_from_env_file(env_key)
    released_held = release_process_api_key(env_key)
    if keyring_error is not None:
        raise keyring_error
    return removed_keyring or removed_env_file or released_held


def remove_api_key(
    provider: ProviderConfig, *, ignore_keyring_errors_on_skip_flag: bool = False
) -> None:
    remove_stored_api_key(
        provider.api_key_env_var,
        ignore_keyring_errors_on_skip_flag=ignore_keyring_errors_on_skip_flag,
    )
