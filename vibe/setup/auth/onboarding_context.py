from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
import tomllib
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from vibe.core.config import (
    DEFAULT_ACTIVE_MODEL_CONFIG,
    DEFAULT_CONSOLE_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_MODELS,
    DEFAULT_PROVIDERS,
    DEFAULT_VIBE_BASE_URL,
    ModelConfig,
    ProviderConfig,
    VibeConfigSchema,
)
from vibe.core.config._self_hosted import (
    is_valid_custom_domain,
    normalize_origin,
    self_hosted_console,
)
from vibe.core.config.harness_files import get_harness_files_manager
from vibe.core.config.models import normalize_model_configs
from vibe.observability.logging import logger
from vibe.setup.auth.browser_sign_in_gateway import normalize_url_origin

_ONBOARDING_LIST_ADAPTER = TypeAdapter(list[Any])


def resolve_browser_auth_urls(
    domain: str, api_base_url: str | None = None
) -> tuple[str, str]:
    base = normalize_origin(domain)
    if api_base_url:
        return base, normalize_origin(api_base_url)
    return base, f"{base}/api"


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(value: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(normalize_origin(value))
    # A malformed port in hand-edited config must not crash callers like ACP
    # auth; treat it as "no port" and let the HTTP gateway reject
    # the bad URL later. The shared normalize_url_origin raises on bad ports;
    # we swallow it here but the gateway does not.
    try:
        return normalize_url_origin(parsed)
    except ValueError:
        scheme = parsed.scheme.lower()
        return scheme, parsed.hostname, _DEFAULT_PORTS.get(scheme)


def browser_auth_requires_origin_rewrite(
    browser_base_url: str, api_base_url: str
) -> bool:
    return _origin_key(browser_base_url) != _origin_key(api_base_url)


def browser_auth_account_base(browser_base_url: str, api_base_url: str | None) -> str:
    """CLI-reachable base for account calls (/whoami, plan lookups).

    In a split-horizon deployment the browser console host is not reachable by
    the CLI, but the connector API base is: use the API base's origin so account
    calls hit the host the CLI can actually reach. In the common single-host
    case (no API base, or one that shares the browser base's origin) return the
    browser base verbatim — path included — so a console mounted under a path
    prefix keeps it and /whoami still resolves under `{browser_base}/api/...`.
    """
    browser_base = normalize_origin(browser_base_url)
    if not api_base_url or not browser_auth_requires_origin_rewrite(
        browser_base_url, api_base_url
    ):
        return browser_base
    parsed = urlsplit(normalize_origin(api_base_url))
    return f"{parsed.scheme}://{parsed.netloc}"


CUSTOM_CONSOLE_URL_ENV_VAR = "VIBE_CUSTOM_CONSOLE_URL"


def pinned_console_url_from_env(environ: Mapping[str, str] | None = None) -> str | None:
    """Administrator-pinned console URL for sign-in (`VIBE_CUSTOM_CONSOLE_URL`).

    Accepts a full URL or a bare domain (scheme-less upgrades to `https://`,
    trailing slashes stripped). Unset, empty, or invalid values mean no pin —
    an invalid value warns rather than blocking sign-in.
    """
    value = _find_env_value(CUSTOM_CONSOLE_URL_ENV_VAR, environ=environ)
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if not is_valid_custom_domain(stripped):
        logger.warning(
            "Ignoring invalid %s environment value: %r",
            CUSTOM_CONSOLE_URL_ENV_VAR,
            value,
        )
        return None
    return normalize_origin(stripped)


def pinned_console_api_base(provider: ProviderConfig, pin: str) -> str | None:
    """Configured split-horizon API base belonging to the pinned console.

    The pin fixes the browser sign-in host; it must not clobber an API base
    configured for the same deployment. Only returned when the configured
    browser base normalizes to the pin.
    """
    browser_base = provider.browser_auth_base_url
    api_base = provider.browser_auth_api_base_url
    if (
        browser_base is not None
        and api_base is not None
        and normalize_origin(browser_base) == pin
    ):
        return api_base
    return None


def _default_provider_payloads() -> list[dict[str, Any]]:
    return [provider.model_dump(mode="json") for provider in DEFAULT_PROVIDERS]


def _default_model_payloads() -> list[dict[str, Any]]:
    return [model.model_dump(mode="json") for model in DEFAULT_MODELS]


class _OnboardingSnapshot(BaseModel):
    active_model: str = DEFAULT_ACTIVE_MODEL_CONFIG.alias
    vibe_base_url: str = DEFAULT_VIBE_BASE_URL
    console_base_url: str = DEFAULT_CONSOLE_BASE_URL
    providers: list[Any] = Field(default_factory=_default_provider_payloads)
    models: list[Any] = Field(default_factory=_default_model_payloads)


_ONBOARDING_FIELDS = frozenset(_OnboardingSnapshot.model_fields)


def _can_resolve_provider_from_explicit_overrides(
    explicit_overrides: dict[str, Any],
) -> bool:
    return "providers" in explicit_overrides


def _find_env_value(
    name: str, *, environ: Mapping[str, str] | None = None
) -> str | None:
    expected_name = name.upper()
    env = os.environ if environ is None else environ
    for env_name, value in env.items():
        if env_name.upper() == expected_name:
            return value
    return None


def _find_env_list(name: str) -> list[Any] | None:
    if not (value := _find_env_value(name)):
        return None
    try:
        return _ONBOARDING_LIST_ADAPTER.validate_json(value)
    except ValueError:
        logger.warning("Ignoring unparseable %s environment value", name)
        return None


def _load_onboarding_toml_payload() -> dict[str, Any]:
    try:
        harness_files = get_harness_files_manager()
    except RuntimeError:
        return {}

    config_file = harness_files.config_file
    if config_file is None:
        return {}

    try:
        with config_file.open("rb") as file:
            toml_data = tomllib.load(file)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as err:
        raise RuntimeError(f"Invalid TOML in {config_file}: {err}") from err
    except OSError as err:
        raise RuntimeError(f"Cannot read {config_file}: {err}") from err

    payload = {
        field_name: toml_data[field_name]
        for field_name in _ONBOARDING_FIELDS
        if field_name in toml_data
    }
    if "models" in payload:
        payload["models"] = _normalize_onboarding_model_payloads(payload["models"])
    return payload


def _normalize_onboarding_model_payloads(value: Any) -> Any:
    normalized = normalize_model_configs(value)
    if isinstance(normalized, dict):
        return list(normalized.values())
    return normalized


def _load_onboarding_env_payload_for_fields(
    field_names: frozenset[str],
) -> dict[str, Any]:
    payload: dict[str, Any] = {}

    if (
        "active_model" in field_names
        and (active_model := _find_env_value("VIBE_ACTIVE_MODEL")) is not None
    ):
        payload["active_model"] = active_model
    if (
        "providers" in field_names
        and (providers := _find_env_list("VIBE_PROVIDERS")) is not None
    ):
        payload["providers"] = providers
    if (
        "models" in field_names
        and (models := _find_env_list("VIBE_MODELS")) is not None
    ):
        payload["models"] = models
    if (
        "vibe_base_url" in field_names
        and (vibe_base_url := _find_env_value("VIBE_VIBE_BASE_URL")) is not None
    ):
        payload["vibe_base_url"] = vibe_base_url
    if (
        "console_base_url" in field_names
        and (console_base_url := _find_env_value("VIBE_CONSOLE_BASE_URL")) is not None
    ):
        payload["console_base_url"] = console_base_url

    return payload


def _explicit_onboarding_overrides(**overrides: Any) -> dict[str, Any]:
    return {
        field_name: value
        for field_name, value in overrides.items()
        if field_name in _ONBOARDING_FIELDS
    }


def _build_onboarding_snapshot_payload(**overrides: Any) -> dict[str, Any]:
    explicit_overrides = _explicit_onboarding_overrides(**overrides)
    payload = _OnboardingSnapshot().model_dump()

    if explicit_overrides.keys() >= _ONBOARDING_FIELDS:
        payload.update(explicit_overrides)
        return payload

    try:
        payload.update(_load_onboarding_toml_payload())
    except RuntimeError:
        if not _can_resolve_provider_from_explicit_overrides(explicit_overrides):
            raise
    payload.update(
        _load_onboarding_env_payload_for_fields(
            _ONBOARDING_FIELDS.difference(explicit_overrides)
        )
    )
    payload.update(explicit_overrides)
    return payload


def _validated_payloads[PayloadConfig: ModelConfig | ProviderConfig](
    payloads: list[Any], model_type: type[PayloadConfig]
) -> list[PayloadConfig]:
    validated_payloads: list[PayloadConfig] = []
    for payload in payloads:
        if isinstance(payload, model_type):
            validated_payloads.append(payload)
            continue
        if not isinstance(payload, dict):
            continue
        try:
            validated_payloads.append(model_type.model_validate(payload))
        except (ValidationError, ValueError):
            continue
    return validated_payloads


def _resolve_provider(
    *, active_model: str, snapshot: _OnboardingSnapshot
) -> ProviderConfig:
    providers_by_name: dict[str, ProviderConfig] = {}
    for provider in _validated_payloads(snapshot.providers, ProviderConfig):
        providers_by_name.setdefault(provider.name, provider)

    models = _validated_payloads(snapshot.models, ModelConfig)

    for model_alias in (active_model, DEFAULT_ACTIVE_MODEL_CONFIG.alias):
        for model in models:
            if model.alias != model_alias:
                continue
            if provider := providers_by_name.get(model.provider):
                return provider

    for model in models:
        if provider := providers_by_name.get(model.provider):
            return provider

    if len(providers_by_name) == 1:
        return next(iter(providers_by_name.values()))

    return DEFAULT_PROVIDERS[0]


_PINNED_CONSOLE_URL_UNSET: Any = object()


class SignInUrls(NamedTuple):
    """A provider's browser sign-in fields, which only ever change together."""

    base_url: str | None
    api_base_url: str | None
    allow_origin_rewrite: bool


MISTRAL_SIGN_IN_URLS = SignInUrls(
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    False,
)
# Left out of config.toml, so the config's own defaults apply when it is read.
_UNSET_SIGN_IN_URLS = SignInUrls(None, None, False)


def sign_in_urls(provider: ProviderConfig) -> SignInUrls:
    return SignInUrls(
        provider.browser_auth_base_url,
        provider.browser_auth_api_base_url,
        provider.browser_auth_allow_origin_rewrite,
    )


def with_sign_in_urls(provider: ProviderConfig, urls: SignInUrls) -> ProviderConfig:
    return provider.model_copy(
        update={
            "browser_auth_base_url": urls.base_url,
            "browser_auth_api_base_url": urls.api_base_url,
            "browser_auth_allow_origin_rewrite": urls.allow_origin_rewrite,
        }
    )


def with_console_sign_in_urls(
    provider: ProviderConfig, console_base_url: str
) -> ProviderConfig:
    """The provider signing in on ``console_base_url`` when its browser-auth
    URLs are still the Mistral defaults. Never persisted, so the URLs follow
    later changes to ``console_base_url``.
    """
    if sign_in_urls(provider) != MISTRAL_SIGN_IN_URLS:
        return provider
    derived = _console_sign_in_urls(console_base_url)
    return provider if derived is None else with_sign_in_urls(provider, derived)


def without_console_sign_in_urls(
    provider: ProviderConfig, configured: ProviderConfig | None, console_base_url: str
) -> ProviderConfig:
    """The provider to persist: browser-auth URLs that
    ``with_console_sign_in_urls`` derived from ``console_base_url`` are left
    out, so they keep following it. URLs the ``configured`` entry already holds
    are the user's own and stay.
    """
    if configured is not None and sign_in_urls(configured) != MISTRAL_SIGN_IN_URLS:
        return provider
    derived = _console_sign_in_urls(console_base_url)
    if derived is None or sign_in_urls(provider) != derived:
        return provider
    return with_sign_in_urls(provider, _UNSET_SIGN_IN_URLS)


def _console_sign_in_urls(console_base_url: str) -> SignInUrls | None:
    """The sign-in URLs derived from a self-hosted console. None for the
    consoles Mistral hosts, the default and Private Cloud ones included, and
    for a value that is not a URL: they sign in on console.mistral.ai.
    """
    console = self_hosted_console(console_base_url)
    return None if console is None else _sign_in_urls_on(console)


def provider_on_console(
    provider: ProviderConfig, domain: str, api_base_url: str | None = None
) -> ProviderConfig:
    """The provider signing in on ``domain``; the API base is ``domain/api``
    unless a split-horizon ``api_base_url`` is given.
    """
    return with_sign_in_urls(provider, _sign_in_urls_on(domain, api_base_url))


def _sign_in_urls_on(domain: str, api_base_url: str | None = None) -> SignInUrls:
    base_url, api_base = resolve_browser_auth_urls(domain, api_base_url)
    return SignInUrls(
        base_url, api_base, browser_auth_requires_origin_rewrite(base_url, api_base)
    )


@dataclass(frozen=True)
class OnboardingContext:
    provider: ProviderConfig
    vibe_base_url: str = DEFAULT_VIBE_BASE_URL
    console_base_url: str = DEFAULT_CONSOLE_BASE_URL
    pinned_console_url: str | None = None
    # Why the provider is the default one, when the config could not resolve
    # an active provider: protocol surfaces report it instead of silently
    # answering over the default provider.
    config_error: str | None = None
    # The provider's sign-in URLs come from console_base_url, not from the
    # config: signing in on them is a change to resolve and persist.
    sign_in_urls_derived: bool = False

    @property
    def supports_browser_sign_in(self) -> bool:
        return self.provider.supports_browser_sign_in

    @classmethod
    def from_config(cls, config: VibeConfigSchema) -> OnboardingContext:
        configured, config_error = configured_active_provider_or_reason(config)
        provider = with_console_sign_in_urls(configured, config.console_base_url)
        return cls(
            provider=provider,
            vibe_base_url=config.vibe_base_url,
            console_base_url=config.console_base_url,
            pinned_console_url=pinned_console_url_from_env(),
            config_error=config_error,
            sign_in_urls_derived=provider != configured,
        )

    @classmethod
    def load(cls, **overrides: Any) -> OnboardingContext:
        # Sentinel: an explicit pinned_console_url=None forces "no pin" even
        # when VIBE_CUSTOM_CONSOLE_URL is set.
        pinned_console_url = overrides.pop(
            "pinned_console_url", _PINNED_CONSOLE_URL_UNSET
        )
        if pinned_console_url is _PINNED_CONSOLE_URL_UNSET:
            pinned_console_url = pinned_console_url_from_env()
        try:
            snapshot = _OnboardingSnapshot.model_validate(
                _build_onboarding_snapshot_payload(**overrides)
            )
            return cls(
                provider=_resolve_provider(
                    active_model=snapshot.active_model, snapshot=snapshot
                ),
                vibe_base_url=snapshot.vibe_base_url,
                console_base_url=snapshot.console_base_url,
                pinned_console_url=pinned_console_url,
            )
        except (RuntimeError, ValidationError, ValueError):
            logger.warning(
                "Onboarding config fallback activated; using defaults", exc_info=True
            )
            return cls.from_config(VibeConfigSchema.model_construct())

    @classmethod
    async def load_async(cls, **overrides: Any) -> OnboardingContext:
        """Adapter for async loader seams: the loading itself stays synchronous."""
        return cls.load(**overrides)


# The machine-readable reason surfaces report for a degraded config, in the
# app server's snake_case reason vocabulary.
CONFIG_ERROR_MODEL_INVALID = "model_config_invalid"


def configured_active_provider_or_reason(
    config: VibeConfigSchema,
) -> tuple[ProviderConfig, str | None]:
    """The canonical "which provider is active" rule for the setup wizard and
    ACP auth, as the config holds it: the config's active provider, or the
    default provider with a machine-readable reason when the config cannot
    resolve one.
    """
    try:
        return config.get_active_provider(), None
    except ValueError:
        logger.warning(
            "Config could not resolve an active provider; "
            "falling back to the default provider.",
            exc_info=True,
        )
        return DEFAULT_PROVIDERS[0], CONFIG_ERROR_MODEL_INVALID


def resolve_active_provider_or_reason(
    config: VibeConfigSchema,
) -> tuple[ProviderConfig, str | None]:
    """The active provider and its reason, signing in on ``console_base_url``."""
    provider, reason = configured_active_provider_or_reason(config)
    return with_console_sign_in_urls(provider, config.console_base_url), reason


def resolve_active_provider(config: VibeConfigSchema) -> ProviderConfig:
    """The wizard's provider: the canonical rule `OnboardingContext` uses."""
    return resolve_active_provider_or_reason(config)[0]
