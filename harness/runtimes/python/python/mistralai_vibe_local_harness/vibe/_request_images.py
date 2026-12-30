"""Keep images a provider would refuse out of a completion request.

Providers refuse a request holding an image over ``MAX_ENCODED_IMAGE_BYTES``
once base64-encoded, and the Mistral API refuses one holding an animated GIF.
No provider reads a PNG cut off before its end.
History is resent on every request, so one such image would fail every later
turn of its session. Core projects each request from the model's image input
and knows no provider limit; this Runtime sends the request, so it replaces such
an image with a placeholder here, in the request only. The stored history keeps
the image, so a session that moves to a provider which reads it sends it again.
This also covers images that reach history without the checks ``read_file`` and
attachments run, such as MCP tool results, and sessions saved before those
checks existed. Compaction transcripts already carry images as placeholders, and
the adapters send an embedded file image as its link, never its bytes.
"""

from __future__ import annotations

import base64
import logging

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustImageContentBlock,
    RustMessage,
    RustTextContentBlock,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe._route_profile import reads_animated_gifs
from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig
from mistralai_vibe_local_harness.vibe._sandbox_helper import (
    MAX_ENCODED_IMAGE_BYTES,
    PNG_END,
    is_animated_gif,
    is_truncated_png,
)

logger = logging.getLogger(__name__)

# Base64 of ``GIF8``, the start of every GIF: other images skip the decode.
_GIF_BASE64_PREFIX = "R0lGOD"

_ANIMATED_GIF_PLACEHOLDER = "[Image omitted: animated GIF, which the provider refuses]"

# Base64 of the PNG signature's first 8 bytes.
_PNG_BASE64_PREFIX = "iVBORw0KGgo"
_TRUNCATED_PNG_PLACEHOLDER = "[Image omitted: incomplete PNG, which no provider reads]"


def without_refused_images(
    messages: list[RustMessage], config: LocalRuntimeAdapterConfig
) -> list[RustMessage]:
    """``messages`` with each image ``config``'s provider would refuse replaced
    by a placeholder; the same list when there is none. Logs one warning per
    request that replaces any.
    """
    refuse_animated_gifs = not reads_animated_gifs(config)
    result: list[RustMessage] | None = None
    oversized: list[int] = []
    animated: list[int] = []
    truncated: list[int] = []
    for index, message in enumerate(messages):
        if not isinstance(
            message, RustUserMessage | RustToolMessage | RustAssistantMessage
        ):
            continue
        content = [
            _fitting(
                block,
                oversized,
                animated,
                truncated,
                refuse_animated_gifs=refuse_animated_gifs,
            )
            for block in message.content
        ]
        if all(new is old for new, old in zip(content, message.content, strict=True)):
            continue
        if result is None:
            result = list(messages)
        result[index] = message.model_copy(update={"content": content})
    if oversized:
        logger.warning(
            "Sent a placeholder for %d image(s) over the provider limit of %d "
            "encoded bytes (largest %d)",
            len(oversized),
            MAX_ENCODED_IMAGE_BYTES,
            max(oversized),
        )
    if animated:
        logger.warning(
            "Sent a placeholder for %d animated GIF(s) the provider refuses "
            "(largest %d encoded bytes)",
            len(animated),
            max(animated),
        )
    if truncated:
        logger.warning(
            "Sent a placeholder for %d incomplete PNG(s) (largest %d encoded bytes)",
            len(truncated),
            max(truncated),
        )
    return messages if result is None else result


def _fitting[B](
    block: B,
    oversized: list[int],
    animated: list[int],
    truncated: list[int],
    *,
    refuse_animated_gifs: bool,
) -> B | RustTextContentBlock:
    """``block``, or a placeholder when it is an image over the size limit, an
    animated GIF the provider refuses, or an incomplete PNG; the encoded size of
    each replaced image goes to ``oversized``, ``animated`` or ``truncated``.
    """
    if not isinstance(block, RustImageContentBlock):
        return block
    size = len(block.data)
    if size > MAX_ENCODED_IMAGE_BYTES:
        oversized.append(size)
        return RustTextContentBlock(
            text=(
                f"[Image omitted: {size} bytes encoded, over the provider's "
                f"{MAX_ENCODED_IMAGE_BYTES // 1_048_576} MiB image limit]"
            )
        )
    if refuse_animated_gifs and _is_animated_gif_base64(block.data):
        animated.append(size)
        return RustTextContentBlock(text=_ANIMATED_GIF_PLACEHOLDER)
    if _is_truncated_png_base64(block.data):
        truncated.append(size)
        return RustTextContentBlock(text=_TRUNCATED_PNG_PLACEHOLDER)
    return block


def _is_animated_gif_base64(data: str) -> bool:
    if not data.startswith(_GIF_BASE64_PREFIX):
        return False
    try:
        raw = base64.b64decode(data)
    except ValueError:  # binascii.Error, or a character outside ASCII
        return False
    return is_animated_gif(raw)


def _is_truncated_png_base64(data: str) -> bool:
    if not data.startswith(_PNG_BASE64_PREFIX):
        return False
    # A complete PNG usually ends with its IEND chunk: decode only the tail. A
    # tail that does not decode alone, as in line-wrapped base64, proves nothing.
    try:
        if base64.b64decode(data[-24:]).endswith(PNG_END):
            return False
    except ValueError:
        pass
    try:
        raw = base64.b64decode(data)
    except ValueError:  # binascii.Error, or a character outside ASCII
        return False
    return is_truncated_png(raw)


__all__ = ["without_refused_images"]
