"""Vibe's display content on target Sessions, which keep no entry annotations.

The client's ``userDisplayContent`` rides whole in the first block's ``meta``,
under the same ``vibe.userDisplayContent`` key the local runtime uses, and is
read back as it was sent.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import JsonValue

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AudioContentBlock,
    ContentBlock,
    ContentBlockAdapter,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    ResourceLinkContentBlock,
    TextContentBlock,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    ContextMessage,
)
from vibe.app_server._skill_invocation import (
    invoked_skill_block_meta,
    is_invoked_skill_context_entry,
    skill_invocation_display_names,
)
from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT
from vibe.user_content import UserDisplayContent


def with_display_content(
    blocks: Sequence[ContentBlock], display: UserDisplayContent | None
) -> list[ContentBlock]:
    """``blocks`` with ``display`` whole on the first block's ``meta``."""
    if not blocks or display is None:
        return list(blocks)
    first = with_block_meta(blocks[0], {USER_DISPLAY_CONTENT: display.model_dump()})
    return [first, *blocks[1:]]


def display_from_blocks(blocks: Sequence[ContentBlock]) -> JsonValue:
    """The ``userDisplayContent`` carried on a block's ``meta``, as sent, or None."""
    for block in blocks:
        meta = getattr(block, "meta", None)
        display = meta.get(USER_DISPLAY_CONTENT) if isinstance(meta, dict) else None
        if isinstance(display, dict):
            return display
    return None


def with_block_meta(block: ContentBlock, meta: dict[str, JsonValue]) -> ContentBlock:
    """``block`` with ``meta`` added; encrypted and unknown blocks have none."""
    if not isinstance(
        block,
        TextContentBlock
        | ImageContentBlock
        | AudioContentBlock
        | ResourceLinkContentBlock
        | EmbeddedResourceContentBlock,
    ):
        return block
    return block.model_copy(update={"meta": {**(block.meta or {}), **meta}})


def invoked_skill_context_message(entry: object) -> ContextMessage | None:
    """Convert a queued invoked-skill context entry into a target ``ContextMessage``."""
    if not is_invoked_skill_context_entry(entry):
        return None
    annotations = getattr(entry, "annotations", None)
    display = getattr(annotations, "vibe_user_display_content", None)
    meta = invoked_skill_block_meta(skill_invocation_display_names(display)[0])
    blocks = [
        with_block_meta(
            ContentBlockAdapter.validate_python(
                block.model_dump(mode="json", by_alias=True)
            ),
            meta,
        )
        for block in getattr(entry, "content", ())
    ]
    return ContextMessage(content=blocks)


__all__ = [
    "display_from_blocks",
    "invoked_skill_context_message",
    "with_block_meta",
    "with_display_content",
]
