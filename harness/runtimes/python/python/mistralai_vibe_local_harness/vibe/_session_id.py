"""Session ID generation with a stable suffix preserved across fork and rewind."""

from __future__ import annotations

import re
import secrets
from uuid import UUID

_SUFFIX_PATTERN = re.compile(r"^[0-9a-f]{12}$")


def generate_session_id(*, suffix: str | None = None) -> str:
    """Generate a UUID-shaped session ID with an optional stable suffix.

    The last segment (12 hex chars after the final hyphen) is either
    the provided *suffix* or freshly random.  The first four segments
    (20 hex chars) are always random.

    Format: ``xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx``
    """
    head = secrets.token_hex(10)  # 10 bytes = 20 hex chars
    tail = suffix or secrets.token_hex(6)  # 6 bytes = 12 hex chars
    return f"{head[:8]}-{head[8:12]}-{head[12:16]}-{head[16:20]}-{tail}"


def is_canonical_uuid(value: str) -> bool:
    """Whether *value* is a UUID in its lowercase hyphenated form."""
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def extract_suffix(session_id: str) -> str:
    """Extract the stable suffix (last segment after the final hyphen)."""
    return session_id.rsplit("-", 1)[-1]


def generate_fork_session_id(source_session_id: str) -> str:
    """Generate a fork's session ID that keeps *source_session_id*'s suffix.

    Analytics group a session with its forks by this suffix. A source ID
    without a 12-hex suffix (imported or legacy) gets a fresh one.
    """
    suffix = extract_suffix(source_session_id)
    return generate_session_id(
        suffix=suffix if _SUFFIX_PATTERN.fullmatch(suffix) else None
    )


__all__ = [
    "extract_suffix",
    "generate_fork_session_id",
    "generate_session_id",
    "is_canonical_uuid",
]
