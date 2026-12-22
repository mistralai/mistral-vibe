from __future__ import annotations

import logging

import pytest

from tests.conftest import ConfigBuilder
from vibe.core.config import (
    ModelConfig,
    ProviderConfig,
    TranscribeProviderConfig,
    TTSProviderConfig,
    VibeConfigSchema,
    build_default_orchestrator,
)
from vibe.core.config._self_hosted import (
    crash_reports_allowed,
    experiments_allowed,
    is_valid_custom_domain,
    log_self_hosted_services,
    normalize_origin,
    self_hosted_host,
    skips_console_account_reads,
)
from vibe.core.types import Backend


@pytest.mark.parametrize(
    ("api_base", "host"),
    [
        ("https://api.mistral.ai/v1", None),
        ("https://api.eu.mistral.ai/v1", None),
        ("https://api.customer.mistral.ai/v1", None),
        ("https://API.Mistral.AI/v1", None),
        ("https://api.asml.example/v1", "api.asml.example"),
        ("http://10.0.0.5:8080/v1", "10.0.0.5"),
        ("https://api.mistral.ai.example.com/v1", "api.mistral.ai.example.com"),
        ("https://notmistral.ai/v1", "notmistral.ai"),
        ("", ""),
        ("not a url", "not a url"),
    ],
)
def test_the_api_base_host_decides_self_hosted(
    api_base: str, host: str | None, build_config: ConfigBuilder
) -> None:
    config = build_config(providers=[_mistral(api_base)])

    assert self_hosted_host(config) == host


@pytest.mark.parametrize(
    ("console_base_url", "host"),
    [
        ("https://console.globalaegis.net", "console.globalaegis.net"),
        ("console.globalaegis.net", "console.globalaegis.net"),
        ("http://localhost:8080", "localhost"),
        ("https://console.mistral.ai", None),
        ("https://console.customer.mistral.ai", None),
        ("not a url", None),
        ("http:/console.globalaegis.net", None),
        ("", None),
    ],
)
def test_a_self_hosted_console_decides_self_hosted_on_the_default_api_base(
    console_base_url: str, host: str | None, build_config: ConfigBuilder
) -> None:
    config = build_config(
        console_base_url=console_base_url,
        providers=[_mistral("https://api.mistral.ai/v1")],
    )

    assert self_hosted_host(config) == host


def test_a_self_hosted_api_base_is_named_before_the_console(
    build_config: ConfigBuilder,
) -> None:
    config = build_config(
        console_base_url="https://console.globalaegis.net",
        providers=[_mistral("https://api.globalaegis.net/v1")],
    )

    assert self_hosted_host(config) == "api.globalaegis.net"


def _mistral(api_base: str) -> ProviderConfig:
    return ProviderConfig(
        name="mistral",
        api_base=api_base,
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )


@pytest.mark.parametrize(
    ("api_base", "console_base_url", "allowed"),
    [
        ("https://api.mistral.ai/v1", "https://console.mistral.ai", True),
        ("https://api.customer.mistral.ai/v1", "https://console.mistral.ai", True),
        ("https://api.asml.example/v1", "https://console.mistral.ai", False),
        ("https://api.mistral.ai/v1", "https://console.globalaegis.net", False),
    ],
)
def test_telemetry_on_allows_experiments_and_crash_reports_off_self_hosted(
    api_base: str, console_base_url: str, allowed: bool, build_config: ConfigBuilder
) -> None:
    config = build_config(
        enable_telemetry=True,
        experiments={"enable": True},
        console_base_url=console_base_url,
        providers=[_mistral(api_base)],
    )

    assert experiments_allowed(config) is allowed
    assert crash_reports_allowed(config) is allowed


def test_telemetry_off_allows_neither(build_config: ConfigBuilder) -> None:
    config = build_config(enable_telemetry=False)

    assert experiments_allowed(config) is False
    assert crash_reports_allowed(config) is False


@pytest.mark.parametrize(
    ("console_base_url", "allowed"),
    [("https://console.mistral.ai", True), ("https://console.globalaegis.net", False)],
)
def test_without_a_mistral_provider_the_console_decides(
    console_base_url: str, allowed: bool, build_config: ConfigBuilder
) -> None:
    config = build_config(
        enable_telemetry=True,
        console_base_url=console_base_url,
        providers=[ProviderConfig(name="local", api_base="http://127.0.0.1:8080/v1")],
        models={"m": ModelConfig(name="m", provider="local", alias="m")},
        active_model="m",
    )

    assert crash_reports_allowed(config) is allowed


@pytest.mark.parametrize(
    ("api_base", "transcription", "speech"),
    [
        ("https://api.mistral.ai/v1", "wss://api.mistral.ai", "https://api.mistral.ai"),
        (
            "https://api.eu.mistral.ai/v1",
            "wss://api.mistral.ai",
            "https://api.mistral.ai",
        ),
        (
            "https://api.customer.mistral.ai/v1",
            "wss://api.customer.mistral.ai",
            "https://api.customer.mistral.ai",
        ),
        (
            "https://api.asml.example/v1",
            "wss://api.asml.example",
            "https://api.asml.example",
        ),
        ("http://10.0.0.5:8080/v1", "ws://10.0.0.5:8080", "http://10.0.0.5:8080"),
    ],
)
def test_default_voice_follows_the_mistral_provider(
    api_base: str, transcription: str, speech: str, build_config: ConfigBuilder
) -> None:
    config = build_config(providers=[_mistral(api_base)])

    assert _voice_servers(config) == (transcription, speech)
    # The stored config keeps the built-in addresses: only the lookup follows.
    assert [p.api_base for p in config.transcribe_providers] == ["wss://api.mistral.ai"]
    assert [p.api_base for p in config.tts_providers] == ["https://api.mistral.ai"]


@pytest.mark.asyncio
async def test_a_configured_voice_address_is_kept() -> None:
    orchestrator = await build_default_orchestrator({
        "providers": [_mistral("https://api.asml.example/v1").model_dump()],
        "transcribe_providers": [
            TranscribeProviderConfig(
                name="mistral",
                api_base="wss://voice.asml.example",
                api_key_env_var="MISTRAL_API_KEY",
            ).model_dump()
        ],
    })

    assert _voice_servers(orchestrator.config) == (
        "wss://voice.asml.example",
        "https://api.asml.example",
    )


@pytest.mark.asyncio
async def test_built_in_voice_entries_in_a_layer_still_follow_the_deployment() -> None:
    # Configs from before July 2026 hold the built-in entries Vibe wrote there,
    # and a managed config may add a provider of its own beside them.
    orchestrator = await build_default_orchestrator({
        "providers": [_mistral("https://api.asml.example/v1").model_dump()],
        "transcribe_providers": [
            TranscribeProviderConfig(
                name="mistral",
                api_base="wss://api.mistral.ai",
                api_key_env_var="MISTRAL_API_KEY",
            ).model_dump()
        ],
        "tts_providers": [
            TTSProviderConfig(name="other", api_base="https://tts.example").model_dump()
        ],
    })

    assert _voice_servers(orchestrator.config) == (
        "wss://api.asml.example",
        "https://api.asml.example",
    )


def test_default_voice_uses_the_mistral_provider_key(
    build_config: ConfigBuilder,
) -> None:
    mistral = _mistral("https://api.asml.example/v1").model_copy(
        update={"api_key_env_var": "ASML_API_KEY"}
    )
    config = build_config(providers=[mistral])

    transcription = config.get_transcribe_provider_for_model(
        config.get_active_transcribe_model()
    )
    speech = config.get_tts_provider_for_model(config.get_active_tts_model())

    assert transcription.api_key_env_var == "ASML_API_KEY"
    assert speech.api_key_env_var == "ASML_API_KEY"


def _voice_servers(config: VibeConfigSchema) -> tuple[str, str]:
    transcription = config.get_transcribe_provider_for_model(
        config.get_active_transcribe_model()
    )
    speech = config.get_tts_provider_for_model(config.get_active_tts_model())
    return transcription.api_base, speech.api_base


def test_a_self_hosted_deployment_says_so_in_the_log(
    build_config: ConfigBuilder, caplog: pytest.LogCaptureFixture
) -> None:
    config = build_config(providers=[_mistral("https://api.asml.example/v1")])

    with caplog.at_level(logging.WARNING, logger="vibe"):
        log_self_hosted_services(config)

    assert (
        "Self-hosted deployment (api.asml.example): "
        "experiments and crash reports are off"
    ) in caplog.text


def test_saas_logs_nothing(
    build_config: ConfigBuilder, caplog: pytest.LogCaptureFixture
) -> None:
    config = build_config(providers=[_mistral("https://api.mistral.ai/v1")])

    with caplog.at_level(logging.INFO, logger="vibe"):
        log_self_hosted_services(config)

    assert "Self-hosted" not in caplog.text


def test_normalize_origin_does_not_append_v1() -> None:
    assert normalize_origin("https://api.custom.example.com") == (
        "https://api.custom.example.com"
    )


def test_normalize_origin_strips_trailing_slash_and_adds_scheme() -> None:
    assert normalize_origin("api.custom.example.com/") == (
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


@pytest.mark.parametrize(
    ("api_base", "console_base_url", "sign_in_api_base", "skipped"),
    [
        pytest.param(
            "https://api.mistral.ai/v1",
            "https://console.mistral.ai",
            "https://api.mais.example/v1",
            True,
            id="signed-in-on-prem",
        ),
        pytest.param(
            "https://api.mistral.ai/v1",
            "https://console.mais.example",
            None,
            True,
            id="self-hosted-console",
        ),
        pytest.param(
            "https://api.mistral.ai/v1",
            "https://console.mistral.ai",
            "https://api.mistral.ai/v1",
            False,
            id="signed-in-saas",
        ),
        pytest.param(
            "https://api.acme.dc.mistral.ai/v1",
            "https://console.mistral.ai",
            "https://api.acme.dc.mistral.ai/v1",
            False,
            id="connected-private-cloud",
        ),
        pytest.param(
            "https://api.acme.example/v1",
            "https://console.mistral.ai",
            None,
            False,
            id="vanity-api-base",
        ),
        pytest.param(
            "https://api.mistral.ai/v1",
            "https://console.mistral.ai",
            None,
            False,
            id="saas",
        ),
    ],
)
def test_console_account_reads_are_skipped_only_off_mistral_ai(
    api_base: str,
    console_base_url: str,
    sign_in_api_base: str | None,
    skipped: bool,
    build_config: ConfigBuilder,
) -> None:
    """*Prepare*: A session signed in to a server, or not, with a console on
    ``mistral.ai`` or off it.
    *Do*: Ask whether the console's account and billing reads are skipped.
    *Assert*: Skipped for a sign-in to a server off ``mistral.ai`` and for a
    self-hosted console. Connected Private Cloud and a tenant under its own
    API domain still read their plan from ``console.mistral.ai``.
    """
    # Prepare
    config = build_config(
        console_base_url=console_base_url, providers=[_mistral(api_base)]
    )

    # Do
    result = skips_console_account_reads(config, sign_in_api_base)

    # Assert
    assert result is skipped


@pytest.mark.parametrize(
    ("origin_rewrite", "sign_in_api_base", "skipped"),
    [
        pytest.param(True, None, False, id="proxied-console"),
        pytest.param(False, None, True, id="self-hosted-console"),
        pytest.param(
            True,
            "https://api.mais.example/v1",
            True,
            id="proxied-but-signed-in-on-prem",
        ),
    ],
)
def test_a_split_horizon_console_keeps_its_account_reads(
    origin_rewrite: bool,
    sign_in_api_base: str | None,
    skipped: bool,
    build_config: ConfigBuilder,
) -> None:
    """*Prepare*: A console off ``mistral.ai``, on a provider that rewrites
    the browser sign-in origin (a split-horizon proxy such as SAP Cloud
    Connector in front of Mistral's console), or not.
    *Do*: Ask whether the console's account and billing reads are skipped.
    *Assert*: The proxy keeps its reads; a console of its own, or a sign-in
    to an on-prem server, still skips them.
    """
    # Prepare
    provider = _mistral("https://api.mistral.ai/v1").model_copy(
        update={"browser_auth_allow_origin_rewrite": origin_rewrite}
    )
    config = build_config(
        console_base_url="https://connector.acme.internal:443", providers=[provider]
    )

    # Do
    result = skips_console_account_reads(config, sign_in_api_base)

    # Assert
    assert result is skipped
