from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatch
import functools
import re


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
