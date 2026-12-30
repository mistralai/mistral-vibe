from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatch
import functools
import re

_HARNESS_IDENTIFIER_CHAR = re.compile(r"[A-Za-z0-9_$]")


@functools.lru_cache(maxsize=256)
def _compile_icase(expr: str) -> re.Pattern[str] | None:
    try:
        return re.compile(expr, re.IGNORECASE)
    except re.error:
        return None


def non_blank_patterns(patterns: Iterable[str]) -> list[str]:
    """The patterns that are not blank.

    A blank pattern matches no tool, so an allowlist holding only blanks would
    hide every tool instead of filtering nothing.
    """
    return [pattern for pattern in patterns if pattern.strip()]


def name_matches(name: str, patterns: list[str]) -> bool:
    """Check if a name matches any of the provided patterns.

    Supports two forms (case-insensitive):
    - Glob wildcards using fnmatch (e.g., 'serena_*')
    - Regex when prefixed with 're:' (e.g., 're:serena.*')
    """
    n = name.lower()
    for raw in patterns:
        if not (p := (raw or "").strip()):
            continue

        if p.startswith("re:"):
            rx = _compile_icase(p.removeprefix("re:"))
            if rx is not None and rx.fullmatch(name) is not None:
                return True
        elif fnmatch(n, p.lower()):
            return True

    return False


def has_unparsable_regex(patterns: list[str]) -> bool:
    """Whether a ``re:`` pattern fails to compile, so it cannot be evaluated."""
    return any(
        (p := raw.strip()).startswith("re:")
        and _compile_icase(p.removeprefix("re:")) is None
        for raw in patterns
    )


def harness_mcp_server_prefix(server_name: str) -> str:
    """Guaranteed display-name prefix for every tool from ``server_name``."""
    if not server_name:
        return ""
    normalized = "".join(
        ch if _HARNESS_IDENTIFIER_CHAR.fullmatch(ch) else "_" for ch in server_name
    )
    if normalized[0].isdigit():
        normalized = f"_{normalized}"
    return f"{normalized}_"


def namespace_excluded(
    prefix: str, enabled_tools: Iterable[str], disabled_tools: Iterable[str]
) -> bool:
    """Return True only when every ``f'{prefix}*'`` tool is excluded by filters.

    Handles exact names and trailing ``*`` prefix globs (e.g. ``server_*``,
    ``*``). Regexes and other wildcards fail open (return False) so servers are
    never wrongly skipped.
    """
    if not prefix:
        return False
    pfx = prefix.lower()

    raw_disabled = [p for p in disabled_tools if (p or "").strip()]
    disabled = [p.strip().lower() for p in raw_disabled]
    if any(_pattern_covers_prefix(p, pfx) for p in disabled):
        return True

    enabled = [p.strip().lower() for p in enabled_tools if (p or "").strip()]
    return bool(enabled) and all(
        _enabled_pattern_blocked(p, pfx, raw_disabled, disabled) for p in enabled
    )


def _enabled_pattern_blocked(
    pattern: str, prefix: str, raw_disabled: list[str], disabled: list[str]
) -> bool:
    """Whether no ``f'{prefix}*'`` name passes ``pattern`` and survives ``disabled``."""
    if not _pattern_may_match_prefix(pattern, prefix):
        return True
    if pattern.startswith("re:") or "?" in pattern or "[" in pattern:
        return False
    if "*" not in pattern:
        return name_matches(pattern, raw_disabled)
    if pattern.endswith("*") and "*" not in pattern[:-1]:
        narrowest = max(pattern[:-1], prefix, key=len)
        return any(_pattern_covers_prefix(p, narrowest) for p in disabled)
    return False


def _pattern_may_match_prefix(pattern: str, prefix: str) -> bool:
    if pattern.startswith("re:") or "?" in pattern or "[" in pattern:
        return True
    if "*" not in pattern:
        return pattern.startswith(prefix)
    if pattern.endswith("*") and "*" not in pattern[:-1]:
        stem = pattern[:-1]
        return prefix.startswith(stem) or stem.startswith(prefix)
    return True


def _pattern_covers_prefix(pattern: str, prefix: str) -> bool:
    if pattern.startswith("re:") or "?" in pattern or "[" in pattern:
        return False
    return (
        pattern.endswith("*")
        and "*" not in pattern[:-1]
        and prefix.startswith(pattern[:-1])
    )
