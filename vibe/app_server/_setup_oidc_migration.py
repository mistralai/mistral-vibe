"""Migration API-key cleanup, rollback, and tenant listing/selection for ``SetupOidcHandler``."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import hmac
import os
from typing import TYPE_CHECKING, Literal, cast

from pydantic import Field

from vibe.app_server._connection_protocol import CliAuthMechanism
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import ProtocolErrorCode, RuntimeSnapshot
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    AuthMechanismSource,
    ResolvedAuthMechanism,
    clear_persisted_auth_mechanism,
    read_persisted_auth_mechanism_with_source,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_config import OidcError

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_service import OidcService

type StoredApiKeyRemoval = Literal[
    "removed", "account_mismatch", "unverified", "failed", "skipped"
]


class OidcTenantRef(ProtocolModel):
    organization_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    workspace_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class OidcTenantOptionView(ProtocolModel):
    organization_id: str
    organization_name: str
    workspace_id: str
    workspace_name: str


class OidcListTenantsResponse(ProtocolModel):
    tenants: list[OidcTenantOptionView]
    current: OidcTenantRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    suggested: OidcTenantRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    env_override: OidcTenantRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class OidcSelectTenantParams(ProtocolModel):
    organization_id: str = ""
    workspace_id: str = ""
    attempt_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    session_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class OidcSelectTenantResponse(ProtocolModel):
    organization_id: str
    workspace_id: str
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stored_api_key_removal: StoredApiKeyRemoval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    shell_api_key_preserved: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    runtime: RuntimeSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


@dataclass(slots=True)
class MigrationAttemptState:
    """All per-attempt migration and shell-key tracking for one in-flight OIDC sign-in."""

    attempt_id: str
    armed: bool = False
    defer_cleanup: bool = False
    disarmed: bool = False
    expected_customer_id: str | None = None
    expected_organization_id: str | None = None
    expected_workspace_id: str | None = None
    is_process_env: bool = False
    prior_auth_mechanism: ResolvedAuthMechanism | None = None
    had_shell_api_key: bool = False
    client_environ: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class CleanedUpMigration:
    """Cached cleanup outcome for idempotent polls of a finished attempt."""

    attempt_id: str
    removal: StoredApiKeyRemoval | None
    shell_api_key_preserved: bool
    bound: AuthMechanism | None


async def verify_migration_account_ownership(
    expected_customer_id: str | None,
    fetch_oidc_customer_id: Callable[[], Awaitable[str | None]] | None,
) -> Literal["match", "account_mismatch", "unverified"]:
    expected = (expected_customer_id or "").strip()
    if not expected or fetch_oidc_customer_id is None:
        logger.warning(
            "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
            "account ownership could not be verified"
        )
        return "unverified"
    try:
        actual_raw = await fetch_oidc_customer_id()
    except Exception as exc:
        logger.warning(
            "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
            "failed to verify OIDC account (%s)",
            type(exc).__name__,
        )
        return "unverified"
    actual = (actual_raw or "").strip()
    if not actual:
        logger.warning(
            "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
            "OIDC account-context returned no customer_id"
        )
        return "unverified"
    if actual != expected:
        logger.warning(
            "Skipping local MISTRAL_API_KEY removal after OIDC migration: "
            "signed-in OIDC account does not match API key customer_id"
        )
        return "account_mismatch"
    return "match"


def stored_keys_match_process_env(
    env_var: str, *, environ: Mapping[str, str] | None = None
) -> bool:
    """Whether at least one local stored key exists and every present stored
    copy matches the active shell ``env_var`` value.
    """
    from keyring.errors import KeyringError

    from vibe.utils.api_keys import env_file_value, environment_api_key
    from vibe.utils.keyring import probe_api_key_from_keyring

    shell_value = (
        (environ.get(env_var) or None)
        if environ is not None and environ is not os.environ
        else environment_api_key(env_var)
    )
    if not shell_value:
        return False
    env_val = env_file_value(env_var)
    try:
        keyring_val = probe_api_key_from_keyring(env_var)
    except KeyringError:
        return False
    present = [value for value in (env_val, keyring_val) if value is not None]
    if not present:
        return False
    shell_bytes = shell_value.encode("utf-8", "surrogateescape")
    return all(
        hmac.compare_digest(value.encode("utf-8", "surrogateescape"), shell_bytes)
        for value in present
    )


def shell_api_key_preserved(
    state: MigrationAttemptState | None, attempt_id: str
) -> bool:
    if state is None or state.attempt_id != attempt_id or not state.had_shell_api_key:
        return False
    record = read_persisted_auth_mechanism_with_source()
    return (
        record is not None
        and record.mechanism is AuthMechanism.OIDC
        and record.ignore_shell_api_key
    )


async def cleanup_migrated_api_key(
    *,
    bound: AuthMechanism | None,
    expected_customer_id: str | None,
    fetch_oidc_customer_id: Callable[[], Awaitable[str | None]] | None,
    on_api_key_migrated: Callable[[str | None], None] | None,
    is_process_env: bool = False,
    had_shell_api_key: bool = False,
    client_environ: Mapping[str, str] | None = None,
) -> tuple[StoredApiKeyRemoval | None, bool]:
    """Remove the old local stored ``MISTRAL_API_KEY`` after OIDC migration."""
    if bound is not AuthMechanism.OIDC:
        return None, False
    persisted = read_persisted_auth_mechanism_with_source()
    if persisted is None or persisted.mechanism is not AuthMechanism.OIDC:
        return "failed", False
    shell_preserved = persisted.ignore_shell_api_key and had_shell_api_key

    from keyring.errors import KeyringError

    from vibe.core.config._defaults import DEFAULT_MISTRAL_API_ENV_KEY
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
    from vibe.setup.auth.api_key_persistence import (
        has_unremovable_env_file_api_key,
        remove_stored_api_key,
    )
    from vibe.setup.auth.whoami import (
        clear_all_cached_whoami,
        clear_api_key_scope,
        clear_cached_whoami,
    )

    env_var = DEFAULT_MISTRAL_API_ENV_KEY
    should_remove = (
        await asyncio.to_thread(
            stored_keys_match_process_env, env_var, environ=client_environ
        )
        if is_process_env
        else True
    )
    if should_remove or bool((expected_customer_id or "").strip()):
        ownership = await verify_migration_account_ownership(
            expected_customer_id, fetch_oidc_customer_id
        )
        if ownership != "match":
            return ownership, shell_preserved

    old_principal: str | None = None
    try:
        old_principal = await asyncio.to_thread(
            ApiKeyPlatformCredentialProvider(env_var, bypass_oidc=True).cached_principal
        )
    except Exception as exc:
        logger.warning(
            "Could not resolve legacy %s principal after OIDC migration (%s)",
            env_var,
            type(exc).__name__,
        )
    removal: StoredApiKeyRemoval | None = None
    if should_remove:
        try:
            removed = await asyncio.to_thread(remove_stored_api_key, env_var)
        except (KeyringError, OSError, ValueError) as exc:
            logger.warning(
                "Could not remove legacy stored %s after OIDC migration (%s)",
                env_var,
                type(exc).__name__,
            )
            return "failed", shell_preserved
        env_file_still_has_key = await asyncio.to_thread(
            has_unremovable_env_file_api_key, env_var
        )
        removal = "removed" if (removed and not env_file_still_has_key) else "skipped"
    try:
        if old_principal is not None:
            await asyncio.to_thread(clear_cached_whoami, old_principal)
            if removal == "removed":
                await asyncio.to_thread(clear_api_key_scope, old_principal)
        else:
            await asyncio.to_thread(clear_all_cached_whoami)
    except Exception as exc:
        logger.warning(
            "Could not clear cached whoami after OIDC migration (%s)",
            type(exc).__name__,
        )
    if on_api_key_migrated is not None:
        try:
            on_api_key_migrated(old_principal)
        except Exception:
            pass
    return removal, shell_preserved


async def restore_auth_mechanism_after_mismatch(
    *, prior_auth_mechanism: ResolvedAuthMechanism | None, is_process_env: bool
) -> None:
    """Restore ``auth_mechanism.json`` so a rolled-back migration never
    leaves the CLI persisted in OIDC mode on the wrong organization.
    """
    try:
        if (
            prior_auth_mechanism is not None
            and prior_auth_mechanism.mechanism is AuthMechanism.API_KEY
        ):
            await asyncio.to_thread(
                write_persisted_auth_mechanism,
                AuthMechanism.API_KEY,
                source=prior_auth_mechanism.source,
            )
        elif not is_process_env:
            await asyncio.to_thread(
                write_persisted_auth_mechanism,
                AuthMechanism.API_KEY,
                source=AuthMechanismSource.INFERRED,
            )
        else:
            await asyncio.to_thread(clear_persisted_auth_mechanism)
    except OSError as exc:
        logger.warning(
            "Could not restore auth_mechanism.json after OIDC account mismatch (%s)",
            type(exc).__name__,
        )


async def clear_mismatched_oidc_session(
    service: OidcService | None, on_credentials_changed: Callable[[], None] | None
) -> None:
    """Remove newly stored OIDC tokens and invalidate caches after a confirmed
    migration ``account_mismatch``, keeping the active attempt record intact.
    """
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        clear_default_cli_tenant_resolver,
    )
    from vibe.setup.auth._oidc_credentials import (
        bump_oidc_slot_generation,
        is_oidc_storage_disabled,
    )

    try:
        storage_disabled = is_oidc_storage_disabled()
        if service is not None and not storage_disabled:
            clear_session = getattr(service, "clear_session", None)
            if callable(clear_session):
                await cast(Callable[..., Awaitable[bool]], clear_session)(
                    require_flag=False, cancel_attempt=False
                )
                return
            bump_oidc_slot_generation()
            clear_default_cli_tenant_resolver()
            clear = getattr(service, "clear", None)
            if callable(clear):
                await cast(Callable[[], Awaitable[None]], clear)()
                return
        else:
            bump_oidc_slot_generation()
            clear_default_cli_tenant_resolver()
    except Exception as exc:
        logger.warning(
            "Could not clear mismatched OIDC session after migration rollback (%s)",
            type(exc).__name__,
        )
        bump_oidc_slot_generation()
        clear_default_cli_tenant_resolver()
    if on_credentials_changed is not None:
        try:
            on_credentials_changed()
        except Exception:
            pass


async def list_oidc_tenants_response(
    service: OidcService, migration: MigrationAttemptState | None
) -> OidcListTenantsResponse:
    from vibe.setup.auth._oidc_tenant import (
        OidcUnauthorized,
        TenantSelection,
        list_oidc_tenants,
    )

    tokens = await service.access_tokens(require_fresh_id_token=True)
    try:
        options = await list_oidc_tenants(
            tokens.audience, tokens.id_token.get_secret_value()
        )
    except OidcUnauthorized:
        tokens = await service.access_tokens(
            force_refresh=True, require_fresh_id_token=True
        )
        options = await list_oidc_tenants(
            tokens.audience, tokens.id_token.get_secret_value()
        )

    current: OidcTenantRef | None = None
    if tokens.tenant is not None and tokens.tenant.organization_id:
        current = OidcTenantRef(
            organization_id=tokens.tenant.organization_id,
            workspace_id=tokens.tenant.workspace_id or None,
        )
    suggested: OidcTenantRef | None = None
    if migration is not None and (
        migration.expected_organization_id or migration.expected_workspace_id
    ):
        suggested = OidcTenantRef(
            organization_id=migration.expected_organization_id,
            workspace_id=migration.expected_workspace_id,
        )
    selection = TenantSelection.from_env()
    env_override: OidcTenantRef | None = None
    if selection.organization_id or selection.workspace_id:
        env_override = OidcTenantRef(
            organization_id=selection.organization_id or None,
            workspace_id=selection.workspace_id or None,
        )
    return OidcListTenantsResponse(
        tenants=[
            OidcTenantOptionView(
                organization_id=opt.organization_id,
                organization_name=opt.organization_name,
                workspace_id=opt.workspace_id,
                workspace_name=opt.workspace_name,
            )
            for opt in options
        ],
        current=current,
        suggested=suggested,
        env_override=env_override,
    )


def validate_select_tenant_params(params: OidcSelectTenantParams) -> tuple[str, str]:
    if params.attempt_id is not None and params.session_id is not None:
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "attemptId and sessionId cannot both be set",
        )
    org_id = params.organization_id.strip()
    ws_id = params.workspace_id.strip()
    if bool(org_id) != bool(ws_id):
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "organizationId and workspaceId must both be set or both empty",
        )
    if not org_id and params.attempt_id is None:
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "organizationId and workspaceId are required",
        )
    return org_id, ws_id


async def persist_selected_oidc_tenant(
    service: OidcService,
    params: OidcSelectTenantParams,
    on_credentials_changed: Callable[[], None] | None,
    *,
    expected_tokens: OidcTokens | None = None,
    on_tokens_replaced: Callable[[OidcTokens], None] | None = None,
    on_tenant_persisted: Callable[[OidcTokens, StoredOidcTenant, int], None]
    | None = None,
) -> tuple[str, str]:
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        clear_default_cli_tenant_resolver,
        default_cli_tenant_resolver,
        principal_for_tokens,
    )
    from vibe.setup.auth._oidc_credentials import (
        OidcCredentialStore,
        OidcTenant as StoredOidcTenant,
        oidc_session_generation,
    )
    from vibe.setup.auth.whoami import clear_cached_whoami

    org_id, ws_id = validate_select_tenant_params(params)
    if params.session_id is not None:
        from vibe.setup.auth._oidc_tenant import (
            ORGANIZATION_ENV,
            WORKSPACE_ENV,
            TenantSelection,
        )

        env_selection = TenantSelection.from_env()
        env_vars = [
            name
            for name, value in (
                (ORGANIZATION_ENV, env_selection.organization_id),
                (WORKSPACE_ENV, env_selection.workspace_id),
            )
            if value
        ]
        if env_vars:
            names = " and ".join(env_vars)
            if len(env_vars) > 1:
                detail = f"{names} are set and override /org. Unset them first."
            else:
                detail = f"{names} is set and overrides /org. Unset it first."
            raise RequestFailure(ProtocolErrorCode.CONFLICT, detail)

    store: OidcCredentialStore = (
        getattr(service, "store", None) or OidcCredentialStore()
    )
    tokens = await store.reload()
    if tokens is None:
        raise OidcError("OIDC re-login required: no stored credentials")
    client = getattr(service, "client", None)
    if client is not None and not tokens.matches(client.config):
        raise OidcError("OIDC re-login required: credential configuration changed")
    if expected_tokens is not None and not tokens.same_session(expected_tokens):
        raise OidcError("OIDC session changed; retry sign-in")

    if org_id:
        audience = tokens.audience or (
            client.config.audience if client is not None else ""
        )
        old_principal = principal_for_tokens(
            tokens, default_cli_tenant_resolver(), audience=audience
        )
        persisted_tenant = StoredOidcTenant(
            selection="", organization_id=org_id, workspace_id=ws_id
        )

        def _persist() -> tuple[bool, int]:
            ok = store.save_tenant(
                tokens, persisted_tenant, bump_session_generation=True
            )
            return ok, oidc_session_generation()

        save_task = asyncio.create_task(asyncio.to_thread(_persist))
        try:
            saved, persisted_generation = await asyncio.shield(save_task)
        except asyncio.CancelledError:
            saved, persisted_generation = await save_task
            if saved and on_tenant_persisted is not None:
                on_tenant_persisted(tokens, persisted_tenant, persisted_generation)
            raise
        if not saved:
            raise OidcError("OIDC session changed; retry sign-in")
        if on_tenant_persisted is not None:
            on_tenant_persisted(tokens, persisted_tenant, persisted_generation)
        clear_default_cli_tenant_resolver()
        if on_tokens_replaced is not None:
            on_tokens_replaced(tokens)
        elif on_credentials_changed is not None:
            on_credentials_changed()
        if old_principal is not None:
            await asyncio.to_thread(clear_cached_whoami, old_principal)
    return org_id, ws_id


async def rollback_persisted_oidc_tenant(
    service: OidcService,
    previous_tokens: OidcTokens,
    *,
    expected_generation: int,
    persisted_tenant: StoredOidcTenant | None = None,
    on_credentials_changed: Callable[[], None] | None,
    on_tokens_replaced: Callable[[OidcTokens], None] | None = None,
) -> bool:
    """Restore ``previous_tokens.tenant`` when an in-session switch fails after persist."""
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        clear_default_cli_tenant_resolver,
        default_cli_tenant_resolver,
        principal_for_tokens,
    )
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore
    from vibe.setup.auth.whoami import clear_cached_whoami

    store: OidcCredentialStore = (
        getattr(service, "store", None) or OidcCredentialStore()
    )
    current = await store.reload()
    if (
        current is None
        or not current.same_session(previous_tokens)
        or current.tenant == previous_tokens.tenant
        or (persisted_tenant is not None and current.tenant != persisted_tenant)
    ):
        return False
    client = getattr(service, "client", None)
    audience = current.audience or (
        client.config.audience if client is not None else ""
    )
    failed_principal = principal_for_tokens(
        current, default_cli_tenant_resolver(), audience=audience
    )
    restored = await asyncio.to_thread(
        store.save_tenant,
        previous_tokens,
        previous_tokens.tenant,
        expected_generation=expected_generation,
        expected_tenant=persisted_tenant,
        bump_session_generation=True,
    )
    if not restored:
        return False
    clear_default_cli_tenant_resolver()
    if on_tokens_replaced is not None:
        on_tokens_replaced(current)
    elif on_credentials_changed is not None:
        on_credentials_changed()
    if failed_principal is not None:
        await asyncio.to_thread(clear_cached_whoami, failed_principal)
    return True
