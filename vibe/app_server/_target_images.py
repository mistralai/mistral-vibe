"""Images on target Sessions.

The target runtime reads only ``http(s)`` URLs and ``data:`` URIs, while a
client such as Desktop names an image on its disk by path or ``file:`` URI.
The app server reads the file and sends its bytes inline, from the Session's
workspace roots and attachments folder only, as the local runtime does.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterable, Sequence
import mimetypes
from pathlib import Path
import stat
from urllib.parse import urlparse

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ContentBlock,
    ImageContentBlock,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._turn_input import (
    image_attachment_from_session_block,
    is_windows_drive_path,
)
from vibe.app_server.models import FileImageSource
from vibe.app_server.protocol import ProtocolErrorCode, SessionImageContentBlock
from vibe.utils.images import MAX_IMAGE_BYTES, image_too_large_message
from vibe.utils.paths import file_uri_to_path

_RUNTIME_SCHEMES = frozenset({"data", "http", "https"})


def _refused(reason: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.INVALID_PARAMS, f"Image refused: {reason}", expected=True
    )


def _file_path(uri: str) -> Path | None:
    """The file ``uri`` names, or ``None`` when the runtime reads it itself."""
    scheme = urlparse(uri).scheme.lower()
    if scheme in _RUNTIME_SCHEMES:
        return None
    if scheme == "file":
        return Path(file_uri_to_path(uri))
    if is_windows_drive_path(uri):
        return Path(uri)
    if "://" in uri:
        raise _refused(f"{uri!r} is neither a file nor an http(s) or data: URI")
    return Path(uri).expanduser()


def _within_roots(path: Path, roots: Iterable[Path]) -> Path:
    source = path.expanduser().resolve()
    if not any(source.is_relative_to(root.expanduser().resolve()) for root in roots):
        raise _refused(f"{source} is outside the workspace or session attachments")
    return source


def _checked_media_type(path: Path, declared: str | None) -> str:
    try:
        info = path.stat()
    except OSError as exc:
        raise _refused(f"failed to read {path}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise _refused(f"{path} is not a file")
    if info.st_size > MAX_IMAGE_BYTES:
        raise _refused(f"{path}: {image_too_large_message(info.st_size)}")
    media_type = declared or mimetypes.guess_type(path.name)[0]
    if media_type is None or not media_type.startswith("image/"):
        raise _refused(f"{path} is not an image ({media_type or 'unknown media type'})")
    return media_type


def _data_uri(path: Path, declared: str | None, roots: Iterable[Path]) -> str:
    path = _within_roots(path, roots)
    media_type = _checked_media_type(path, declared)
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError as exc:
        raise _refused(f"failed to read {path}: {exc}") from exc
    if len(data) > MAX_IMAGE_BYTES:
        raise _refused(f"{path}: {image_too_large_message(len(data))}")
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


async def inline_image_files(
    blocks: Sequence[ContentBlock], roots: Sequence[Path]
) -> list[ContentBlock]:
    """``blocks`` with each image file replaced by its bytes as a ``data:`` URI.

    A file outside ``roots`` is refused.
    """
    inlined: list[ContentBlock] = []
    for block in blocks:
        if (
            isinstance(block, ImageContentBlock)
            and (path := _file_path(block.uri)) is not None
        ):
            uri = await asyncio.to_thread(_data_uri, path, block.media_type, roots)
            block = block.model_copy(update={"uri": uri})
        inlined.append(block)
    return inlined


async def check_queued_images(blocks: Iterable[object], roots: Sequence[Path]) -> None:
    """Refuse a queued prompt the app server's queue could not start.

    The queue keeps the prompt as it came and turns it into a Turn later, when
    it reads each image file; refusing at enqueue keeps a prompt that cannot
    start from sitting at the queue's head.
    """
    for block in blocks:
        if not isinstance(block, SessionImageContentBlock):
            continue
        try:
            attachment = image_attachment_from_session_block(block)
        except ValueError as exc:
            raise _refused(str(exc)) from exc
        if isinstance(attachment.source, FileImageSource):
            path = await asyncio.to_thread(
                _within_roots, Path(attachment.source.path), roots
            )
            await asyncio.to_thread(_checked_media_type, path, attachment.mime_type)


__all__ = ["check_queued_images", "inline_image_files"]
