from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
import sys
from typing import Literal, cast
from urllib.parse import urlsplit

_OIDC_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})


def oidc_enabled() -> bool:
    return (
        os.environ.get("VIBE_CLI_OIDC_ENABLED", "").strip().lower()
        not in _OIDC_DISABLED_VALUES
    )


type OidcFlow = Literal["browser", "device"]
type OidcFlowPreference = Literal["auto", "browser", "device"]
_ASCII_PRINTABLE_MIN = 0x20
_ASCII_DEL = 0x7F


def has_control_chars(value: str) -> bool:
    return any(ord(ch) < _ASCII_PRINTABLE_MIN or ord(ch) == _ASCII_DEL for ch in value)


type OidcErrorReason = Literal[
    "access_denied",
    "provider_error",
    "browser_timeout",
    "timeout",
    "network_error",
    "callback_bind_error",
    "storage_error",
    "cancelled",
    "oidc_error",
    "unexpected_error",
]


@dataclass(frozen=True, slots=True)
class _CliRegistration:
    client_id: str
    audience: str
    # First-party web origins that also accept the CLI ID token.
    web_origins: tuple[str, ...]


# Dedicated CLI registrations: sre-infra PR #10140, VIBE-5365.
_CLI_REGISTRATIONS = {
    "https://auth.globalaegis.net": _CliRegistration(
        client_id="3484b11e-2029-4a52-b289-dc826fc03c00",
        audience="https://api.globalaegis.net",
        web_origins=("https://chat.globalaegis.net", "https://console.globalaegis.net"),
    ),
    "https://auth.mistral.ai": _CliRegistration(
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        web_origins=("https://chat.mistral.ai", "https://console.mistral.ai"),
    ),
}
_DEFAULT_ISSUER = "https://auth.mistral.ai"


@dataclass(frozen=True, slots=True)
class RegisteredWebOrigin:
    """A first-party web origin that accepts the ID token issued for ``audience``."""

    issuer: str
    audience: str


def registered_web_origin(origin: str) -> RegisteredWebOrigin | None:
    """The registration whose ID token ``origin`` (``scheme://host[:port]``)
    accepts, when it is one of its first-party web origins.
    """
    for issuer, registration in _CLI_REGISTRATIONS.items():
        if origin in registration.web_origins:
            return RegisteredWebOrigin(issuer=issuer, audience=registration.audience)
    return None


class OidcError(Exception):
    """A safe-to-display error from the isolated CLI experiment."""

    def __init__(self, message: str, *, reason: OidcErrorReason | None = None) -> None:
        super().__init__(message)
        self.reason: OidcErrorReason | None = reason


def require_oidc_enabled() -> None:
    if not oidc_enabled():
        raise OidcError("CLI OIDC authentication is disabled")


def _oidc_config_from_env(*, require_flag: bool) -> OidcConfig:
    if require_flag:
        require_oidc_enabled()
    issuer = os.environ.get("VIBE_CLI_OIDC_ISSUER", _DEFAULT_ISSUER)
    registration = _CLI_REGISTRATIONS.get(issuer)
    client_id = os.environ.get(
        "VIBE_CLI_OIDC_CLIENT_ID",
        registration.client_id if registration is not None else "",
    )
    if not issuer or not client_id:
        raise OidcError("Set VIBE_CLI_OIDC_CLIENT_ID for the configured issuer")
    redirect = os.environ.get(
        "VIBE_CLI_OIDC_REDIRECT_URI", "http://127.0.0.1:8766/callback"
    )
    audience = os.environ.get(
        "VIBE_CLI_OIDC_AUDIENCE",
        registration.audience if registration is not None else "",
    )
    validate_oidc_url(issuer)
    validate_oidc_url(redirect, loopback=True)
    if audience:
        # The audience origin receives ID tokens: never over cleartext.
        validate_oidc_url(audience)
    scope = os.environ.get("VIBE_CLI_OIDC_SCOPE", "openid offline_access email profile")
    if "openid" not in scope.split():
        raise OidcError("OIDC scope must include openid")
    return OidcConfig(
        issuer=issuer,
        client_id=client_id,
        audience=audience,
        redirect_uri=redirect,
        scope=scope,
    )


def validate_oidc_url(
    value: str, *, loopback: bool = False, allow_query: bool = False
) -> str:
    if has_control_chars(value) or any(ch.isspace() for ch in value):
        raise OidcError("OIDC URLs must not contain whitespace or control characters")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise OidcError("Invalid OIDC URL port") from None
    local = parsed.hostname in {"127.0.0.1", "::1"}
    invalid_origin = (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    )
    invalid_scheme = parsed.scheme != "https" and not (
        local and parsed.scheme == "http"
    )
    if (
        invalid_origin
        or invalid_scheme
        or (parsed.query and not allow_query)
        or parsed.fragment
    ):
        raise OidcError("OIDC URLs must use HTTPS (HTTP is allowed only on loopback)")
    if loopback and (not local or parsed.scheme != "http" or not port):
        raise OidcError(
            "OIDC redirect must use HTTP on a loopback IP with a fixed port"
        )
    return value


def is_explicit_oidc_flow(
    requested: OidcFlowPreference | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether ``requested`` or ``VIBE_CLI_OIDC_FLOW`` explicitly pinned a concrete flow."""
    if requested in {"browser", "device"}:
        return True
    env = os.environ if environ is None else environ
    return env.get("VIBE_CLI_OIDC_FLOW", "").strip().lower() in {"browser", "device"}


def resolve_oidc_flow(
    requested: OidcFlowPreference | None = None,
    *,
    delegated: bool = False,
    environ: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> OidcFlow:
    """Choose between the loopback browser flow and the RFC 8628 device flow.

    Explicit ``requested`` (``"browser"`` or ``"device"``) wins over the
    environment. Otherwise ``VIBE_CLI_OIDC_FLOW`` (``auto``, ``browser``,
    ``device``) decides; ``auto`` picks ``device`` over SSH or on headless
    Linux when no ``DISPLAY``/``WAYLAND_DISPLAY`` is usable (a forwarded
    display still gets the browser flow) and ``browser`` everywhere else.

    When ``delegated`` is True (ACP ``browser-auth-delegated``), the browser
    opens on the client host rather than the agent host's display, so any
    remote session (SSH, Dev Containers, Codespaces) picks ``device`` even
    when ``DISPLAY``/``WAYLAND_DISPLAY`` is set, while still honoring explicit
    ``VIBE_CLI_OIDC_FLOW`` overrides and keeping automatic browser fallback.
    """
    if requested in {"browser", "device"}:
        return cast(OidcFlow, requested)
    env = os.environ if environ is None else environ
    configured = env.get("VIBE_CLI_OIDC_FLOW", "").strip().lower()
    if configured in {"browser", "device"}:
        return cast(OidcFlow, configured)
    if configured not in {"", "auto"}:
        raise OidcError("VIBE_CLI_OIDC_FLOW must be 'auto', 'browser', or 'device'")
    plat = sys.platform if platform is None else platform
    has_display = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    over_ssh = bool(
        env.get("SSH_CONNECTION") or env.get("SSH_TTY") or env.get("SSH_CLIENT")
    )
    if delegated:
        remote_container = any(
            env.get(var, "").strip().lower() not in {"", "0", "false"}
            for var in ("REMOTE_CONTAINERS", "CODESPACES")
        )
        if over_ssh or remote_container:
            return "device"
    # A forwarded display (X11/Wayland over SSH) can still run the loopback
    # browser flow, so only fall back to device when no display is usable.
    headless_linux = plat.startswith("linux") and not has_display
    return "device" if (over_ssh and not has_display) or headless_linux else "browser"


@dataclass(frozen=True, slots=True)
class OidcConfig:
    issuer: str
    client_id: str
    audience: str
    redirect_uri: str
    scope: str = "openid offline_access email profile"

    @property
    def web_origins(self) -> tuple[str, ...]:
        registration = _CLI_REGISTRATIONS.get(self.issuer)
        return registration.web_origins if registration is not None else ()

    @classmethod
    def from_env(cls, *, require_flag: bool = True) -> OidcConfig:
        return _oidc_config_from_env(require_flag=require_flag)
