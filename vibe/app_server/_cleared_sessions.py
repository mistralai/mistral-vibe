"""Where a ``/clear`` continued a session.

``/clear`` starts a new conversation and leaves the earlier one stored, with
``cleared_into`` naming the new one. Another session's tools naming the
earlier id reach the newest conversation. A message the earlier one takes
afterwards drops its ``cleared_into``: it is a conversation of its own again.
Loop and goal turns do not.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._unified_scheduled_loops import unified_session_dir

# Bounds a chain of `cleared_into` links, which a broken store could loop.
_MAX_CLEARS_FOLLOWED: Final = 50


def followed_clears(
    storage_root: str, session_id: str, is_open: Callable[[str], bool]
) -> list[str]:
    """``session_id``, then each session a ``/clear`` started from the one
    before, while it is stored or open.
    """
    chain = [session_id]
    metadata = read_session_metadata(unified_session_dir(storage_root, session_id))
    for _ in range(_MAX_CLEARS_FOLLOWED):
        following = metadata.cleared_into if metadata is not None else None
        if following is None or following in chain:
            break
        next_metadata = read_session_metadata(
            unified_session_dir(storage_root, following)
        )
        if next_metadata is None and not is_open(following):
            break
        chain.append(following)
        metadata = next_metadata
    return chain


def stored_earlier_ids(storage_root: str, session_id: str) -> list[str]:
    metadata = read_session_metadata(unified_session_dir(storage_root, session_id))
    return list(metadata.earlier_session_ids) if metadata is not None else []


__all__ = ["followed_clears", "stored_earlier_ids"]
