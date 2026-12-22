from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
import sys
from typing import Literal, cast
from urllib.parse import urlsplit

from vibe.utils.session_environment import session_variables

_SSH_SESSION_ENV_VARS = ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")


def oidc_enabled(*, environ: Mapping[str, str] | None = None) -> bool:
    """Whether CLI OIDC has a client registration for the configured issuer.

    Built-in SaaS issuers (``https://auth.mistral.ai`` and
    ``https://auth.globalaegis.net``) carry dedicated CLI registrations so
    OIDC is unconditionally enabled for them. A custom
    ``VIBE_CLI_OIDC_ISSUER`` requires an explicit ``VIBE_CLI_OIDC_CLIENT_ID``.
    """
    env = os.environ if environ is None else environ
    issuer = env.get("VIBE_CLI_OIDC_ISSUER", _DEFAULT_ISSUER)
    registration = _CLI_REGISTRATIONS.get(issuer)
    client_id = env.get(
        "VIBE_CLI_OIDC_CLIENT_ID",
        registration.client_id if registration is not None else "",
    )
    return bool(issuer and client_id)


type OidcFlow = Literal["browser", "device"]
type OidcFlowPreference = Literal["auto", "browser", "device"]
type OidcFlowFallback = Literal[
    "browser_to_device", "device_to_browser", "skipped_unsupported"
]
type OidcFlowFallbackReason = Literal["callback_bind_error"]
_ASCII_PRINTABLE_MIN = 0x20
_ASCII_DEL = 0x7F


def has_control_chars(value: str) -> bool:
    return any(ord(ch) < _ASCII_PRINTABLE_MIN or ord(ch) == _ASCII_DEL for ch in value)


type OidcErrorType = Literal["oidc_error", "storage_error", "unexpected_error"]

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
    # Regional API origins that also accept the ID token minted for ``audience``.
    regional_api_origins: tuple[str, ...] = ()


# Dedicated CLI registrations: sre-infra PR #10140, VIBE-5365.
_CLI_REGISTRATIONS = {
    "https://auth.globalaegis.net": _CliRegistration(
        client_id="3484b11e-2029-4a52-b289-dc826fc03c00",
        audience="https://api.globalaegis.net",
        web_origins=("https://chat.globalaegis.net", "https://console.globalaegis.net"),
        regional_api_origins=("https://api.eu.globalaegis.net",),
    ),
    "https://auth.mistral.ai": _CliRegistration(
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        web_origins=("https://chat.mistral.ai", "https://console.mistral.ai"),
        regional_api_origins=("https://api.eu.mistral.ai", "https://api.us.mistral.ai"),
    ),
}
_DEFAULT_ISSUER = "https://auth.mistral.ai"


type NormalizedOrigin = tuple[str, str, int]


def normalized_origin(
    value: str, *, bare_origin: bool = True, allow_websocket: bool = False
) -> NormalizedOrigin | None:
    """Return ``(scheme, host, port)`` for a valid HTTP(S) (or WS(S) when
    ``allow_websocket`` is True) URL, else ``None``.

    Rejects control characters, whitespace, embedded userinfo, invalid ports,
    and — when ``bare_origin`` is True — any non-root path, query, or fragment.
    """
    if not value or has_control_chars(value) or any(ch.isspace() for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme
    if allow_websocket:
        scheme = {"wss": "https", "ws": "http"}.get(scheme, scheme)
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if bare_origin and (
        parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        return None
    default_port = 80 if scheme == "http" else 443
    return scheme, parsed.hostname, port if port is not None else default_port


@dataclass(frozen=True, slots=True)
class RegisteredAudienceAlias:
    """A first-party web or regional API origin that accepts the ID token
    issued for a registration's primary ``audience``.
    """

    issuer: str
    audience: str


def _build_registered_audience_aliases() -> dict[
    NormalizedOrigin, RegisteredAudienceAlias
]:
    aliases: dict[NormalizedOrigin, RegisteredAudienceAlias] = {}
    for issuer, registration in _CLI_REGISTRATIONS.items():
        alias = RegisteredAudienceAlias(issuer=issuer, audience=registration.audience)
        for candidate in (
            *registration.web_origins,
            *registration.regional_api_origins,
        ):
            key = normalized_origin(candidate)
            if key is None:
                raise ValueError(f"Invalid registered origin: {candidate!r}")
            aliases[key] = alias
    return aliases


_REGISTERED_AUDIENCE_ALIASES = _build_registered_audience_aliases()


def _build_registered_console_origins() -> frozenset[NormalizedOrigin]:
    origins: set[NormalizedOrigin] = set()
    for registration in _CLI_REGISTRATIONS.values():
        for candidate in registration.web_origins:
            key = normalized_origin(candidate)
            if key is not None and key[1].startswith("console."):
                origins.add(key)
    return frozenset(origins)


def _build_registered_primary_audiences() -> frozenset[NormalizedOrigin]:
    origins: set[NormalizedOrigin] = set()
    for registration in _CLI_REGISTRATIONS.values():
        key = normalized_origin(registration.audience)
        if key is not None:
            origins.add(key)
    return frozenset(origins)


_REGISTERED_CONSOLE_ORIGINS = _build_registered_console_origins()
_REGISTERED_PRIMARY_AUDIENCES = _build_registered_primary_audiences()


def is_registered_console_origin(origin: str) -> bool:
    """Whether ``origin`` is a registered first-party console origin."""
    key = normalized_origin(origin)
    return key is not None and key in _REGISTERED_CONSOLE_ORIGINS


def is_registered_primary_audience(origin: str) -> bool:
    """Whether ``origin`` is a registered first-party primary API audience."""
    key = normalized_origin(origin)
    return key is not None and key in _REGISTERED_PRIMARY_AUDIENCES


def registered_audience_alias(origin: str) -> RegisteredAudienceAlias | None:
    """The registration whose ID token ``origin`` (``scheme://host[:port]``)
    accepts as an alias for its primary audience (first-party web or regional
    API origin), or ``None`` otherwise (including for the primary audience).
    """
    normalized = normalized_origin(origin)
    if normalized is None:
        return None
    return _REGISTERED_AUDIENCE_ALIASES.get(normalized)


class OidcError(Exception):
    """A safe-to-display error from the isolated CLI experiment."""

    def __init__(self, message: str, *, reason: OidcErrorReason | None = None) -> None:
        super().__init__(message)
        self.reason: OidcErrorReason | None = reason


def _oidc_config_from_env() -> OidcConfig:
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
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise OidcError("Invalid OIDC URL") from None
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


def is_ssh_session(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``environ`` (default: active session variables) indicates an SSH session."""
    env = session_variables() if environ is None else environ
    return any(bool(env.get(var, "").strip()) for var in _SSH_SESSION_ENV_VARS)


def has_graphical_display(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``environ`` (default: active session variables) exposes an X11 or Wayland display."""
    env = session_variables() if environ is None else environ
    return bool(
        env.get("DISPLAY", "").strip() or env.get("WAYLAND_DISPLAY", "").strip()
    )


def is_explicit_oidc_flow(
    requested: OidcFlowPreference | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether ``requested`` or ``VIBE_CLI_OIDC_FLOW`` explicitly pinned a concrete flow."""
    if requested in {"browser", "device"}:
        return True
    env = session_variables() if environ is None else environ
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
    env = session_variables() if environ is None else environ
    configured = env.get("VIBE_CLI_OIDC_FLOW", "").strip().lower()
    if configured in {"browser", "device"}:
        return cast(OidcFlow, configured)
    if configured not in {"", "auto"}:
        raise OidcError("VIBE_CLI_OIDC_FLOW must be 'auto', 'browser', or 'device'")
    plat = sys.platform if platform is None else platform
    has_display = has_graphical_display(env)
    over_ssh = is_ssh_session(env)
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

    def _matched_registration(self) -> _CliRegistration | None:
        """The built-in registration matching both ``issuer`` and ``audience``."""
        registration = _CLI_REGISTRATIONS.get(self.issuer)
        if registration is None:
            return None
        audience_origin = normalized_origin(self.audience)
        if audience_origin is None or audience_origin != normalized_origin(
            registration.audience
        ):
            return None
        return registration

    @property
    def web_origins(self) -> tuple[str, ...]:
        registration = self._matched_registration()
        return registration.web_origins if registration is not None else ()

    @property
    def regional_api_origins(self) -> tuple[str, ...]:
        registration = self._matched_registration()
        return registration.regional_api_origins if registration is not None else ()

    @classmethod
    def from_env(cls) -> OidcConfig:
        return _oidc_config_from_env()
