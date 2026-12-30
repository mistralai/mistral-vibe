"""Session ID generation: RFC 9562 UUIDv7 with a stable suffix across fork and rewind."""

from __future__ import annotations

import re
from uuid import UUID

from uuid_utils import uuid4, uuid7

_SUFFIX_PATTERN = re.compile(r"^[0-9a-f]{12}$")


def generate_session_id(*, suffix: str | None = None) -> str:
    """Generate a lowercase RFC 9562 UUIDv7 session ID with an optional stable suffix.

    Time-ordered by creation timestamp (48-bit Unix milliseconds). When a valid
    12 lowercase hex *suffix* is given, it fills the trailing 48 bits (the
    segment after the last hyphen) so forks and rewinds share a family suffix
    for analytics grouping, while the 26 random bits between the version nibble
    and the suffix are drawn fresh so same-millisecond forks stay distinct.
    """
    value = str(uuid7())
    if suffix is not None and _SUFFIX_PATTERN.fullmatch(suffix):
        # uuid_utils.uuid7() keeps the leading 80 bits constant within a
        # millisecond and increments its counter inside the trailing 48 bits,
        # so splice fresh random middle bits (with RFC 4122 variant) from uuid4().
        random_mid = str(uuid4())
        return f"{value[:15]}{random_mid[15:24]}{suffix}"
    return value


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
