# Twin: mistralai.vibe.harness.runtime.completion.tool_message_images
# ruff: noqa: I002
"""Recognize a provider's refusal of every image in a message with role `tool`.

The Chat Completions format allows only text in a tool message, and some endpoints
hold to it. Each known text is matched whole, as its producer writes it:

- OpenAI: "Invalid 'messages[{index}]'. Image URLs are only allowed for messages
  with role 'user', but this message with role 'tool' contains an image URL.";
- vLLM serving a model through a Mistral tokenizer older than v15: mistral-common's
  "Unexpected content chunk types in tool message: ['ImageURLChunk']".

llama.cpp's server reads an image in a message of any role, so it has no such text.
A refusal of one image, such as one too large or one that cannot be read, is not one
of these: it says nothing of the next image. A LiteLLM proxy's wrapper around the
upstream text ("litellm.BadRequestError: OpenAIException - ...") is removed first.

The other Runtime package keeps a copy of this module, named on the first line;
change both together.
"""

import json
import re

_OPENAI_ROLE = re.compile(
    r"(?:Invalid 'messages\[\d{1,6}\]'\. )?Image URLs are only allowed for messages "
    r"with role 'user', but this message with role 'tool' contains an image URL\."
)
_MISTRAL_COMMON_CHUNKS = re.compile(
    r"Unexpected content chunk types in tool message: "
    r"\['Image(?:URL)?Chunk'(?:, 'ImageURLChunk')?\]"
)
_TEXTS = (_OPENAI_ROLE, _MISTRAL_COMMON_CHUNKS)
_LITELLM_WRAPPER = re.compile(r"litellm\.[A-Za-z]+Error: \w+?Exception - ")
_LITELLM_TRAILER = "\n\nLiteLLM: "
_MAX_UNWRAPS = 2


def refuses_tool_message_images(message: str) -> bool:
    """Whether a provider's error `message` refuses images in a tool message."""
    text = _once(_upstream_text(message.strip()))
    return any(pattern.fullmatch(text) for pattern in _TEXTS)


def _once(text: str) -> str:
    """`text` without one repeat: vLLM 0.9.2 to 0.14.1 send `f"{e} {e.__cause__}"`."""
    half, rest = divmod(len(text) - 1, 2)
    if rest == 0 and text[half] == " " and text[:half] == text[half + 1 :]:
        return text[:half]
    return text


def _upstream_text(message: str) -> str:
    """The upstream provider's text inside up to two LiteLLM wrappers."""
    for _ in range(_MAX_UNWRAPS):
        wrapper = _LITELLM_WRAPPER.match(message)
        if wrapper is None:
            break
        inner = message[wrapper.end() :].split(_LITELLM_TRAILER, 1)[0].strip()
        message = _error_message(inner) or inner
    return message


def _error_message(text: str) -> str | None:
    """The `error.message` of the JSON error body `text` starts with, else `None`."""
    try:
        payload, _ = json.JSONDecoder().raw_decode(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    # vLLM servers before the nested OpenAI shape put `message` at the top level.
    source = error if isinstance(error, dict) else payload
    message = source.get("message")
    return message.strip() if isinstance(message, str) else None


__all__ = ["refuses_tool_message_images"]
