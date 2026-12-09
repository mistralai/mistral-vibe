"""Shared validation and wire behavior for the Session API."""

from typing import Any

from pydantic import SerializationInfo

from ....session_values import ForwardCompatibleModel as ForwardCompatibleModel
from ....session_values import SessionModel as SessionModel
from ....session_values import original_tag_keys, refuse_known_original

type JsonSchema = dict[str, Any]


def read_unknown_variant(value: object, known_tags: frozenset[str], tag: str = "type") -> object:
    """The fields of a reader fallback for a wire object whose ``tag`` this reader does not know.

    The object's ``tag`` goes to ``original_<tag>`` and ``tag`` becomes ``unknown``. An object
    already in that shape, as built in Python or stored by an older reader, is returned as it
    is, unless it names one of ``known_tags``: it would be written back as that variant without
    the fields the variant requires.
    """
    if not isinstance(value, dict):
        return value
    original_keys = original_tag_keys(tag)
    if not original_keys.isdisjoint(value) and value.get(tag, "unknown") == "unknown":
        refuse_known_original(value, known_tags, tag)
        return value
    # The object's own field of that name, if any, would hide its real tag, so it is dropped.
    fields = {key: item for key, item in value.items() if key not in original_keys}
    return {**fields, tag: "unknown", f"original_{tag}": value.get(tag)}


def write_unknown_variant(
    fields: dict[str, Any],
    original_tag: str,
    extra: dict[str, Any] | None,
    info: SerializationInfo,
    tag: str = "type",
) -> dict[str, Any]:
    """The wire object of a reader fallback: its real ``tag`` and no ``original_<tag>``.

    ``unknown`` is only this reader's name for it. A stored or relayed copy must keep the
    real type, so that a reader that knows the type reads it. It must also keep the fields
    as they came, so a field sent as null stays null even when the dump excludes none.
    """
    if info.exclude_none:
        excluded = info.exclude or ()
        kept_nulls = {
            key: None
            for key, item in (extra or {}).items()
            if item is None
            and key not in excluded
            and (info.include is None or key in info.include)
        }
        fields = {**fields, **kept_nulls}
    wire_tag_keys = original_tag_keys(tag) | {tag}
    return {
        tag: original_tag,
        **{key: item for key, item in fields.items() if key not in wire_tag_keys},
    }
