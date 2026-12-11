"""Environment variable names, matched as the platform matches them.

On Windows the process environment ignores case: a ``.env`` line written
``mistral_api_key=`` sets ``MISTRAL_API_KEY``. Every lookup that pairs a
``.env`` name with a process-environment name goes through here, so the two
never disagree.
"""

from __future__ import annotations

from collections.abc import Mapping
import sys


def names_ignore_case() -> bool:
    """Whether the process environment matches names whatever their case."""
    return sys.platform == "win32"


def lookup[V](mapping: Mapping[str, V], name: str) -> V | None:
    """``name``'s entry in ``mapping``, matched as the environment matches
    names: exactly, or on Windows whatever the case.
    """
    found = mapping.get(name)
    if found is not None or not names_ignore_case():
        return found
    folded = name.casefold()
    return next(
        (value for key, value in mapping.items() if key.casefold() == folded), None
    )


def without[V](mapping: Mapping[str, V], name: str) -> dict[str, V]:
    """``mapping`` without ``name``, matched as the environment matches names:
    exactly, or on Windows whatever the case.
    """
    if not names_ignore_case():
        return {key: value for key, value in mapping.items() if key != name}
    folded = name.casefold()
    return {key: value for key, value in mapping.items() if key.casefold() != folded}


__all__ = ["lookup", "names_ignore_case", "without"]
