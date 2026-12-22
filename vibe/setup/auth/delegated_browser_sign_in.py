"""The delegated browser sign-in core shared by every host surface.

The ACP agent serves this flow to clients that still speak it; the app-server
serves it to the VS Code extension. One implementation owns the semantics —
resolving the provider for a requested sign-in target, driving the console
PKCE service, and persisting the exchanged credentials — so a fix lands on
both surfaces at once.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx2

from vibe.core.config import ProviderConfig
from vibe.core.config._defaults import (
    DEFAULT_CONSOLE_BASE_URL,
    DEFAULT_MISTRAL_API_BASE,
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
)
from vibe.core.platform_auth import is_mistral_platform_host
from vibe.setup.auth import (
    BrowserSignInAttempt,
    BrowserSignInError,
    BrowserSignInErrorCode,
    BrowserSignInService,
    HttpBrowserSignInGateway,
)
from vibe.setup.auth._oidc_config import oidc_enabled
from vibe.setup.auth.api_key_persistence import (
    ProviderCredentialsPersistRequest,
    ProviderCredentialsPersistResult,
    persist_api_key,
    persist_provider_credentials,
    resolve_api_key_provider,
)
from vibe.setup.auth.auth_state import (
    supports_cli_oidc_provider,
    targets_default_mistral_console,
)
from vibe.setup.auth.browser_sign_in_gateway import normalize_url_origin
from vibe.setup.auth.onboarding_context import (
    MISTRAL_SIGN_IN_URLS,
    OnboardingContext,
    browser_auth_account_base,
    browser_auth_requires_origin_rewrite,
    is_valid_custom_domain,
    pinned_console_api_base,
    resolve_browser_auth_urls,
    with_sign_in_urls,
)
from vibe.setup.auth.whoami import resolve_tenant_domains

SIGN_IN_TARGET_MISTRAL = "mistral"
SIGN_IN_TARGET_CUSTOM = "custom"


class InvalidSignInRequestError(Exception):
    """A refused sign-in request: bad target, unknown attempt, or a provider
    without browser sign-in. The serving surface maps it to its own
    invalid-request error; nothing has started, so nothing needs cleanup.
    """


class BrowserSignInConfigurationError(Exception):
    """The resolved provider lacks the browser auth URLs a service needs."""


class BrowserSignInServicePort(Protocol):
    async def authenticate(self) -> str: ...

    async def start_attempt(self) -> BrowserSignInAttempt: ...

    async def complete_attempt(self, attempt: BrowserSignInAttempt) -> str: ...

    async def aclose(self) -> None: ...


class ApiKeyPersister(Protocol):
    def __call__(
        self, provider: ProviderConfig, api_key: str, *, custom_domain: bool = False
    ) -> str: ...


type OnboardingContextLoader = Callable[[], Awaitable[OnboardingContext]]
type BrowserSignInServiceFactory = Callable[[ProviderConfig], BrowserSignInServicePort]
type CredentialsPersister = Callable[
    [ProviderCredentialsPersistRequest], Awaitable[ProviderCredentialsPersistResult]
]
type TenantDomainResolver = Callable[
    [ProviderConfig, str, str, str], Awaitable[tuple[ProviderConfig, str]]
]


@dataclass(frozen=True, slots=True)
class PendingBrowserSignIn:
    attempt: BrowserSignInAttempt
    provider: ProviderConfig


def custom_domain_of(provider: ProviderConfig) -> str | None:
    base_url = provider.browser_auth_base_url
    if not base_url or base_url == DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL:
        return None
    return base_url


type _NormalizedBrowserAuthUrlKey = (
    tuple[str, str, int | None, str | None, str | None, str, str, str] | str
)


def _normalized_browser_auth_url_key(url: str) -> _NormalizedBrowserAuthUrlKey:
    """Canonical comparison key for a browser-auth URL.

    Normalizes scheme case, hostname case, default HTTP(S) port, and trailing
    path slashes while preserving non-default ports, paths, query, fragment,
    and userinfo. Falls back to the raw URL on malformed ports so hand-edited
    config never crashes or falsely matches a valid origin.
    """
    try:
        parsed = urlsplit(url)
        scheme, host, port = normalize_url_origin(parsed)
    except ValueError:
        return url
    if not host:
        return url
    return (
        scheme,
        host,
        port,
        parsed.username,
        parsed.password,
        parsed.path.rstrip("/"),
        parsed.query,
        parsed.fragment,
    )


def _normalized_tenant_urls(
    provider: ProviderConfig,
) -> tuple[_NormalizedBrowserAuthUrlKey, _NormalizedBrowserAuthUrlKey] | None:
    if not provider.browser_auth_base_url:
        return None
    base_url, api_base_url = resolve_browser_auth_urls(
        provider.browser_auth_base_url, provider.browser_auth_api_base_url
    )
    return (
        _normalized_browser_auth_url_key(base_url),
        _normalized_browser_auth_url_key(api_base_url),
    )


def is_same_tenant(requested: ProviderConfig, current: ProviderConfig) -> bool:
    """Compare the sign-in URLs that identify a tenant.

    Configured URLs may be hand-written (trailing slash, no scheme, uppercase
    scheme/host, explicit default port), so both sides are resolved and
    compared by normalized origin and path.
    """
    requested_urls = _normalized_tenant_urls(requested)
    current_urls = _normalized_tenant_urls(current)
    return (
        requested_urls is not None
        and current_urls is not None
        and requested_urls == current_urls
    )


def account_base_of(provider: ProviderConfig) -> str | None:
    """CLI-reachable console origin for account calls, or None for the default.

    Handles four cases: (1) default console without split → None, (2) custom
    domain without split → the custom domain origin, (3) custom domain with
    split → the connector origin, (4) default console with split → the
    connector origin. Cases 2–4 all need a non-None result so /whoami and plan
    lookups target the host the CLI can actually reach.
    """
    custom = custom_domain_of(provider)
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
    try:
        return is_mistral_platform_host(url)
    except (ValueError, httpx2.InvalidURL):
        return False


def reset_api_base_for_mistral_default(
    resolved: ProviderConfig, current: ProviderConfig
) -> ProviderConfig:
    """Canonicalize default Mistral console sign-in URLs and, when switching
    from another console tenant back to the unsplit default Mistral console,
    reset a non-Mistral tenant ``api_base`` to the default Mistral API base
    (while preserving same-tenant custom gateways and ``preserve_api_base``).
    """
    if not targets_default_mistral_console(resolved):
        return resolved
    canonical = with_sign_in_urls(resolved, MISTRAL_SIGN_IN_URLS)
    if is_same_tenant(canonical, current):
        return canonical
    if canonical.preserve_api_base or _is_mistral_platform_url(canonical.api_base):
        return canonical
    return canonical.model_copy(update={"api_base": DEFAULT_MISTRAL_API_BASE})


class DelegatedBrowserSignInController:
    """Owns a delegated sign-in end to end for one server process.

    Start mints a console attempt for a resolved provider and parks it in a
    registry; complete exchanges it, persists the credentials, and reports the
    same persist metadata the surfaces have always surfaced. The registry is
    process-local, exactly like the ACP agent's was.
    """

    def __init__(
        self,
        *,
        context_loader: OnboardingContextLoader | None = None,
        service_factory: BrowserSignInServiceFactory | None = None,
        api_key_persister: ApiKeyPersister | None = None,
        credentials_persister: CredentialsPersister | None = None,
        tenant_domain_resolver: TenantDomainResolver | None = None,
    ) -> None:
        self._load_context = context_loader or OnboardingContext.load_async
        self._service_factory = service_factory or self._build_service
        self._persist_api_key = api_key_persister or persist_api_key
        self._persist_credentials_impl = (
            credentials_persister or _default_credentials_persister
        )
        self._resolve_tenant_domains = tenant_domain_resolver or resolve_tenant_domains
        self._pending: dict[str, PendingBrowserSignIn] = {}

    def build_service(self, provider: ProviderConfig) -> BrowserSignInServicePort:
        """The injected-or-default service factory, for surfaces that drive a
        full (non-delegated) browser sign-in with the same factory.
        """
        return self._service_factory(provider)

    async def resolve_sign_in_provider(
        self,
        *,
        sign_in_target: str | None = None,
        domain: str | None = None,
        api_base_url: str | None = None,
    ) -> ProviderConfig:
        provider = await self._enabled_provider()
        pinned = (await self._load_context()).pinned_console_url
        if pinned is not None:
            # An administrator-pinned console URL wins over any requested target
            # so users cannot point Vibe at a different deployment. A split-
            # horizon API base configured for the pinned console is preserved.
            return self._provider_for_console_url(
                provider, pinned, pinned_console_api_base(provider, pinned)
            )
        if sign_in_target is None:
            resolved = provider
        elif sign_in_target == SIGN_IN_TARGET_MISTRAL:
            resolved = provider.model_copy(
                update={
                    "browser_auth_base_url": DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
                    "browser_auth_api_base_url": (
                        DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL
                    ),
                    "browser_auth_allow_origin_rewrite": False,
                }
            )
        elif sign_in_target == SIGN_IN_TARGET_CUSTOM:
            if not isinstance(domain, str) or not is_valid_custom_domain(domain):
                raise InvalidSignInRequestError(
                    f"Invalid custom sign-in domain: {domain!r}"
                )
            # api_base_url is the browser-auth /api sign-in base, not the /v1 LLM API
            # base. Callers behind a split-horizon proxy pass the CLI-reachable host
            # here; absent (or empty), it is derived as domain/api (prior behavior).
            # A non-string value is a client bug and is rejected rather than ignored.
            if api_base_url is not None and not isinstance(api_base_url, str):
                raise InvalidSignInRequestError(
                    f"Invalid custom sign-in API base URL: {api_base_url!r}"
                )
            api_base_arg = (
                api_base_url.strip() if isinstance(api_base_url, str) else None
            )
            if api_base_arg and not is_valid_custom_domain(api_base_arg):
                raise InvalidSignInRequestError(
                    f"Invalid custom sign-in API base URL: {api_base_arg!r}"
                )
            resolved = self._provider_for_console_url(
                provider, domain, api_base_arg or None
            )
        else:
            raise InvalidSignInRequestError(
                f"Unsupported sign-in target: {sign_in_target}"
            )
        resolved = reset_api_base_for_mistral_default(resolved, provider)
        if oidc_enabled() and supports_cli_oidc_provider(resolved):
            raise InvalidSignInRequestError(
                "Default Mistral sign-in uses OIDC; use setup/oidc-start instead."
            )
        return resolved

    async def start(self, provider: ProviderConfig) -> PendingBrowserSignIn:
        service = self._service_factory(provider)
        try:
            attempt = await service.start_attempt()
        finally:
            await service.aclose()
        pending = PendingBrowserSignIn(attempt, provider)
        self._pending[attempt.process_id] = pending
        return pending

    async def complete(
        self, attempt_id: str
    ) -> tuple[PendingBrowserSignIn, dict[str, str]]:
        pending = self._pending.get(attempt_id)
        if pending is None:
            raise InvalidSignInRequestError(
                f"Unknown browser sign-in attempt: {attempt_id}"
            )
        service = self._service_factory(pending.provider)
        try:
            api_key = await service.complete_attempt(pending.attempt)
        except BrowserSignInError as exc:
            if exc.code not in {
                BrowserSignInErrorCode.EXCHANGE_FAILED,
                BrowserSignInErrorCode.POLL_FAILED,
            }:
                self._pending.pop(attempt_id, None)
            raise
        finally:
            await service.aclose()
        meta = await self.persist_credentials(pending.provider, api_key)
        self._pending.pop(attempt_id, None)
        return pending, meta

    def cancel(self, attempt_id: str) -> None:
        """Drop a parked attempt. The console-side attempt expires on its own."""
        self._pending.pop(attempt_id, None)

    async def persist_credentials(
        self, provider: ProviderConfig, api_key: str
    ) -> dict[str, str]:
        custom_domain = custom_domain_of(provider)
        meta: dict[str, str] = {
            "persistResult": self._persist_api_key(
                resolve_api_key_provider(provider),
                api_key,
                custom_domain=custom_domain is not None,
            )
        }
        context = await self._load_context()
        # Use the CLI-reachable connector origin (not the browser-only console)
        # for /whoami and the persisted console URL, so split-horizon tenant
        # resolution hits a host the CLI can reach.
        account_base = account_base_of(provider)
        desired_console = account_base or DEFAULT_CONSOLE_BASE_URL
        desired_vibe_base_url = context.vibe_base_url
        # Skip the persist round-trip only when the provider is unchanged AND
        # the console URL is already aligned. A split-horizon provider set in
        # config.toml without a signInTarget override still needs the console
        # URL aligned to the connector origin — checking provider equality
        # alone would skip that and leave /whoami pointing at a stale host.
        if provider == context.provider and desired_console == context.console_base_url:
            return meta
        # Only fetch tenant domains for on-prem consoles — the public Mistral
        # console has no per-tenant redirection to discover.
        if account_base is not None:
            provider, desired_vibe_base_url = await self._resolve_tenant_domains(
                provider, desired_console, api_key, context.vibe_base_url
            )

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

    async def _enabled_provider(self) -> ProviderConfig:
        context = await self._load_context()
        if not context.supports_browser_sign_in:
            raise InvalidSignInRequestError(
                "Browser sign-in is not available for the configured provider."
            )
        return context.provider

    @staticmethod
    def _provider_for_console_url(
        provider: ProviderConfig, domain: str, api_base_url: str | None = None
    ) -> ProviderConfig:
        base_url, api_base = resolve_browser_auth_urls(domain, api_base_url)
        return provider.model_copy(
            update={
                "browser_auth_base_url": base_url,
                "browser_auth_api_base_url": api_base,
                "browser_auth_allow_origin_rewrite": browser_auth_requires_origin_rewrite(
                    base_url, api_base
                ),
            }
        )

    @staticmethod
    def _build_service(provider: ProviderConfig) -> BrowserSignInServicePort:
        browser_url = provider.browser_auth_base_url
        api_url = provider.browser_auth_api_base_url
        if browser_url is None or api_url is None:
            raise BrowserSignInConfigurationError(
                "Browser sign-in requires both browser auth URLs"
            )
        return BrowserSignInService(
            HttpBrowserSignInGateway(
                browser_base_url=browser_url,
                api_base_url=api_url,
                allow_origin_rewrite=provider.browser_auth_allow_origin_rewrite,
            )
        )
