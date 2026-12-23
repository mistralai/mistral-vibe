from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from vibe.app_server._billing import (
    BillingGateway,
    BillingRead,
    SubscriptionResult,
    default_billing_gateway,
)
from vibe.app_server.models import (
    AccountAction,
    AccountActionKind,
    AccountApiKeyView,
    AccountBudgetView,
    AccountBudgetWindowView,
    AccountPlanKind,
    AccountPlanView,
    AccountStatus,
    AccountView,
    OidcRecoveryKind,
)
from vibe.app_server.provider_auth import ProviderCredentialSourceKind
from vibe.core.config import DEFAULT_VIBE_BASE_URL, VibeConfigSchema
from vibe.core.config._self_hosted import skips_console_reads
from vibe.core.config._vibe_base_url import resolve_vibe_base_url
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.platform_auth import (
    PlatformCredentialFactory,
    PlatformCredentialProvider,
    PlatformCredentialSnapshot,
)
from vibe.core.platform_auth._mistral import (
    MistralCredentials,
    is_cli_oidc_sign_in_expired,
    mistral_credentials,
    resolve_snapshot,
)
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.setup.auth.api_key_persistence import (
    apply_provider_to_config,
    apply_vibe_base_url,
)
from vibe.setup.auth.whoami import (
    NO_PLAN_DATA,
    UNKNOWN_API_KEY_SCOPE,
    AccountGateway,
    AccountGatewayForbidden,
    AccountGatewayUnauthorized,
    AccountGatewayUnavailable,
    ApiKeyScopeClassification,
    HttpAccountGateway,
    WhoAmIResult,
    _sanitize_tenant_url,
    credential_principal,
    derive_user_plan,
    fetch_whoami,
    load_api_key_scope,
    load_cached_whoami,
    load_stale_whoami_api_key_scope,
    store_api_key_scope,
    store_cached_whoami,
)
from vibe.utils.session_environment import current_session_environment

if TYPE_CHECKING:
    from vibe.core.config import ProviderConfig
    from vibe.core.identity import IdentityGateway
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth._oidc_migration import (
        OidcMigrationEligibility,
        OidcMigrationMode,
    )

# Re-exports for existing callers (server.py, _resources.py, tests) that used to
# import these names from ``vibe.app_server._account``. Keeping the alias avoids
# a bigger import churn; the canonical location is ``vibe.setup.auth.whoami``.
__all__ = [
    "AccountController",
    "AccountGateway",
    "AccountGatewayForbidden",
    "AccountGatewayUnauthorized",
    "AccountGatewayUnavailable",
    "AccountHost",
    "HttpAccountGateway",
    "WhoAmIResult",
    "fetch_whoami",
    "reconcile_tenant_domains",
]


def _client_environ() -> Mapping[str, str] | None:
    """Where the OIDC migration reads its override and CI variables: the
    calling client's environment on a shared server, else the process's
    (``None``).
    """
    environment = current_session_environment()
    return None if environment is None else environment.vars


# How long an account read waits for billing once /whoami has answered.
_BILLING_GRACE_SECONDS = 2.0
# The one budget window the clients show; Billing's other windows are left out.
_WEEK_WINDOW = "week"
# Vibe keys read the chat plan; billing names the same plans.
_CHAT_PLAN_TITLES = {
    "FREE": "Free",
    "INDIVIDUAL": "Pro",
    "MAX": "Max",
    "EDU": "Student",
    "TEAM": "Team",
}
_RECONCILE_REASON = "tenant-domain-reconcile"
# Fallback when an older backend omits api_key_scope on /api/vibe/whoami.
_KEY_SCOPES = {
    AccountPlanKind.API: "workspace",
    AccountPlanKind.CHAT: "vibe",
    AccountPlanKind.MISTRAL_CODE: "codestral",
}
_KEY_PREVIEW_SUFFIX_CHARS = 4
# Never reveal more than a quarter of the secret: no suffix on shorter keys.
_KEY_PREVIEW_MIN_KEY_LEN = 4 * _KEY_PREVIEW_SUFFIX_CHARS
_UPGRADE_PLANS_URL = (
    "https://admin.mistral.ai/subscriptions/upgrade/plans"
    "?return_to=https%3A%2F%2Fchat.mistral.ai"
)


@dataclass(frozen=True, slots=True)
class _TenantDomainUpdate:
    provider_name: str
    whoami: WhoAmIResult


async def reconcile_tenant_domains(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    whoami: WhoAmIResult,
    *,
    provider_name: str,
) -> None:
    """Heal config.toml with any tenant URLs from /whoami that differ from
    what's currently persisted. Safe to call every whoami fetch — no-ops when
    the response has no ``domains`` field or when values already match.

    Covers two cases:
    - Onboarding whoami failed → next startup fetches it and self-heals.
    - Tenant admin changes URLs → next runtime whoami picks up the drift.

    A provider with ``preserve_api_base = true`` opts out of the ``api_base``
    heal: its configured base is kept verbatim (split-horizon deployments
    where the CLI reaches the API through a proxy). The ``vibe_base`` heal is
    unaffected.
    """
    if whoami.api_base is None and whoami.vibe_base is None:
        return
    current = orchestrator.config

    provider = next(
        (
            candidate
            for candidate in current.providers
            if candidate.name == provider_name and candidate.backend is Backend.MISTRAL
        ),
        None,
    )
    if whoami.api_base and provider is not None and not provider.preserve_api_base:
        sanitized_api = _sanitize_tenant_url(whoami.api_base, field="api_base")
        if sanitized_api is not None:
            desired_api_base = f"{sanitized_api}/v1"
            if provider.api_base != desired_api_base:
                await apply_provider_to_config(
                    orchestrator,
                    provider.model_copy(update={"api_base": desired_api_base}),
                    reason=_RECONCILE_REASON,
                )

    if whoami.vibe_base:
        sanitized_chat = _sanitize_tenant_url(whoami.vibe_base, field="vibe_base")
        if sanitized_chat is not None and current.vibe_base_url != sanitized_chat:
            await apply_vibe_base_url(
                orchestrator, sanitized_chat, reason=_RECONCILE_REASON
            )


@dataclass(frozen=True, slots=True)
class _Plan:
    kind: AccountPlanKind
    name: str
    prompt_switching_to_pro_plan: bool
    has_paid_vibe_entitlement: bool

    @classmethod
    def from_result(cls, result: WhoAmIResult) -> _Plan:
        return cls(
            kind=result.plan_type,
            name=result.plan_name.strip(),
            prompt_switching_to_pro_plan=result.prompt_switching_to_pro_plan,
            has_paid_vibe_entitlement=result.has_paid_vibe_entitlement,
        )

    @property
    def normalized_name(self) -> str:
        return self.name.upper()

    @property
    def user_plan(self) -> str | None:
        return derive_user_plan(
            WhoAmIResult(
                plan_type=self.kind,
                plan_name=self.name,
                prompt_switching_to_pro_plan=self.prompt_switching_to_pro_plan,
            )
        )

    def title(self, subscription: SubscriptionResult | None = None) -> str | None:
        name = self.normalized_name
        match self.kind:
            case AccountPlanKind.CHAT:
                return _chat_title(name, subscription)
            case AccountPlanKind.API:
                return ("Free" if "FREE" in name else "Pay-as-you-go") if name else None
            case AccountPlanKind.MISTRAL_CODE:
                return {"F": "Mistral Code Free", "E": "Mistral Code Enterprise"}.get(
                    name
                )
            case _:
                return None

    @property
    def offers_upgrade(self) -> bool:
        if self.has_paid_vibe_entitlement:
            return False
        return (
            self.kind is AccountPlanKind.API
            or (self.kind is AccountPlanKind.CHAT and self.normalized_name == "FREE")
            or (
                self.kind is AccountPlanKind.MISTRAL_CODE
                and self.normalized_name == "F"
            )
        )

    @property
    def rate_limit_upgrade_available(self) -> bool:
        return self.kind is AccountPlanKind.API or (
            self.kind is AccountPlanKind.MISTRAL_CODE and self.normalized_name == "F"
        )


class AccountHost(Protocol):
    """What ``AccountController`` needs of its session. ``AgentLoop`` satisfies
    it as it stands, so the legacy construction is unchanged and the Unified
    backend reaches this same controller through a small shim instead of a
    second copy of the status ladder.

    ``config`` and ``config_orchestrator`` are declared read-only because
    ``AgentLoop`` exposes them as properties; a mutable-attribute Protocol would
    reject it. The Protocol is enforced rather than cast: reaching for a further
    ``AgentLoop`` member inside the controller has to fail the type check, not
    the Unified path at runtime.
    """

    @property
    def config(self) -> VibeConfigSchema: ...

    @property
    def config_orchestrator(self) -> ConfigOrchestrator[VibeConfigSchema]: ...

    def set_user_plan(self, user_plan: str | None) -> None: ...

    def peek_account_whoami(
        self, *, console_base_url: str, principal: str
    ) -> WhoAmIResult | None: ...

    def peek_oidc_recovery_eligibility(
        self, *, principal: str
    ) -> OidcRecoveryKind | None: ...

    def record_oidc_recovery_eligibility(
        self, *, principal: str | None, recovery: OidcRecoveryKind | None
    ) -> None: ...

    async def apply_account_whoami(
        self, *, console_base_url: str, principal: str | None, whoami: WhoAmIResult
    ) -> None: ...

    async def clear_account_whoami(self, *, principal: str | None) -> None: ...

    async def mark_account_without_plan(self) -> None:
        """Report no plan (``NO_PLAN_DATA``) for a server with no account to
        read, keeping the user and tenant the session already knows.
        """
        ...


class AccountController:
    def __init__(
        self,
        agent_loop: AccountHost,
        gateway: AccountGateway | None = None,
        *,
        billing_gateway: BillingGateway | None = None,
        credentials: PlatformCredentialFactory | None = None,
        client_entrypoint: Callable[[], str | None] | None = None,
        identity_cache: IdentityCache | None = None,
        identity_gateway: IdentityGateway | None = None,
    ) -> None:
        self._agent_loop = agent_loop
        self._gateway = gateway or HttpAccountGateway()
        self._billing_gateway = billing_gateway or default_billing_gateway()
        self._credentials = credentials
        self._client_entrypoint = client_entrypoint
        self._identity_cache = identity_cache
        self._identity_gateway = identity_gateway
        self._lock = asyncio.Lock()
        self._initial_forced_read_done = False

    async def read(self) -> AccountView:
        async with self._lock:
            tenant_update, view = await self._read()
        # Reconcile outside the lock: config writes hit the filesystem and can
        # block, and they don't need the account lock's mutual exclusion.
        if tenant_update is not None:
            await reconcile_tenant_domains(
                self._agent_loop.config_orchestrator,
                tenant_update.whoami,
                provider_name=tenant_update.provider_name,
            )
        return view

    async def _read(self) -> tuple[_TenantDomainUpdate | None, AccountView]:
        runtime_config = self._agent_loop.config
        vibe_base_url = resolve_vibe_base_url(runtime_config)
        # Resolve a Mistral credential (prefers the active provider, else the
        # first configured Mistral provider). Runs in a thread because key
        # resolution can touch the keyring / filesystem.
        mistral = await asyncio.to_thread(
            mistral_credentials, runtime_config, self._credentials
        )
        if mistral is None:
            return None, await self._account_view_without_credentials(
                runtime_config, vibe_base_url=vibe_base_url
            )
        if skips_console_reads(runtime_config, mistral.credentials):
            # A self-hosted server serves no account or /v1/billing read. No
            # plan, so no plan UI, and a plan read before the session moved
            # gives way to none.
            logger.info("Account and billing not read on a self-hosted server")
            self._agent_loop.record_oidc_recovery_eligibility(
                principal=None, recovery=None
            )
            await self._agent_loop.mark_account_without_plan()
            return None, AccountView(status=AccountStatus.UNAVAILABLE)

        # Do NOT reset user_plan to None before the fetch. The experiments
        # init path may have already set it from a successful /whoami, and a
        # slow or failed account fetch here would clobber that value —
        # leaking null into telemetry for the rest of the session. Only the
        # success path below overwrites it.
        console_base_url = runtime_config.console_base_url
        principal = await credential_principal(mistral.credentials, console_base_url)
        api_key = await _api_key(mistral.credentials, console_base_url)
        # Billing runs beside /whoami so the plan title and budget add no round trip.
        # The budget only counts usage on the Mistral key: skip it for other models.
        with_budget = self._agent_loop.config.is_active_model_mistral()
        billing = asyncio.create_task(
            self._read_billing(
                mistral.provider.api_base, mistral.credentials, with_budget=with_budget
            )
        )
        try:
            return await self._read_plan(
                mistral, principal, api_key, billing, vibe_base_url
            )
        finally:
            billing.cancel()
            await asyncio.gather(billing, return_exceptions=True)

    async def _read_plan(
        self,
        mistral: MistralCredentials,
        principal: str | None,
        api_key: str | None,
        billing: asyncio.Task[BillingRead],
        vibe_base_url: str,
    ) -> tuple[_TenantDomainUpdate | None, AccountView]:
        upgrade = _account_action(AccountActionKind.UPGRADE_TO_PRO, vibe_base_url)
        console_base_url = self._agent_loop.config.console_base_url
        try:
            result = await self._gateway.read(
                base_url=console_base_url, credentials=mistral.credentials
            )
        except AccountGatewayForbidden:
            # HTTP 403 refuses the account/plan/RBAC request, not the
            # credential itself: keep the cached whoami intact and do not
            # prompt the user to re-authenticate.
            logger.warning("Account lookup refused with HTTP 403")
            return None, AccountView(status=AccountStatus.UNAVAILABLE)
        except AccountGatewayUnauthorized:
            # Read any cached whoami (or persisted key-scope classification, which
            # outlives the 6h whoami TTL and survives prior 401 clears) before
            # clearing whoami on 401 so recovery can verify legacy Vibe API-key
            # scope without retaining a stale plan.
            (
                metadata,
                recorded_recovery,
            ) = await self._prepare_unauthorized_recovery_evidence(
                console_base_url=console_base_url, principal=principal
            )
            # Clear stale cached whoami/plan now (which also awaits any in-flight
            # experiments init so GrowthBook rollout flags settle, matching the
            # 200 path before _is_oidc_migration_eligible), then evaluate and
            # record principal-keyed recovery eligibility for subsequent turn 401s.
            await self._agent_loop.clear_account_whoami(principal=principal)
            oidc_recovery = await self._oidc_recovery_for_unauthorized(
                config=self._agent_loop.config,
                provider=mistral.provider,
                credentials=mistral.credentials,
                cached_whoami=metadata,
                recorded_recovery=recorded_recovery,
            )
            self._agent_loop.record_oidc_recovery_eligibility(
                principal=principal, recovery=oidc_recovery
            )
            # Suppress the account UI entirely for a non-Mistral active model.
            # Otherwise offer no plan, since the user must fix the key, not buy
            # one; the rate-limit action still opens the key page.
            if not self._agent_loop.config.is_active_model_mistral():
                return None, AccountView(status=AccountStatus.UNAVAILABLE)
            return None, AccountView(
                status=AccountStatus.UNAUTHORIZED,
                rate_limit_action=upgrade,
                oidc_recovery=oidc_recovery,
            )
        except AccountGatewayUnavailable as exc:
            logger.warning(
                "Failed to fetch account status (%s)", type(exc).__name__, exc_info=exc
            )
            return None, AccountView(status=AccountStatus.UNAVAILABLE)

        # Warm the cross-session cache, and reconcile telemetry's plan fields
        # with this live result so user_plan and experiment_attributes never
        # diverge (the experiments path may have used a stale disk-cache hit).
        if principal is not None:
            store_cached_whoami(principal, result)
        await self._agent_loop.apply_account_whoami(
            console_base_url=console_base_url, principal=principal, whoami=result
        )

        # Evaluate OIDC migration eligibility before waiting on billing so
        # forced-mode prompts are never stalled behind slow billing reads.
        # Runs against the configured public Mistral SaaS provider even when
        # active_model is on another provider (e.g. a gateway or third-party
        # provider), so dual-configured users holding a stored Vibe API key can
        # still migrate it without disturbing their active non-Mistral provider.
        oidc_migration_mode = (
            await self._oidc_migration_mode(
                config=self._agent_loop.config, provider=mistral.provider, whoami=result
            )
            if api_key is not None
            else None
        )
        offer_oidc_migration = oidc_migration_mode is not None

        plan = _Plan.from_result(result)
        # Only a Vibe key's chat plan is the one billing describes. Forced
        # migration blocks the session until OIDC completes (which triggers a
        # fresh account read), so take an already-finished billing read without
        # waiting for the grace period.
        if plan.kind is not AccountPlanKind.CHAT:
            reads = BillingRead()
        elif oidc_migration_mode == "forced" and not self._initial_forced_read_done:
            self._initial_forced_read_done = True
            reads = _done_billing(billing)
        else:
            reads = await _settled(billing)
        plan_view = AccountPlanView(
            kind=plan.kind, name=plan.name, title=plan.title(reads.subscription)
        )
        api_key_view = (
            None
            if api_key is None
            else AccountApiKeyView(
                preview=_key_preview(api_key),
                scope=_api_key_display_scope(result, plan.kind),
                access_scope=(
                    "personal_and_shared"
                    if result.can_access_private_resources
                    else "shared_only"
                )
                if result.can_access_private_resources is not None
                else None,
            )
        )
        # The OIDC registration, not account-context, decides which hosts a
        # user token may reach: a dedicated api_base or vibe_base written to
        # config.toml would fail every request until the user edits it out.
        tenant_update = (
            None
            if api_key is None
            else _TenantDomainUpdate(provider_name=mistral.provider.name, whoami=result)
        )

        if not self._agent_loop.config.is_active_model_mistral():
            return tenant_update, AccountView(
                status=AccountStatus.UNAVAILABLE,
                plan=plan_view,
                api_key=api_key_view,
                offer_oidc_migration=offer_oidc_migration,
                oidc_migration_mode=oidc_migration_mode,
                organization_id=result.organization_id,
                organization_name=result.organization_name,
                workspace_id=result.workspace_id,
                workspace_name=result.workspace_name,
            )

        switch_key = _account_action(AccountActionKind.SWITCH_API_KEY, vibe_base_url)
        plan_offer: AccountAction | None = None
        if plan.prompt_switching_to_pro_plan:
            plan_offer = switch_key
        elif plan.offers_upgrade:
            plan_offer = _upgrade_offer(vibe_base_url)

        return tenant_update, AccountView(
            status=AccountStatus.READY,
            plan=plan_view,
            plan_offer=plan_offer,
            rate_limit_action=(upgrade if plan.rate_limit_upgrade_available else None),
            api_key=api_key_view,
            budget=_budget_view(reads),
            offer_oidc_migration=offer_oidc_migration,
            oidc_migration_mode=oidc_migration_mode,
            organization_id=result.organization_id,
            organization_name=result.organization_name,
            workspace_id=result.workspace_id,
            workspace_name=result.workspace_name,
        )

    async def _resolve_verified_whoami(
        self, console_base_url: str, credentials: PlatformCredentialProvider
    ) -> WhoAmIResult | None:
        from vibe.setup.auth.whoami import SharedAccountGateway

        if isinstance(self._gateway, SharedAccountGateway):
            return await self._gateway.resolve_cached(
                base_url=console_base_url, credentials=credentials, timeout=5.0
            )
        try:
            return await self._gateway.read(
                base_url=console_base_url, credentials=credentials, timeout=5.0
            )
        except (
            AccountGatewayForbidden,
            AccountGatewayUnauthorized,
            AccountGatewayUnavailable,
        ):
            return None

    async def _oidc_migration_mode(
        self,
        *,
        config: VibeConfigSchema,
        provider: ProviderConfig,
        whoami: WhoAmIResult,
        credential_source: ProviderCredentialSourceKind | None = None,
    ) -> OidcMigrationMode | None:
        entrypoint = (
            self._client_entrypoint() if self._client_entrypoint is not None else None
        )
        env = _client_environ()
        from vibe.setup.auth._oidc_migration import (
            evaluate_oidc_migration_mode,
            is_vscode_migration_entrypoint,
        )

        if entrypoint != "cli" and not is_vscode_migration_entrypoint(
            entrypoint, environ=env
        ):
            return None
        from vibe.setup.auth._auth_mechanism import AuthMechanism
        from vibe.setup.auth._oidc_config import oidc_enabled

        if not oidc_enabled():
            return None

        return await evaluate_oidc_migration_mode(
            client_entrypoint=entrypoint,
            config=config,
            provider=provider,
            whoami=whoami,
            auth_mechanism=AuthMechanism.API_KEY,
            credential_source=credential_source,
            orchestrator=self._agent_loop.config_orchestrator,
            environ=env,
        )

    async def _prepare_unauthorized_recovery_evidence(
        self, *, console_base_url: str, principal: str | None
    ) -> tuple[
        WhoAmIResult | ApiKeyScopeClassification | None, OidcRecoveryKind | None
    ]:
        if principal is None:
            return None, None
        cached_whoami = self._agent_loop.peek_account_whoami(
            console_base_url=console_base_url, principal=principal
        ) or load_cached_whoami(principal)
        scope_classification = (
            load_api_key_scope(principal) if cached_whoami is None else None
        )
        stale_scope = (
            load_stale_whoami_api_key_scope(principal)
            if cached_whoami is None and scope_classification is None
            else None
        )
        metadata = cached_whoami or scope_classification or stale_scope
        if metadata is not None and scope_classification is None:
            # Backfill api_key_scope.json before clear_account_whoami removes
            # whoami_cache.json so upgrading users (pre-PR whoami_cache.json)
            # and concurrent turn 401s while awaiting experiments init keep
            # key-scope evidence across launches without retaining stale plan.
            await asyncio.to_thread(store_api_key_scope, principal, metadata)
        if metadata is not None:
            return metadata, None
        return None, self._agent_loop.peek_oidc_recovery_eligibility(
            principal=principal
        )

    async def _account_view_without_credentials(
        self, runtime_config: VibeConfigSchema, *, vibe_base_url: str
    ) -> AccountView:
        self._agent_loop.record_oidc_recovery_eligibility(principal=None, recovery=None)
        provider = runtime_config.get_mistral_provider()
        if provider is None:
            # No Mistral provider at all — not our user. Expected absence:
            # stamp NO_PLAN_DATA (distinct from the null "tried but failed"
            # case) and show no account UI.
            self._agent_loop.set_user_plan(NO_PLAN_DATA)
            return AccountView(status=AccountStatus.UNAVAILABLE)
        is_mistral = self._agent_loop.config.is_active_model_mistral()
        # When the user is in CLI OIDC mode and their stored tokens were
        # cleared (e.g. refresh rejected with invalid_grant), surface
        # expired_sign_in recovery immediately on startup/resume instead of
        # waiting for a failed Mistral model turn.
        if await asyncio.to_thread(
            is_cli_oidc_sign_in_expired, runtime_config, self._credentials
        ):
            oidc_recovery = self._oidc_recovery_for_expired_cli_sign_in(
                config=runtime_config, provider=provider
            )
            if oidc_recovery is not None and is_mistral:
                return AccountView(
                    status=AccountStatus.UNAUTHORIZED,
                    rate_limit_action=_account_action(
                        AccountActionKind.UPGRADE_TO_PRO, vibe_base_url
                    ),
                    oidc_recovery=oidc_recovery,
                )
            if oidc_recovery is not None and runtime_config.enable_connectors:
                return AccountView(
                    status=AccountStatus.UNAVAILABLE, oidc_recovery=oidc_recovery
                )
        # A Mistral provider is configured but its key is missing. Do NOT
        # clobber a user_plan the experiments path may have set; null
        # already signals the failure. Surface MISSING_KEY only when the
        # active model is Mistral — otherwise there is no account UI.
        return AccountView(
            status=(
                AccountStatus.MISSING_KEY if is_mistral else AccountStatus.UNAVAILABLE
            )
        )

    def _oidc_recovery_for_expired_cli_sign_in(
        self, *, config: VibeConfigSchema, provider: ProviderConfig
    ) -> OidcRecoveryKind | None:
        if self._client_entrypoint is None or self._client_entrypoint() != "cli":
            return None
        from vibe.setup.auth._oidc_recovery import (
            evaluate_expired_cli_oidc_recovery_eligibility,
        )

        return evaluate_expired_cli_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            environ=_client_environ(),
        )

    async def _oidc_recovery_for_unauthorized(
        self,
        *,
        config: VibeConfigSchema,
        provider: ProviderConfig,
        credentials: PlatformCredentialProvider,
        cached_whoami: WhoAmIResult | ApiKeyScopeClassification | None,
        recorded_recovery: OidcRecoveryKind | None = None,
    ) -> OidcRecoveryKind | None:
        if self._client_entrypoint is None or self._client_entrypoint() != "cli":
            return None
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )
        from vibe.setup.auth._oidc_recovery import evaluate_oidc_recovery_eligibility

        return await evaluate_oidc_recovery_eligibility(
            client_entrypoint="cli",
            config=config,
            provider=provider,
            uses_cli_oidc=isinstance(credentials, CliOidcPlatformCredentialProvider),
            whoami=cached_whoami,
            recorded_recovery=recorded_recovery,
            orchestrator=self._agent_loop.config_orchestrator,
            environ=_client_environ(),
        )

    async def check_oidc_migration_eligibility(self) -> OidcMigrationEligibility:
        """Re-evaluate OIDC migration eligibility against current session state."""
        from vibe.app_server._provider_auth import active_credential_source
        from vibe.setup.auth._oidc_config import oidc_enabled
        from vibe.setup.auth._oidc_migration import (
            OidcMigrationEligibility,
            is_vscode_migration_entrypoint,
            oidc_migration_rollout_enabled,
        )

        ineligible = OidcMigrationEligibility(eligible=False)
        runtime_config = self._agent_loop.config
        entrypoint = (
            self._client_entrypoint() if self._client_entrypoint is not None else None
        )
        env = _client_environ()
        if (
            (
                entrypoint != "cli"
                and not is_vscode_migration_entrypoint(entrypoint, environ=env)
            )
            or not oidc_enabled()
            or not oidc_migration_rollout_enabled(
                self._agent_loop.config_orchestrator,
                client_entrypoint=entrypoint,
                environ=env,
            )
        ):
            return ineligible
        mistral = await asyncio.to_thread(
            mistral_credentials, runtime_config, self._credentials
        )
        console_base_url = runtime_config.console_base_url
        if (
            mistral is None
            # Migration verifies the key against the console's account read.
            or skips_console_reads(runtime_config, mistral.credentials)
            or await _api_key(mistral.credentials, console_base_url) is None
        ):
            return ineligible
        whoami = await self._resolve_verified_whoami(
            console_base_url, mistral.credentials
        )
        if whoami is None:
            return ineligible
        source = await active_credential_source(mistral.provider, uses_cli_oidc=False)
        if (
            await self._oidc_migration_mode(
                config=runtime_config,
                provider=mistral.provider,
                whoami=whoami,
                credential_source=source,
            )
            is None
        ):
            return ineligible
        customer_id = (whoami.customer_id or "").strip() or None
        expected_organization_id: str | None = None
        expected_workspace_id: str | None = None
        if self._identity_cache is not None:
            try:
                identity = await self._identity_cache.resolve(
                    base_url=mistral.provider.api_base,
                    credentials=mistral.credentials,
                    gateway=self._identity_gateway,
                    timeout=5.0,
                )
            except Exception as exc:
                logger.warning(
                    "Could not resolve identity for OIDC migration tenant suggestion (%s)",
                    type(exc).__name__,
                )
                identity = None
            if identity is not None:
                if identity.organization is not None:
                    expected_organization_id = (
                        identity.organization.id or ""
                    ).strip() or None
                if identity.workspace is not None:
                    expected_workspace_id = (
                        identity.workspace.id or ""
                    ).strip() or None
        return OidcMigrationEligibility(
            eligible=True,
            expected_customer_id=customer_id,
            expected_organization_id=expected_organization_id,
            expected_workspace_id=expected_workspace_id,
            is_process_env=source is ProviderCredentialSourceKind.PROCESS_ENV,
        )

    async def _read_billing(
        self,
        api_base: str,
        credentials: PlatformCredentialProvider,
        *,
        with_budget: bool,
    ) -> BillingRead:
        if self._billing_gateway is None:
            return BillingRead()
        try:
            return await self._billing_gateway.read(
                api_base=api_base, credentials=credentials, with_budget=with_budget
            )
        except Exception as exc:
            logger.warning("Billing read failed (%s)", type(exc).__name__, exc_info=exc)
            return BillingRead()


def _done_billing(billing: asyncio.Task[BillingRead]) -> BillingRead:
    """Return an already-completed billing read without waiting."""
    if billing.done() and not billing.cancelled() and billing.exception() is None:
        return billing.result()
    return BillingRead()


async def _settled(billing: asyncio.Task[BillingRead]) -> BillingRead:
    """The billing reads, given a short grace once /whoami has answered."""
    try:
        return await asyncio.wait_for(asyncio.shield(billing), _BILLING_GRACE_SECONDS)
    except TimeoutError:
        logger.info("Billing reads still pending; the account read goes without them")
        return BillingRead()


def _chat_title(name: str, subscription: SubscriptionResult | None) -> str | None:
    """The plan billing names, else the one /whoami names."""
    billed = subscription.plan_name.strip().upper() if subscription else ""
    return _CHAT_PLAN_TITLES.get(billed) or _CHAT_PLAN_TITLES.get(name)


def _budget_view(reads: BillingRead) -> AccountBudgetView | None:
    detail = reads.budget.vibe_budget if reads.budget else None
    if detail is None or not detail.has_allowance:
        return None
    payg = detail.payg_enabled
    if payg is None and reads.subscription is not None:
        payg = reads.subscription.vibe_payg_enabled
    return AccountBudgetView(
        usage_percentage=max(0.0, detail.usage_percentage),
        reset_at=detail.reset_at,
        payg_enabled=bool(payg),
        windows=[
            AccountBudgetWindowView(
                name=window.name,
                usage_percentage=max(0.0, window.usage_percentage),
                resets_at=window.resets_at,
            )
            for window in detail.windows
            if window.name == _WEEK_WINDOW
        ],
    )


async def _api_key(credentials: PlatformCredentialProvider, url: str) -> str | None:
    """The API key the account view previews; ``None`` for a user token."""
    snapshot = await resolve_snapshot(credentials, url)
    if not isinstance(snapshot, PlatformCredentialSnapshot):
        return None
    value = snapshot.headers.get("Authorization", "")
    if snapshot.kind != "api_key" or not value.startswith("Bearer "):
        return None
    return value.removeprefix("Bearer ")


def _api_key_display_scope(result: WhoAmIResult, plan_kind: AccountPlanKind) -> str:
    """Resolve the display scope label for ``/whoami`` (never used for eligibility)."""
    if result.is_vibe_api_key is True:
        return "vibe"
    if (
        result.api_key_scope
        and result.api_key_scope != UNKNOWN_API_KEY_SCOPE
        and not (result.is_vibe_api_key is False and result.api_key_scope == "vibe")
    ):
        return result.api_key_scope
    return _KEY_SCOPES[plan_kind]


def _key_preview(api_key: str) -> str:
    # Match Studio: mask everything but the last few characters.
    suffix = (
        api_key[-_KEY_PREVIEW_SUFFIX_CHARS:]
        if len(api_key) >= _KEY_PREVIEW_MIN_KEY_LEN
        else ""
    )
    return f"****{suffix}"


def _account_action(kind: AccountActionKind, vibe_base_url: str) -> AccountAction:
    return AccountAction(
        kind=kind, url=f"{vibe_base_url.rstrip('/')}/code/extensions?focus=key"
    )


def _upgrade_offer(vibe_base_url: str) -> AccountAction | None:
    # The plans page only sells Mistral's own Vibe; a tenant's plan is Enterprise.
    if vibe_base_url.rstrip("/") != DEFAULT_VIBE_BASE_URL:
        return None
    return AccountAction(kind=AccountActionKind.UPGRADE_TO_PRO, url=_UPGRADE_PLANS_URL)
