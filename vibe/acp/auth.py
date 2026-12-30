from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import os
from typing import Any, Protocol
import webbrowser

from acp.schema import AuthenticateResponse, AuthMethodAgent
import httpx2
from keyring.errors import KeyringError

from vibe.acp._dead_key_cleanup import (
    DeadKeyCleanupContext,
    OidcCustomerIdFetcher,
    capture_rejected_api_key_fingerprint,
    default_fetch_oidc_customer_id,
    inspect_dead_legacy_api_key,
    maybe_cleanup_dead_api_key,
)
from vibe.acp.exceptions import ConfigurationError, InternalError, InvalidRequestError
from vibe.acp.oidc_setup import OidcPoll, OidcSetupError, OidcSetupPort
from vibe.core.config import ProviderConfig
from vibe.core.config._defaults import (
    DEFAULT_CONSOLE_BASE_URL,
    DEFAULT_MISTRAL_API_ENV_KEY,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_VIBE_BASE_URL,
)
from vibe.core.config._self_hosted import is_valid_custom_domain
from vibe.core.platform_auth import is_mistral_platform_host
from vibe.setup.auth import (
    AuthState,
    BrowserSignInAttempt,
    BrowserSignInError,
    BrowserSignInErrorCode,
    BrowserSignInService,
    HttpBrowserSignInGateway,
    assess_auth_state,
)
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_persisted_auth_mechanism,
    effective_cli_auth_mechanism,
    resolve_cli_auth_mechanism,
)
from vibe.setup.auth._oidc_config import OidcFlowPreference, oidc_enabled
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
    persist_api_key,
    persist_provider_credentials,
    remove_api_key,
    resolve_api_key_provider,
)
from vibe.setup.auth.auth_state import supports_cli_oidc_provider
from vibe.setup.auth.browser_sign_in import BrowserOpener
from vibe.setup.auth.delegated_browser_sign_in import (
    is_same_tenant,
    reset_api_base_for_mistral_default,
)
from vibe.setup.auth.onboarding_context import (
    MISTRAL_SIGN_IN_URLS,
    OnboardingContext,
    browser_auth_account_base,
    pinned_console_api_base,
    provider_on_console,
    with_sign_in_urls,
)
from vibe.setup.auth.whoami import resolve_tenant_domains
from vibe.utils.api_keys import uses_cli_oidc_credential

SIGN_IN_TARGET_MISTRAL = "mistral"
SIGN_IN_TARGET_CUSTOM = "custom"
OIDC_POLL_SECONDS = 0.5
# Fallback expiry when the app server does not report expires_in (the loopback
# browser flow fails an attempt five minutes after it starts).
_OIDC_ATTEMPT_LIFETIME = timedelta(minutes=5)


class BrowserSignInServicePort(Protocol):
    async def authenticate(self) -> str: ...

    async def start_attempt(self) -> BrowserSignInAttempt: ...

    async def complete_attempt(self, attempt: BrowserSignInAttempt) -> str: ...

    async def aclose(self) -> None: ...


class ApiKeyPersister(Protocol):
    def __call__(
        self, provider: ProviderConfig, api_key: str, *, custom_domain: bool = False
    ) -> str: ...


type ApiKeyRemover = Callable[[ProviderConfig], None]
type OnboardingContextLoader = Callable[[], Awaitable[OnboardingContext]]
type BrowserSignInServiceFactory = Callable[[ProviderConfig], BrowserSignInServicePort]
type AuthMechanismLoader = Callable[[], AuthMechanism]
type CredentialsPersister = Callable[
    [ProviderCredentialsPersistRequest], Awaitable[ProviderCredentialsPersistResult]
]
type TenantDomainResolver = Callable[
    [ProviderConfig, str, str, str], Awaitable[tuple[ProviderConfig, str]]
]
type CredentialsChangedHook = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PendingBrowserSignIn:
    attempt: BrowserSignInAttempt
    provider: ProviderConfig


@dataclass(frozen=True, slots=True)
class _PendingOidcSignIn:
    provider: ProviderConfig
    cleanup: DeadKeyCleanupContext | None = None


@dataclass(frozen=True, slots=True)
class AuthStatusReport:
    """Everything the auth/status endpoint reports, from one context load."""

    state: AuthState
    custom_domain: str | None
    custom_domain_locked: bool
    # Why the config is degraded, when it is: a machine-readable reason the
    # client can surface instead of a confident answer over the defaults.
    config_error: str | None = None


def _custom_domain_of(provider: ProviderConfig) -> str | None:
    base_url = provider.browser_auth_base_url
    if not base_url or base_url == DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL:
        return None
    return base_url


def _is_default_mistral_console(provider: ProviderConfig) -> bool:
    return supports_cli_oidc_provider(provider) and bool(provider.browser_auth_base_url)


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _account_base_of(provider: ProviderConfig) -> str | None:
    """CLI-reachable console origin for account calls, or None for the default.

    Handles four cases: (1) default console without split → None, (2) custom
    domain without split → the custom domain origin, (3) custom domain with
    split → the connector origin, (4) default console with split → the
    connector origin. Cases 2–4 all need a non-None result so /whoami and plan
    lookups target the host the CLI can actually reach.
    """
    custom = _custom_domain_of(provider)
    if custom is None and not provider.browser_auth_allow_origin_rewrite:
        return None
    browser_base = provider.browser_auth_base_url
    api_base = provider.browser_auth_api_base_url
    if not browser_base or not api_base:
        return custom or browser_base
    return browser_auth_account_base(browser_base, api_base)


async def _default_credentials_persister(
    request: ProviderCredentialsPersistRequest,
) -> ProviderCredentialsPersistResult:
    return await persist_provider_credentials(request)


def _is_mistral_platform_url(url: str) -> bool:
    # A malformed port in hand-edited config must not crash ACP initialize/auth.
    try:
        return is_mistral_platform_host(url)
    except (ValueError, httpx2.InvalidURL):
        return False


def _is_oidc_allowed_api_base(url: str) -> bool:
    from vibe.setup.auth._cli_oidc_platform_credentials import destination_allowed
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError

    try:
        return destination_allowed(OidcConfig.from_env(), url)
    except (OidcError, ValueError, httpx2.InvalidURL):
        return False


def _uses_mistral_platform_oidc(provider: ProviderConfig) -> bool:
    if not provider.uses_mistral_connection:
        return False
    if not _is_oidc_allowed_api_base(provider.api_base):
        return False
    if provider.browser_auth_base_url is not None and not _is_mistral_platform_url(
        provider.browser_auth_base_url
    ):
        return False
    return (
        provider.api_key_env_var or DEFAULT_MISTRAL_API_ENV_KEY
    ) == DEFAULT_MISTRAL_API_ENV_KEY


def _remove_api_key_for_sign_out(provider: ProviderConfig) -> None:
    remove_api_key(provider, ignore_keyring_errors_on_skip_flag=True)


class AcpAuthController:
    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        *,
        context_loader: OnboardingContextLoader,
        oidc_setup: OidcSetupPort,
        service_factory: BrowserSignInServiceFactory | None = None,
        api_key_persister: ApiKeyPersister = persist_api_key,
        api_key_remover: ApiKeyRemover = _remove_api_key_for_sign_out,
        credentials_persister: CredentialsPersister = _default_credentials_persister,
        tenant_domain_resolver: TenantDomainResolver = resolve_tenant_domains,
        auth_mechanism_loader: AuthMechanismLoader = effective_cli_auth_mechanism,
        environ_before_dotenv_load: Mapping[str, str] | None = None,
        browser_opener: BrowserOpener = webbrowser.open,
        on_credentials_changed: CredentialsChangedHook | None = None,
        oidc_customer_id_fetcher: OidcCustomerIdFetcher = default_fetch_oidc_customer_id,
        oidc_poll_interval: float = OIDC_POLL_SECONDS,
    ) -> None:
        self._load_context = context_loader
        self._oidc = oidc_setup
        self._service_factory = service_factory or self._build_service
        self._persist_api_key = api_key_persister
        self._remove_api_key = api_key_remover
        self._persist_credentials_impl = credentials_persister
        self._resolve_tenant_domains = tenant_domain_resolver
        self._auth_mechanism = auth_mechanism_loader
        self._initial_environment = dict(
            environ_before_dotenv_load
            if environ_before_dotenv_load is not None
            else os.environ
        )
        self._pending: dict[str, PendingBrowserSignIn] = {}
        self._open_browser = browser_opener
        self._on_credentials_changed = on_credentials_changed
        self._fetch_oidc_customer_id = oidc_customer_id_fetcher
        self._oidc_poll_interval = oidc_poll_interval
        # The app server runs one OIDC attempt at a time.
        self._pending_oidc: dict[str, _PendingOidcSignIn] = {}
        # Providers whose active credential was rejected (HTTP 401 /
        # UNAUTHORIZED) on this connection so `authenticate("browser-auth")`
        # runs re-auth instead of short-circuiting on the stale local credential.
        self._reauth_required_providers: set[str | None] = set()
        # Per-provider SHA-256 fingerprint of the active durable API key that
        # failed with 401. Missing means the rejected key could not be
        # identified (fail closed: dead-key cleanup leaves storage alone).
        self._rejected_api_key_fingerprints: dict[str | None, bytes] = {}
        self._auth_rejection_generation = 0

    @property
    def reauth_required(self) -> bool:
        return bool(self._reauth_required_providers)

    @property
    def auth_rejection_generation(self) -> int:
        return self._auth_rejection_generation

    def note_auth_required(
        self,
        provider_name: str | None = None,
        *,
        rejected_api_key_fingerprint: bytes | None = None,
    ) -> None:
        self._reauth_required_providers.add(provider_name)
        self._auth_rejection_generation += 1
        if rejected_api_key_fingerprint is not None:
            self._rejected_api_key_fingerprints[provider_name] = (
                rejected_api_key_fingerprint
            )
        else:
            self._rejected_api_key_fingerprints.pop(provider_name, None)

    async def record_auth_required(self, provider_name: str | None = None) -> None:
        self.note_auth_required(provider_name)
        if provider_name is None:
            return
        generation = self._auth_rejection_generation
        try:
            context = await self._load_context()
        except Exception:
            return
        if context.provider.name != provider_name:
            return
        fingerprint = await capture_rejected_api_key_fingerprint(
            context,
            initial_environment=self._initial_environment,
            uses_oidc=self._uses_oidc(context),
        )
        if (
            fingerprint is not None
            and self._auth_rejection_generation == generation
            and provider_name in self._reauth_required_providers
        ):
            self._rejected_api_key_fingerprints[provider_name] = fingerprint

    def clear_auth_required(
        self,
        provider_name: str | None = None,
        *,
        clear_unspecified: bool = False,
        expected_generation: int | None = None,
    ) -> None:
        if (
            expected_generation is not None
            and expected_generation != self._auth_rejection_generation
        ):
            return
        if provider_name is None:
            self._reauth_required_providers.clear()
            self._rejected_api_key_fingerprints.clear()
            return
        self._reauth_required_providers.discard(provider_name)
        self._rejected_api_key_fingerprints.pop(provider_name, None)
        if clear_unspecified:
            self._reauth_required_providers.discard(None)
            self._rejected_api_key_fingerprints.pop(None, None)

    def _needs_reauth(self, provider: ProviderConfig) -> bool:
        return (
            None in self._reauth_required_providers
            or provider.name in self._reauth_required_providers
        )

    async def active_provider_name(self) -> str:
        return (await self._load_context()).provider.name

    async def can_skip_initial_auth(self) -> bool:
        context = await self._load_context()
        if self._needs_reauth(context.provider):
            return False
        return (await self._assess_state(context)).can_use_active_provider

    async def aclose(self) -> None:
        await self._cancel_pending_oidc()
        await self._oidc.close()

    async def browser_methods(self, *, delegated: bool) -> list[AuthMethodAgent]:
        context = await self._load_context()
        if not context.supports_browser_sign_in:
            return []
        methods = [self._browser_method("browser-auth")]
        if delegated:
            methods.append(self._browser_method("browser-auth-delegated"))
        return methods

    async def authenticate(
        self, method_id: str, arguments: dict[str, Any]
    ) -> AuthenticateResponse:
        if method_id == "browser-auth":
            return await self._authenticate_browser(arguments)
        if method_id == "browser-auth-delegated":
            return await self._authenticate_delegated(arguments)
        raise InvalidRequestError(f"Unsupported auth method: {method_id}")

    async def signs_in_with_oidc(self, provider_name: str | None = None) -> bool:
        """Whether the provider (default: the active one) signs in via OIDC."""
        if provider_name is None:
            context = await self._load_context()
            if (
                context.pinned_console_url is not None
                or not _uses_mistral_platform_oidc(context.provider)
            ):
                return False
            mechanism = await asyncio.to_thread(self._auth_mechanism)
            return mechanism is AuthMechanism.OIDC
        mechanism = await asyncio.to_thread(self._auth_mechanism)
        if mechanism is not AuthMechanism.OIDC:
            return False
        context = await self._load_context()
        return (
            context.provider.name == provider_name
            and context.pinned_console_url is None
            and _uses_mistral_platform_oidc(context.provider)
        )

    async def status(self) -> AuthState:
        return await self._assess_state(await self._load_context())

    def _had_initial_env_value(self, env_key: str) -> bool:
        return bool(env_key and (self._initial_environment.get(env_key) or "").strip())

    def _uses_oidc(self, context: OnboardingContext) -> bool:
        provider = context.provider
        if context.pinned_console_url is not None or not supports_cli_oidc_provider(
            provider
        ):
            return False
        env_key = provider.api_key_env_var
        if self._had_initial_env_value(env_key):
            resolved = resolve_cli_auth_mechanism(
                entrypoint="acp", environ=self._initial_environment
            )
            return (
                resolved.mechanism is AuthMechanism.OIDC
                and resolved.ignore_shell_api_key
                and uses_cli_oidc_credential(env_key, entrypoint="acp")
            )
        return uses_cli_oidc_credential(env_key, entrypoint="acp")

    async def _assess_state(self, context: OnboardingContext) -> AuthState:
        provider = context.provider
        process_env_had_value = self._had_initial_env_value(provider.api_key_env_var)
        oidc_session = (
            await self._oidc.has_session() if self._uses_oidc(context) else None
        )
        return assess_auth_state(
            provider,
            process_env_had_value_before_dotenv_load=process_env_had_value,
            oidc_session=oidc_session,
        )

    async def status_report(self) -> AuthStatusReport:
        context = await self._load_context()
        pinned = context.pinned_console_url
        return AuthStatusReport(
            state=await self._assess_state(context),
            custom_domain=(
                pinned if pinned is not None else _custom_domain_of(context.provider)
            ),
            custom_domain_locked=pinned is not None,
            config_error=context.config_error,
        )

    async def sign_out(self) -> None:
        context = await self._load_context()
        state = await self._assess_state(context)
        if not state.sign_out_available:
            raise InvalidRequestError(
                f"Sign out is not available for auth state: {state.kind.value}"
            )
        await self._cancel_pending_oidc()
        self._pending.clear()
        # Scope OIDC and auth_mechanism.json cleanup to first-party Mistral
        # providers using MISTRAL_API_KEY (including custom-domain, regional,
        # or admin-pinned Mistral providers). Generic-backend proxies and
        # third-party providers leave Mistral's OIDC session and persisted auth
        # mechanism untouched.
        env_key = context.provider.api_key_env_var
        active_oidc = self._uses_oidc(context)
        is_first_party_mistral_key = (
            context.provider.uses_mistral_connection
            and env_key == DEFAULT_MISTRAL_API_ENV_KEY
            and (active_oidc or not self._had_initial_env_value(env_key))
        )
        clear_oidc = is_first_party_mistral_key and active_oidc
        try:
            if clear_oidc:
                await self._clear_oidc()
            # Drop any leftover Vibe API key so clearing OIDC and
            # auth_mechanism.json cannot revive a stale key on rebind and
            # lock the user back into api_key mode.
            try:
                self._remove_api_key(context.provider)
            except (OSError, ValueError, KeyringError) as exc:
                raise InternalError(f"Failed to sign out: {exc}") from exc
            # Removing a first-party Mistral API key also clears any dormant
            # stored OIDC bundle (matching or for other OIDC settings) before
            # deleting auth_mechanism.json (OIDC sign-out already cleared both
            # inside ``self._oidc.clear()``). Ordering matters: if reading or
            # clearing OIDC fails, the ``api_key`` pin stays intact so rebind
            # cannot revive an uncleared OIDC session.
            if is_first_party_mistral_key and not clear_oidc:
                try:
                    has_dormant_oidc = await self._oidc.has_any_stored_session()
                except OidcSetupError as exc:
                    raise InternalError(f"Failed to sign out: {exc}") from exc
                if has_dormant_oidc:
                    await self._clear_oidc()
                try:
                    await asyncio.to_thread(
                        clear_persisted_auth_mechanism, raise_on_error=True
                    )
                except OSError as exc:
                    raise InternalError(f"Failed to sign out: {exc}") from exc
            self.clear_auth_required()
        finally:
            await self._credentials_changed()

    async def _clear_oidc(self) -> None:
        try:
            await self._oidc.clear()
        except OidcSetupError as exc:
            raise InternalError(f"Failed to sign out: {exc}") from exc

    async def _authenticate_browser(
        self, arguments: dict[str, Any]
    ) -> AuthenticateResponse:
        action = arguments.get("action")
        if action not in {None, "start"}:
            raise InvalidRequestError(f"Unsupported browser auth action: {action}")
        context = await self._enabled_context()
        provider = self._resolve_sign_in_provider(arguments, context)
        needs_reauth = self._needs_reauth(context.provider)
        # Some ACP clients call authenticate on every connection. The stored
        # credential belongs to the tenant configured on the active provider, so
        # a request for that same tenant has nothing to sign in to unless that
        # credential was rejected (HTTP 401 / UNAUTHORIZED) on this connection.
        # One context load backs the tenant check and the state assessment, so
        # both describe the same config even if the files change mid-request.
        if (
            is_same_tenant(provider, context.provider)
            and not needs_reauth
            and (await self._assess_state(context)).can_use_active_provider
        ):
            return AuthenticateResponse()
        if self._signs_in_with_oidc(provider, context):
            cleanup = await self._dead_key_cleanup_context(
                context, provider, was_reauth_after_401=needs_reauth
            )
            return await self._authenticate_browser_oidc(provider, cleanup=cleanup)
        await self._cancel_pending_oidc()
        service = self._service_factory(provider)
        try:
            api_key = await service.authenticate()
        except BrowserSignInError as exc:
            raise InternalError(str(exc)) from exc
        finally:
            await service.aclose()
        meta = await self._persist_credentials(provider, api_key)
        return AuthenticateResponse(
            field_meta={"browser-auth": {**meta, "status": "completed"}}
        )

    async def _authenticate_delegated(
        self, arguments: dict[str, Any]
    ) -> AuthenticateResponse:
        action = arguments.get("action", "start")
        if action == "start":
            return await self._start_delegated(arguments)
        if action == "complete":
            return await self._complete_delegated(arguments)
        raise InvalidRequestError(
            f"Unsupported delegated browser auth action: {action}"
        )

    async def _start_delegated(self, arguments: dict[str, Any]) -> AuthenticateResponse:
        context = await self._enabled_context()
        provider = self._resolve_sign_in_provider(arguments, context)
        if self._signs_in_with_oidc(provider, context):
            cleanup = await self._dead_key_cleanup_context(
                context,
                provider,
                was_reauth_after_401=self._needs_reauth(context.provider),
            )
            return await self._start_delegated_oidc(provider, cleanup=cleanup)
        await self._cancel_pending_oidc()
        service = self._service_factory(provider)
        try:
            attempt = await service.start_attempt()
        except BrowserSignInError as exc:
            raise InternalError(str(exc)) from exc
        finally:
            await service.aclose()
        self._pending[attempt.process_id] = PendingBrowserSignIn(attempt, provider)
        return AuthenticateResponse(
            field_meta={
                "browser-auth-delegated": {
                    "attemptId": attempt.process_id,
                    "expiresAt": _utc_timestamp(attempt.expires_at),
                    "signInUrl": attempt.sign_in_url,
                }
            }
        )

    async def _complete_delegated(
        self, arguments: dict[str, Any]
    ) -> AuthenticateResponse:
        attempt_id = arguments.get("attemptId") or arguments.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise InvalidRequestError("Missing browser sign-in attempt ID.")
        pending_oidc = self._pending_oidc.get(attempt_id)
        if pending_oidc is not None:
            return await self._complete_delegated_oidc(attempt_id, pending_oidc)
        pending = self._pending.get(attempt_id)
        if pending is None:
            raise InvalidRequestError(f"Unknown browser sign-in attempt: {attempt_id}")
        service = self._service_factory(pending.provider)
        try:
            api_key = await service.complete_attempt(pending.attempt)
        except BrowserSignInError as exc:
            if exc.code not in {
                BrowserSignInErrorCode.EXCHANGE_FAILED,
                BrowserSignInErrorCode.POLL_FAILED,
            }:
                self._pending.pop(attempt_id, None)
            raise InvalidRequestError(str(exc)) from exc
        finally:
            await service.aclose()
        self._pending.pop(attempt_id, None)
        meta = await self._persist_credentials(pending.provider, api_key)
        return AuthenticateResponse(
            field_meta={
                "browser-auth-delegated": {
                    "attemptId": attempt_id,
                    **meta,
                    "status": "completed",
                }
            }
        )

    def _signs_in_with_oidc(
        self, provider: ProviderConfig, context: OnboardingContext
    ) -> bool:
        """Follow the same rule as ``vibe --setup``: when OIDC is enabled and
        no console URL is pinned, browser sign-in to the default Mistral
        console always uses OIDC rather than minting a Vibe API key.
        """
        return (
            oidc_enabled()
            and context.pinned_console_url is None
            and _is_default_mistral_console(provider)
        )

    async def _authenticate_browser_oidc(
        self, provider: ProviderConfig, *, cleanup: DeadKeyCleanupContext | None = None
    ) -> AuthenticateResponse:
        self._pending.clear()
        # Non-delegated browser-auth opens the browser on this host directly,
        # with no client surface to display a device user code.
        attempt_id = await self._start_oidc(flow="browser")
        pending = _PendingOidcSignIn(provider=provider, cleanup=cleanup)
        self._pending_oidc = {attempt_id: pending}
        try:
            _poll, url = await self._oidc_sign_in_poll(attempt_id)
            self._open_browser_or_raise(url)
            await self._poll_oidc(attempt_id, until_completed=True)
        except OidcSetupError as exc:
            self._pending_oidc.pop(attempt_id, None)
            await self._cancel_oidc(attempt_id)
            raise InternalError(str(exc)) from exc
        except BaseException:
            self._pending_oidc.pop(attempt_id, None)
            await self._cancel_oidc(attempt_id)
            raise
        if self._pending_oidc.pop(attempt_id, None) is None:
            raise InternalError("OIDC sign-in was cancelled.")
        meta = await self._finish_oidc_sign_in(provider, cleanup=pending.cleanup)
        return AuthenticateResponse(
            field_meta={"browser-auth": {**meta, "status": "completed"}}
        )

    async def _start_delegated_oidc(
        self, provider: ProviderConfig, *, cleanup: DeadKeyCleanupContext | None = None
    ) -> AuthenticateResponse:
        self._pending.clear()
        started_at = datetime.now(UTC)
        attempt_id = await self._start_oidc(flow="auto", delegated=True)
        self._pending_oidc = {
            attempt_id: _PendingOidcSignIn(provider=provider, cleanup=cleanup)
        }
        try:
            poll, url = await self._oidc_sign_in_poll(attempt_id)
        except OidcSetupError as exc:
            self._pending_oidc.pop(attempt_id, None)
            await self._cancel_oidc(attempt_id)
            raise InternalError(str(exc)) from exc
        except BaseException:
            self._pending_oidc.pop(attempt_id, None)
            await self._cancel_oidc(attempt_id)
            raise
        if attempt_id not in self._pending_oidc:
            raise InternalError("OIDC sign-in was cancelled.")
        expires_at = (
            datetime.now(UTC) + timedelta(seconds=poll.expires_in)
            if poll.expires_in is not None and poll.expires_in > 0
            else started_at + _OIDC_ATTEMPT_LIFETIME
        )
        meta: dict[str, Any] = {
            "attemptId": attempt_id,
            "expiresAt": _utc_timestamp(expires_at),
            "signInUrl": url,
        }
        if poll.flow is not None:
            meta["flow"] = poll.flow
        if poll.flow == "device":
            if poll.user_code:
                meta["userCode"] = poll.user_code
            if poll.verification_uri:
                meta["verificationUri"] = poll.verification_uri
            if poll.verification_uri_complete:
                meta["verificationUriComplete"] = poll.verification_uri_complete
        if poll.fallback_reason is not None:
            meta["fallbackReason"] = poll.fallback_reason
        return AuthenticateResponse(field_meta={"browser-auth-delegated": meta})

    async def _complete_delegated_oidc(
        self, attempt_id: str, pending: _PendingOidcSignIn
    ) -> AuthenticateResponse:
        try:
            await self._poll_oidc(attempt_id, until_completed=True)
        except OidcSetupError as exc:
            self._pending_oidc.pop(attempt_id, None)
            await self._cancel_oidc(attempt_id)
            raise InvalidRequestError(str(exc)) from exc
        except BaseException:
            self._pending_oidc.pop(attempt_id, None)
            await self._cancel_oidc(attempt_id)
            raise
        if self._pending_oidc.pop(attempt_id, None) is None:
            raise InvalidRequestError("OIDC sign-in was cancelled.")
        meta = await self._finish_oidc_sign_in(
            pending.provider, cleanup=pending.cleanup
        )
        return AuthenticateResponse(
            field_meta={
                "browser-auth-delegated": {
                    "attemptId": attempt_id,
                    **meta,
                    "status": "completed",
                }
            }
        )

    async def _dead_key_cleanup_context(
        self,
        context: OnboardingContext,
        target_provider: ProviderConfig,
        *,
        was_reauth_after_401: bool,
    ) -> DeadKeyCleanupContext | None:
        return await inspect_dead_legacy_api_key(
            context,
            target_provider,
            initial_environment=self._initial_environment,
            uses_oidc=self._uses_oidc(context),
            was_reauth_after_401=was_reauth_after_401,
            rejected_key_fingerprint=self._rejected_api_key_fingerprints.get(
                context.provider.name
            ),
        )

    async def _start_oidc(
        self, *, flow: OidcFlowPreference | None = None, delegated: bool = False
    ) -> str:
        try:
            return await self._oidc.start(flow=flow, delegated=delegated)
        except OidcSetupError as exc:
            raise InternalError(str(exc)) from exc

    async def _cancel_oidc(self, attempt_id: str) -> None:
        with suppress(OidcSetupError):
            await self._oidc.cancel(attempt_id)

    async def _cancel_pending_oidc(self) -> None:
        pending_ids = list(self._pending_oidc)
        self._pending_oidc.clear()
        for attempt_id in pending_ids:
            await self._cancel_oidc(attempt_id)

    async def _oidc_sign_in_poll(self, attempt_id: str) -> tuple[OidcPoll, str]:
        poll = await self._poll_oidc(attempt_id, until_completed=False)
        url = poll.sign_in_url
        if url is None:
            raise OidcSetupError("OIDC sign-in did not return a sign-in URL.")
        return poll, url

    async def _poll_oidc(self, attempt_id: str, *, until_completed: bool) -> OidcPoll:
        while True:
            poll = await self._oidc.poll(attempt_id)
            if poll.status == "failed":
                raise OidcSetupError(poll.detail or "OIDC sign-in failed.")
            if poll.status == "completed" or (
                not until_completed and poll.sign_in_url is not None
            ):
                return poll
            await asyncio.sleep(self._oidc_poll_interval)

    def _open_browser_or_raise(self, url: str) -> None:
        try:
            opened = self._open_browser(url)
        except Exception as exc:
            raise InternalError("Failed to open browser for sign-in.") from exc
        if not opened:
            raise InternalError("Failed to open browser for sign-in.")

    async def _finish_oidc_sign_in(
        self, provider: ProviderConfig, *, cleanup: DeadKeyCleanupContext | None = None
    ) -> dict[str, str]:
        # Tokens and auth_mechanism.json are already stored once polling
        # completes; rebind live connections and clear re-auth state even if
        # persisting provider settings raises.
        try:
            await maybe_cleanup_dead_api_key(
                cleanup, fetch_oidc_customer_id=self._fetch_oidc_customer_id
            )
            return await self._persist_provider_settings(provider, api_key=None)
        finally:
            self.clear_auth_required(provider.name, clear_unspecified=True)
            await self._credentials_changed()

    async def _credentials_changed(self) -> None:
        if self._on_credentials_changed is not None:
            await self._on_credentials_changed()

    async def _persist_credentials(
        self, provider: ProviderConfig, api_key: str
    ) -> dict[str, str]:
        custom_domain = _custom_domain_of(provider)
        persist_result = self._persist_api_key(
            resolve_api_key_provider(provider),
            api_key,
            custom_domain=custom_domain is not None,
        )
        # Rebind live connections even if persisting provider settings raises
        # after the API key and auth_mechanism.json were written.
        try:
            settings_meta = await self._persist_provider_settings(provider, api_key)
        finally:
            self.clear_auth_required(provider.name, clear_unspecified=True)
            await self._credentials_changed()
        return {"persistResult": persist_result, **settings_meta}

    async def _persist_provider_settings(
        self, provider: ProviderConfig, api_key: str | None
    ) -> dict[str, str]:
        meta: dict[str, str] = {}
        context = await self._load_context()
        # Use the CLI-reachable connector origin (not the browser-only console)
        # for /whoami and the persisted console URL, so split-horizon tenant
        # resolution hits a host the CLI can reach.
        account_base = _account_base_of(provider)
        desired_console = account_base or DEFAULT_CONSOLE_BASE_URL
        desired_vibe_base_url = context.vibe_base_url
        # Skip the persist round-trip only when the provider is unchanged AND
        # the console URL is already aligned. A split-horizon provider set in
        # config.toml without a signInTarget override still needs the console
        # URL aligned to the connector origin — checking provider equality
        # alone would skip that and leave /whoami pointing at a stale host.
        # Sign-in URLs derived from console_base_url are not in the config, so
        # they never count as unchanged.
        if (
            provider == context.provider
            and not context.sign_in_urls_derived
            and desired_console == context.console_base_url
        ):
            return meta
        # Only fetch tenant domains for on-prem consoles — the public Mistral
        # console has no per-tenant redirection to discover.
        if account_base is not None and api_key is not None:
            provider, desired_vibe_base_url = await self._resolve_tenant_domains(
                provider, desired_console, api_key, context.vibe_base_url
            )
        elif account_base is None and not is_same_tenant(provider, context.provider):
            desired_vibe_base_url = DEFAULT_VIBE_BASE_URL

        request = ProviderCredentialsPersistRequest(
            provider=provider,
            console_base_url=(
                desired_console if desired_console != context.console_base_url else None
            ),
            vibe_base_url=(
                desired_vibe_base_url
                if desired_vibe_base_url != context.vibe_base_url
                else None
            ),
        )
        result = await self._persist_credentials_impl(request)
        meta["persistProviderResult"] = "completed" if result.provider else "failed"
        if result.console_base_url is not None:
            meta["persistConsoleBaseUrlResult"] = (
                "completed" if result.console_base_url else "failed"
            )
        if result.vibe_base_url is not None:
            meta["persistVibeBaseUrlResult"] = (
                "completed" if result.vibe_base_url else "failed"
            )
        return meta

    def _resolve_sign_in_provider(
        self, arguments: dict[str, Any], context: OnboardingContext
    ) -> ProviderConfig:
        provider = context.provider
        pinned = context.pinned_console_url
        if pinned is not None:
            # An administrator-pinned console URL wins over any requested target
            # so users cannot point Vibe at a different deployment. A split-
            # horizon API base configured for the pinned console is preserved.
            return provider_on_console(
                provider, pinned, pinned_console_api_base(provider, pinned)
            )
        target = arguments.get("signInTarget")
        if target is None:
            return provider
        if target == SIGN_IN_TARGET_MISTRAL:
            resolved = with_sign_in_urls(provider, MISTRAL_SIGN_IN_URLS)
        elif target == SIGN_IN_TARGET_CUSTOM:
            domain = arguments.get("domain")
            if not isinstance(domain, str) or not is_valid_custom_domain(domain):
                raise InvalidRequestError(f"Invalid custom sign-in domain: {domain!r}")
            # apiBaseUrl is the browser-auth /api sign-in base, not the /v1 LLM API
            # base. Callers behind a split-horizon proxy pass the CLI-reachable host
            # here; absent (or empty), it is derived as domain/api (prior behavior). A
            # non-string value is a client bug and is rejected rather than ignored.
            api_base_raw = arguments.get("apiBaseUrl")
            if api_base_raw is not None and not isinstance(api_base_raw, str):
                raise InvalidRequestError(
                    f"Invalid custom sign-in API base URL: {api_base_raw!r}"
                )
            api_base_arg = (
                api_base_raw.strip() if isinstance(api_base_raw, str) else None
            )
            if api_base_arg and not is_valid_custom_domain(api_base_arg):
                raise InvalidRequestError(
                    f"Invalid custom sign-in API base URL: {api_base_arg!r}"
                )
            resolved = provider_on_console(provider, domain, api_base_arg or None)
        else:
            raise InvalidRequestError(f"Unsupported sign-in target: {target}")
        return reset_api_base_for_mistral_default(resolved, provider)

    async def _enabled_context(self) -> OnboardingContext:
        context = await self._load_context()
        if not context.supports_browser_sign_in:
            raise InvalidRequestError(
                "Browser sign-in is not available for the configured provider."
            )
        return context

    @staticmethod
    def _browser_method(method_id: str) -> AuthMethodAgent:
        return AuthMethodAgent(
            id=method_id,
            name="Sign in through Mistral AI Studio",
            description=(
                "Sign into Mistral Vibe through your Mistral AI Studio account."
            ),
        )

    @staticmethod
    def _build_service(provider: ProviderConfig) -> BrowserSignInService:
        browser_url = provider.browser_auth_base_url
        api_url = provider.browser_auth_api_base_url
        if browser_url is None or api_url is None:
            raise ConfigurationError("Browser sign-in requires both browser auth URLs")
        return BrowserSignInService(
            HttpBrowserSignInGateway(
                browser_base_url=browser_url,
                api_base_url=api_url,
                allow_origin_rewrite=provider.browser_auth_allow_origin_rewrite,
            )
        )
