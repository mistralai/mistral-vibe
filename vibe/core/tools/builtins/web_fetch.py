from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import ipaddress
import logging
import math
import re
from typing import Any, ClassVar, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from vibe.core.tools.base import (
    BaseTool,
    BaseToolConfig,
    BaseToolState,
    ToolError,
    ToolPermission,
)
from vibe.core.tools.permissions import (
    PermissionContext,
    PermissionScope,
    RequiredPermission,
)

logger = logging.getLogger(__name__)

MAX_URL_LENGTH = 2_048
SUSPICIOUS_QUERY_LENGTH = 128

_MAX_IPV4_PARTS = 4
_MAX_OCTET = 0xFF
_MAX_PORT = 65_535
_SUSPICIOUS_PERCENT_MIN_COUNT = 6
_SUSPICIOUS_PERCENT_RATIO = 0.30
_SUSPICIOUS_BASE64_ENTROPY = 4.2
_SUSPICIOUS_QUERY_ENTROPY_MIN_LEN = 40
_SUSPICIOUS_QUERY_ENTROPY = 4.5

type WebFetchSource = Literal["auto", "local", "connector", "off"]
type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_PERCENT_ENCODED_RE = re.compile(r"%[0-9a-fA-F]{2}")
_BASE64_LIKE_RE = re.compile(r"^[A-Za-z0-9+/=_-]{32,}$")

# Legacy default preserved for recognizing pre-hardening config.toml files.
LEGACY_CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


@dataclass(frozen=True, slots=True)
class ValidatedUrl:
    """A syntactically validated HTTP(S) URL with normalized host and origin."""

    url: str
    scheme: Literal["http", "https"]
    host: str
    port: int
    origin: str
    query: str


def unwrap_ip(ip: IPAddress) -> IPAddress:
    """Unwrap IPv4-mapped IPv6 addresses (e.g. ``::ffff:127.0.0.1`` -> ``127.0.0.1``)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def parse_ip_literal(host: str) -> IPAddress | None:
    """Parse an IPv4 or IPv6 literal, including decimal/octal/hex IPv4 forms.

    Returns the unwrapped address (converting ``::ffff:x.x.x.x`` to IPv4) or
    ``None`` when *host* is a domain name rather than an IP literal.
    """
    stripped = host.strip().strip("[]")
    if not stripped:
        return None
    # Strip IPv6 zone identifier if present (e.g. fe80::1%eth0).
    zone_stripped = stripped.split("%", 1)[0]
    try:
        return unwrap_ip(ipaddress.ip_address(zone_stripped))
    except ValueError:
        pass
    # Handle non-canonical IPv4 literals (single decimal integer, hex, octal,
    # or shortened 1/2/3-part BSD inet_aton forms like 127.1 or 0177.0.0.1).
    ipv4 = _parse_noncanonical_ipv4(stripped)
    return ipv4


def _parse_noncanonical_ipv4(host: str) -> ipaddress.IPv4Address | None:
    parts = host.split(".")
    if not 1 <= len(parts) <= _MAX_IPV4_PARTS or any(not p for p in parts):
        return None
    values: list[int] = []
    for part in parts:
        val = _parse_c_int(part)
        if val is None or val < 0:
            return None
        values.append(val)
    last_max = (1 << (8 * (5 - len(values)))) - 1
    if values[-1] > last_max or any(v > _MAX_OCTET for v in values[:-1]):
        return None
    addr_int = values[-1]
    for idx, val in enumerate(values[:-1]):
        addr_int |= val << (24 - 8 * idx)
    return ipaddress.IPv4Address(addr_int)


def _parse_c_int(token: str) -> int | None:
    if token.startswith(("0x", "0X")):
        digits = token[2:]
        if not digits or not all(c in "0123456789abcdefABCDEF" for c in digits):
            return None
        return int(digits, 16)
    if len(token) > 1 and token.startswith("0"):
        if not all(c in "01234567" for c in token):
            return None
        return int(token, 8)
    if not token.isdigit():
        return None
    return int(token, 10)


def normalize_hostname(host: str) -> str:
    """Normalize a hostname: strip IPv6 brackets, trailing dots, lowercase, IDNA."""
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    cleaned = cleaned.rstrip(".")
    if not cleaned:
        return ""
    ip = parse_ip_literal(cleaned)
    if ip is not None:
        return str(ip)
    try:
        return cleaned.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return cleaned.lower()


def host_matches_domain_pattern(host: str, pattern: str) -> bool:
    """Codex-style domain matching with IDNA normalization.

    - ``example.com``: exact host match
    - ``*.example.com``: subdomains only (never apex ``example.com``)
    - ``**.example.com``: apex ``example.com`` and any subdomain
    """
    norm_host = normalize_hostname(host)
    if not norm_host:
        return False
    raw = pattern.strip().rstrip(".")
    if not raw:
        return False
    if raw.startswith("**."):
        base = normalize_hostname(raw[3:])
        return bool(base) and (norm_host == base or norm_host.endswith(f".{base}"))
    if raw.startswith("*."):
        base = normalize_hostname(raw[2:])
        return bool(base) and norm_host != base and norm_host.endswith(f".{base}")
    target = normalize_hostname(raw)
    return bool(target) and norm_host == target


def _split_domain_pattern(pattern: str) -> tuple[str, str]:
    raw = pattern.strip().rstrip(".")
    if raw.startswith("**."):
        return "**.", normalize_hostname(raw[3:])
    if raw.startswith("*."):
        return "*.", normalize_hostname(raw[2:])
    return "", normalize_hostname(raw)


def pattern_is_covered_by(candidate: str, broader: str) -> bool:
    """Whether every host matched by *candidate* is also matched by *broader*."""
    cand_prefix, cand_base = _split_domain_pattern(candidate)
    broad_prefix, broad_base = _split_domain_pattern(broader)
    if not cand_base or not broad_base:
        return False
    if cand_prefix == "":
        return host_matches_domain_pattern(cand_base, broader)
    same_or_sub = cand_base == broad_base or cand_base.endswith(f".{broad_base}")
    if cand_prefix == "*.":
        return broad_prefix in {"*.", "**."} and same_or_sub
    if broad_prefix == "**.":
        return same_or_sub
    return (
        broad_prefix == "*."
        and cand_base != broad_base
        and cand_base.endswith(f".{broad_base}")
    )


def intersect_domain_patterns(
    admin_patterns: Sequence[str], user_patterns: Sequence[str]
) -> list[str]:
    """Narrow *admin_patterns* with *user_patterns* (``admin ∩ user``)."""
    result: list[str] = []
    seen: set[tuple[str, str]] = set()
    for candidate in (*user_patterns, *admin_patterns):
        key = _split_domain_pattern(candidate)
        if not key[1] or key in seen:
            continue
        covered_by_admin = any(
            pattern_is_covered_by(candidate, a) for a in admin_patterns
        )
        covered_by_user = any(
            pattern_is_covered_by(candidate, u) for u in user_patterns
        )
        if covered_by_admin and covered_by_user:
            seen.add(key)
            result.append(candidate)
    return result


def host_or_ip_matches_private_entry(
    host: str, ip: IPAddress | None, pattern: str
) -> bool:
    """Whether *host* or resolved *ip* matches a ``private_hosts`` entry (glob or CIDR)."""
    raw = pattern.strip()
    if not raw:
        return False
    cidr_candidate = raw.strip("[]")
    try:
        network = ipaddress.ip_network(cidr_candidate, strict=False)
    except ValueError:
        return host_matches_domain_pattern(host, raw)
    target_ip = unwrap_ip(ip) if ip is not None else parse_ip_literal(host)
    if target_ip is None:
        return False
    return target_ip.version == network.version and target_ip in network


def is_loopback_hostname(host: str) -> bool:
    """Whether *host* is syntactically a loopback hostname or loopback IP literal."""
    norm = normalize_hostname(host)
    if not norm:
        return False
    if norm == "localhost" or norm.endswith(".localhost"):
        return True
    ip = parse_ip_literal(norm)
    return ip is not None and ip.is_loopback


def is_internal_host(
    host: str, *, private_hosts: Sequence[str], allow_loopback: bool
) -> bool:
    """Whether *host* is an internal host permitted via ``private_hosts`` or ``allow_loopback``."""
    if allow_loopback and is_loopback_hostname(host):
        return True
    ip = parse_ip_literal(host)
    return any(
        host_or_ip_matches_private_entry(host, ip, entry) for entry in private_hosts
    )


def parse_and_validate_url(
    url: str, *, allowed_ports: Sequence[int] | None = None
) -> ValidatedUrl:
    """Validate an HTTP(S) URL strictly without silent scheme upgrades."""
    if not isinstance(url, str) or not url:
        raise ValueError("URL must be a non-empty string.")
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(
            f"URL exceeds the maximum length of {MAX_URL_LENGTH} characters."
        )
    if _CONTROL_CHAR_RE.search(url) or any(ch.isspace() for ch in url):
        raise ValueError("URL must not contain whitespace or control characters.")

    split = urlsplit(url)
    scheme = split.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(
            f"Unsupported URL scheme {split.scheme!r}: only 'http' and 'https' are allowed."
        )
    if "@" in split.netloc:
        raise ValueError("URLs with embedded credentials (userinfo) are not allowed.")

    import httpx2

    try:
        parsed = httpx2.URL(url)
    except httpx2.InvalidURL as error:
        raise ValueError(f"Invalid URL: {error}") from error

    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials (userinfo) are not allowed.")
    if not parsed.raw_host:
        raise ValueError("URL must include a hostname.")

    raw_host_str = parsed.raw_host.decode("ascii")
    norm_host = normalize_hostname(raw_host_str)
    if not norm_host:
        raise ValueError("URL must include a valid hostname.")

    default_port = 443 if scheme == "https" else 80
    effective_port = parsed.port if parsed.port is not None else default_port
    if not 1 <= effective_port <= _MAX_PORT:
        raise ValueError(f"Invalid port: {effective_port}.")
    if allowed_ports is not None and effective_port not in allowed_ports:
        allowed_text = ", ".join(str(p) for p in allowed_ports) or "none"
        raise ValueError(
            f"Port {effective_port} is not allowed (allowed_ports: {allowed_text})."
        )

    origin_host = f"[{norm_host}]" if ":" in norm_host else norm_host
    port_suffix = "" if effective_port == default_port else f":{effective_port}"
    origin = f"{scheme}://{origin_host}{port_suffix}"
    return ValidatedUrl(
        url=url,
        scheme="https" if scheme == "https" else "http",
        host=norm_host,
        port=effective_port,
        origin=origin,
        query=split.query,
    )


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    length = len(text)
    counts = Counter(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def suspicious_query_warning(query: str) -> str | None:
    """Warn when a URL query string looks like encoded data exfiltration."""
    if not query:
        return None
    if len(query) > SUSPICIOUS_QUERY_LENGTH:
        return (
            f"Warning: long query string ({len(query)} chars) — "
            "inspect the full URL before approving."
        )
    percent_matches = _PERCENT_ENCODED_RE.findall(query)
    if (
        len(percent_matches) >= _SUSPICIOUS_PERCENT_MIN_COUNT
        and (len(percent_matches) * 3) / len(query) >= _SUSPICIOUS_PERCENT_RATIO
    ):
        return (
            "Warning: heavily percent-encoded query string — "
            "inspect the full URL before approving."
        )
    for _key, value in parse_qsl(query, keep_blank_values=True):
        if (
            _BASE64_LIKE_RE.match(value)
            and _shannon_entropy(value) >= _SUSPICIOUS_BASE64_ENTROPY
        ):
            return (
                "Warning: high-entropy encoded parameter in query string — "
                "inspect the full URL before approving."
            )
    if (
        len(query) >= _SUSPICIOUS_QUERY_ENTROPY_MIN_LEN
        and _shannon_entropy(query) >= _SUSPICIOUS_QUERY_ENTROPY
    ):
        return (
            "Warning: high-entropy query string — "
            "inspect the full URL before approving."
        )
    return None


def web_fetch_approval_warning(
    url: str, *, private_hosts: Sequence[str] = (), allow_loopback: bool = False
) -> str | None:
    """Build any user-visible warning for a ``web_fetch`` approval prompt."""
    warnings: list[str] = []
    try:
        validated = parse_and_validate_url(url)
    except ValueError:
        return None
    if is_internal_host(
        validated.host, private_hosts=private_hosts, allow_loopback=allow_loopback
    ):
        warnings.append(f"Internal host ({validated.host}).")
    query_warning = suspicious_query_warning(validated.query)
    if query_warning is not None:
        warnings.append(query_warning)
    return " ".join(warnings) if warnings else None


def _url_origin(url: str) -> str:
    try:
        return parse_and_validate_url(url).origin
    except ValueError as error:
        raise ToolError(str(error)) from error


def _origin_in_allowlist(origin: str, allowlist: Sequence[str]) -> bool:
    for entry in allowlist:
        candidate = entry.strip()
        if not candidate:
            continue
        if candidate == origin:
            return True
        try:
            if parse_and_validate_url(candidate).origin == origin:
                return True
        except ValueError:
            continue
    return False


class WebFetchArgs(BaseModel):
    url: str = Field(
        description="The full HTTP or HTTPS URL to fetch content from (must include http:// or https://)."
    )
    timeout: int | None = Field(
        default=None, ge=1, le=120, description="Optional timeout in seconds (max 120)."
    )


class WebFetchResult(BaseModel):
    url: str
    content: str
    content_type: str
    was_truncated: bool = False


_MAX_TIMEOUT_SECONDS = 120


def _is_valid_legacy_default_timeout(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= _MAX_TIMEOUT_SECONDS
    )


class WebFetchConfig(BaseToolConfig):
    source: WebFetchSource = Field(
        default="auto",
        description=(
            "Which web fetch implementation to expose: 'auto' (connector when "
            "available, else local), 'local', 'connector', or 'off'."
        ),
    )
    permission: ToolPermission = ToolPermission.ASK
    allowed_domains: list[str] = Field(
        default_factory=list,
        description="Optional domain allowlist (exact, *.sub, or **.apex-and-sub).",
    )
    denied_domains: list[str] = Field(
        default_factory=list,
        description="Domain denylist; always wins over allowed_domains and allowlist.",
    )
    private_hosts: list[str] = Field(
        default_factory=list,
        description="Hostname patterns or CIDRs permitted to reach private/internal IPs.",
    )
    allow_loopback: StrictBool = Field(
        default=False,
        description="Whether fetches to loopback addresses (127.0.0.0/8, ::1, localhost) are permitted.",
    )
    allowed_ports: list[StrictInt] = Field(
        default_factory=lambda: [80, 443],
        description="TCP ports permitted for local web_fetch requests.",
    )
    timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=120,
        description="Default and maximum wall-clock timeout in seconds (1-120).",
    )
    max_download_bytes: int = Field(
        default=10_000_000,
        ge=1_000_000,
        le=50_000_000,
        description="Maximum decompressed download size in bytes (1 MB - 50 MB).",
    )
    # Deprecated legacy fields preserved so pre-hardening config.toml files validate.
    default_timeout: int | None = Field(
        default=None, description="Deprecated legacy alias for timeout_seconds."
    )
    max_timeout: int | None = Field(
        default=None, description="Deprecated legacy setting (no effect)."
    )
    max_content_bytes: int | None = Field(
        default=None, description="Deprecated legacy setting (no effect)."
    )
    user_agent: str | None = Field(
        default=None, description="Deprecated legacy setting (no effect)."
    )

    @model_validator(mode="before")
    @classmethod
    def _apply_legacy_default_timeout(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if data.get("timeout_seconds") is None and _is_valid_legacy_default_timeout(
            legacy := data.get("default_timeout")
        ):
            return {**data, "timeout_seconds": legacy}
        return data

    @property
    def allowed_domains_disjoint(self) -> bool:
        extra = self.model_extra or {}
        return bool(extra.get("_disjoint_allowed_domains"))


# Numeric/legacy fields that can safely fall back to defaults individually
# without weakening security policy fields (denied_domains, allowed_domains,
# private_hosts, allowed_ports, allow_loopback, permission, source).
_RECOVERABLE_WEB_FETCH_LIMIT_FIELDS = frozenset({
    "timeout_seconds",
    "max_download_bytes",
    "default_timeout",
    "max_timeout",
    "max_content_bytes",
    "user_agent",
})
_PERMISSION_STRICTNESS: dict[ToolPermission, int] = {
    ToolPermission.ALWAYS: 0,
    ToolPermission.ASK: 1,
    ToolPermission.NEVER: 2,
}


@dataclass(frozen=True, slots=True)
class _ParsedWebFetchLayer:
    config: WebFetchConfig
    failed_closed: bool
    explicit_valid_keys: frozenset[str]
    allowlist_extra: tuple[str, ...] = ()
    disjoint_allowed_domains: bool = False


def _fail_closed_web_fetch_config() -> WebFetchConfig:
    return WebFetchConfig(source="off", permission=ToolPermission.NEVER)


def _failed_closed_layer() -> _ParsedWebFetchLayer:
    return _ParsedWebFetchLayer(
        config=_fail_closed_web_fetch_config(),
        failed_closed=True,
        explicit_valid_keys=frozenset(),
    )


def _failed_closed_web_fetch_dict() -> dict[str, Any]:
    return {
        "source": "off",
        "permission": ToolPermission.NEVER.value,
        "allow_loopback": False,
        "allowed_domains": [],
        "denied_domains": [],
        "private_hosts": [],
        "allowed_ports": [80, 443],
        "allowlist": [],
        "allowlist_extra": [],
        "_failed_closed": True,
    }


def _extract_allowlist_extra(raw: Mapping[str, Any]) -> tuple[str, ...] | None:
    if "allowlist_extra" not in raw:
        return ()
    extra = raw["allowlist_extra"]
    if not isinstance(extra, list) or not all(isinstance(x, str) for x in extra):
        return None
    return tuple(dict.fromkeys(extra))


def _explicit_keys_from_raw(raw: Mapping[str, Any]) -> frozenset[str]:
    keys = set(raw.keys())
    if "timeout_seconds" not in keys and _is_valid_legacy_default_timeout(
        raw.get("default_timeout")
    ):
        keys.add("timeout_seconds")
    return frozenset(keys)


def _recover_invalid_limit_fields(
    raw: dict[str, Any],
    exc: ValidationError,
    *,
    allowlist_extra: tuple[str, ...],
    disjoint: bool,
) -> _ParsedWebFetchLayer:
    failed_fields: set[str] = set()
    for err in exc.errors():
        loc = err.get("loc")
        if not loc or not isinstance(loc[0], str):
            logger.warning(
                "Invalid [tools.web_fetch] config failed model validation; failing closed."
            )
            return _failed_closed_layer()
        failed_fields.add(loc[0])

    if not failed_fields or not failed_fields.issubset(
        _RECOVERABLE_WEB_FETCH_LIMIT_FIELDS
    ):
        logger.warning(
            "Invalid [tools.web_fetch] security policy field(s) %s; failing closed.",
            ", ".join(sorted(failed_fields)),
        )
        return _failed_closed_layer()

    sanitized = {k: v for k, v in raw.items() if k not in failed_fields}
    if "timeout_seconds" in failed_fields:
        sanitized.pop("default_timeout", None)
    logger.warning(
        "Ignoring invalid [tools.web_fetch] limit field(s) %s; keeping remaining policy.",
        ", ".join(sorted(failed_fields)),
    )
    try:
        cfg = WebFetchConfig.model_validate(sanitized)
    except ValidationError:
        logger.warning(
            "Re-validation of [tools.web_fetch] failed after dropping %s; failing closed.",
            ", ".join(sorted(failed_fields)),
        )
        return _failed_closed_layer()
    return _ParsedWebFetchLayer(
        config=cfg,
        failed_closed=False,
        explicit_valid_keys=_explicit_keys_from_raw(sanitized),
        allowlist_extra=allowlist_extra,
        disjoint_allowed_domains=disjoint,
    )


def _parse_web_fetch_layer(overrides: Mapping[str, Any] | None) -> _ParsedWebFetchLayer:
    """Parse one ``[tools.web_fetch]`` layer into a typed policy + explicit-key set.

    Malformed security policy fields always mark the layer ``failed_closed=True``.
    Invalid numeric/legacy limit fields are dropped from ``explicit_valid_keys``
    with a warning so they never override tighter valid limits from another layer.
    """
    raw = dict(overrides or {})
    if raw.get("_failed_closed"):
        return _failed_closed_layer()

    allowlist_extra = _extract_allowlist_extra(raw)
    if allowlist_extra is None:
        logger.warning(
            "Invalid [tools.web_fetch] allowlist_extra field; failing closed."
        )
        return _failed_closed_layer()

    if "default_timeout" in raw and raw["default_timeout"] is not None:
        if not _is_valid_legacy_default_timeout(raw["default_timeout"]):
            logger.warning(
                "Ignoring invalid legacy [tools.web_fetch] default_timeout; keeping remaining policy."
            )
            raw.pop("default_timeout", None)

    disjoint = bool(raw.get("_disjoint_allowed_domains"))
    try:
        cfg = WebFetchConfig.model_validate(raw)
    except ValidationError as exc:
        return _recover_invalid_limit_fields(
            raw, exc, allowlist_extra=allowlist_extra, disjoint=disjoint
        )
    except ValueError:
        logger.warning("Invalid [tools.web_fetch] config; failing closed.")
        return _failed_closed_layer()

    return _ParsedWebFetchLayer(
        config=cfg,
        failed_closed=False,
        explicit_valid_keys=_explicit_keys_from_raw(raw),
        allowlist_extra=allowlist_extra,
        disjoint_allowed_domains=disjoint,
    )


def parse_web_fetch_config(overrides: Mapping[str, Any] | None) -> WebFetchConfig:
    """Parse ``[tools.web_fetch]`` without ever dropping security policy fields."""
    return _parse_web_fetch_layer(overrides).config


def _merge_typed_allowed_domains(
    primary: _ParsedWebFetchLayer, secondary: _ParsedWebFetchLayer
) -> tuple[list[str], bool]:
    if primary.disjoint_allowed_domains or secondary.disjoint_allowed_domains:
        return [], True
    p_allowed = primary.config.allowed_domains
    s_allowed = secondary.config.allowed_domains
    if p_allowed and s_allowed:
        narrowed = intersect_domain_patterns(p_allowed, s_allowed)
        return narrowed, not narrowed
    return list(p_allowed or s_allowed), False


def _merge_optional_min_int(
    primary: _ParsedWebFetchLayer,
    secondary: _ParsedWebFetchLayer,
    key: str,
    default_value: int,
) -> int:
    p_set = key in primary.explicit_valid_keys
    s_set = key in secondary.explicit_valid_keys
    p_val: int = getattr(primary.config, key)
    s_val: int = getattr(secondary.config, key)
    if p_set and s_set:
        return min(p_val, s_val)
    if p_set:
        return p_val
    if s_set:
        return s_val
    return default_value


def _merge_admin_ports(
    admin: _ParsedWebFetchLayer, user: _ParsedWebFetchLayer
) -> list[int]:
    a_set = "allowed_ports" in admin.explicit_valid_keys
    u_set = "allowed_ports" in user.explicit_valid_keys
    if a_set and u_set:
        u_ports = set(user.config.allowed_ports)
        return list(
            dict.fromkeys(p for p in admin.config.allowed_ports if p in u_ports)
        )
    if a_set:
        return list(dict.fromkeys(admin.config.allowed_ports))
    if u_set:
        return list(dict.fromkeys(user.config.allowed_ports))
    return [80, 443]


def _base_non_policy_fields(base_merged: Mapping[str, Any] | None) -> dict[str, Any]:
    """Preserve non-policy BaseToolConfig fields (denylist, sensitive_patterns, etc.)."""
    if not base_merged:
        return {}
    return {
        k: v
        for k, v in base_merged.items()
        if k not in {"allowlist_extra", "_disjoint_allowed_domains"}
        and k not in _RECOVERABLE_WEB_FETCH_LIMIT_FIELDS
    }


def merge_web_fetch_project_over_user(
    user_raw: Mapping[str, Any],
    project_raw: Mapping[str, Any],
    *,
    base_merged: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse and merge ``project-toml`` over ``user`` monotonically (tighten-only).

    Returns ``(combined_dict, explicit_dict)`` where ``explicit_dict`` carries
    only keys explicitly configured by user or project (avoiding default clamping
    if a higher-priority admin layer runs later).
    """
    user = _parse_web_fetch_layer(user_raw)
    project = _parse_web_fetch_layer(project_raw)
    if user.failed_closed or project.failed_closed:
        closed = _failed_closed_web_fetch_dict()
        return closed, dict(closed)

    uc, pc = user.config, project.config
    p_keys = project.explicit_valid_keys
    allowed_domains, disjoint = _merge_typed_allowed_domains(user, project)
    user_origins = set(uc.allowlist) | set(user.allowlist_extra)
    merged_extra = (
        list(dict.fromkeys(p for p in project.allowlist_extra if p in user_origins))
        if "allowlist_extra" in p_keys
        else ([] if "allowlist" in p_keys else list(user.allowlist_extra))
    )

    combined: dict[str, Any] = {
        **_base_non_policy_fields(base_merged),
        "source": (
            "off"
            if uc.source == "off" or ("source" in p_keys and pc.source == "off")
            else uc.source
        ),
        "permission": (
            pc.permission
            if "permission" in p_keys
            and _PERMISSION_STRICTNESS[pc.permission]
            > _PERMISSION_STRICTNESS[uc.permission]
            else uc.permission
        ).value,
        "allow_loopback": uc.allow_loopback
        and (pc.allow_loopback if "allow_loopback" in p_keys else True),
        "denied_domains": list(dict.fromkeys([*uc.denied_domains, *pc.denied_domains])),
        "allowed_domains": allowed_domains,
        "private_hosts": (
            list(
                dict.fromkeys(h for h in pc.private_hosts if h in set(uc.private_hosts))
            )
            if "private_hosts" in p_keys
            else list(uc.private_hosts)
        ),
        "allowed_ports": (
            list(
                dict.fromkeys(p for p in uc.allowed_ports if p in set(pc.allowed_ports))
            )
            if "allowed_ports" in p_keys
            else list(uc.allowed_ports)
        ),
        "timeout_seconds": (
            min(uc.timeout_seconds, pc.timeout_seconds)
            if "timeout_seconds" in p_keys
            else uc.timeout_seconds
        ),
        "max_download_bytes": (
            min(uc.max_download_bytes, pc.max_download_bytes)
            if "max_download_bytes" in p_keys
            else uc.max_download_bytes
        ),
        "allowlist": (
            list(dict.fromkeys(p for p in pc.allowlist if p in user_origins))
            if "allowlist" in p_keys
            else list(uc.allowlist)
        ),
    }
    if merged_extra or "allowlist_extra" in user.explicit_valid_keys:
        combined["allowlist_extra"] = merged_extra
    if disjoint:
        combined["_disjoint_allowed_domains"] = True

    explicit_keys = user.explicit_valid_keys | p_keys
    explicit = {k: combined[k] for k in explicit_keys if k in combined}
    if disjoint:
        explicit["_disjoint_allowed_domains"] = True
    return combined, explicit


def merge_web_fetch_admin_over_user(
    admin_raw: Mapping[str, Any],
    user_raw: Mapping[str, Any],
    *,
    base_merged: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse and merge org-managed ``admin`` ``[tools.web_fetch]`` over lower layers."""
    admin = _parse_web_fetch_layer(admin_raw)
    user = _parse_web_fetch_layer(user_raw)
    if admin.failed_closed or user.failed_closed:
        return _failed_closed_web_fetch_dict()

    ac, uc = admin.config, user.config
    a_keys, u_keys = admin.explicit_valid_keys, user.explicit_valid_keys
    allowed_domains, disjoint = _merge_typed_allowed_domains(admin, user)
    allowlist_extra = (
        list(admin.allowlist_extra)
        if "allowlist_extra" in a_keys
        else ([] if "allowlist" in a_keys else list(user.allowlist_extra))
    )

    combined: dict[str, Any] = {
        **_base_non_policy_fields(base_merged),
        "source": ac.source if "source" in a_keys else uc.source,
        "permission": (
            ac.permission if "permission" in a_keys else uc.permission
        ).value,
        "allow_loopback": (
            ac.allow_loopback
            and (uc.allow_loopback if "allow_loopback" in u_keys else True)
            if "allow_loopback" in a_keys
            else uc.allow_loopback
        ),
        "denied_domains": list(dict.fromkeys([*ac.denied_domains, *uc.denied_domains])),
        "allowed_domains": allowed_domains,
        "private_hosts": (
            list(ac.private_hosts)
            if "private_hosts" in a_keys
            else list(uc.private_hosts)
        ),
        "allowed_ports": _merge_admin_ports(admin, user),
        "timeout_seconds": _merge_optional_min_int(admin, user, "timeout_seconds", 30),
        "max_download_bytes": _merge_optional_min_int(
            admin, user, "max_download_bytes", 10_000_000
        ),
        "allowlist": list(ac.allowlist)
        if "allowlist" in a_keys
        else list(uc.allowlist),
    }
    if allowlist_extra:
        combined["allowlist_extra"] = allowlist_extra
    if disjoint:
        combined["_disjoint_allowed_domains"] = True
    return combined


def merge_web_fetch_same_trust(
    lower_raw: Mapping[str, Any],
    upper_raw: Mapping[str, Any],
    *,
    base_merged: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Combine two non-default layers of the same trust tier (e.g. user + overrides).

    Returns ``(combined_dict, explicit_dict)``. Fails closed if either layer
    contains a malformed security policy field. Invalid numeric limit fields on
    ``upper_raw`` are omitted so they cannot overwrite a valid tighter limit
    from ``lower_raw``, and setting ``allowlist`` clears lower ``allowlist_extra``.
    """
    lower = _parse_web_fetch_layer(lower_raw)
    upper = _parse_web_fetch_layer(upper_raw)
    if lower.failed_closed or upper.failed_closed:
        closed = _failed_closed_web_fetch_dict()
        return closed, dict(closed)
    valid_lower = {k: lower_raw[k] for k in lower.explicit_valid_keys if k in lower_raw}
    if (
        "timeout_seconds" in lower.explicit_valid_keys
        and "timeout_seconds" not in valid_lower
    ):
        valid_lower["timeout_seconds"] = lower.config.timeout_seconds
    valid_upper = {k: upper_raw[k] for k in upper.explicit_valid_keys if k in upper_raw}
    if (
        "timeout_seconds" in upper.explicit_valid_keys
        and "timeout_seconds" not in valid_upper
    ):
        valid_upper["timeout_seconds"] = upper.config.timeout_seconds
    explicit = {**valid_lower, **valid_upper}
    if "allowlist" in upper.explicit_valid_keys:
        if upper.allowlist_extra:
            explicit["allowlist_extra"] = list(upper.allowlist_extra)
        else:
            explicit["allowlist_extra"] = []
    elif lower.allowlist_extra or upper.allowlist_extra:
        explicit["allowlist_extra"] = list(
            dict.fromkeys([*lower.allowlist_extra, *upper.allowlist_extra])
        )
    combined = {**_base_non_policy_fields(base_merged), **explicit}
    return combined, explicit


class WebFetch(BaseTool[WebFetchArgs, WebFetchResult, WebFetchConfig, BaseToolState]):
    description: ClassVar[str] = (
        "Fetch content from an HTTP or HTTPS URL locally and convert HTML to Markdown."
    )
    allowlist_scopes: ClassVar[frozenset[PermissionScope]] = frozenset({
        PermissionScope.URL_PATTERN
    })

    @classmethod
    def is_available(cls, config: Any = None) -> bool:
        del config
        return True

    def _policy_denial_reason(self, validated: ValidatedUrl) -> str | None:
        if validated.port not in self.config.allowed_ports:
            allowed_text = (
                ", ".join(str(p) for p in self.config.allowed_ports) or "none"
            )
            return (
                f"Port {validated.port} is not allowed (allowed_ports: {allowed_text})."
            )
        if any(
            host_matches_domain_pattern(validated.host, pattern)
            for pattern in self.config.denied_domains
        ):
            return f"Fetching from '{validated.host}' is blocked by denied_domains."
        if self.config.allowed_domains_disjoint:
            return (
                f"Fetching from '{validated.host}' is blocked because no domain "
                "matches both admin and user allowed_domains."
            )
        if self.config.allowed_domains and not any(
            host_matches_domain_pattern(validated.host, pattern)
            for pattern in self.config.allowed_domains
        ):
            return (
                f"Fetching from '{validated.host}' is not permitted by allowed_domains."
            )
        return None

    def resolve_permission(self, args: WebFetchArgs) -> PermissionContext | None:
        if self.config.permission is ToolPermission.NEVER:
            return PermissionContext(
                permission=ToolPermission.NEVER, reason="Tool 'web_fetch' is disabled."
            )

        try:
            validated = parse_and_validate_url(args.url)
        except ValueError:
            return None

        if (denial := self._policy_denial_reason(validated)) is not None:
            return PermissionContext(permission=ToolPermission.NEVER, reason=denial)

        if self.config.permission is ToolPermission.ALWAYS or _origin_in_allowlist(
            validated.origin, self.config.allowlist
        ):
            return PermissionContext(permission=ToolPermission.ALWAYS)

        internal = is_internal_host(
            validated.host,
            private_hosts=self.config.private_hosts,
            allow_loopback=self.config.allow_loopback,
        )
        label = (
            f"fetching from {validated.origin} (internal host)"
            if internal
            else f"fetching from {validated.origin}"
        )
        reason = web_fetch_approval_warning(
            args.url,
            private_hosts=self.config.private_hosts,
            allow_loopback=self.config.allow_loopback,
        )
        return PermissionContext(
            permission=ToolPermission.ASK,
            reason=reason,
            required_permissions=[
                RequiredPermission(
                    scope=PermissionScope.URL_PATTERN,
                    invocation_pattern=validated.origin,
                    session_pattern=validated.origin,
                    label=label,
                    literal=True,
                )
            ],
        )
