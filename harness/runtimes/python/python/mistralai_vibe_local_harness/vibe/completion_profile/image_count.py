# Twin: mistralai.vibe.harness.runtime.completion.profile.image_count. Keep both copies identical below this line.
"""The Mistral API's refusal of a request that holds more images than its route takes.

The Mistral API refuses such a request with an HTTP 400, the type
`invalid_request_invalid_args` (code `3051`) and the sentence "Total number of images
exceeds the maximum allowed of {limit}." Only that refusal, sent by the Mistral API
itself, names the route's limit. A refusal in that shape whose limit cannot be read,
such as a reworded sentence or a limit Core cannot hold, is `UNREAD_IMAGE_LIMIT`. The
same refusal relayed by a LiteLLM proxy, another provider's refusal, and the same
sentence for audio items or documents are none of these.

Every runtime that lowers a session's image limit after this refusal reads it with
this rule, so they agree on the route's limit.
"""

import ast
import json
import re
from typing import Final, Literal

from .types import MAXIMUM_IMAGE_LIMIT

UNREAD_IMAGE_LIMIT: Final = "unread"
"""A count refusal whose limit cannot be read."""

type ImageCountRefusal = int | Literal["unread"]


def mistral_image_count_refusal(
    status: int | None, body: str | None
) -> ImageCountRefusal | None:
    """The route's image limit a direct Mistral API count refusal names,
    `UNREAD_IMAGE_LIMIT` when the refusal names none Core can hold, else `None`.
    """
    if status != 400 or body is None:
        return None
    payload = _leading_json_object(body)
    if payload is None:
        return None
    error = payload.get("error")
    source: dict[str, object] = error if isinstance(error, dict) else payload  # pyright: ignore[reportUnknownVariableType]
    message = source.get("message")
    if not isinstance(message, str) and isinstance(error, str):
        message = error
    if not isinstance(message, str):
        return None
    message = message.strip()
    if _LITELLM_WRAPPER.match(message):
        return None
    error_type = _text(source.get("type"))
    if error_type == _INVALID_ARGS_TYPE and (
        match := _TOO_MANY_IMAGES.fullmatch(message)
    ):
        limit = int(match.group(1))
        # Core reads the limit as a u32, and a limit of 0 would refuse every image.
        return limit if 0 < limit <= MAXIMUM_IMAGE_LIMIT else UNREAD_IMAGE_LIMIT
    mistral_shape = (
        error_type == _INVALID_ARGS_TYPE
        or _text(source.get("code")) == _INVALID_ARGS_NUMBER
    )
    if mistral_shape and message.startswith(_TOO_MANY_IMAGES_START):
        return UNREAD_IMAGE_LIMIT
    return None


_INVALID_ARGS_TYPE = "invalid_request_invalid_args"
_INVALID_ARGS_NUMBER = "3051"
# The API's 400 has no typed field for the limit, so it is read from the English sentence.
_TOO_MANY_IMAGES = re.compile(
    r"Total number of images exceeds the maximum allowed of (\d{1,10})\."
)
_TOO_MANY_IMAGES_START = "Total number of images exceeds the maximum allowed"
_LITELLM_WRAPPER = re.compile(r"litellm\.[A-Za-z]+Error: (\w+?)Exception - ")
# Error bodies are small; a larger one is not parsed.
_MAX_BODY_CHARS = 64 * 1024


def _text(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    return str(value)


def _leading_json_object(text: str) -> dict[str, object] | None:
    """The JSON object `text` starts with, also as a Python bytes literal, else `None`."""
    text = text.strip()
    if len(text) > _MAX_BODY_CHARS:
        return None
    if text.startswith(("b'", 'b"')):
        decoded = _bytes_literal(text)
        if decoded is None:
            return None
        text = decoded.strip()
    try:
        payload, _ = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _bytes_literal(text: str) -> str | None:
    """Decode the Python bytes literal `text` starts with, such as `b'{...}'`."""
    quote = text[1]
    index = 2
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            try:
                value = ast.literal_eval(text[: index + 1])
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                return None
            return (
                value.decode("utf-8", "replace") if isinstance(value, bytes) else None
            )
        index += 1
    return None
