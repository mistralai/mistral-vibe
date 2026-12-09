"""Display content on a target Session's first block."""

from __future__ import annotations

from pydantic import JsonValue

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ImageContentBlock,
    TextContentBlock,
)
from vibe.app_server._target_display_content import (
    display_from_blocks,
    with_display_content,
)
from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT
from vibe.user_content import UserDisplayContent


def _display(*parts: dict[str, JsonValue]) -> UserDisplayContent:
    return UserDisplayContent(version="1", host="code-local", content=list(parts))


def test_the_display_content_rides_whole_on_the_first_block_and_reads_back_as_sent() -> (
    None
):
    display = _display(
        {"type": "text", "text": "look"},
        {"type": "attachment", "fileId": "a", "name": "a.png"},
    )

    message = with_display_content(
        [
            ImageContentBlock(uri="data:image/png;base64,cG5n"),
            TextContentBlock(text="x"),
            TextContentBlock(text='<session_title title="Fix the build">'),
        ],
        display,
    )

    assert [getattr(block, "meta", None) for block in message] == [
        {USER_DISPLAY_CONTENT: display.model_dump()},
        None,
        None,
    ]
    assert display_from_blocks(message) == display.model_dump()


def test_input_without_display_content_is_left_as_it_is() -> None:
    blocks = [TextContentBlock(text="plain")]

    assert with_display_content(blocks, None) == blocks
    assert display_from_blocks(blocks) is None
