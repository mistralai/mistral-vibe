from __future__ import annotations

import os
import sys

import pytest

from vibe.core.config._defaults import PUBLIC_REGIONAL_MISTRAL_API_HOSTS
from vibe.setup.auth._oidc_config import (
    _CLI_REGISTRATIONS,
    OidcConfig,
    OidcError,
    RegisteredAudienceAlias,
    declared_audience_aliases,
    has_graphical_display,
    is_explicit_oidc_flow,
    is_ssh_session,
    oidc_enabled,
    registered_audience_alias,
    resolve_oidc_flow,
)
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


@pytest.fixture(autouse=True)
def clean_oidc_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)


def test_default_env_selects_dedicated_production_registration():
    # Producer: sre-infra PR #10140, docs/runbooks/vibe-oidc/vibe-code-cli-production.json.
    config = OidcConfig.from_env()
    assert config.issuer == "https://auth.mistral.ai"
    assert config.client_id == "829da7e7-628f-4795-829a-8cca609c76d4"
    assert config.audience == "https://api.mistral.ai"
    assert config.web_origins == (
        "https://chat.mistral.ai",
        "https://console.mistral.ai",
    )
    assert config.regional_api_origins == (
        "https://api.eu.mistral.ai",
        "https://api.us.mistral.ai",
    )


def test_prod_regional_api_origins_are_subset_of_public_regional_mistral_hosts():
    """Prod OIDC regional origins must stay a subset of public regional routing hosts.

    ``_CLI_REGISTRATIONS`` is hardcoded on purpose: a region joins it only once
    its regional API / ``albe`` accepts ``auth.mistral.ai`` ID tokens. Checking
    a subset (rather than equality) still catches typos and stale entries
    without pressuring future additions to ``PUBLIC_REGIONAL_MISTRAL_API_HOSTS``
    into prematurely widening the OIDC token allowlist.
    """
    config = OidcConfig.from_env()
    assert set(config.regional_api_origins) <= {
        f"https://{host}" for host in PUBLIC_REGIONAL_MISTRAL_API_HOSTS
    }


def _configure_acme(monkeypatch) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "acme-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")


def test_no_staging_registration_is_built_in(monkeypatch):
    assert list(_CLI_REGISTRATIONS) == ["https://auth.mistral.ai"]
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.acme.example")
    assert oidc_enabled() is False
    with pytest.raises(OidcError, match="CLIENT_ID"):
        OidcConfig.from_env()


def test_issuer_without_built_in_registration_takes_origins_from_env(monkeypatch):
    _configure_acme(monkeypatch)
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_WEB_ORIGINS",
        " https://chat.acme.example/ , HTTPS://CONSOLE.ACME.EXAMPLE:443,",
    )
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.acme.example:8443"
    )
    config = OidcConfig.from_env()
    assert config.issuer == "https://auth.acme.example"
    assert config.client_id == "acme-cli"
    assert config.audience == "https://api.acme.example"
    assert config.web_origins == (
        "https://chat.acme.example",
        "https://console.acme.example",
    )
    assert config.regional_api_origins == ("https://api.eu.acme.example:8443",)


def test_configured_origins_deduplicate_preserving_order(monkeypatch):
    _configure_acme(monkeypatch)
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_WEB_ORIGINS",
        " https://Chat.ACME.Example:443/ , https://console.acme.example , "
        "https://chat.acme.example , https://[::1]:8443 , https://[::1]:8443/ ",
    )
    monkeypatch.setenv(
        "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS",
        "https://api.eu.acme.example:443, https://API.EU.ACME.EXAMPLE/",
    )
    config = OidcConfig.from_env()
    assert config.web_origins == (
        "https://chat.acme.example",
        "https://console.acme.example",
        "https://[::1]:8443",
    )
    assert config.regional_api_origins == ("https://api.eu.acme.example",)


@pytest.mark.parametrize(
    "name", ["VIBE_CLI_OIDC_WEB_ORIGINS", "VIBE_CLI_OIDC_REGIONAL_API_ORIGINS"]
)
@pytest.mark.parametrize(
    "raw_value",
    [
        "https://chat.acme.example\n",
        "https://chat.acme.example\r",
        "https://chat.acme.example\t",
        "\x01https://chat.acme.example",
        "https://chat.acme.example\x7f",
        "https://chat.acme.example\u00a0",
    ],
)
def test_configured_origins_reject_control_chars_and_non_ascii_whitespace(
    monkeypatch, name: str, raw_value: str
):
    _configure_acme(monkeypatch)
    monkeypatch.setenv(name, raw_value)
    with pytest.raises(OidcError):
        OidcConfig.from_env()


def test_origins_from_env_rejects_nul_control_char(monkeypatch):
    from vibe.setup.auth._oidc_config import _origins_from_env

    monkeypatch.setattr(
        os, "environ", {"VIBE_CLI_OIDC_WEB_ORIGINS": "\x00https://chat.acme.example"}
    )
    with pytest.raises(OidcError, match="control characters"):
        _origins_from_env("VIBE_CLI_OIDC_WEB_ORIGINS")


def test_issuer_without_built_in_registration_has_no_origins_by_default(monkeypatch):
    _configure_acme(monkeypatch)
    config = OidcConfig.from_env()
    assert config.web_origins == ()
    assert config.regional_api_origins == ()


@pytest.mark.parametrize(
    ("name", "value", "match"),
    [
        ("VIBE_CLI_OIDC_WEB_ORIGINS", "http://chat.acme.example", "HTTPS"),
        ("VIBE_CLI_OIDC_WEB_ORIGINS", "https://chat.acme.example/app", "HTTPS"),
        ("VIBE_CLI_OIDC_WEB_ORIGINS", "https://chat.mistral.ai", "built-in"),
        ("VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.eu.mistral.ai", "built-in"),
        ("VIBE_CLI_OIDC_REGIONAL_API_ORIGINS", "https://api.mistral.ai", "built-in"),
    ],
)
def test_configured_origins_must_be_https_and_not_built_in(
    monkeypatch, name: str, value: str, match: str
):
    _configure_acme(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(OidcError, match=match):
        OidcConfig.from_env()


@pytest.mark.parametrize(
    ("audience", "match"),
    [
        ("https://api.acme.example/v1", "audience must be a bare HTTPS origin"),
        ("https://api.mistral.ai", "audience must not be a built-in origin"),
    ],
)
def test_configured_origins_error_names_the_audience_it_rejects(
    monkeypatch, audience: str, match: str
):
    _configure_acme(monkeypatch)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", audience)
    monkeypatch.setenv("VIBE_CLI_OIDC_WEB_ORIGINS", "https://chat.acme.example")
    with pytest.raises(OidcError, match=match):
        OidcConfig.from_env()


@pytest.mark.parametrize(
    "origin", ["https://chat.acme.example", "https://chat.mistral.ai"]
)
def test_configured_origins_never_widen_the_built_in_registration(
    monkeypatch, origin: str
):
    monkeypatch.setenv("VIBE_CLI_OIDC_WEB_ORIGINS", origin)
    with pytest.raises(OidcError, match="VIBE_CLI_OIDC_WEB_ORIGINS and"):
        OidcConfig.from_env()
    # A trailing slash still names the built-in issuer.
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.mistral.ai/")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "another-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "https://api.acme.example")
    with pytest.raises(OidcError, match="no built-in registration"):
        OidcConfig.from_env()


@pytest.mark.parametrize(
    "issuer", ["https://auth.mistral.ai/", "HTTPS://Auth.Mistral.AI:443"]
)
def test_built_in_issuer_however_spelled_keeps_its_registration(
    monkeypatch, issuer: str
):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", issuer)
    for name in ("CLIENT_ID", "AUDIENCE", "WEB_ORIGINS", "REGIONAL_API_ORIGINS"):
        monkeypatch.delenv(f"VIBE_CLI_OIDC_{name}", raising=False)
    assert oidc_enabled() is True
    config = OidcConfig.from_env()
    # Spelled as discovery returns it: the client compares the exact string.
    assert config.issuer == "https://auth.mistral.ai"
    assert config.client_id == "829da7e7-628f-4795-829a-8cca609c76d4"
    assert config.audience == "https://api.mistral.ai"
    assert config.web_origins == (
        "https://chat.mistral.ai",
        "https://console.mistral.ai",
    )
    assert config.regional_api_origins == (
        "https://api.eu.mistral.ai",
        "https://api.us.mistral.ai",
    )


@pytest.mark.parametrize(
    "issuer",
    [
        "https://user@auth.mistral.ai",
        "https://auth.mistral.ai/?tenant=x",
        "https://auth.mistral.ai/#x",
        "https://auth.mistral.ai?",
        "https://auth.mistral.ai#",
        " https://auth.mistral.ai",
        "http://auth.mistral.ai",
    ],
)
def test_malformed_built_in_issuer_is_rejected_not_respelled(monkeypatch, issuer: str):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", issuer)
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert oidc_enabled() is False
    with pytest.raises(OidcError, match="OIDC URLs"):
        OidcConfig.from_env()


def test_configured_origins_require_an_audience(monkeypatch):
    _configure_acme(monkeypatch)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "")
    monkeypatch.setenv("VIBE_CLI_OIDC_WEB_ORIGINS", "https://chat.acme.example")
    with pytest.raises(OidcError, match="AUDIENCE"):
        OidcConfig.from_env()


def test_explicit_registration_overrides_remain_available(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "another-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "")
    config = OidcConfig.from_env()
    assert config.client_id == "another-cli"
    assert config.audience == ""
    assert config.web_origins == ()
    assert config.regional_api_origins == ()


@pytest.mark.parametrize(
    ("audience", "expected_regional", "expected_web"),
    [
        ("https://api.custom.example", (), ()),
        ("https://api.eu.mistral.ai", (), ()),
        ("https://api.us.mistral.ai", (), ()),
        ("http://127.0.0.1:8000", (), ()),
        ("https://api.mistral.ai/custom", (), ()),
        (
            "https://api.mistral.ai/",
            ("https://api.eu.mistral.ai", "https://api.us.mistral.ai"),
            ("https://chat.mistral.ai", "https://console.mistral.ai"),
        ),
        (
            "https://api.mistral.ai:443",
            ("https://api.eu.mistral.ai", "https://api.us.mistral.ai"),
            ("https://chat.mistral.ai", "https://console.mistral.ai"),
        ),
        (
            "HTTPS://API.MISTRAL.AI:443/",
            ("https://api.eu.mistral.ai", "https://api.us.mistral.ai"),
            ("https://chat.mistral.ai", "https://console.mistral.ai"),
        ),
    ],
)
def test_custom_audience_override_does_not_inherit_registration_aliases(
    monkeypatch,
    audience: str,
    expected_regional: tuple[str, ...],
    expected_web: tuple[str, ...],
):
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", audience)
    config = OidcConfig.from_env()
    assert config.regional_api_origins == expected_regional
    assert config.web_origins == expected_web


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        (
            "https://chat.mistral.ai",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://console.mistral.ai",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://api.eu.mistral.ai",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://api.eu.mistral.ai/",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://api.eu.mistral.ai:443",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "HTTPS://API.EU.MISTRAL.AI:443/",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://api.us.mistral.ai",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://api.us.mistral.ai/",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "https://api.us.mistral.ai:443",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        (
            "HTTPS://API.US.MISTRAL.AI:443/",
            RegisteredAudienceAlias(
                "https://auth.mistral.ai", "https://api.mistral.ai"
            ),
        ),
        ("https://api.mistral.ai", None),
        ("https://api.eu.acme.example", None),
        ("https://chat.acme.example", None),
        ("https://api.ap.mistral.ai", None),
        ("https://api.acme.mistral.ai", None),
        ("https://api.custom.example", None),
        ("https://api.eu.mistral.ai:8443", None),
        ("https://api.us.mistral.ai:8443", None),
        ("https://api.eu.mistral.ai:99999", None),
        ("https://[::1", None),
        ("http://api.eu.mistral.ai", None),
        ("http://api.us.mistral.ai", None),
        ("https://api.eu.mistral.ai/v1", None),
        ("https://api.us.mistral.ai/v1", None),
        ("https://user:pass@api.eu.mistral.ai", None),
        ("https://@api.eu.mistral.ai", None),
        ("https://api.eu.mistral.ai\n", None),
        ("https://api.eu.mistral.ai\t", None),
        ("https://api.eu.mistral.ai?x=1", None),
        ("https://api.eu.mistral.ai#frag", None),
        ("https://api.eu.mistral.ai?", None),
        ("https://api.eu.mistral.ai#", None),
    ],
)
def test_registered_audience_alias_maps_web_and_regional_api_origins(
    origin: str, expected: RegisteredAudienceAlias | None
):
    assert registered_audience_alias(origin) == expected


ACME = RegisteredAudienceAlias("https://auth.acme.example", "https://api.acme.example")


def test_declared_audience_aliases_extend_but_never_override_built_in_ones():
    declared = declared_audience_aliases(
        ACME.issuer,
        ACME.audience,
        ["https://chat.acme.example", "https://api.eu.acme.example/"],
    )
    assert registered_audience_alias("https://chat.acme.example", declared) == ACME
    assert registered_audience_alias("HTTPS://API.EU.ACME.EXAMPLE:443", declared) == (
        ACME
    )
    assert registered_audience_alias("https://chat.acme.example") is None
    assert registered_audience_alias("https://api.acme.example", declared) is None
    assert registered_audience_alias(
        "https://chat.mistral.ai", declared
    ) == RegisteredAudienceAlias("https://auth.mistral.ai", "https://api.mistral.ai")


@pytest.mark.parametrize(
    ("issuer", "audience", "origin", "match"),
    [
        (
            "https://auth.mistral.ai",
            "https://api.mistral.ai",
            "https://chat.acme.example",
            "built-in registration",
        ),
        (
            "https://auth.mistral.ai/",
            ACME.audience,
            "https://chat.acme.example",
            "built-in registration",
        ),
        (
            "HTTPS://AUTH.MISTRAL.AI",
            ACME.audience,
            "https://chat.acme.example",
            "built-in registration",
        ),
        (ACME.issuer, ACME.audience, "http://chat.acme.example", "HTTPS"),
        (ACME.issuer, ACME.audience, "https://chat.acme.example/app", "HTTPS"),
        (ACME.issuer, ACME.audience, "https://console.mistral.ai", "built-in origin"),
        (ACME.issuer, ACME.audience, "https://api.mistral.ai", "built-in origin"),
        (ACME.issuer, ACME.audience, "https://chat.mistral.ai.", "HTTPS"),
        (ACME.issuer, "https://api.mistral.ai.", "https://chat.acme.example", "HTTPS"),
        (
            "http://auth.acme.example",
            ACME.audience,
            "https://chat.acme.example",
            "HTTPS",
        ),
        (ACME.issuer, "http://api.acme.example", "https://chat.acme.example", "HTTPS"),
    ],
)
def test_declared_audience_aliases_reject_unsafe_declarations(
    issuer: str, audience: str, origin: str, match: str
):
    with pytest.raises(OidcError, match=match):
        declared_audience_aliases(issuer, audience, [origin])


@pytest.mark.parametrize(
    "audience", ["http://api.mistral.ai", "https://user:pw@api.mistral.ai"]
)
def test_audience_receiving_id_tokens_must_be_https(monkeypatch, audience):
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", audience)
    with pytest.raises(OidcError, match="HTTPS"):
        OidcConfig.from_env()


@pytest.mark.parametrize("audience", ["https://[::1", "https://api.mistral.ai:99999"])
def test_malformed_oidc_audience_url_raises_oidc_error(monkeypatch, audience):
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", audience)
    with pytest.raises(OidcError, match="Invalid OIDC URL"):
        OidcConfig.from_env()


def test_loopback_audience_may_use_http_for_local_testing(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "http://127.0.0.1:8000")
    assert OidcConfig.from_env().audience == "http://127.0.0.1:8000"


def test_unknown_issuer_requires_explicit_client_id(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    with pytest.raises(OidcError, match="CLIENT_ID"):
        OidcConfig.from_env()
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "custom-client")
    assert OidcConfig.from_env().audience == ""


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
@pytest.mark.parametrize(
    "raw_value",
    [None, "", "0", "false", "FALSE", "no", "off", "1", "true", "yes", "on"],
)
def test_oidc_enabled_ignores_removed_kill_switch_for_registered_issuers(
    monkeypatch: pytest.MonkeyPatch, platform: str, raw_value: str | None
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    if raw_value is None:
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    else:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", raw_value)
    assert oidc_enabled() is True
    explicit_env = {} if raw_value is None else {"VIBE_CLI_OIDC_ENABLED": raw_value}
    assert oidc_enabled(environ=explicit_env) is True
    assert OidcConfig.from_env().issuer == "https://auth.mistral.ai"


def test_oidc_enabled_reflects_issuer_client_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    monkeypatch.delenv("VIBE_CLI_OIDC_CLIENT_ID", raising=False)
    assert oidc_enabled() is False
    assert (
        oidc_enabled(environ={"VIBE_CLI_OIDC_ISSUER": "https://issuer.example"})
        is False
    )

    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "custom-client")
    assert oidc_enabled() is True
    assert (
        oidc_enabled(
            environ={
                "VIBE_CLI_OIDC_ISSUER": "https://issuer.example",
                "VIBE_CLI_OIDC_CLIENT_ID": "custom-client",
            }
        )
        is True
    )


@pytest.mark.parametrize(
    ("env", "platform", "expected"),
    [
        ({}, "darwin", "browser"),
        ({}, "win32", "browser"),
        ({"DISPLAY": ":0"}, "linux", "browser"),
        ({"WAYLAND_DISPLAY": "wayland-0"}, "linux", "browser"),
        ({}, "linux", "device"),
        ({"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"}, "darwin", "device"),
        ({"SSH_TTY": "/dev/pts/0"}, "darwin", "device"),
        ({"SSH_TTY": "/dev/pts/0", "DISPLAY": ":0"}, "linux", "browser"),
        (
            {"SSH_CONNECTION": "1 2 3 4", "WAYLAND_DISPLAY": "wayland-0"},
            "linux",
            "browser",
        ),
        ({"SSH_CONNECTION": "1 2 3 4"}, "win32", "device"),
        ({"VIBE_CLI_OIDC_FLOW": "device"}, "darwin", "device"),
        ({"VIBE_CLI_OIDC_FLOW": "device", "DISPLAY": ":0"}, "linux", "device"),
        (
            {"VIBE_CLI_OIDC_FLOW": "browser", "SSH_CONNECTION": "1 2 3 4"},
            "linux",
            "browser",
        ),
        ({"VIBE_CLI_OIDC_FLOW": "browser"}, "linux", "browser"),
        ({"VIBE_CLI_OIDC_FLOW": "auto", "SSH_TTY": "/dev/pts/0"}, "darwin", "device"),
        ({"VIBE_CLI_OIDC_FLOW": "auto", "DISPLAY": ":0"}, "linux", "browser"),
        ({"VIBE_CLI_OIDC_FLOW": "  DEVICE  "}, "darwin", "device"),
    ],
)
def test_resolve_oidc_flow_auto_selects_and_honors_env_override(
    env: dict[str, str], platform: str, expected: str
) -> None:
    assert resolve_oidc_flow(environ=env, platform=platform) == expected


def test_resolve_oidc_flow_explicit_argument_wins_over_env() -> None:
    assert (
        resolve_oidc_flow(
            "browser",
            environ={"VIBE_CLI_OIDC_FLOW": "device", "SSH_TTY": "/dev/pts/0"},
            platform="linux",
        )
        == "browser"
    )
    assert (
        resolve_oidc_flow(
            "device",
            environ={"VIBE_CLI_OIDC_FLOW": "browser", "DISPLAY": ":0"},
            platform="darwin",
        )
        == "device"
    )
    assert (
        resolve_oidc_flow(
            "auto", environ={"VIBE_CLI_OIDC_FLOW": "device"}, platform="darwin"
        )
        == "device"
    )


@pytest.mark.parametrize(
    ("env", "platform", "expected"),
    [
        ({}, "darwin", "browser"),
        ({}, "win32", "browser"),
        ({"DISPLAY": ":0"}, "linux", "browser"),
        ({}, "linux", "device"),
        (
            {"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22", "DISPLAY": ":10"},
            "linux",
            "device",
        ),
        ({"SSH_TTY": "/dev/pts/0", "WAYLAND_DISPLAY": "wayland-0"}, "linux", "device"),
        ({"SSH_CLIENT": "10.0.0.1 1234 22", "DISPLAY": ":0"}, "darwin", "device"),
        ({"REMOTE_CONTAINERS": "true", "DISPLAY": ":0"}, "linux", "device"),
        ({"CODESPACES": "true", "DISPLAY": ":0"}, "linux", "device"),
        ({"REMOTE_CONTAINERS": "false", "DISPLAY": ":0"}, "linux", "browser"),
        ({"CODESPACES": "0", "DISPLAY": ":0"}, "linux", "browser"),
        (
            {
                "SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22",
                "DISPLAY": ":10",
                "VIBE_CLI_OIDC_FLOW": "browser",
            },
            "linux",
            "browser",
        ),
        ({"VIBE_CLI_OIDC_FLOW": "device"}, "darwin", "device"),
    ],
)
def test_resolve_oidc_flow_delegated_prefers_device_in_remote_sessions(
    env: dict[str, str], platform: str, expected: str
) -> None:
    assert (
        resolve_oidc_flow("auto", delegated=True, environ=env, platform=platform)
        == expected
    )


def test_resolve_oidc_flow_rejects_invalid_env_value() -> None:
    with pytest.raises(OidcError, match="VIBE_CLI_OIDC_FLOW"):
        resolve_oidc_flow(environ={"VIBE_CLI_OIDC_FLOW": "magic"}, platform="darwin")


@pytest.mark.parametrize(
    ("requested", "env", "expected"),
    [
        (None, {}, False),
        ("auto", {}, False),
        (None, {"VIBE_CLI_OIDC_FLOW": "auto"}, False),
        ("auto", {"VIBE_CLI_OIDC_FLOW": "auto"}, False),
        ("device", {}, True),
        ("browser", {}, True),
        (None, {"VIBE_CLI_OIDC_FLOW": "device"}, True),
        (None, {"VIBE_CLI_OIDC_FLOW": "browser"}, True),
        ("auto", {"VIBE_CLI_OIDC_FLOW": "device"}, True),
    ],
)
def test_is_explicit_oidc_flow(
    requested: str | None, env: dict[str, str], expected: bool
) -> None:
    assert is_explicit_oidc_flow(requested, environ=env) is expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({"SSH_CONNECTION": ""}, False),
        ({"SSH_TTY": "   "}, False),
        ({"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"}, True),
        ({"SSH_TTY": "/dev/ttys001"}, True),
        ({"SSH_CLIENT": "10.0.0.1 1234 22"}, True),
    ],
)
def test_is_ssh_session_matches_device_flow_env_vars(
    env: dict[str, str], expected: bool
) -> None:
    assert is_ssh_session(env) is expected


def test_is_ssh_session_reads_session_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 1234 10.0.0.2 22")
    assert is_ssh_session() is True
    with using_session_environment(SessionEnvironment.from_client({})):
        assert is_ssh_session() is False
        assert resolve_oidc_flow(platform="darwin") == "browser"
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    with using_session_environment(
        SessionEnvironment.from_client({"SSH_TTY": "/dev/ttys001"})
    ):
        assert is_ssh_session() is True
        assert resolve_oidc_flow(platform="darwin") == "device"


def test_oidc_flow_helpers_read_session_variables_over_process_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a shared app server, each client's session environment overrides the
    process environment for both ``is_explicit_oidc_flow`` and ``resolve_oidc_flow``.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "device")
    with using_session_environment(
        SessionEnvironment.from_client({"VIBE_CLI_OIDC_FLOW": "browser"})
    ):
        assert is_explicit_oidc_flow() is True
        assert resolve_oidc_flow(platform="linux") == "browser"

    with using_session_environment(SessionEnvironment.from_client({"DISPLAY": ":0"})):
        assert is_explicit_oidc_flow() is False
        assert resolve_oidc_flow(platform="linux") == "browser"

    monkeypatch.delenv("VIBE_CLI_OIDC_FLOW", raising=False)
    with using_session_environment(
        SessionEnvironment.from_client({"VIBE_CLI_OIDC_FLOW": "browser"})
    ):
        assert is_explicit_oidc_flow() is True
        assert resolve_oidc_flow(platform="darwin") == "browser"


def test_has_graphical_display_handles_x11_wayland_whitespace_and_session_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert has_graphical_display({}) is False
    assert has_graphical_display({"DISPLAY": "   ", "WAYLAND_DISPLAY": "\t"}) is False
    assert has_graphical_display({"DISPLAY": ":0"}) is True
    assert has_graphical_display({"WAYLAND_DISPLAY": "wayland-0"}) is True

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert has_graphical_display() is True
    with using_session_environment(SessionEnvironment.from_client({})):
        assert has_graphical_display() is False
    with using_session_environment(
        SessionEnvironment.from_client({"WAYLAND_DISPLAY": "wayland-0"})
    ):
        assert has_graphical_display() is True
