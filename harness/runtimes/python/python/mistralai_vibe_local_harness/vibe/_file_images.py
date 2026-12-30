"""File-backed images: an image kept with its file is a standard embedded resource.

History holds the image bytes in the resource's blob and the file in its URI.
Core gives a model that reads images the image, and a model without image
input `[Image]` with the link, so nothing here depends on the model.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import os
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from mistralai_vibe_local_harness.protocol import (
    RustBlobResourceContents,
    RustContentAnnotations,
    RustEmbeddedResourceContentBlock,
)

_IMAGE_SUFFIX_BY_MIME_TYPE = {
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def file_image_content_block(
    *,
    data: str,
    uri: str,
    mime_type: str,
    annotations: RustContentAnnotations | None = None,
) -> RustEmbeddedResourceContentBlock:
    """The block for an image read from the file at `uri`, its bytes base64 in `data`."""
    return RustEmbeddedResourceContentBlock(
        resource=RustBlobResourceContents(uri=uri, mime_type=mime_type, blob=data),
        annotations=annotations,
    )


def is_image_media_type(media_type: str | None) -> bool:
    """Whether ``media_type`` names an image, read regardless of case as Core reads it.

    The rule of ``embedded_image`` in Core's ``model_input_projection.rs``, which turns an
    embedded resource that holds an image into ``[Image]`` for a model without image input. A
    notice about that replacement must match it.
    """
    return (media_type or "").lower().startswith("image/")


def is_file_image(block: object) -> bool:
    """Whether `block` is an embedded image resource whose URI names a file.

    Its media type is read case-sensitively on purpose: this decides how history shows the image
    and what a Session import saves, not the images-replaced notice, so `is_image_media_type`
    does not apply.
    """
    if not isinstance(block, RustEmbeddedResourceContentBlock):
        return False
    resource = block.resource
    return (
        isinstance(resource, RustBlobResourceContents)
        and (resource.mime_type or "").startswith("image/")
        and urlparse(resource.uri).scheme == "file"
    )


def save_imported_image(
    data: str,
    *,
    mime_type: str,
    attachments_root: Path,
    create_session_root: bool = True,
) -> str:
    """Write imported image bytes into the destination session; returns the file URI.

    The file is named by its content and written durably: staged beside its
    destination, flushed, renamed into place, then the directory is flushed, so
    a crash leaves either no file or the whole one. A file already at that name
    whose bytes are not the image's is one a crash damaged, and is written
    again. A directory created for it is flushed into its parent. A filesystem
    that cannot flush a directory, or does not let it be opened to flush,
    is trusted to keep the rename.

    ``create_session_root`` is False for a session that already exists, such as
    one a rewind cuts: its folder is never created again, so a session deleted
    meanwhile is not brought back holding an orphan image.
    """
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ValueError("Imported file image is not valid base64") from exc

    suffix = _IMAGE_SUFFIX_BY_MIME_TYPE.get(mime_type, ".img")
    digest = hashlib.sha256(raw).hexdigest()
    created = not attachments_root.is_dir()
    attachments_root.mkdir(parents=create_session_root, exist_ok=True)
    if created:
        _flush_directory(attachments_root.parent)
    destination = attachments_root / f"{digest}{suffix}"
    if not _holds(destination, raw):
        _write_durably(destination, raw)
    return destination.resolve().as_uri()


def _holds(destination: Path, raw: bytes) -> bool:
    try:
        return destination.read_bytes() == raw
    except FileNotFoundError:
        return False


def _write_durably(destination: Path, raw: bytes) -> None:
    temporary = destination.with_name(f"{destination.name}.{uuid4().hex}.part")
    try:
        with temporary.open("wb") as staged:
            staged.write(raw)
            staged.flush()
            os.fsync(staged.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    _flush_directory(destination.parent)


def _flush_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        if error.errno not in _DIRECTORY_FLUSH_UNSUPPORTED:
            raise


_DIRECTORY_FLUSH_UNSUPPORTED = frozenset({
    errno.EACCES,
    errno.EBADF,
    errno.EINVAL,
    errno.ENOTSUP,
    errno.EPERM,
})


__all__ = [
    "file_image_content_block",
    "is_file_image",
    "is_image_media_type",
    "save_imported_image",
]
