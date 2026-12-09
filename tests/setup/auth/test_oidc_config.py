from __future__ import annotations

import os

import pytest

from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    is_explicit_oidc_flow,
    oidc_enabled,
    resolve_oidc_flow,
)


@pytest.fixture(autouse=True)
def clean_oidc_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)


def test_flag_alone_selects_dedicated_production_registration(monkeypatch):
    # Producer: sre-infra PR #10140, docs/runbooks/vibe-oidc/vibe-code-cli-production.json.
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    config = OidcConfig.from_env()
    assert config.issuer == "https://auth.mistral.ai"
    assert config.client_id == "829da7e7-628f-4795-829a-8cca609c76d4"
    assert config.audience == "https://api.mistral.ai"
    assert config.web_origins == (
        "https://chat.mistral.ai",
        "https://console.mistral.ai",
    )


def test_staging_issuer_selects_dedicated_staging_registration(monkeypatch):
    # Producer: sre-infra PR #10140, docs/runbooks/vibe-oidc/vibe-code-cli-staging.json.
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://auth.globalaegis.net")
    config = OidcConfig.from_env()
    assert config.issuer == "https://auth.globalaegis.net"
    assert config.client_id == "3484b11e-2029-4a52-b289-dc826fc03c00"
    assert config.audience == "https://api.globalaegis.net"
    assert config.web_origins == (
        "https://chat.globalaegis.net",
        "https://console.globalaegis.net",
    )


def test_explicit_registration_overrides_remain_available(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "another-cli")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "")
    config = OidcConfig.from_env()
    assert config.client_id == "another-cli"
    assert config.audience == ""


@pytest.mark.parametrize(
    "audience", ["http://api.mistral.ai", "https://user:pw@api.mistral.ai"]
)
def test_audience_receiving_id_tokens_must_be_https(monkeypatch, audience):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", audience)
    with pytest.raises(OidcError, match="HTTPS"):
        OidcConfig.from_env()


def test_loopback_audience_may_use_http_for_local_testing(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", "http://127.0.0.1:8000")
    assert OidcConfig.from_env().audience == "http://127.0.0.1:8000"


def test_unknown_issuer_requires_explicit_client_id(monkeypatch):
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", "https://issuer.example")
    with pytest.raises(OidcError, match="CLIENT_ID"):
        OidcConfig.from_env()
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", "custom-client")
    assert OidcConfig.from_env().audience == ""


@pytest.mark.parametrize(
    "raw_value", [None, "", "  ", "1", "true", "TRUE", "yes", "on"]
)
def test_oidc_enabled_by_default_and_for_non_disable_values(
    monkeypatch: pytest.MonkeyPatch, raw_value: str | None
) -> None:
    if raw_value is None:
        monkeypatch.delenv("VIBE_CLI_OIDC_ENABLED", raising=False)
    else:
        monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", raw_value)
    assert oidc_enabled() is True
    assert OidcConfig.from_env().issuer == "https://auth.mistral.ai"


@pytest.mark.parametrize(
    "raw_value", ["0", "false", "FALSE", "False", " false ", "no", "NO", "off", "OFF"]
)
def test_explicit_rollback_values_disable_oidc(
    monkeypatch: pytest.MonkeyPatch, raw_value: str
) -> None:
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", raw_value)
    assert oidc_enabled() is False
    with pytest.raises(OidcError, match="disabled"):
        OidcConfig.from_env()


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
