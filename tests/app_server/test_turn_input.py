from __future__ import annotations

from pathlib import Path
import threading

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ImageContentBlock as ApiImageContentBlock,
)
from vibe.app_server import _target_images as target_images
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_images import _file_path
from vibe.app_server._turn_input import (
    image_attachment_from_session_block,
    session_content_blocks,
    vibe_content_blocks,
)
from vibe.app_server.models import (
    FileImageSource,
    ImageAttachment,
    ImageContentBlock,
    InlineImageSource,
)
from vibe.app_server.protocol import SessionImageContentBlock, SessionTextContentBlock
from vibe.utils import paths


def test_vibe_content_blocks_decode_windows_file_uri(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(paths, "is_windows", lambda: True)
    block = SessionImageContentBlock(
        uri="file:///C:/Users/acmedev/image%20one.png",
        media_type="image/png",
        alt_text="image one",
    )

    content = vibe_content_blocks([block])

    image = content[0]
    assert isinstance(image, ImageContentBlock)
    assert isinstance(image.attachment.source, FileImageSource)
    assert image.attachment.source.path == r"C:\Users\acmedev\image one.png"


def test_a_file_image_reaches_the_session_with_its_file_link(tmp_path: Path) -> None:
    """*Prepare*: A user message with an image from a file and a pasted inline image.
    *Do*: Build the session turn input.
    *Assert*: The file image is a standard image block named by its file URI, so
    the Harness keeps the link; the inline image stays inline and no file is saved.
    """
    # Prepare
    image_path = tmp_path / "shot.png"
    image_path.write_bytes(b"image")
    file_image = ImageAttachment(
        source=FileImageSource(path=str(image_path)),
        alias="shot.png",
        mime_type="image/png",
    )
    pasted = ImageAttachment(
        source=InlineImageSource(data="aW1hZ2U="), alias="image", mime_type="image/png"
    )

    # Do
    content = session_content_blocks("look", [file_image, pasted])

    # Assert
    assert content == [
        SessionTextContentBlock(text="look"),
        SessionImageContentBlock(
            uri=image_path.resolve().as_uri(),
            media_type="image/png",
            alt_text="shot.png",
        ),
        SessionImageContentBlock(
            uri="data:image/png;base64,aW1hZ2U=",
            media_type="image/png",
            alt_text="image",
        ),
    ]
    assert list(tmp_path.iterdir()) == [image_path]


@pytest.mark.parametrize(
    ("uri", "queued", "direct"),
    [
        (r"C:\Users\acmedev\shot one.png", True, True),
        (r"C:\x.png", True, True),
        ("c:/x.png", True, True),
        ("C://x.png", True, True),
        (r"\\srv\sh\x.png", True, True),
        ("//srv/sh/x.png", True, True),
        ("/tmp/x.png", True, True),
        ("file:///tmp/x.png", True, True),
        # A name with a colon is a relative path to a Turn start, but the queue
        # reads it as a URL scheme and cannot promote it, so it is refused there.
        ("C:x.png", False, True),
        ("a:x.png", False, True),
        ("ab:x.png", False, True),
        ("shot:v2.png", False, True),
        ("ftp://host/x.png", False, False),
    ],
)
def test_the_queue_and_the_turn_start_classify_image_names_as_listed(
    uri: str, queued: bool, direct: bool
) -> None:
    block = SessionImageContentBlock(uri=uri, media_type="image/png")

    try:
        attachment = image_attachment_from_session_block(block)
        queue_reads_it = True
        if not uri.startswith("file:"):
            assert getattr(attachment.source, "path", None) == uri
    except ValueError:
        queue_reads_it = False
    try:
        turn_start_reads_it = _file_path(uri) is not None
    except SessionBackendError:
        turn_start_reads_it = False

    assert (queue_reads_it, turn_start_reads_it) == (queued, direct)


@pytest.mark.asyncio
async def test_a_queued_image_file_is_checked_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def record(path: Path, declared: str | None) -> str:
        seen.append(threading.get_ident())
        return "image/png"

    monkeypatch.setattr(target_images, "_checked_media_type", record)

    await target_images.check_queued_images(
        [SessionImageContentBlock(uri="/tmp/shot.png", media_type="image/png")],
        [Path("/tmp")],
    )

    assert seen
    assert loop_thread not in seen


@pytest.mark.asyncio
async def test_an_image_file_outside_the_roots_is_refused_when_queued_and_inlined(
    tmp_path: Path,
) -> None:
    """*Prepare*: A PNG in a folder that is not one of the Session's roots.
    *Do*: Check it as a queued image and inline it as a Turn's image.
    *Assert*: Both refuse it as outside the workspace, as the local runtime does;
    the same file under a root is read.
    """
    # Prepare
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "elsewhere" / "shot.png"
    outside.parent.mkdir()
    outside.write_bytes(b"\x89PNG")
    inside = root / "shot.png"
    inside.write_bytes(b"\x89PNG")

    # Do / Assert
    with pytest.raises(SessionBackendError, match="outside the workspace"):
        await target_images.check_queued_images(
            [SessionImageContentBlock(uri=str(outside), media_type="image/png")], [root]
        )
    with pytest.raises(SessionBackendError, match="outside the workspace"):
        await target_images.inline_image_files(
            [ApiImageContentBlock(uri=outside.as_uri(), media_type="image/png")], [root]
        )
    await target_images.check_queued_images(
        [SessionImageContentBlock(uri=str(inside), media_type="image/png")], [root]
    )
    [read] = await target_images.inline_image_files(
        [ApiImageContentBlock(uri=str(inside), media_type="image/png")], [root]
    )
    assert isinstance(read, ApiImageContentBlock)
    assert read.uri.startswith("data:image/png;base64,")
