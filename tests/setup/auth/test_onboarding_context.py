from __future__ import annotations

import pytest

from vibe.core.config import DEFAULT_PROVIDERS, ProviderConfig, VibeConfigSchema
from vibe.setup.auth.onboarding_context import (
    CONFIG_ERROR_MODEL_INVALID,
    CUSTOM_CONSOLE_URL_ENV_VAR,
    OnboardingContext,
    _normalize_origin,
    browser_auth_account_base,
    browser_auth_requires_origin_rewrite,
    is_valid_custom_domain,
    pinned_console_api_base,
    pinned_console_url_from_env,
    resolve_browser_auth_urls,
    with_console_sign_in_urls,
)


def test_resolve_browser_auth_urls_bare_domain_adds_scheme_and_api() -> None:
    base, api = resolve_browser_auth_urls("custom.example.com")
    assert base == "https://custom.example.com"
    assert api == "https://custom.example.com/api"


def test_resolve_browser_auth_urls_strips_trailing_slash() -> None:
    base, api = resolve_browser_auth_urls("https://custom.example.com/")
    assert base == "https://custom.example.com"
    assert api == "https://custom.example.com/api"


def test_resolve_browser_auth_urls_preserves_scheme() -> None:
    base, api = resolve_browser_auth_urls("http://localhost:8080")
    assert base == "http://localhost:8080"
    assert api == "http://localhost:8080/api"


def test_resolve_browser_auth_urls_always_appends_api() -> None:
    base, api = resolve_browser_auth_urls("https://custom.example.com/api")
    assert base == "https://custom.example.com/api"
    assert api == "https://custom.example.com/api/api"


def test_resolve_browser_auth_urls_uses_explicit_api_base_verbatim() -> None:
    base, api = resolve_browser_auth_urls(
        "https://console.x", "https://connector.x:443/api"
    )
    assert base == "https://console.x"
    assert api == "https://connector.x:443/api"


def test_resolve_browser_auth_urls_normalizes_explicit_api_base_scheme() -> None:
    base, api = resolve_browser_auth_urls("console.x", "connector.x:8443/api/")
    assert base == "https://console.x"
    assert api == "https://connector.x:8443/api"


def test_resolve_browser_auth_urls_empty_api_base_derives_default() -> None:
    base, api = resolve_browser_auth_urls("https://console.x", "")
    assert base == "https://console.x"
    assert api == "https://console.x/api"


@pytest.mark.parametrize(
    ("browser_base_url", "api_base_url"),
    [
        ("https://console.x", "https://connector.x/api"),
        ("https://console.x", "https://console.x:8443/api"),
        ("https://console.x", "http://console.x/api"),
    ],
)
def test_browser_auth_requires_origin_rewrite_true_when_origins_differ(
    browser_base_url: str, api_base_url: str
) -> None:
    assert browser_auth_requires_origin_rewrite(browser_base_url, api_base_url)


@pytest.mark.parametrize(
    ("browser_base_url", "api_base_url"),
    [
        ("https://console.x", "https://console.x/api"),
        ("https://console.x", "https://console.x:443/api"),
        ("https://console.x:443", "https://console.x/api"),
        ("http://console.x:80", "http://console.x/api"),
    ],
)
def test_browser_auth_requires_origin_rewrite_false_when_origins_match(
    browser_base_url: str, api_base_url: str
) -> None:
    assert not browser_auth_requires_origin_rewrite(browser_base_url, api_base_url)


def test_browser_auth_requires_origin_rewrite_tolerates_bad_port() -> None:
    # A malformed port in hand-edited config must not raise.
    assert browser_auth_requires_origin_rewrite(
        "https://console.x", "https://connector.x:999999/api"
    )


def test_browser_auth_account_base_uses_api_origin() -> None:
    assert (
        browser_auth_account_base("https://console.x", "https://connector.x:443/api")
        == "https://connector.x:443"
    )


def test_browser_auth_account_base_falls_back_to_browser_base() -> None:
    assert browser_auth_account_base("https://console.x", None) == "https://console.x"


def test_browser_auth_account_base_single_host_is_noop() -> None:
    assert (
        browser_auth_account_base("https://console.x", "https://console.x/api")
        == "https://console.x"
    )


def test_browser_auth_account_base_single_host_preserves_path() -> None:
    # A same-origin console mounted under a path prefix must keep the prefix so
    # /whoami resolves under `{browser_base}/api/...` rather than the bare origin.
    assert (
        browser_auth_account_base(
            "https://example.com/console", "https://example.com/console/api"
        )
        == "https://example.com/console"
    )


def test_browser_auth_account_base_split_horizon_drops_api_path() -> None:
    # Distinct origins → connector origin only; the API base's own path is
    # dropped because /whoami appends the absolute `/api/vibe/whoami` path.
    assert (
        browser_auth_account_base(
            "https://console.x/console", "https://connector.x:443/api"
        )
        == "https://connector.x:443"
    )


def test_normalize_origin_does_not_append_v1() -> None:
    assert _normalize_origin("https://api.custom.example.com") == (
        "https://api.custom.example.com"
    )


def test_normalize_origin_strips_trailing_slash_and_adds_scheme() -> None:
    assert _normalize_origin("api.custom.example.com/") == (
        "https://api.custom.example.com"
    )


@pytest.mark.parametrize(
    "value",
    [
        "example.com",
        "https://example.com",
        "http://example.com",
        "sub.domain.example.com",
        "https://custom.example.com/api",
        "http://localhost:8080",
        "localhost",
        "my-company.internal",
        "192.168.1.10",
        "http://[::1]:8080",
    ],
)
def test_is_valid_custom_domain_accepts_valid_urls(value: str) -> None:
    assert is_valid_custom_domain(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "https://",
        "https:/",
        "http://",
        "https:// ",
        "example .com",
        "https://exa mple.com",
        "ftp://example.com",
        "http://example.com:notaport",
    ],
)
def test_is_valid_custom_domain_rejects_invalid_urls(value: str) -> None:
    assert not is_valid_custom_domain(value)


@pytest.fixture
def _no_pinned_console_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CUSTOM_CONSOLE_URL_ENV_VAR, raising=False)


def test_pinned_console_url_from_env_returns_none_when_unset(
    _no_pinned_console_url: None,
) -> None:
    assert pinned_console_url_from_env() is None


@pytest.mark.parametrize("value", ["", "   "])
def test_pinned_console_url_from_env_returns_none_when_blank(
    monkeypatch: pytest.MonkeyPatch, _no_pinned_console_url: None, value: str
) -> None:
    monkeypatch.setenv(CUSTOM_CONSOLE_URL_ENV_VAR, value)
    assert pinned_console_url_from_env() is None


def test_pinned_console_url_from_env_normalizes_bare_domain(
    monkeypatch: pytest.MonkeyPatch, _no_pinned_console_url: None
) -> None:
    monkeypatch.setenv(CUSTOM_CONSOLE_URL_ENV_VAR, "console.acme.internal/")
    assert pinned_console_url_from_env() == "https://console.acme.internal"


def test_pinned_console_url_from_env_keeps_explicit_scheme(
    monkeypatch: pytest.MonkeyPatch, _no_pinned_console_url: None
) -> None:
    monkeypatch.setenv(CUSTOM_CONSOLE_URL_ENV_VAR, "http://localhost:8080")
    assert pinned_console_url_from_env() == "http://localhost:8080"


@pytest.mark.parametrize("value", ["not a domain", "ftp://example.com", "http://a b"])
def test_pinned_console_url_from_env_ignores_invalid_values(
    monkeypatch: pytest.MonkeyPatch, _no_pinned_console_url: None, value: str
) -> None:
    monkeypatch.setenv(CUSTOM_CONSOLE_URL_ENV_VAR, value)
    assert pinned_console_url_from_env() is None


def _split_provider(browser_base: str | None, api_base: str | None) -> ProviderConfig:
    return ProviderConfig(
        name="acme",
        api_base="https://api.acme.internal/v1",
        browser_auth_base_url=browser_base,
        browser_auth_api_base_url=api_base,
    )


def test_pinned_console_api_base_preserves_split_base_matching_pin() -> None:
    provider = _split_provider(
        "https://console.acme.internal", "https://connector.acme.internal/api"
    )
    assert (
        pinned_console_api_base(provider, "https://console.acme.internal")
        == "https://connector.acme.internal/api"
    )


def test_pinned_console_api_base_matches_pin_despite_slash_and_scheme() -> None:
    provider = _split_provider(
        "console.acme.internal/", "https://connector.acme.internal/api"
    )
    assert (
        pinned_console_api_base(provider, "https://console.acme.internal")
        == "https://connector.acme.internal/api"
    )


@pytest.mark.parametrize(
    ("browser_base", "api_base"),
    [
        # A split base of a different deployment must not be preserved.
        ("https://console.other.internal", "https://connector.acme.internal/api"),
        # No split base configured: the pin derives `{pin}/api`.
        ("https://console.acme.internal", None),
        (None, "https://connector.acme.internal/api"),
    ],
)
def test_pinned_console_api_base_returns_none_otherwise(
    browser_base: str | None, api_base: str | None
) -> None:
    provider = _split_provider(browser_base, api_base)
    assert pinned_console_api_base(provider, "https://console.acme.internal") is None


def test_onboarding_context_from_config_reports_a_reason_when_provider_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = VibeConfigSchema.model_construct(
        providers=[],
        models=[{"name": "orphan", "provider": "ghost", "alias": "orphan"}],
        active_model="orphan",
    )
    context = OnboardingContext.from_config(config)

    assert context.config_error == CONFIG_ERROR_MODEL_INVALID
    assert context.provider == DEFAULT_PROVIDERS[0]


ON_PREM_CONSOLE = "https://console.acme.internal"


@pytest.mark.parametrize(
    "console_base_url",
    [ON_PREM_CONSOLE, f"{ON_PREM_CONSOLE}/", "console.acme.internal"],
)
def test_with_console_sign_in_urls_signs_in_on_a_custom_console(
    console_base_url: str,
) -> None:
    provider = with_console_sign_in_urls(DEFAULT_PROVIDERS[0], console_base_url)

    assert provider.browser_auth_base_url == ON_PREM_CONSOLE
    assert provider.browser_auth_api_base_url == f"{ON_PREM_CONSOLE}/api"
    assert provider.browser_auth_allow_origin_rewrite is False
    assert DEFAULT_PROVIDERS[0].browser_auth_base_url == "https://console.mistral.ai"


@pytest.mark.parametrize(
    "console_base_url",
    [
        "https://console.mistral.ai",
        "https://console.mistral.ai/",
        "https://Console.Mistral.AI",
        "https://console.mistral.ai:443",
        "console.mistral.ai",
        "https://console.acme.mistral.ai",
        "https://Console.Acme.Mistral.AI/",
        "https://blue.console.mistral.ai",
        "not a url",
        "",
    ],
)
def test_with_console_sign_in_urls_keeps_the_mistral_urls_for_mistral_or_invalid_consoles(
    console_base_url: str,
) -> None:
    provider = with_console_sign_in_urls(DEFAULT_PROVIDERS[0], console_base_url)

    assert provider == DEFAULT_PROVIDERS[0]


@pytest.mark.parametrize(
    "update",
    [
        {
            "browser_auth_base_url": "https://login.other.internal",
            "browser_auth_api_base_url": "https://login.other.internal/api",
        },
        {
            "browser_auth_api_base_url": "https://connector.acme.internal/api",
            "browser_auth_allow_origin_rewrite": True,
        },
    ],
    ids=["explicit-domain", "split-horizon"],
)
def test_with_console_sign_in_urls_keeps_configured_sign_in_urls(
    update: dict[str, object],
) -> None:
    configured = DEFAULT_PROVIDERS[0].model_copy(update=update)

    assert with_console_sign_in_urls(configured, ON_PREM_CONSOLE) == configured


def test_with_console_sign_in_urls_leaves_providers_without_browser_sign_in() -> None:
    provider = ProviderConfig(name="llamacpp", api_base="http://127.0.0.1:8080/v1")

    assert with_console_sign_in_urls(provider, ON_PREM_CONSOLE) == provider


def test_onboarding_context_from_config_signs_in_on_the_configured_console() -> None:
    config = VibeConfigSchema.model_construct(console_base_url=ON_PREM_CONSOLE)

    context = OnboardingContext.from_config(config)

    assert context.provider.browser_auth_base_url == ON_PREM_CONSOLE
    assert context.provider.browser_auth_api_base_url == f"{ON_PREM_CONSOLE}/api"
