"""The ``vibe.*`` keys of Session API history entry annotations, in one place.

Vibe data that belongs to a history entry and cannot be recomputed travels as
optional annotations on the request that creates the entry (ADR 0020). This
module names every key the app server reads, and will write, so they keep one
spelling and one owner. Today the local runtime writes these keys on the
entries it projects; once the app server sends them as annotations on
``turn/start``, ``turn/steer`` and ``message/send``, the local runtime only
translates entries it saved before.

A target Session keeps no entry annotations, so its user display content rides
whole in the first content block's ``meta`` under ``USER_DISPLAY_CONTENT``, and
the app server works out ``INPUT_ENTRY_ID`` from its history instead
(``_session_api_projection``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final

from pydantic import JsonValue

__all__ = [
    "CHECKPOINT_KIND",
    "EFFECT",
    "INPUT_ENTRY_ID",
    "NOTICE_DETAILS_KEY",
    "OUTCOME",
    "RELATED_ENTRY_ID",
    "SOURCE",
    "USER_DISPLAY_CONTENT",
    "VIBE_ANNOTATION_PREFIX",
    "annotation",
    "vibe_fields",
]

VIBE_ANNOTATION_PREFIX: Final = "vibe."

RELATED_ENTRY_ID: Final = "vibe.relatedEntryId"
INPUT_ENTRY_ID: Final = "vibe.inputEntryId"
SOURCE: Final = "vibe.source"
USER_DISPLAY_CONTENT: Final = "vibe.userDisplayContent"
OUTCOME: Final = "vibe.outcome"
NOTICE_DETAILS_KEY: Final = "vibe.noticeDetailsKey"
CHECKPOINT_KIND: Final = "vibe.checkpointKind"
EFFECT: Final = "vibe.effect"


def annotation(annotations: Mapping[str, JsonValue], key: str) -> JsonValue:
    """The value of one ``vibe.*`` key, or None."""
    _require_vibe_key(key)
    return annotations.get(key)


def vibe_fields(
    annotations: Mapping[str, JsonValue], keys: Iterable[str]
) -> dict[str, JsonValue]:
    """The present ``vibe.*`` keys, by their name without the prefix."""
    fields: dict[str, JsonValue] = {}
    for key in keys:
        _require_vibe_key(key)
        if key in annotations:
            fields[key.removeprefix(VIBE_ANNOTATION_PREFIX)] = annotations[key]
    return fields


def _require_vibe_key(key: str) -> None:
    if not key.startswith(VIBE_ANNOTATION_PREFIX):
        raise ValueError(f"Not a Vibe annotation key: {key}")
