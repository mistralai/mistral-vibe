# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""Session API content blocks in this Runtime's shape.

Two inputs carry Session API content: Turn input, which the transport hands the
Session as messages, and a client tool's answer. Both split an image data URI
with ``split_data_uri``. Turn input may also name an image file, which the
Session reads under its own image roots; a client tool's answer has no such
roots, so ``tool_result_blocks`` takes an image only as a base64 data URI or an
HTTP(S) URL, the way the Session API's reference Runtime does.
"""

import base64
import binascii
from collections.abc import Sequence
from pathlib import PurePosixPath
from urllib.parse import urlparse

from mistralai_vibe_local_harness.protocol import (
    RustBlobResourceContents,
    RustContentAnnotations,
    RustContentBlock,
    RustEmbeddedResourceContentBlock,
    RustImageContentBlock,
    RustResourceLinkContentBlock,
    RustTextContentBlock,
    RustTextResourceContents,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AudioContentBlock,
    ContentBlock,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    ResourceLinkContentBlock,
    TextContentBlock,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models.content import (
    AUDIO_NOT_SUPPORTED,
    refuse_unsupported_blocks,
)

# The media type of a web image link given without one.
_ANY_IMAGE_MEDIA_TYPE = "image/*"


def split_data_uri(uri: str) -> tuple[str, str]:
    """The media type and the data of a ``data:`` URI; the media type may be empty."""
    header, _, data = uri.partition(",")
    return header.removeprefix("data:").removesuffix(";base64"), data


def tool_result_blocks(blocks: Sequence[ContentBlock]) -> list[RustContentBlock]:
    """A client tool answer's content, one Runtime block for one block.

    Raises ``ValueError`` for content the model cannot be given: audio, a block
    of an unknown type, an annotation or ``meta`` a request refuses, or an image
    that is neither a base64 data URI nor an HTTP(S) URL. An inline SVG image
    passes, so that a tool answer may show one to its user.
    """
    refuse_unsupported_blocks(list(blocks), refuse_unsupported_media=False)
    return [_with_metadata(_tool_result_block(block), block) for block in blocks]


def _tool_result_block(block: ContentBlock) -> RustContentBlock:
    match block:
        case TextContentBlock():
            return RustTextContentBlock(text=block.text)
        case ImageContentBlock():
            return _image(block)
        case ResourceLinkContentBlock():
            return RustResourceLinkContentBlock(
                uri=block.uri,
                name=block.name or block.uri,
                title=block.title,
                description=block.description,
                mime_type=block.media_type,
                size=block.size,
            )
        case EmbeddedResourceContentBlock():
            resource: RustTextResourceContents | RustBlobResourceContents = (
                RustTextResourceContents(
                    uri=block.uri, mime_type=block.media_type, text=block.text
                )
                if block.text is not None
                else RustBlobResourceContents(
                    uri=block.uri, mime_type=block.media_type, blob=block.blob or ""
                )
            )
            return RustEmbeddedResourceContentBlock(resource=resource)
        case AudioContentBlock():
            # Until a completion provider takes it.
            raise ValueError(AUDIO_NOT_SUPPORTED)
        case _:
            raise ValueError(f"content block type {block.type!r} is not supported")


def _image(
    block: ImageContentBlock,
) -> RustImageContentBlock | RustResourceLinkContentBlock:
    parsed = urlparse(block.uri)
    if parsed.scheme in {"http", "https"}:
        # A web image reaches the model as a link, never as an image.
        return RustResourceLinkContentBlock(
            uri=block.uri,
            name=PurePosixPath(parsed.path).name or "image",
            title=block.alt_text,
            mime_type=block.media_type or _ANY_IMAGE_MEDIA_TYPE,
        )
    if parsed.scheme != "data" or ";base64," not in block.uri:
        raise ValueError("images must use an HTTP(S) URL or a base64 image data URI")
    media_type, data = split_data_uri(block.uri)
    if not data:
        raise ValueError("image data must not be empty")
    try:
        base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("image data is not valid base64") from error
    return RustImageContentBlock(data=data, mime_type=block.media_type or media_type)


def _with_metadata(
    converted: RustContentBlock, block: ContentBlock
) -> RustContentBlock:
    update: dict[str, object] = {}
    annotations = getattr(block, "annotations", None)
    if annotations is not None:
        update["annotations"] = RustContentAnnotations.model_validate(
            annotations.model_dump(mode="json", exclude_none=True)
        )
    meta = getattr(block, "meta", None)
    if meta:
        update["meta"] = dict(meta)
    return converted.model_copy(update=update) if update else converted


__all__ = ["split_data_uri", "tool_result_blocks"]
