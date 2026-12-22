# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""A provided tool's result too large to hold: saved to a file, replaced by a small stand-in.

A result above the policy's limit is not delivered whole to anyone: a call inside a program gets
``tool_result_too_large``, and the Runtime journals a direct call's result several times over.
Its JSON is written as it is to the Session's saved outputs, and the Runtime keeps what the model
needs to find it: the size and the start and end of the text. The stand-in replaces the result
before the Runtime journals it and the Harness Core reads it. A result up to the limit goes on
untouched.
"""

import asyncio
import codecs
import logging
import os
from pathlib import Path
import re
import secrets
from urllib.parse import quote

from pydantic import BaseModel, JsonValue
from pydantic_core import to_json

from mistralai_vibe_local_harness.protocol import (
    RustContentBlock,
    RustEmbeddedResourceContentBlock,
    RustProtocolError,
    RustProvidedToolCallAction,
    RustTextContentBlock,
    RustToolFailedEvent,
    RustToolFailureResult,
    RustToolSucceededEvent,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe._paths import PRIVATE_DIRECTORY_MODE
from mistralai_vibe_local_harness.vibe._projection import (
    APPROVAL_META_KEY,
    APPROVAL_NOTE_META_KEY,
    SMART_APPROVE_META_KEY,
)
from mistralai_vibe_local_harness.vibe._runtime_config import OversizedResultPolicy

logger = logging.getLogger(__name__)

TOO_LARGE_CODE = "tool_result_too_large"
# The message Core gives a program for a nested result above its limit.
TOO_LARGE_MESSAGE = (
    "The tool ran, but its result is too large to return to run_typescript: it exceeds the "
    "{limit} MiB limit. Request a smaller result by filtering, paginating, or narrowing the "
    "query, or split the work across multiple run_typescript calls."
)
# Upper bounds on what a character and a value or block add to a result's JSON: an escaped
# character takes at most six bytes, and a value or block's punctuation and fixed keys at most this.
_BYTES_PER_CHARACTER = 6
_BYTES_PER_VALUE = 128
_DECODE_SLICE = 1024 * 1024
_NULL_STRUCTURED_CONTENT = b',"structured_content":null'
_NULL_DETAILS = b',"details":null'
_META_KEPT_BYTES = 2 * 1024
_RUNTIME_META_KEYS = (APPROVAL_NOTE_META_KEY, APPROVAL_META_KEY, SMART_APPROVE_META_KEY)
_ERROR_MESSAGE_KEPT = 500
_NAME_SEGMENT_CHARACTERS = 64
_NAME_SEGMENT_BYTES = 96
_SMALLEST_EXCERPT = 16

type SavedEvent = RustToolSucceededEvent | RustToolFailedEvent


async def saved_if_oversized(
    event: object,
    action: RustProvidedToolCallAction,
    *,
    policy: OversizedResultPolicy,
    folder: Path,
) -> SavedEvent | None:
    """The stand-in for ``event``'s result when its JSON is above the policy's limit, after
    saving that JSON under ``folder``; None when the result goes on as it is, which includes a
    result that could not be saved.
    """
    if not isinstance(event, RustToolSucceededEvent | RustToolFailedEvent):
        return None
    result = event.result
    if not _may_reach(result, policy.limit_bytes):
        return None
    try:
        return await asyncio.to_thread(_save_and_replace, event, action, policy, folder)
    except (OSError, ValueError):
        logger.warning(
            "The result of %s could not be saved; it goes on whole",
            action.call.tool_name,
            exc_info=True,
        )
        return None


def _save_and_replace(
    event: SavedEvent,
    action: RustProvidedToolCallAction,
    policy: OversizedResultPolicy,
    folder: Path,
) -> SavedEvent | None:
    raw = to_json(event.result, by_alias=True, exclude_none=True)
    if len(raw) + _null_fields_bytes(event.result) <= policy.limit_bytes:
        return None
    path = _write(raw, folder, action)
    try:
        return _stand_in(event, action, policy, raw, path)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _stand_in(
    event: SavedEvent,
    action: RustProvidedToolCallAction,
    policy: OversizedResultPolicy,
    raw: bytes,
    path: Path,
) -> SavedEvent:
    characters = _characters(raw)
    # The excerpt is in a program's failure twice, as its content and as its message.
    wanted = policy.excerpt_characters // (2 if action.parent_call_id else 1)
    while True:
        excerpt = _excerpt(raw, characters, wanted)
        if action.parent_call_id is not None:
            stand_in = _too_large_in_program(
                event, path, characters, excerpt, wanted, policy
            )
        else:
            stand_in = _receipt(event, path, characters, excerpt, wanted)
        if (
            _serialized_characters(stand_in) <= policy.stand_in_max_characters
            or wanted <= _SMALLEST_EXCERPT
        ):
            return stand_in
        wanted //= 2


def _serialized_characters(event: SavedEvent) -> int:
    text = to_json(event.result, by_alias=True).decode("utf-8", "replace")
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _null_fields_bytes(result: RustToolSuccessResult | RustToolFailureResult) -> int:
    """What Core counts of the null fields it serializes and the JSON written here leaves out."""
    extra = 0
    if (
        result.structured_content is None
        and "structured_content" in result.model_fields_set
    ):
        extra += len(_NULL_STRUCTURED_CONTENT)
    if isinstance(result, RustToolFailureResult) and result.error.details is None:
        extra += len(_NULL_DETAILS)
    return extra


def _may_reach(
    result: RustToolSuccessResult | RustToolFailureResult, limit: int
) -> bool:
    """Whether the result's JSON can be longer than ``limit``, without writing it out.

    An upper bound from its characters, blocks and values; a result under it is far from the
    limit and goes on untouched, one over it is measured exactly.
    """
    bound = _BYTES_PER_VALUE * (len(result.content) + 1)
    pending: list[object] = [result.structured_content, result.meta]
    if isinstance(result, RustToolFailureResult):
        pending.extend((result.error.message, result.error.details))
    for block in result.content:
        pending.extend(vars(block).values())
        if isinstance(block, RustEmbeddedResourceContentBlock):
            pending.extend(vars(block.resource).values())
    while pending and bound < limit:
        value = pending.pop()
        bound += _BYTES_PER_VALUE
        if isinstance(value, str):
            bound += _BYTES_PER_CHARACTER * len(value)
        elif isinstance(value, dict):
            bound += _BYTES_PER_CHARACTER * sum(len(key) for key in value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, BaseModel):
            pending.extend(vars(value).values())
        elif isinstance(value, int):
            bound += value.bit_length() // 3
    return bound >= limit


def _write(raw: bytes, folder: Path, action: RustProvidedToolCallAction) -> Path:
    name = "-".join((
        _segment(action.call.tool_name),
        _segment(action.call_id),
        secrets.token_hex(8),
    ))
    path = folder / f"{name}.json"
    folder.mkdir(parents=True, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    partial = folder / f".{name}.{secrets.token_hex(4)}.partial"
    try:
        descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(raw)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return path


def _segment(value: str) -> str:
    """``value`` as Core writes a segment of a saved output's name."""
    quoted = quote(value[:_NAME_SEGMENT_CHARACTERS], safe="-_.!~*'()")
    return re.sub(r"%[0-9A-Fa-f]?$", "", quoted[:_NAME_SEGMENT_BYTES])


def _characters(raw: bytes) -> int:
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    view = memoryview(raw)
    total = 0
    for start in range(0, len(view), _DECODE_SLICE):
        total += len(decoder.decode(view[start : start + _DECODE_SLICE]))
    return total + len(decoder.decode(b"", final=True))


def _excerpt(raw: bytes, characters: int, wanted: int) -> str:
    """The start and the end of the JSON, about ``wanted`` characters in all, with what is left
    out counted between them.
    """
    each = wanted // 2
    if characters <= wanted:
        return raw.decode("utf-8", "replace")
    window = each * 4
    head = raw[:window].decode("utf-8", "ignore")[:each]
    tail = raw[-window:].decode("utf-8", "ignore")[-each:]
    omitted = characters - len(head) - len(tail)
    return f"{head}\n[... {omitted} characters omitted ...]\n{tail}"


def _receipt(
    event: SavedEvent,
    path: Path,
    characters: int,
    excerpt: str,
    excerpt_characters: int,
) -> SavedEvent:
    """What a direct call gets, in the words Core uses for a result it saves."""
    notice = (
        f"<system>The tool output is large. To preserve your context window, it was saved to "
        f"the file system under {path}.\nOutput size: {characters} characters\n"
        f"The excerpt below keeps about {excerpt_characters} characters of the tool "
        "response: its start and its end, with the middle omitted.</system>"
    )
    text = "\n".join((
        notice,
        f"<truncated-output>\n{excerpt}\n</truncated-output>",
        f"<system>Remember: The full content was saved to {path}.\n"
        "It holds the tool result as one line of JSON, which `read_file` cannot page. To see "
        "an omitted part, extract the field you need with `jq`, or slice the file with "
        "`head -c`, `tail -c` or `grep -o`.</system>",
    ))
    content: list[RustContentBlock] = [RustTextContentBlock(text=text)]
    meta = _small_meta(event)
    if isinstance(event, RustToolFailedEvent):
        error = event.result.error
        return RustToolFailedEvent(
            action_id=event.action_id,
            call_id=event.call_id,
            duration_ms=event.duration_ms,
            result=RustToolFailureResult(
                content=content,
                _meta=meta,
                error=RustProtocolError(
                    code=error.code,
                    message=f"{error.message[:_ERROR_MESSAGE_KEPT]}\n{notice}",
                    retryable=error.retryable,
                    details=None,
                ),
            ),
        )
    return RustToolSucceededEvent(
        action_id=event.action_id,
        call_id=event.call_id,
        duration_ms=event.duration_ms,
        result=RustToolSuccessResult(content=content, _meta=meta),
    )


def _small_meta(event: SavedEvent) -> dict[str, JsonValue] | None:
    """The Runtime's own ``_meta`` keys (the approval note and decision), which ride to the user.

    The tool's ``_meta`` stays in the file: it can be of any size.
    """
    meta = event.result.meta or {}
    kept = {key: meta[key] for key in _RUNTIME_META_KEYS if key in meta}
    if not kept or len(to_json(kept)) > _META_KEPT_BYTES:
        return None
    return kept


def _too_large_in_program(
    event: SavedEvent,
    path: Path,
    characters: int,
    excerpt: str,
    excerpt_characters: int,
    policy: OversizedResultPolicy,
) -> RustToolFailedEvent:
    """The failure a program gets today for a result above the limit, and where the whole result
    is.
    """
    message = "\n".join((
        TOO_LARGE_MESSAGE.format(limit=f"{policy.limit_bytes / (1024 * 1024):g}"),
        f"The full result ({characters} characters) was saved to {path}. Read it with "
        "`jq`, `grep -o`, `head -c` or `tail -c` (it is one line of JSON, which `read_file` "
        "cannot page) instead of requesting it again. The excerpt below "
        f"keeps about {excerpt_characters} characters of it: its start and its end, "
        "with the middle omitted.",
        f"<truncated-output>\n{excerpt}\n</truncated-output>",
    ))
    return RustToolFailedEvent(
        action_id=event.action_id,
        call_id=event.call_id,
        duration_ms=event.duration_ms,
        result=RustToolFailureResult(
            content=[RustTextContentBlock(text=message)],
            _meta=_small_meta(event),
            error=RustProtocolError(
                code=TOO_LARGE_CODE,
                message=message,
                retryable=False,
                details={"limit_bytes": policy.limit_bytes},
            ),
        ),
    )


__all__ = ["TOO_LARGE_CODE", "TOO_LARGE_MESSAGE", "saved_if_oversized"]
