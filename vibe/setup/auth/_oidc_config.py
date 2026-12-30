from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
import sys
from typing import Literal, cast
from urllib.parse import urlsplit

from vibe.utils.session_environment import session_variables

_SSH_SESSION_ENV_VARS = ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")


def oidc_enabled(*, environ: Mapping[str, str] | None = None) -> bool:
    """Whether CLI OIDC has a client registration for the configured issuer.

    The built-in issuer (``https://auth.mistral.ai``, however spelled) carries
    a dedicated CLI registration, so OIDC is unconditionally enabled for it.
    Any other ``VIBE_CLI_OIDC_ISSUER`` requires an explicit
    ``VIBE_CLI_OIDC_CLIENT_ID``.
    """
    env = os.environ if environ is None else environ
    issuer = env.get("VIBE_CLI_OIDC_ISSUER", _DEFAULT_ISSUER)
    try:
        built_in = _built_in_registration(validate_oidc_url(issuer))
    except OidcError:
        built_in = None
    client_id = env.get(
        "VIBE_CLI_OIDC_CLIENT_ID", built_in[1].client_id if built_in is not None else ""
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
_HTTPS_PORT = 443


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


# Dedicated CLI registration: sre-infra PR #10140, VIBE-5365. Other
# environments are configured through the VIBE_CLI_OIDC_* variables (CLI) or
# declared by the client at ``initialize`` (Desktop).
_CLI_REGISTRATIONS = {
    "https://auth.mistral.ai": _CliRegistration(
        client_id="829da7e7-628f-4795-829a-8cca609c76d4",
        audience="https://api.mistral.ai",
        web_origins=("https://chat.mistral.ai", "https://console.mistral.ai"),
        regional_api_origins=("https://api.eu.mistral.ai", "https://api.us.mistral.ai"),
    )
}
_DEFAULT_ISSUER = "https://auth.mistral.ai"


def _issuer_key(issuer: str) -> tuple[str, str, int | None, str] | str:
    try:
        parsed = urlsplit(issuer.strip())
        port = parsed.port
    except ValueError:
        return issuer
    scheme = parsed.scheme.lower()
    if port is None:
        port = {"https": 443, "http": 80}.get(scheme)
    return scheme, (parsed.hostname or "").rstrip("."), port, parsed.path.rstrip("/")


_BUILT_IN_BY_KEY = {
    _issuer_key(issuer): (issuer, registration)
    for issuer, registration in _CLI_REGISTRATIONS.items()
}


def _built_in_registration(issuer: str) -> tuple[str, _CliRegistration] | None:
    """The built-in issuer spelling (discovery compares the exact string) and
    registration for ``issuer``, however spelled (scheme and host case,
    default port, trailing slash), or ``None`` when none is built in.
    """
    return _BUILT_IN_BY_KEY.get(_issuer_key(issuer))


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
    if bare_origin and (parsed.path not in {"", "/"} or "?" in value or "#" in value):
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
_REGISTERED_ORIGINS = frozenset(_REGISTERED_AUDIENCE_ALIASES) | (
    _REGISTERED_PRIMARY_AUDIENCES
)


def is_registered_console_origin(origin: str) -> bool:
    """Whether ``origin`` is a registered first-party console origin."""
    key = normalized_origin(origin)
    return key is not None and key in _REGISTERED_CONSOLE_ORIGINS


def is_registered_primary_audience(origin: str) -> bool:
    """Whether ``origin`` is a registered first-party primary API audience."""
    key = normalized_origin(origin)
    return key is not None and key in _REGISTERED_PRIMARY_AUDIENCES


type AudienceAliases = Mapping[NormalizedOrigin, RegisteredAudienceAlias]


def registered_audience_alias(
    origin: str, declared: AudienceAliases | None = None
) -> RegisteredAudienceAlias | None:
    """The registration whose ID token ``origin`` (``scheme://host[:port]``)
    accepts as an alias for its primary audience (first-party web or regional
    API origin), or ``None`` otherwise (including for the primary audience).
    ``declared`` adds the aliases a client declared for an issuer that has no
    registration built in (``declared_audience_aliases``); built-in ones win.
    """
    normalized = normalized_origin(origin)
    if normalized is None:
        return None
    alias = _REGISTERED_AUDIENCE_ALIASES.get(normalized)
    if alias is None and declared:
        alias = declared.get(normalized)
    return alias


def declared_audience_aliases(
    issuer: str, audience: str, origins: Sequence[str]
) -> dict[NormalizedOrigin, RegisteredAudienceAlias]:
    """The aliases of a registration declared for an issuer that has none
    built in: ``origins`` accept the ID token ``issuer`` issues for
    ``audience``. Every URL must be HTTPS (``audience`` and ``origins`` bare
    origins), and an origin of a built-in registration cannot be claimed.

    Raises ``OidcError`` for a built-in issuer or an invalid URL.
    """
    if _built_in_registration(issuer) is not None:
        raise OidcError("The issuer has a built-in registration")
    validate_oidc_url(issuer)
    _check_declared_origin(audience, _AUDIENCE_LABEL)
    alias = RegisteredAudienceAlias(issuer=issuer, audience=audience)
    return {_check_declared_origin(origin, _ALIAS_LABEL): alias for origin in origins}


_AUDIENCE_LABEL = "The OIDC audience"
_ALIAS_LABEL = "Each OIDC alias origin"


def _check_declared_origin(value: str, label: str) -> NormalizedOrigin:
    """``value`` as a bare HTTPS origin that no built-in registration names:
    a declared audience or alias origin, which receives ID tokens.

    Raises ``OidcError`` naming ``label`` otherwise.
    """
    key = normalized_origin(value)
    # A trailing dot names the same DNS host under a key that the built-in
    # origin check would not match.
    if key is None or key[0] != "https" or key[1].endswith("."):
        raise OidcError(f"{label} must be a bare HTTPS origin")
    if key in _REGISTERED_ORIGINS:
        raise OidcError(f"{label} must not be a built-in origin")
    return key


class OidcError(Exception):
    """A safe-to-display error from the isolated CLI experiment."""

    def __init__(self, message: str, *, reason: OidcErrorReason | None = None) -> None:
        super().__init__(message)
        self.reason: OidcErrorReason | None = reason


def _oidc_config_from_env() -> OidcConfig:
    issuer = os.environ.get("VIBE_CLI_OIDC_ISSUER", _DEFAULT_ISSUER)
    registration: _CliRegistration | None = None
    # Validated as typed: only then does a built-in issuer take its
    # registration's spelling.
    if issuer and (built_in := _built_in_registration(validate_oidc_url(issuer))):
        issuer, registration = built_in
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
    validate_oidc_url(redirect, loopback=True)
    if audience:
        # The audience origin receives ID tokens: never over cleartext.
        validate_oidc_url(audience)
    scope = os.environ.get("VIBE_CLI_OIDC_SCOPE", "openid offline_access email profile")
    if "openid" not in scope.split():
        raise OidcError("OIDC scope must include openid")
    web_origins = _origins_from_env("VIBE_CLI_OIDC_WEB_ORIGINS")
    regional_api_origins = _origins_from_env("VIBE_CLI_OIDC_REGIONAL_API_ORIGINS")
    if web_origins or regional_api_origins:
        # Only for an issuer with no registration built in, with an audience
        # that, like the origins, no built-in registration names.
        if registration is not None:
            raise OidcError(
                "VIBE_CLI_OIDC_WEB_ORIGINS and VIBE_CLI_OIDC_REGIONAL_API_ORIGINS"
                " apply only to an issuer with no built-in registration"
            )
        if not audience:
            raise OidcError("Set VIBE_CLI_OIDC_AUDIENCE for the configured origins")
        _check_declared_origin(audience, _AUDIENCE_LABEL)
        web_origins = tuple(dict.fromkeys(map(_declared_origin_url, web_origins)))
        regional_api_origins = tuple(
            dict.fromkeys(map(_declared_origin_url, regional_api_origins))
        )
    return OidcConfig(
        issuer=issuer,
        client_id=client_id,
        audience=audience,
        redirect_uri=redirect,
        scope=scope,
        configured_web_origins=web_origins,
        configured_regional_api_origins=regional_api_origins,
    )


def _origins_from_env(name: str) -> tuple[str, ...]:
    """The comma-separated values of ``name``, trimmed of ASCII spaces only.

    Rejects control characters anywhere in the value so ``\\t``, ``\\r``,
    ``\\n``, or NUL are never silently stripped away.
    """
    raw = os.environ.get(name, "")
    if has_control_chars(raw):
        raise OidcError(f"{name} must not contain control characters")
    return tuple(value for part in raw.split(",") if (value := part.strip(" ")))


def _declared_origin_url(value: str) -> str:
    """``value`` as ``https://host[:port]`` once ``_check_declared_origin``
    accepts it as an alias origin.
    """
    _, host, port = _check_declared_origin(value, _ALIAS_LABEL)
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" if port == _HTTPS_PORT else f"https://{host}:{port}"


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
        or ("?" in value and not allow_query)
        or "#" in value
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
    # The first-party web and regional API origins that accept the ID token,
    # for an issuer with no registration built in (VIBE_CLI_OIDC_WEB_ORIGINS,
    # VIBE_CLI_OIDC_REGIONAL_API_ORIGINS). Rejected for a built-in issuer.
    configured_web_origins: tuple[str, ...] = ()
    configured_regional_api_origins: tuple[str, ...] = ()

    def _alias_origins(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The (web, regional API) origins that accept the ID token: the
        configured ones for an issuer with no registration built in, else the
        built-in registration's when ``audience`` is its audience, else none.
        """
        built_in = _built_in_registration(self.issuer)
        if built_in is None:
            return self.configured_web_origins, self.configured_regional_api_origins
        _, registration = built_in
        audience_origin = normalized_origin(self.audience)
        if audience_origin is None or audience_origin != normalized_origin(
            registration.audience
        ):
            return (), ()
        return registration.web_origins, registration.regional_api_origins

    @property
    def web_origins(self) -> tuple[str, ...]:
        return self._alias_origins()[0]

    @property
    def regional_api_origins(self) -> tuple[str, ...]:
        return self._alias_origins()[1]

    @classmethod
    def from_env(cls) -> OidcConfig:
        return _oidc_config_from_env()
