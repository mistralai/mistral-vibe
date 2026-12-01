"""Keep images a provider would refuse out of a completion request.

Providers refuse a request holding an image over ``MAX_ENCODED_IMAGE_BYTES``
once base64-encoded, and history is resent on every request, so one such
image would fail every later turn of its session. Core projects each request
from the model's image input and knows no provider limit; this Runtime sends
the request, so it replaces such an image with a placeholder here, in the
request only. The stored history keeps the image. Compaction transcripts
already carry images as placeholders, and the adapters send an embedded file
image as its link, never its bytes.
"""

from __future__ import annotations

import logging

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustImageContentBlock,
    RustMessage,
    RustTextContentBlock,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe._sandbox_helper import MAX_ENCODED_IMAGE_BYTES

logger = logging.getLogger(__name__)


def without_oversized_images(messages: list[RustMessage]) -> list[RustMessage]:
    """``messages`` with each image over the provider limit replaced by a
    placeholder; the same list when there is none. Logs one warning per
    request that replaces any.
    """
    result: list[RustMessage] | None = None
    replaced: list[int] = []
    for index, message in enumerate(messages):
        if not isinstance(
            message, RustUserMessage | RustToolMessage | RustAssistantMessage
        ):
            continue
        content = [_fitting(block, replaced) for block in message.content]
        if all(new is old for new, old in zip(content, message.content, strict=True)):
            continue
        if result is None:
            result = list(messages)
        result[index] = message.model_copy(update={"content": content})
    if replaced:
        logger.warning(
            "Sent a placeholder for %d image(s) over the provider limit of %d "
            "encoded bytes (largest %d)",
            len(replaced),
            MAX_ENCODED_IMAGE_BYTES,
            max(replaced),
        )
    return messages if result is None else result


def _fitting[B](block: B, replaced: list[int]) -> B | RustTextContentBlock:
    if not isinstance(block, RustImageContentBlock):
        return block
    size = len(block.data)
    if size <= MAX_ENCODED_IMAGE_BYTES:
        return block
    replaced.append(size)
    return RustTextContentBlock(
        text=(
            f"[Image omitted: {size} bytes encoded, over the provider's "
            f"{MAX_ENCODED_IMAGE_BYTES // 1_048_576} MiB image limit]"
        )
    )


__all__ = ["without_oversized_images"]
