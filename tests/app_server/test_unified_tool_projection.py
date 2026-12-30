from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from mistralai_vibe_local_harness.protocol import (
    JsonObject,
    RustEvent,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustToolSucceededEvent,
)
from vibe.app_server import _unified_tool_projection
from vibe.app_server._provided_tool_executor import provided_tool_executor_factory
from vibe.app_server._provided_tools import VIBE_TOOL_GROUP, VibeProvidedTools
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._unified_scratchpad import SCRATCHPAD_TOOL_NAME
from vibe.app_server._unified_tool_projection import (
    _parse_grep_invocation,
    is_large_output_receipt,
    project_unified_history_entry,
    unified_tool_category,
)
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    CompletedEffectState,
    EffectResultDisplay,
    FailedEffectState,
    FileEditEffectDetail,
    FileEditEffectInput,
    FileEditEffectOutput,
    FileReadEffectDetail,
    FileReadEffectOutput,
    FileSearchEffectDetail,
    FileSearchEffectInput,
    FileSearchEffectOutput,
    FileWriteEffectDetail,
    FileWriteEffectOutput,
    GenericEffectDetail,
    ProcessEffectDetail,
    PublicCallbackEntry,
    PublicEffectEntry,
    RunningEffectState,
    ScratchpadEffectDetail,
    ScratchpadEffectOutput,
    ScratchpadListInput,
    ScratchpadReadInput,
    ScratchpadWriteInput,
    ShellEffectDetail,
    ShellEffectOutput,
    SkillEffectDetail,
    TodoEffectDetail,
    TodoEffectItem,
    TodoEffectOutput,
    UserQuestionEffectDetail,
    UserQuestionResult,
    WebFetchEffectDetail,
    WebFetchEffectOutput,
    WebSearchEffectDetail,
    WebSearchEffectOutput,
    validate_history_entry,
)
from vibe.core.tools.builtins.todo import TodoConfig
from vibe.utils.tool_presentation import ToolEffectKind


def test_projects_unified_read_file_with_nullable_limit() -> None:
    entry = _effect(
        "file_system.read_file",
        {"path": "src/main.py", "offset": 1, "limit": None},
        result={
            "structured_content": {
                "path": "/workspace/src/main.py",
                "content": "second\nthird\n",
                "file_size_bytes": 30,
                "returned_bytes": 13,
                "offset": 1,
                "lines_read": 2,
                "was_truncated": False,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert projected.id == entry.id
    assert isinstance(projected.detail, FileReadEffectDetail)
    assert projected.detail.tool_name == "file_system.read_file"
    assert projected.detail.input is not None
    assert projected.detail.input.file_path == "src/main.py"
    assert projected.detail.input.offset == 2
    assert projected.detail.input.limit is None
    assert isinstance(projected.state, CompletedEffectState)
    assert FileReadEffectOutput.model_validate(projected.state.output) == (
        FileReadEffectOutput(
            file_path="/workspace/src/main.py",
            content="second\nthird\n",
            num_lines=2,
            start_line=2,
            requested_offset=2,
            requested_limit=None,
            was_truncated=False,
        )
    )


def test_an_image_read_says_it_read_the_image() -> None:
    entry = _effect(
        "file_system.read_file",
        {"path": "shot.png"},
        result={
            "content": [
                {"type": "text", "text": "{}"},
                {"type": "image", "data": "aW1hZ2U=", "mimeType": "image/png"},
            ],
            "structured_content": {
                "path": "/workspace/shot.png",
                "content": "Image file (image/png, 5 bytes).",
                "file_size_bytes": 5,
                "returned_bytes": 0,
                "offset": 0,
                "lines_read": 0,
                "was_truncated": False,
            },
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == "the image /workspace/shot.png"


@pytest.mark.parametrize(
    ("source_offset", "display_offset", "resolved_offset", "start_line"),
    [(0, None, 0, 1), (-1, -1, 8, 9)],
)
def test_projects_unified_read_offsets(
    source_offset: int,
    display_offset: int | None,
    resolved_offset: int,
    start_line: int,
) -> None:
    entry = _effect(
        "read_file",
        {"path": "README.md", "offset": source_offset},
        result={
            "structured_content": {
                "path": "/workspace/README.md",
                "content": "line\n",
                "offset": resolved_offset,
                "lines_read": 1,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileReadEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.offset == display_offset
    assert isinstance(projected.state, CompletedEffectState)
    output = FileReadEffectOutput.model_validate(projected.state.output)
    assert output.start_line == start_line
    assert output.requested_offset == display_offset


def test_projects_unified_write_file_with_retained_call_content() -> None:
    entry = _effect(
        "write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result={
            "structured_content": {
                "path": "/workspace/notes.txt",
                "bytes_written": 6,
                "file_existed": False,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileWriteEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    assert FileWriteEffectOutput.model_validate(projected.state.output) == (
        FileWriteEffectOutput(file_path="/workspace/notes.txt", content="hello\n")
    )


def test_projects_unified_write_file_over_an_existing_file() -> None:
    entry = _effect(
        "write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result={
            "structured_content": {
                "path": "/workspace/notes.txt",
                "bytes_written": 6,
                "file_existed": True,
            },
            "_meta": {
                "mistralai.vibe.sdk.write_file": {"previous_content": "goodbye\n"}
            },
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(projected.state.output)
    assert output.file_existed
    assert output.previous_content == "goodbye\n"
    assert projected.state.display.verb == "Updated"


@pytest.mark.parametrize(
    ("previous", "content", "written"),
    [
        ("one\r\ntwo\r\n", "alpha\nbeta\r\n", "alpha\r\nbeta\r\n"),
        ("one\ntwo\n", "alpha\r\nbeta\r\n", "alpha\nbeta\n"),
        ("one\rtwo\r", "alpha\nbeta\n", "alpha\rbeta\r"),
        ("one", "alpha\r\nbeta\n", "alpha\r\nbeta\n"),
    ],
)
def test_projects_a_write_with_the_line_endings_of_the_replaced_file(
    previous: str, content: str, written: str
) -> None:
    """*Prepare*: A write over a file with known line endings.
    *Do*: Project the completed call.
    *Assert*: The written content carries the replaced file's dominant line
    ending, as the Runtime wrote it, or stands as given without one.
    """
    # Prepare
    entry = _effect(
        "write_file",
        {"path": "notes.txt", "content": content},
        result={
            "structured_content": {
                "path": "/workspace/notes.txt",
                "bytes_written": len(written),
                "file_existed": True,
            },
            "_meta": {"mistralai.vibe.sdk.write_file": {"previous_content": previous}},
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(projected.state.output)
    assert output.content == written
    assert output.previous_content == previous


def test_projects_unified_write_file_the_runtime_could_not_diff() -> None:
    # The Runtime omits the annotation for a file too large or not text.
    entry = _effect(
        "write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result={
            "structured_content": {
                "path": "/workspace/notes.txt",
                "bytes_written": 6,
                "file_existed": True,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(projected.state.output)
    assert output.file_existed
    assert output.previous_content is None


def test_leaves_a_write_generic_when_the_runtime_omits_file_existed() -> None:
    # A Runtime predating the flag says nothing about what the write replaced.
    # Reading that as a creation would credit the whole body as additions.
    entry = _effect(
        "write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result={
            "structured_content": {"path": "/workspace/notes.txt", "bytes_written": 6}
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)


def test_projects_unified_edit_and_occurrences() -> None:
    entry = _effect(
        "file_system.edit",
        {
            "file_path": "notes.txt",
            "old_string": "one\n",
            "new_string": "two\n",
            "replace_all": True,
        },
        result={
            "structured_content": {
                "file": "/workspace/notes.txt",
                "lines_changed": 2,
                "warnings": ["review generated content"],
            },
            "_meta": {
                "mistralai.vibe.sdk.search_replace": {
                    "blocks": [
                        {
                            "old_start_line": 2,
                            "new_start_line": 2,
                            "old_lines": ["one\n"],
                            "new_lines": ["two\n"],
                        },
                        {
                            "old_start_line": 5,
                            "new_start_line": 5,
                            "old_lines": ["one\n"],
                            "new_lines": ["two\n"],
                        },
                    ]
                }
            },
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileEditEffectDetail)
    assert projected.detail.input == FileEditEffectInput(
        file_path="notes.txt", old_string="one\n", new_string="two\n", replace_all=True
    )
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert output.old_string is None
    assert output.new_string is None
    assert [
        (item.start_line, item.old_text, item.new_text) for item in output.occurrences
    ] == [(2, "one\n", "two\n"), (5, "one\n", "two\n")]
    assert projected.state.display.warnings == ["review generated content"]


def test_projects_edit_carried_preedit_text_and_anchors() -> None:
    entry = _effect(
        "file_system.edit",
        {"file_path": "notes.txt", "old_string": "one\n", "new_string": "two\n"},
        result={
            "structured_content": {
                "file": "/workspace/notes.txt",
                "lines_changed": 1,
                "warnings": [],
            },
            "_meta": {
                "mistralai.vibe.sdk.search_replace": {
                    "blocks": [
                        {
                            "old_start_line": 2,
                            "new_start_line": 2,
                            "old_lines": ["one\n"],
                            "new_lines": ["two\n"],
                        }
                    ],
                    "previous_content": "zero\none\n",
                }
            },
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert output.previous_content == "zero\none\n"
    assert [
        (item.start_line, item.new_start_line, item.old_text, item.new_text)
        for item in output.occurrences
    ] == [(2, 2, "one\n", "two\n")]


def test_projects_edit_without_carried_text_stays_positional() -> None:
    # A runtime predating the carried pre-edit text annotates blocks only;
    # the reversal falls back to the hunks alone.
    entry = _effect(
        "file_system.edit",
        {"file_path": "notes.txt", "old_string": "alpha", "new_string": "beta"},
        result={
            "structured_content": {
                "file": "/workspace/notes.txt",
                "lines_changed": 1,
                "warnings": [],
            },
            "_meta": {
                "mistralai.vibe.sdk.search_replace": {
                    "blocks": [
                        {
                            "old_start_line": 2,
                            "old_lines": ["alpha"],
                            "new_lines": ["beta"],
                        }
                    ]
                }
            },
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert output.previous_content is None
    assert output.occurrences[0].new_start_line is None


# The target runtime's file tool annotations, as its `sandbox_helpers` package
# names them (`FILE_DIFF_PREVIEW_BLOCKS_ANNOTATION_KEY`,
# `FILE_PREVIOUS_CONTENT_ANNOTATION_KEY`). Spelled out to pin the contract: the
# app server does not depend on that package.
_TARGET_PREVIEW_KEY = "mistralai.vibe.harness.file_diff_preview_blocks"
_TARGET_PREVIOUS_KEY = "mistralai.vibe.harness.file_previous_content"


def test_projects_a_target_runtime_write_over_an_existing_file() -> None:
    """*Prepare*: A target runtime write over a CRLF file, with its diff blocks
    and the replaced text.
    *Do*: Project the completed call.
    *Assert*: The write shows as an update that carries the replaced text, and
    the written content takes the replaced file's line endings.
    """
    # Prepare
    entry = _effect(
        "file_system.write_file",
        {"path": "config.yaml", "content": "name: demo\nreplicas: 5\n"},
        result={
            "structured_content": {
                "path": "/workspace/config.yaml",
                "bytes_written": 25,
                "file_existed": True,
            },
            "_meta": {
                _TARGET_PREVIEW_KEY: [
                    {
                        "old_start_line": 2,
                        "new_start_line": 2,
                        "old_lines": ["replicas: 2\r\n"],
                        "new_lines": ["replicas: 5\r\n"],
                    }
                ],
                _TARGET_PREVIOUS_KEY: "name: demo\r\nreplicas: 2\r\n",
            },
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileWriteEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(projected.state.output)
    assert output == FileWriteEffectOutput(
        file_path="/workspace/config.yaml",
        content="name: demo\r\nreplicas: 5\r\n",
        file_existed=True,
        previous_content="name: demo\r\nreplicas: 2\r\n",
    )
    assert projected.state.display.verb == "Updated"


@pytest.mark.parametrize(
    ("meta", "file_existed"),
    [
        pytest.param(None, True, id="binary-or-oversized-overwrite"),
        pytest.param(
            {
                _TARGET_PREVIEW_KEY: [
                    {
                        "old_start_line": 1,
                        "new_start_line": 1,
                        "old_lines": [],
                        "new_lines": ["hello\n"],
                    }
                ]
            },
            False,
            id="creation",
        ),
    ],
)
def test_projects_a_target_runtime_write_without_replaced_text(
    meta: dict[str, object] | None, file_existed: bool
) -> None:
    """*Prepare*: A target runtime write whose result carries no replaced text:
    a creation, or an overwrite of a binary or oversized file.
    *Do*: Project the completed call.
    *Assert*: The write projects with no previous content, as on the local
    runtime.
    """
    # Prepare
    result: dict[str, object] = {
        "structured_content": {
            "path": "/workspace/notes.txt",
            "bytes_written": 6,
            "file_existed": file_existed,
        }
    }
    if meta is not None:
        result["_meta"] = meta
    entry = _effect(
        "file_system.write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result=result,
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(projected.state.output)
    assert output.file_existed is file_existed
    assert output.previous_content is None
    assert projected.state.display.verb == ("Updated" if file_existed else "Created")


def test_projects_a_target_runtime_edit_with_its_blocks_and_replaced_text() -> None:
    """*Prepare*: A target runtime replace-all edit with two diff blocks and the
    pre-edit text.
    *Do*: Project the completed call.
    *Assert*: Each block becomes an anchored occurrence, and the pre-edit text
    is carried for restores.
    """
    # Prepare
    entry = _effect(
        "file_system.edit",
        {
            "file_path": "src/app.py",
            "old_string": "foo",
            "new_string": "bar",
            "replace_all": True,
        },
        result={
            "structured_content": {
                "file": "/workspace/src/app.py",
                "lines_changed": 2,
                "warnings": [],
            },
            "_meta": {
                _TARGET_PREVIEW_KEY: [
                    {
                        "old_start_line": 1,
                        "new_start_line": 1,
                        "old_lines": ["x = foo\n"],
                        "new_lines": ["x = bar\n"],
                    },
                    {
                        "old_start_line": 3,
                        "new_start_line": 3,
                        "old_lines": ["z = foo()\n"],
                        "new_lines": ["z = bar()\n"],
                    },
                ],
                _TARGET_PREVIOUS_KEY: "x = foo\ny = 1\nz = foo()\n",
            },
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileEditEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert output.file == "/workspace/src/app.py"
    assert [
        (item.start_line, item.new_start_line, item.old_text, item.new_text)
        for item in output.occurrences
    ] == [(1, 1, "x = foo\n", "x = bar\n"), (3, 3, "z = foo()\n", "z = bar()\n")]
    assert output.previous_content == "x = foo\ny = 1\nz = foo()\n"
    assert projected.state.display.verb == "Edited"


def test_projects_a_target_runtime_edit_of_an_oversized_file_positionally() -> None:
    """*Prepare*: A target runtime edit of a file too large for its replaced
    text: the result carries the diff blocks only.
    *Do*: Project the completed call.
    *Assert*: The edit still shows its diff, with no previous content, so a
    restore falls back to reversing the blocks.
    """
    # Prepare
    entry = _effect(
        "file_system.edit",
        {"file_path": "big.txt", "old_string": "beta", "new_string": "BETA"},
        result={
            "structured_content": {
                "file": "/workspace/big.txt",
                "lines_changed": 1,
                "warnings": [],
            },
            "_meta": {
                _TARGET_PREVIEW_KEY: [
                    {
                        "old_start_line": 2,
                        "new_start_line": 2,
                        "old_lines": ["beta\n"],
                        "new_lines": ["BETA\n"],
                    }
                ]
            },
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert output.previous_content is None
    assert [
        (item.start_line, item.new_start_line, item.old_text, item.new_text)
        for item in output.occurrences
    ] == [(2, 2, "beta\n", "BETA\n")]


@pytest.mark.parametrize(
    "meta",
    [
        pytest.param(None, id="no-annotations"),
        pytest.param({_TARGET_PREVIOUS_KEY: "alpha\n"}, id="unchanged-file"),
        pytest.param({_TARGET_PREVIEW_KEY: "not blocks"}, id="malformed-blocks"),
    ],
)
def test_leaves_a_target_runtime_edit_without_diff_blocks_generic(
    meta: dict[str, object] | None,
) -> None:
    """*Prepare*: A target runtime edit whose result has no usable diff blocks.
    *Do*: Project the completed call.
    *Assert*: The call stays generic rather than showing an empty diff, as an
    edit without blocks does on the local runtime.
    """
    # Prepare
    result: dict[str, object] = {
        "structured_content": {
            "file": "/workspace/notes.txt",
            "lines_changed": 0,
            "warnings": ["the edit leaves the file unchanged"],
        }
    }
    if meta is not None:
        result["_meta"] = meta
    entry = _effect(
        "file_system.edit",
        {"file_path": "notes.txt", "old_string": "alpha", "new_string": "beta"},
        result=result,
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)


@pytest.mark.parametrize(
    ("blocks", "start_lines"),
    [
        pytest.param(
            # `x a c a d`: replace_all `a` with `a b b2`.
            [
                {
                    "old_start_line": 2,
                    "new_start_line": 3,
                    "old_lines": [],
                    "new_lines": ["b\n", "b2\n"],
                },
                {
                    "old_start_line": 4,
                    "new_start_line": 7,
                    "old_lines": [],
                    "new_lines": ["b\n", "b2\n"],
                },
            ],
            [3, 5],
            id="after-lines",
        ),
        pytest.param(
            # `z`: replace `z` with `top z`.
            [
                {
                    "old_start_line": 1,
                    "new_start_line": 1,
                    "old_lines": [],
                    "new_lines": ["top\n"],
                }
            ],
            [1],
            id="at-the-top",
        ),
    ],
)
def test_projects_target_runtime_insertions_where_their_lines_land(
    blocks: list[dict[str, object]], start_lines: list[int]
) -> None:
    """*Prepare*: A target runtime edit that only adds lines: its blocks, as the
    runtime builds them, have no old lines and name the line before them. It
    carries no replaced text, and its call inserts other lines than its blocks
    show, so no unchanged line is known.
    *Do*: Project the completed call.
    *Assert*: Each occurrence starts at the line its new lines take in the file
    before the edit, and keeps the runtime's new-file anchor.
    """
    # Prepare
    entry = _effect(
        "file_system.edit",
        {"file_path": "f.txt", "old_string": "a\n", "new_string": "a\nb\n"},
        result={
            "structured_content": {
                "file": "/workspace/f.txt",
                "lines_changed": 1,
                "warnings": [],
            },
            "_meta": {_TARGET_PREVIEW_KEY: blocks},
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert [item.start_line for item in output.occurrences] == start_lines
    assert [item.new_start_line for item in output.occurrences] == [
        block["new_start_line"] for block in blocks
    ]
    assert all(item.old_text == "" for item in output.occurrences)


def _insertion(old_start: int, new_start: int, *lines: str) -> dict[str, object]:
    return {
        "old_start_line": old_start,
        "new_start_line": new_start,
        "old_lines": [],
        "new_lines": list(lines),
    }


@pytest.mark.parametrize(
    ("previous", "old_string", "new_string", "blocks", "occurrences", "uncarried"),
    [
        pytest.param(
            "a\nb\nc\n",
            "a\n",
            "a\nNEW1\nNEW2\n",
            [_insertion(1, 2, "NEW1\n", "NEW2\n")],
            [(1, 1, "a\n", "a\nNEW1\nNEW2\n")],
            [(2, 2, "", "NEW1\nNEW2\n")],
            id="after-the-match",
        ),
        pytest.param(
            "a\nb\nc\n",
            "b\n",
            "NEW\nb\n",
            [_insertion(1, 2, "NEW\n")],
            [(2, 2, "b\n", "NEW\nb\n")],
            None,
            id="before-the-match",
        ),
        pytest.param(
            "m\nx\nm\ny\nm\n",
            "m\n",
            "m\nI\n",
            [_insertion(1, 2, "I\n"), _insertion(3, 5, "I\n"), _insertion(5, 8, "I\n")],
            [(1, 1, "m\n", "m\nI\n"), (3, 4, "m\n", "m\nI\n"), (5, 7, "m\n", "m\nI\n")],
            [(2, 2, "", "I\n"), (4, 5, "", "I\n"), (6, 8, "", "I\n")],
            id="replace-all",
        ),
        pytest.param(
            "x = 1\n    y = 2\n\ndef g():\n    x = 1\n    y = 2\n",
            "x = 1\n    y = 2\n",
            "x = 1\n    z = 3\n    y = 2\n",
            [_insertion(1, 2, "    z = 3\n"), _insertion(5, 7, "    z = 3\n")],
            [
                (1, 1, "x = 1\n", "x = 1\n    z = 3\n"),
                (5, 6, "    x = 1\n", "    x = 1\n    z = 3\n"),
            ],
            # The call's first line may start mid-line ("    x = 1" at line 5).
            [(2, 2, "", "    z = 3\n"), (6, 7, "", "    z = 3\n")],
            id="after-a-first-line-matched-mid-line",
        ),
        pytest.param(
            "foo\nbar\nfoo()\n",
            "foo",
            "N\nfoo",
            [_insertion(1, 1, "N\n"), _insertion(2, 4, "N\n")],
            [(1, 1, "foo\n", "N\nfoo\n"), (3, 4, "foo()\n", "N\nfoo()\n")],
            # The call's "foo" may be the start of a longer line ("foo()").
            [(1, 1, "", "N\n"), (3, 4, "", "N\n")],
            id="before-a-last-line-matched-without-its-end",
        ),
        pytest.param(
            "a\nb\n",
            "a\n",
            "TOP\na\n",
            [_insertion(1, 1, "TOP\n")],
            [(1, 1, "a\n", "TOP\na\n")],
            None,
            id="at-the-top",
        ),
        pytest.param(
            "a\r\nb\r\n",
            "a\n",
            "a\nNEW\n",
            [_insertion(1, 2, "NEW\r\n")],
            [(1, 1, "a\r\n", "a\r\nNEW\r\n")],
            [(2, 2, "", "NEW\r\n")],
            id="crlf",
        ),
        pytest.param(
            "\ufeffa\nb\n",
            "a\n",
            "TOP\na\n",
            [_insertion(1, 1, "TOP\n")],
            [(1, 1, "a\n", "TOP\na\n")],
            None,
            id="bom-at-the-top",
        ),
    ],
)
@pytest.mark.parametrize(
    "carried", [True, False], ids=["replaced-text", "call-strings"]
)
def test_projects_target_runtime_insertions_with_a_line_of_context(
    carried: bool,
    previous: str,
    old_string: str,
    new_string: str,
    blocks: list[dict[str, object]],
    occurrences: list[tuple[int, int, str, str]],
    uncarried: list[tuple[int, int, str, str]] | None,
) -> None:
    """*Prepare*: A target runtime edit that only adds lines, with its blocks
    as the runtime builds them (no old lines), with or without the replaced
    text (a file over 64,000 bytes has none).
    *Do*: Project the completed call.
    *Assert*: Each insertion carries one unchanged line on both sides, as the
    local runtime's matched text does, so no side of the diff is empty. The
    line comes from the replaced text, else from the call's matched lines when
    the call kept a line after the insertion; otherwise the insertion stays
    bare, as the Runtime may have moved it past equal file lines.
    """
    # Prepare
    meta: dict[str, object] = {_TARGET_PREVIEW_KEY: blocks}
    if carried:
        meta[_TARGET_PREVIOUS_KEY] = previous
    entry = _effect(
        "file_system.edit",
        {"file_path": "f.txt", "old_string": old_string, "new_string": new_string},
        result={
            "structured_content": {
                "file": "/workspace/f.txt",
                "lines_changed": 1,
                "warnings": [],
            },
            "_meta": meta,
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert [
        (item.start_line, item.new_start_line, item.old_text, item.new_text)
        for item in output.occurrences
    ] == (occurrences if carried or uncarried is None else uncarried)
    assert output.previous_content == (previous if carried else None)


def _removal(old_start: int, new_start: int, *lines: str) -> dict[str, object]:
    return {
        "old_start_line": old_start,
        "new_start_line": new_start,
        "old_lines": list(lines),
        "new_lines": [],
    }


@pytest.mark.parametrize(
    ("previous", "old_string", "new_string", "blocks", "occurrences", "uncarried"),
    [
        pytest.param(
            "a\nb\nc\n",
            "a\nb\n",
            "a\n",
            [_removal(2, 1, "b\n")],
            [(1, 1, "a\nb\n", "a\n")],
            [(2, 1, "b\n", "")],
            id="after-a-kept-line",
        ),
        pytest.param(
            "a\nb\nc\n",
            "a\nb\n",
            "b\n",
            [_removal(1, 1, "a\n")],
            [(1, 1, "a\nb\n", "b\n")],
            None,
            id="before-a-kept-line",
        ),
        pytest.param(
            "x\na\nb\n",
            "a\nb\n",
            "b\n",
            [_removal(2, 1, "a\n")],
            [(2, 2, "a\nb\n", "b\n")],
            None,
            id="before-a-kept-line-below-the-top",
        ),
        pytest.param(
            "x y\na",
            "x y\na",
            "a",
            [_removal(1, 1, "x y\n")],
            [(1, 1, "x y\na", "a")],
            # The call's "a" may be the start of a longer file line.
            [(1, 1, "x y\n", "")],
            id="before-a-last-line-without-a-line-break",
        ),
        pytest.param(
            "k\nx\ny\nk\nx\nz\n",
            "k\nx\n",
            "k\n",
            [_removal(2, 1, "x\n"), _removal(5, 3, "x\n")],
            [(1, 1, "k\nx\n", "k\n"), (4, 3, "k\nx\n", "k\n")],
            [(2, 1, "x\n", ""), (5, 3, "x\n", "")],
            id="replace-all",
        ),
        pytest.param(
            "a\r\nb\r\nc\r\n",
            "a\nb\n",
            "a\n",
            [_removal(2, 1, "b\r\n")],
            [(1, 1, "a\r\nb\r\n", "a\r\n")],
            [(2, 1, "b\r\n", "")],
            id="crlf",
        ),
        pytest.param(
            "a\nb\nc\nd\n",
            "b\nc\n",
            "",
            [_removal(2, 1, "b\n", "c\n")],
            [(2, 1, "b\nc\n", "")],
            None,
            id="no-kept-line-as-on-the-local-runtime",
        ),
    ],
)
@pytest.mark.parametrize(
    "carried", [True, False], ids=["replaced-text", "call-strings"]
)
def test_projects_target_runtime_removals_with_a_line_of_context(
    carried: bool,
    previous: str,
    old_string: str,
    new_string: str,
    blocks: list[dict[str, object]],
    occurrences: list[tuple[int, int, str, str]],
    uncarried: list[tuple[int, int, str, str]] | None,
) -> None:
    """*Prepare*: A target runtime edit that only removes lines, with its blocks
    as the runtime builds them (no new lines), with or without the replaced
    text.
    *Do*: Project the completed call.
    *Assert*: Each removal carries the line the call kept next to it on both
    sides, as the local runtime's matched text does; a call that kept no line
    leaves the new side empty there too. Without the replaced text, the line
    comes from the call only when it kept a line after the removal.
    """
    # Prepare
    meta: dict[str, object] = {_TARGET_PREVIEW_KEY: blocks}
    if carried:
        meta[_TARGET_PREVIOUS_KEY] = previous
    entry = _effect(
        "file_system.edit",
        {"file_path": "f.txt", "old_string": old_string, "new_string": new_string},
        result={
            "structured_content": {
                "file": "/workspace/f.txt",
                "lines_changed": 1,
                "warnings": [],
            },
            "_meta": meta,
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert [
        (item.start_line, item.new_start_line, item.old_text, item.new_text)
        for item in output.occurrences
    ] == (occurrences if carried or uncarried is None else uncarried)


_TARGET_TRUNCATED_WARNING = (
    "edit preview truncated because the diff exceeds preview limits"
)


@pytest.mark.parametrize(
    ("blocks", "previous_content"),
    [
        pytest.param(
            [
                {
                    "old_start_line": 1,
                    "new_start_line": 1,
                    "old_lines": ["a = foo\n"],
                    "new_lines": ["a = bar\n"],
                }
            ],
            "a = foo\nb = foo\n",
            id="partial-blocks",
        ),
        pytest.param(None, "a = foo\nb = foo\n", id="no-blocks"),
        pytest.param(
            [
                {
                    "old_start_line": 1,
                    "new_start_line": 1,
                    "old_lines": ["a = foo\n"],
                    "new_lines": ["a = bar\n"],
                }
            ],
            None,
            id="partial-blocks-oversized-file",
        ),
        pytest.param(None, None, id="no-annotations"),
    ],
)
def test_projects_a_truncated_target_runtime_edit_from_its_call_strings(
    blocks: list[dict[str, object]] | None, previous_content: str | None
) -> None:
    """*Prepare*: A target runtime edit whose diff preview went past its limits:
    it kept some blocks or none, and the warning says so.
    *Do*: Project the completed call.
    *Assert*: The edit shows the call's strings rather than a partial diff that
    a rewind would half undo, and keeps whatever replaced text it carried.
    """
    # Prepare
    meta: dict[str, object] = {}
    if blocks is not None:
        meta[_TARGET_PREVIEW_KEY] = blocks
    if previous_content is not None:
        meta[_TARGET_PREVIOUS_KEY] = previous_content
    entry = _effect(
        "file_system.edit",
        {
            "file_path": "src/app.py",
            "old_string": "foo",
            "new_string": "bar",
            "replace_all": True,
        },
        result={
            "structured_content": {
                "file": "/workspace/src/app.py",
                "lines_changed": 2,
                "warnings": [_TARGET_TRUNCATED_WARNING],
            },
            # As the target runtime sends it: no `_meta` without annotations.
            **({"_meta": meta} if meta else {}),
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileEditEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(projected.state.output)
    assert (output.old_string, output.new_string) == ("foo", "bar")
    assert output.occurrences == []
    assert output.previous_content == previous_content
    assert projected.state.display.warnings == [_TARGET_TRUNCATED_WARNING]


def test_projects_a_target_runtime_write_whatever_its_diff_blocks() -> None:
    """*Prepare*: A target runtime write whose diff blocks are malformed.
    *Do*: Project the completed call.
    *Assert*: The write still carries its replaced text: it diffs from that
    text and never reads the blocks.
    """
    # Prepare
    entry = _effect(
        "file_system.write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result={
            "structured_content": {
                "path": "/workspace/notes.txt",
                "bytes_written": 6,
                "file_existed": True,
            },
            "_meta": {
                _TARGET_PREVIEW_KEY: "not blocks",
                _TARGET_PREVIOUS_KEY: "goodbye\n",
            },
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(projected.state.output)
    assert output.previous_content == "goodbye\n"


def test_leaves_a_target_runtime_write_with_malformed_replaced_text_generic() -> None:
    """*Prepare*: A target runtime write whose replaced text is not a string.
    *Do*: Project the completed call.
    *Assert*: The call stays generic rather than reading as a creation.
    """
    # Prepare
    entry = _effect(
        "file_system.write_file",
        {"path": "notes.txt", "content": "hello\n"},
        result={
            "structured_content": {
                "path": "/workspace/notes.txt",
                "bytes_written": 6,
                "file_existed": True,
            },
            "_meta": {_TARGET_PREVIOUS_KEY: ["goodbye\n"]},
        },
    )

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)


def test_projects_unified_shell_result_from_structured_transcript() -> None:
    entry = _effect(
        "bash",
        {"command": "printf out; printf err >&2"},
        result={
            "structured_content": {
                "command": "printf out; printf err >&2",
                "stdout": "out",
                "stderr": "err",
                "output": "outerr",
                "returncode": 0,
                "was_truncated": True,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ShellEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.command == "printf out; printf err >&2"
    assert projected.detail.display.status_text == "Running command"
    assert isinstance(projected.state, CompletedEffectState)
    assert ShellEffectOutput.model_validate(
        projected.state.output
    ) == ShellEffectOutput(stdout="out", stderr="err", output="outerr", truncated=True)
    assert projected.state.output_text == "outerr"


def test_shell_projection_keeps_the_agents_description() -> None:
    """*Prepare*: A bash effect whose arguments carry the agent's description,
    and one whose arguments do not.
    *Do*: Project both.
    *Assert*: The shell input keeps the description, and has none without it.
    """
    # Prepare
    result = {
        "structured_content": {
            "command": "pytest -q",
            "stdout": "1 passed\n",
            "stderr": "",
            "returncode": 0,
            "was_truncated": False,
        }
    }
    described = _effect(
        "file_system.bash",
        {"command": "pytest -q", "description": "Run the unit tests"},
        result=result,
    )
    plain = _effect("file_system.bash", {"command": "pytest -q"}, result=result)

    # Do
    projected = [project_unified_history_entry(entry) for entry in (described, plain)]

    # Assert
    inputs = [
        entry.detail.input
        for entry in projected
        if isinstance(entry, PublicEffectEntry)
        and isinstance(entry.detail, ShellEffectDetail)
    ]
    assert [(i.command, i.description) for i in inputs if i is not None] == [
        ("pytest -q", "Run the unit tests"),
        ("pytest -q", None),
    ]


def test_shell_projection_preserves_the_auto_approved_note() -> None:
    """*Prepare*: A completed bash effect whose incoming display carries a
    smart-approve auto-approved note.
    *Do*: Project it through the Vibe-owned semantic adapter.
    *Assert*: The rebuilt shell display keeps the note so the TUI can render it.
    """
    note = "Auto-approved: read-only command (ls)"
    entry = _effect(
        "bash",
        {"command": "ls"},
        result={
            "structured_content": {
                "command": "ls",
                "stdout": "file.txt\n",
                "stderr": "",
                "output": "file.txt\n",
                "returncode": 0,
                "was_truncated": False,
            }
        },
        approval_note=note,
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.approval_note == note
    # It is not a warning: the call was authorised and succeeded.
    assert projected.state.display.warnings == []


def test_shell_projection_keeps_a_pre_split_note_stored_as_a_warning() -> None:
    """*Prepare*: A completed bash effect from a session written before the
    approval note had its own field, so the note sits in ``warnings``.
    *Do*: Project it through the Vibe-owned semantic adapter.
    *Assert*: The note survives replay instead of being dropped.
    """
    note = "Auto-approved: read-only command (ls)"
    entry = _effect(
        "bash",
        {"command": "ls"},
        result={
            "structured_content": {
                "command": "ls",
                "stdout": "file.txt\n",
                "stderr": "",
                "output": "file.txt\n",
                "returncode": 0,
                "was_truncated": False,
            }
        },
        warnings=[note],
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.warnings == [note]


def test_projects_unified_skill_without_exposing_the_runtime_result_envelope() -> None:
    """*Prepare*: A generic Unified skill call whose text result contains the loaded body.
    *Do*: Project it through the Vibe-owned semantic adapter.
    *Assert*: The skill keeps its rich detail and text while dropping the raw envelope.
    """
    body = '<skill_content name="code-review">\nReview twice.\n</skill_content>'
    entry = _effect(
        "skill.read",
        {"name": "code-review"},
        result={"structured_content": body},
        output_text=body,
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, SkillEffectDetail)
    assert projected.detail.tool_name == "skill"
    assert projected.detail.input is not None
    assert projected.detail.input.name == "code-review"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.output is None
    assert projected.state.output_text == body
    assert projected.state.display.message == "skill: code-review"


@pytest.mark.parametrize(
    ("name", "input_value", "result"),
    [
        (
            "connector.github.search",
            {"q": "Harness"},
            {"structured_content": {"ok": True}},
        ),
        ("read_file", {"offset": 0}, {"structured_content": {"path": "x"}}),
        (
            "file_system.read_file",
            {"path": "README.md"},
            {"structured_content": {"path": "README.md", "content": 42}},
        ),
    ],
)
def test_unknown_or_malformed_unified_tools_remain_exactly_generic(
    name: str, input_value: object, result: object
) -> None:
    entry = _effect(name, input_value, result=result)
    original = entry.model_copy(deep=True)

    projected = project_unified_history_entry(entry)

    assert projected == original
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)


@pytest.mark.parametrize(
    ("name", "verb", "message", "settled_verb"),
    [
        ("agents.list_configs", "Listing", "subagent configs", "Listed"),
        ("agents.list", "Listing", "subagents", "Listed"),
        ("agents.send_message", "Sending", "a message to a subagent", "Sent"),
        ("agents.interrupt", "Interrupting", "a subagent", "Interrupted"),
        # Deprecated pre-rename spellings; persisted sessions still replay them.
        ("subagent.list", "Listing", "subagents", "Listed"),
        ("subagent.send_message", "Sending", "a message to a subagent", "Sent"),
        ("subagent.interrupt", "Interrupting", "a subagent", "Interrupted"),
        ("subagent.wait", "Waiting", "for a subagent", "Waited"),
    ],
)
def test_humanizes_namespaced_builtin_labels(
    name: str, verb: str, message: str, settled_verb: str
) -> None:
    # The Harness settles a generic tool with its raw key as the result message.
    entry = _effect(name, {}, result={"structured_content": {"ok": True}})
    entry = entry.model_copy(
        update={
            "state": entry.state.model_copy(
                update={"display": EffectResultDisplay(success=True, message=name)}
            )
        }
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    # Identity is untouched; only the human-facing presentation changes.
    assert isinstance(projected.detail, GenericEffectDetail)
    assert projected.detail.tool_name == name
    assert projected.detail.display.verb == verb
    assert projected.detail.display.message == message
    assert projected.detail.display.settled_verb == settled_verb
    assert name not in projected.detail.display.summary.split()
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == message
    assert projected.state.display.verb == settled_verb


def test_projects_process_start_with_command_in_display() -> None:
    entry = _effect(
        "process.start",
        {"command": "sleep 30"},
        result={
            "structured_content": {
                "processId": "process-abc12345-abcdef",
                "status": "running",
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ProcessEffectDetail)
    assert projected.detail.tool_name == "process.start"
    assert projected.detail.display.verb == "Starting"
    assert projected.detail.display.message == "sleep 30"
    assert projected.detail.display.settled_verb == "Started"
    assert projected.detail.display.settled_message == "sleep 30"
    assert projected.detail.display.status_text == "Starting process"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Started"
    assert projected.state.display.message == "sleep 30"
    assert projected.state.display.suffix == "(running)"
    # Clients use the id to show the live status of the started process.
    assert isinstance(projected.state.output, dict)
    assert projected.state.output["processId"] == "process-abc12345-abcdef"


def test_projects_process_start_with_description_in_input_and_command_in_display() -> (
    None
):
    entry = _effect(
        "process.start",
        {"command": "npm run dev", "description": "Run dev server"},
        result={
            "structured_content": {
                "processId": "process-abc12345-abcdef",
                "status": "running",
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ProcessEffectDetail)
    assert projected.detail.input == {
        "command": "npm run dev",
        "description": "Run dev server",
    }
    assert projected.detail.display.message == "npm run dev"
    assert projected.detail.display.settled_message == "npm run dev"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == "npm run dev"


def test_self_sleep_reads_as_a_script_still_in_progress() -> None:
    # The Harness stamps the raw tool key as the settled result message.
    entry = _effect("self.sleep", {"seconds": 5}, result={"structured_content": {}})
    entry = entry.model_copy(
        update={
            "state": entry.state.model_copy(
                update={
                    "display": EffectResultDisplay(success=True, message="self.sleep")
                }
            )
        }
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)
    assert projected.detail.display.verb == "Script in progress,"
    assert projected.detail.display.message == "next step in 5s"
    assert projected.detail.display.status_text == "Script in progress"
    assert projected.detail.display.settled_verb == "Script waited"
    assert projected.detail.display.settled_message == "5s"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Script waited"
    assert projected.state.display.message == "5s"


def test_self_sleep_keeps_a_fractional_duration() -> None:
    projected = project_unified_history_entry(_effect("self.sleep", {"seconds": 0.5}))

    assert isinstance(projected, PublicEffectEntry)
    assert projected.detail.display.message == "next step in 0.5s"


@pytest.mark.parametrize("arguments", [{"seconds": 0}, {}], ids=["zero", "missing"])
def test_self_sleep_without_a_valid_duration_still_reads_as_a_script(
    arguments: dict[str, object],
) -> None:
    projected = project_unified_history_entry(_effect("self.sleep", arguments))

    assert isinstance(projected, PublicEffectEntry)
    assert projected.detail.display.verb == "Script in progress"
    assert projected.detail.display.message == ""
    assert projected.detail.display.settled_verb == "Script waited"


def test_self_wait_label_hides_the_raw_tool_key() -> None:
    # The Harness stamps the raw tool key as the settled result message.
    entry = _effect(
        "self.wait",
        {"timeout_ms": 1000, "deadline_unix_ms": 1},
        result={"structured_content": {"reason": "input_available"}},
    )
    entry = entry.model_copy(
        update={
            "state": entry.state.model_copy(
                update={
                    "display": EffectResultDisplay(success=True, message="self.wait")
                }
            )
        }
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)
    assert projected.detail.display.verb == "Waiting"
    assert projected.detail.display.message == "for background work"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Waited"
    assert projected.state.display.message == "for background work"


@pytest.mark.parametrize(
    ("name", "verb", "message", "settled_verb"),
    [
        ("connector_github_app.get_file_contents", "Reading", "file contents", "Read"),
        ("connector_github_app.search_code", "Searching", "code", "Searched"),
        (
            "connector_github_app.create_pull_request",
            "Creating",
            "a pull request",
            "Created",
        ),
        (
            "connector_github_app.merge_pull_request",
            "Merging",
            "a pull request",
            "Merged",
        ),
        (
            "connector_google_calendar.list_events",
            "Listing",
            "calendar events",
            "Listed",
        ),
        (
            "connector_google_drive_mcp.read_file_content",
            "Reading",
            "a Drive file",
            "Read",
        ),
        ("connector_mistral_ai.list_skills", "Listing", "skills", "Listed"),
        ("connector_slack.slack_send_message", "Sending", "a Slack message", "Sent"),
        ("connector_web_search.news_search", "Searching", "news", "Searched"),
        ("connector_weather.weather_search", "Searching", "weather", "Searched"),
        ("connector_finance.finance_search", "Searching", "financial data", "Searched"),
    ],
)
def test_humanizes_connector_tool_labels(
    name: str, verb: str, message: str, settled_verb: str
) -> None:
    entry = _effect(name, {}, result={"structured_content": {"ok": True}})
    entry = entry.model_copy(
        update={
            "state": entry.state.model_copy(
                update={"display": EffectResultDisplay(success=True, message=name)}
            )
        }
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)
    assert projected.detail.tool_name == name
    assert name not in projected.detail.display.summary.split()
    assert projected.detail.display.verb == verb
    assert projected.detail.display.message == message
    assert projected.detail.display.settled_verb == settled_verb
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == settled_verb
    assert projected.state.display.message == message


def test_humanizes_labeled_builtin_through_approval_callback() -> None:
    raw = {
        "type": "callback",
        "id": "approval-action-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "relatedEntryId": "effect-action-1",
        "callbackId": "approval-action-1",
        "title": "Approve subagent.wait",
        "detail": {
            "kind": "approval",
            "effect": _generic_detail("subagent.wait", {}),
            "requiredPermissions": [],
            "choices": ["approve", "deny"],
            "relatedEntryId": "effect-action-1",
        },
        "state": {"status": "open"},
    }
    callback = validate_history_entry(raw)
    assert isinstance(callback, PublicCallbackEntry)

    projected = project_unified_history_entry(callback)

    assert isinstance(projected, PublicCallbackEntry)
    assert isinstance(projected.detail, ApprovalCallbackDetail)
    effect = projected.detail.effect
    assert isinstance(effect, GenericEffectDetail)
    assert effect.tool_name == "subagent.wait"
    assert effect.display.verb == "Waiting"
    assert effect.display.message == "for a subagent"


def test_failed_recognized_tool_keeps_semantic_call_detail() -> None:
    entry = _effect(
        "file_system.read_file",
        {"path": "missing.txt", "offset": 0, "limit": 20},
        error="File not found",
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileReadEffectDetail)
    assert isinstance(projected.state, FailedEffectState)
    assert projected.state.error.message == "File not found"


def _large_output_receipt() -> dict[str, object]:
    # The Harness swaps an oversized result for this receipt (large_output/mod.rs).
    return {
        "type": "success",
        "content": [
            {
                "type": "text",
                "text": (
                    "<system>The tool output is large. To preserve your context "
                    "window, it was saved to the file system under /tmp/r.json.</system>"
                    '\n<truncated-output>\n{\n  "content": "# Mistral…\n</truncated-output>'
                ),
            }
        ],
    }


def test_an_oversized_read_keeps_its_semantic_header() -> None:
    entry = _effect(
        "file_system.read_file",
        {"path": "README.md"},
        result=_large_output_receipt(),
        approval_note="Auto-approved",
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileReadEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.output is None
    display = projected.state.display
    assert (display.verb, display.message, display.suffix) == (
        "Read",
        "README.md",
        "(truncated)",
    )
    assert display.success
    assert display.approval_note == "Auto-approved"
    assert "<truncated-output>" in projected.state.output_text
    assert is_large_output_receipt(entry)
    assert not is_large_output_receipt(projected)


def test_an_oversized_shell_keeps_its_streamed_output_as_the_body() -> None:
    entry = _effect(
        "file_system.bash",
        {"command": "ls -R"},
        result=_large_output_receipt(),
        output_text="a\nb\n",
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.output_text == "a\nb\n"


def test_a_structured_result_mentioning_the_receipt_tag_still_projects() -> None:
    entry = _effect(
        "read_file",
        {"path": "notes.md"},
        result={
            "content": [{"type": "text", "text": "<truncated-output> is a tag"}],
            "structured_content": {
                "path": "notes.md",
                "content": "<truncated-output> is a tag\n",
                "offset": 0,
                "lines_read": 1,
            },
        },
    )

    projected = project_unified_history_entry(entry)

    assert not is_large_output_receipt(entry)
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == "1 line from notes.md"


@pytest.mark.parametrize(
    ("name", "input_value", "detail_type"),
    [
        ("file_system.bash", {"command": "ls -R"}, ShellEffectDetail),
        ("grep", {"pattern": "TODO", "path": "src/"}, FileSearchEffectDetail),
        ("web_fetch", {"url": "https://example.com/page"}, WebFetchEffectDetail),
    ],
)
def test_an_oversized_result_settles_the_semantic_call_header(
    name: str, input_value: object, detail_type: type
) -> None:
    entry = _effect(name, input_value, result=_large_output_receipt())

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, detail_type)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.output is None
    call = projected.detail.display
    assert projected.state.display.verb == call.settled_verb
    assert projected.state.display.message == (call.settled_message or call.message)
    assert projected.state.display.suffix == "(truncated)"


def test_read_paths_display_relative_to_the_root_holding_them(tmp_path: Path) -> None:
    repo, docs = tmp_path / "repo", tmp_path / "docs"
    path = repo / "src" / "main.py"
    entry = _effect(
        "file_system.read_file",
        {"path": str(path)},
        result={
            "structured_content": {
                "path": str(path),
                "content": "x\n",
                "offset": 0,
                "lines_read": 1,
            }
        },
    )

    projected = project_unified_history_entry(entry, (repo, docs))

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileReadEffectDetail)
    shown = str(Path("src", "main.py"))
    assert projected.detail.display.message == shown
    assert projected.detail.display.summary == f"Reading {shown}"
    assert projected.detail.input is not None
    assert projected.detail.input.file_path == str(path)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == f"1 line from {shown}"
    assert FileReadEffectOutput.model_validate(projected.state.output).file_path == (
        str(path)
    )


@pytest.mark.parametrize(
    ("relative", "shown"),
    [
        (("app", "x.py"), "x.py"),
        (("docs", "guide.md"), str(Path("guide.md"))),
        (("lib", "y.py"), str(Path("lib", "y.py"))),
    ],
)
def test_the_first_display_root_holding_a_path_wins(
    tmp_path: Path, relative: tuple[str, ...], shown: str
) -> None:
    roots = (tmp_path / "app", tmp_path / "docs", tmp_path)
    entry = _effect(
        "read_file", {"path": str(tmp_path.joinpath(*relative))}, error="failed"
    )

    projected = project_unified_history_entry(entry, roots)

    assert isinstance(projected, PublicEffectEntry)
    assert projected.detail.display.message == shown


def test_paths_outside_the_roots_or_relative_stay_as_given(tmp_path: Path) -> None:
    outside = str(tmp_path / "elsewhere" / "a.py")
    roots = (tmp_path / "repo",)

    absolute = project_unified_history_entry(
        _effect("read_file", {"path": outside}, error="failed"), roots
    )
    relative = project_unified_history_entry(
        _effect("read_file", {"path": "src/a.py"}, error="failed"), roots
    )

    assert isinstance(absolute, PublicEffectEntry)
    assert isinstance(relative, PublicEffectEntry)
    assert absolute.detail.display.message == outside
    assert relative.detail.display.message == "src/a.py"


def test_edit_write_and_grep_paths_display_relative(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    target = str(root / "notes.txt")
    edit = _effect(
        "file_system.edit",
        {"file_path": target, "old_string": "a", "new_string": "b"},
        error="failed",
    )
    write = _effect(
        "file_system.write_file", {"path": target, "content": "x"}, error="failed"
    )
    grep = _effect(
        "grep", {"pattern": "TODO", "path": str(root / "src")}, error="failed"
    )

    projected = [project_unified_history_entry(e, (root,)) for e in (edit, write, grep)]

    messages = [
        entry.detail.display.message
        for entry in projected
        if isinstance(entry, PublicEffectEntry)
    ]
    assert messages == ["notes.txt", "notes.txt", "'TODO' in src"]


def test_a_grep_over_the_cwd_names_no_folder(tmp_path: Path) -> None:
    entry = _effect("grep", {"pattern": "TODO", "path": str(tmp_path)}, error="failed")

    projected = project_unified_history_entry(entry, (tmp_path,))

    assert isinstance(projected, PublicEffectEntry)
    assert projected.detail.display.message == "'TODO'"


def test_an_oversized_read_header_displays_a_relative_path(tmp_path: Path) -> None:
    entry = _effect(
        "file_system.read_file",
        {"path": str(tmp_path / "README.md")},
        result=_large_output_receipt(),
    )

    projected = project_unified_history_entry(entry, (tmp_path,))

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == "README.md"


def test_an_oversized_labeled_tool_keeps_its_receipt_body() -> None:
    receipt = _large_output_receipt()
    entry = _effect("connector.github.search", {"q": "x"}, result=receipt)

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.output == receipt
    assert projected.state.display.suffix == ""


def test_projects_unified_ask_user_question_result() -> None:
    questions_input = {
        "questions": [
            {
                "question": "Which visual direction do you prefer?",
                "header": "",
                "options": [
                    {"label": "Distinct background", "description": ""},
                    {"label": "Inline highlight", "description": ""},
                ],
            }
        ]
    }
    result = {
        "structured_content": {
            "answers": [
                {
                    "question": "Which visual direction do you prefer?",
                    "answer": "Distinct background",
                    "isOther": False,
                }
            ],
            "cancelled": False,
        }
    }
    entry = _effect("ui.ask_user_question", questions_input, result=result)

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, UserQuestionEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.questions[0].question == (
        "Which visual direction do you prefer?"
    )
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Answered"
    assert projected.state.display.message == (
        '"Which visual direction do you prefer?" → Distinct background'
    )
    result = UserQuestionResult.model_validate(projected.state.output)
    assert result.answers[0].answer == "Distinct background"
    assert result.cancelled is False


def test_projects_unified_ask_user_question_cancelled() -> None:
    questions_input = {
        "questions": [
            {
                "question": "Pick one",
                "header": "",
                "options": [
                    {"label": "A", "description": ""},
                    {"label": "B", "description": ""},
                ],
            }
        ]
    }
    result = {"structured_content": {"answers": [], "cancelled": True}}
    entry = _effect("ui.ask_user_question", questions_input, result=result)

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, UserQuestionEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Cancelled"
    assert projected.state.display.message == "by user"


def test_projects_unified_ask_user_question_multi_question() -> None:
    questions_input = {
        "questions": [
            {
                "question": "Q1",
                "header": "",
                "options": [
                    {"label": "A", "description": ""},
                    {"label": "B", "description": ""},
                ],
            },
            {
                "question": "Q2",
                "header": "",
                "options": [
                    {"label": "C", "description": ""},
                    {"label": "D", "description": ""},
                ],
            },
        ]
    }
    result = {
        "structured_content": {
            "answers": [
                {"question": "Q1", "answer": "A", "isOther": False},
                {"question": "Q2", "answer": "D", "isOther": False},
            ],
            "cancelled": False,
        }
    }
    entry = _effect("ui.ask_user_question", questions_input, result=result)

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, UserQuestionEffectDetail)
    assert projected.detail.display.message == "2 questions"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Answered"
    assert projected.state.display.message == '"Q1" → A · "Q2" → D'


def test_projects_unified_ask_user_question_tolerates_unknown_fields() -> None:
    questions_input = {
        "questions": [
            {
                "question": "Enqueue the PR?",
                "header": "Merge",
                "context": "CI is green and Bugbot is clean.",
                "options": [
                    {
                        "label": "Enqueue now",
                        "description": "Add to merge queue",
                        "recommended": True,
                    },
                    {"label": "Wait", "description": "Hold off"},
                ],
            }
        ],
        "futureRequestField": True,
    }
    result = {
        "structured_content": {
            "answers": [
                {
                    "question": "Enqueue the PR?",
                    "answer": "Enqueue now",
                    "isOther": False,
                    "futureAnswerField": "extra",
                }
            ],
            "cancelled": False,
            "futureResultField": 1,
        }
    }
    entry = _effect("ui.ask_user_question", questions_input, result=result)

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, UserQuestionEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.questions[0].question == "Enqueue the PR?"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Answered"
    assert projected.state.display.message == '"Enqueue the PR?" → Enqueue now'
    parsed = UserQuestionResult.model_validate(projected.state.output)
    assert parsed.answers[0].answer == "Enqueue now"
    assert parsed.cancelled is False


def test_projects_approval_callback_with_the_same_semantic_call_detail() -> None:
    raw = {
        "type": "callback",
        "id": "approval-action-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "relatedEntryId": "effect-action-1",
        "callbackId": "approval-action-1",
        "title": "Approve file_system.write_file",
        "detail": {
            "kind": "approval",
            "effect": _generic_detail(
                "file_system.write_file", {"path": "notes.txt", "content": "hello"}
            ),
            "requiredPermissions": [],
            "choices": ["approve", "deny"],
            "relatedEntryId": "effect-action-1",
        },
        "state": {"status": "open"},
    }
    callback = validate_history_entry(raw)
    assert isinstance(callback, PublicCallbackEntry)

    projected = project_unified_history_entry(callback)

    assert isinstance(projected, PublicCallbackEntry)
    assert isinstance(projected.detail, ApprovalCallbackDetail)
    assert isinstance(projected.detail.effect, FileWriteEffectDetail)
    assert projected.detail.effect.input is not None
    assert projected.detail.effect.input.file_path == "notes.txt"
    assert projected.related_entry_id == "effect-action-1"


@pytest.mark.parametrize("tool_name", ["web_search", "vibe.web_search"])
def test_projects_unified_web_search_result(tool_name: str) -> None:
    entry = _effect(
        tool_name,
        {"query": "mistral ai"},
        result={
            "structured_content": {
                "query": "mistral ai",
                "answer": "Mistral AI is a Paris-based AI company.",
                "sources": [
                    {"title": "Mistral AI", "url": "https://mistral.ai"},
                    {"title": "Wikipedia", "url": "https://wikipedia.org"},
                ],
            }
        },
    )

    assert unified_tool_category(entry) == "web_search"
    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, WebSearchEffectDetail)
    assert projected.detail.tool_name == tool_name
    assert projected.detail.input is not None
    assert projected.detail.input.query == "mistral ai"
    assert projected.detail.display.verb == "Searching"
    assert "mistral ai" in projected.detail.display.summary
    assert isinstance(projected.state, CompletedEffectState)
    output = WebSearchEffectOutput.model_validate(projected.state.output)
    assert output.query == "mistral ai"
    assert output.answer == "Mistral AI is a Paris-based AI company."
    assert len(output.sources) == 2
    assert output.sources[0].title == "Mistral AI"
    assert projected.state.display.verb == "Searched"
    assert "2 sources" in projected.state.display.message


def test_projects_unified_web_fetch_result() -> None:
    entry = _effect(
        "web_fetch",
        {"url": "https://example.com/page", "timeout": 30},
        result={
            "structured_content": {
                "url": "https://example.com/page",
                "content": "Hello world",
                "content_type": "text/html; charset=utf-8",
                "was_truncated": True,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, WebFetchEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.url == "https://example.com/page"
    assert projected.detail.input.timeout == 30
    assert "example.com" in projected.detail.display.summary
    assert "timeout 30s" in projected.detail.display.summary
    assert isinstance(projected.state, CompletedEffectState)
    output = WebFetchEffectOutput.model_validate(projected.state.output)
    assert output.url == "https://example.com/page"
    assert output.content == "Hello world"
    assert output.content_type == "text/html; charset=utf-8"
    assert output.was_truncated is True
    assert projected.state.display.verb == "Fetched"
    assert "11 chars" in projected.state.display.message
    assert "text/html" in projected.state.display.message
    assert projected.state.display.suffix == "(truncated)"


def test_projects_unified_connector_web_search_result() -> None:
    # The connector answers with cards keyed by opaque reference ids, listed
    # out of rank order: the projected sources follow `rank`.
    entry = _effect(
        "connector_web_search.web_search",
        {"query": "mistral ai", "limit": 10},
        result={
            "structured_content": {
                "xNyQ0Yof": {
                    "url": "https://mistral.ai",
                    "title": "Mistral AI",
                    "description": "AI company",
                    "snippets": [],
                    "date": None,
                    "rank": 1,
                    "can_open": True,
                    "metadata": {"lang": "en", "source": "brave"},
                },
                "CyGcVA9F": {
                    "url": "https://wikipedia.org",
                    "title": "Wikipedia",
                    "description": "Encyclopedia",
                    "snippets": [],
                    "date": None,
                    "rank": 0,
                    "can_open": True,
                    "metadata": {"lang": "en", "source": "brave"},
                },
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, WebSearchEffectDetail)
    assert projected.detail.tool_name == "connector_web_search.web_search"
    assert projected.detail.input is not None
    assert projected.detail.input.query == "mistral ai"
    assert projected.detail.display.verb == "Searching"
    assert "mistral ai" in projected.detail.display.summary
    assert isinstance(projected.state, CompletedEffectState)
    output = WebSearchEffectOutput.model_validate(projected.state.output)
    assert output.query == "mistral ai"
    assert output.answer == ""
    assert [source.url for source in output.sources] == [
        "https://wikipedia.org",
        "https://mistral.ai",
    ]
    assert output.sources[0].title == "Wikipedia"
    assert projected.state.display.verb == "Searched"
    assert "2 sources" in projected.state.display.message
    assert unified_tool_category(entry) == "web_search"


def test_projects_unified_connector_open_url_result() -> None:
    entry = _effect(
        "connector_web_search.open_url",
        {"url": "https://example.com/page"},
        result={
            "structured_content": {
                "url": "https://example.com/page",
                "content": "# Hello\n\nworld\n",
                "can_open": True,
                "title": "Hello",
                "description": None,
                "date": None,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, WebFetchEffectDetail)
    assert projected.detail.tool_name == "connector_web_search.open_url"
    assert projected.detail.input is not None
    assert projected.detail.input.url == "https://example.com/page"
    assert "example.com" in projected.detail.display.summary
    assert isinstance(projected.state, CompletedEffectState)
    output = WebFetchEffectOutput.model_validate(projected.state.output)
    assert output.url == "https://example.com/page"
    assert output.content == "# Hello\n\nworld\n"
    assert output.content_type == ""
    assert output.was_truncated is False
    assert projected.state.display.verb == "Fetched"
    assert "15 chars" in projected.state.display.message
    assert unified_tool_category(entry) == "web_fetch"


def test_projects_unreadable_connector_open_url_page() -> None:
    entry = _effect(
        "connector_web_search.open_url",
        {"url": "https://google.com"},
        result={
            "structured_content": {
                "url": "https://google.com",
                "content": "This page could not be read.",
                "can_open": False,
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.message == "https://google.com"
    assert projected.state.display.suffix == "(unreadable)"


def test_projects_unified_grep_result() -> None:
    entry = _effect(
        "grep",
        {"pattern": "TODO", "path": "src/", "max_matches": 50},
        result={
            "structured_content": {
                "matches": "src/main.py:10:TODO fix\nsrc/util.py:5:TODO refactor",
                "match_count": 2,
                "was_truncated": False,
                "parsed_matches": [
                    {"path": "src/main.py", "line": 10},
                    {"path": "src/util.py", "line": 5},
                ],
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.pattern == "TODO"
    assert projected.detail.input.path == "src/"
    assert projected.detail.input.max_matches == 50
    assert "in src/" in (projected.detail.display.message or "")
    assert "max 50 matches" in (projected.detail.display.message or "")
    assert isinstance(projected.state, CompletedEffectState)
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    assert output.match_count == 2
    assert output.parsed_matches[0].path == "src/main.py"
    assert output.parsed_matches[0].line == 10
    assert projected.state.display.verb == "Searched"
    assert "TODO" in projected.state.display.message
    assert "2 matches" in projected.state.display.message


def test_projects_unified_todo_result() -> None:
    entry = _effect(
        "todo",
        {"action": "write", "todos": [{"id": "1", "content": "Task A"}]},
        result={
            "structured_content": {
                "verb": "Updated",
                "todos": [{"id": "1", "content": "Task A", "status": "pending"}],
                "total_count": 1,
                "message": "Updated 1 todos",
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, TodoEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.action == "write"
    assert projected.detail.input.todos is not None
    assert len(projected.detail.input.todos) == 1
    assert projected.detail.input.todos[0].id == "1"
    assert projected.detail.input.todos[0].content == "Task A"
    assert projected.detail.display.verb == "Updating"
    assert "1 todos" in projected.detail.display.summary
    assert isinstance(projected.state, CompletedEffectState)
    output = TodoEffectOutput.model_validate(projected.state.output)
    assert output.todos == [TodoEffectItem(id="1", content="Task A")]
    assert projected.state.display.verb == "Updated"
    assert projected.state.display.message == "1 todos"


def test_projects_unified_todo_read_action() -> None:
    entry = _effect(
        "todo",
        {"action": "read"},
        result={
            "structured_content": {
                "verb": "Retrieved",
                "todos": [
                    {"id": "1", "content": "Task A", "status": "completed"},
                    {"id": "2", "content": "Task B", "status": "in_progress"},
                ],
                "total_count": 2,
                "message": "Retrieved 2 todos",
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, TodoEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.action == "read"
    assert projected.detail.input.todos is None
    assert projected.detail.display.verb == "Retrieving"
    assert projected.detail.display.message == "todos"
    assert isinstance(projected.state, CompletedEffectState)
    output = TodoEffectOutput.model_validate(projected.state.output)
    assert len(output.todos) == 2
    assert output.todos[0].id == "1"
    assert output.todos[0].content == "Task A"
    assert projected.state.display.verb == "Retrieved"
    assert projected.state.display.message == "2 todos"


def test_projects_the_provided_todo_tool_under_its_group_name() -> None:
    entry = _effect(
        "vibe.todo",
        {"action": "write", "todos": [{"id": "1", "content": "Task A"}]},
        result={
            "structured_content": {
                "verb": "Updated",
                "todos": [{"id": "1", "content": "Task A", "status": "pending"}],
                "total_count": 1,
                "message": "Updated 1 todos",
            }
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, TodoEffectDetail)
    assert unified_tool_category(entry) == "todo"
    assert isinstance(projected.state, CompletedEffectState)
    output = TodoEffectOutput.model_validate(projected.state.output)
    assert output.todos == [TodoEffectItem(id="1", content="Task A")]
    assert projected.state.display.verb == "Updated"
    assert projected.state.display.message == "1 todos"


def test_a_todo_result_without_a_count_is_left_unprojected() -> None:
    entry = _effect(
        "vibe.todo",
        {"action": "read"},
        result={"structured_content": {"verb": "Retrieved", "todos": []}},
    )

    projected = project_unified_history_entry(entry)

    # The whole entry is returned untouched, so a result shape the projector
    # cannot read never turns into a half-projected effect.
    assert projected is entry


def test_the_provided_todo_executor_result_projects_end_to_end(tmp_path: Path) -> None:
    arguments: JsonObject = {
        "action": "write",
        "todos": [{"id": "1", "content": "Task A"}],
    }
    event = _execute(tmp_path, "todo", arguments)

    assert isinstance(event, RustToolSucceededEvent)
    projected = project_unified_history_entry(
        _effect(
            "vibe.todo",
            arguments,
            result={"structured_content": event.result.structured_content},
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = TodoEffectOutput.model_validate(projected.state.output)
    assert output.todos == [TodoEffectItem(id="1", content="Task A")]
    assert projected.state.display.message == "1 todos"


@pytest.mark.parametrize(
    ("arguments", "result", "verb", "message", "settled"),
    [
        (
            {"action": "write", "path": "plan.md", "content": "ship it"},
            {"verb": "Wrote", "path": "plan.md"},
            "Saving",
            "plan.md",
            ("Wrote", "plan.md"),
        ),
        (
            {"action": "read", "path": "plan.md"},
            {"verb": "Read", "path": "plan.md", "content": "ship it"},
            "Reading",
            "plan.md",
            ("Read", "plan.md"),
        ),
        (
            {"action": "list"},
            {"verb": "Listed", "files": ["plan.md", "notes/api.md"]},
            "Listing",
            "the scratchpad",
            ("Listed", "2 files"),
        ),
    ],
)
def test_projects_the_scratchpad_call(
    arguments: dict[str, object],
    result: dict[str, object],
    verb: str,
    message: str,
    settled: tuple[str, str],
) -> None:
    entry = _effect(
        f"vibe.{SCRATCHPAD_TOOL_NAME}", arguments, result={"structured_content": result}
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    # A surface reads the kind rather than matching the tool name.
    assert isinstance(projected.detail, ScratchpadEffectDetail)
    assert projected.detail.kind is ToolEffectKind.SCRATCHPAD
    match projected.detail.input:
        case ScratchpadListInput():
            assert arguments["action"] == "list"
        case ScratchpadReadInput(path=path):
            assert (arguments["action"], path) == ("read", arguments["path"])
        case ScratchpadWriteInput(path=path, content=content):
            assert (arguments["action"], path, content) == (
                "write",
                arguments["path"],
                arguments["content"],
            )
    assert unified_tool_category(entry) == "scratchpad"
    assert projected.detail.display.verb == verb
    assert projected.detail.display.message == message
    assert projected.detail.display.summary == f"{verb} {message}"
    assert isinstance(projected.state, CompletedEffectState)
    assert (projected.state.display.verb, projected.state.display.message) == settled


@pytest.mark.parametrize(
    ("arguments", "result", "expected"),
    [
        # The executor echoes no note back, so a write's text comes from the call.
        (
            {"action": "write", "path": "plan.md", "content": "ship it"},
            {"verb": "Wrote", "path": "plan.md", "content": None},
            ScratchpadEffectOutput(path="plan.md", content="ship it"),
        ),
        (
            {"action": "write", "path": "plan.md", "content": ""},
            {"verb": "Wrote", "path": "plan.md"},
            ScratchpadEffectOutput(path="plan.md", content=""),
        ),
        (
            {"action": "read", "path": "plan.md"},
            {"verb": "Read", "path": "plan.md", "content": "ship it"},
            ScratchpadEffectOutput(path="plan.md", content="ship it"),
        ),
        (
            {"action": "read", "path": "plan.md"},
            {"verb": "Read", "path": "plan.md", "content": ""},
            ScratchpadEffectOutput(path="plan.md", content=""),
        ),
        (
            {"action": "list"},
            {"verb": "Listed", "files": ["plan.md", "notes/api.md"]},
            ScratchpadEffectOutput(files=["plan.md", "notes/api.md"]),
        ),
        ({"action": "list"}, {"verb": "Listed"}, ScratchpadEffectOutput()),
    ],
)
def test_the_scratchpad_result_replaces_the_tool_envelope(
    arguments: dict[str, object],
    result: dict[str, object],
    expected: ScratchpadEffectOutput,
) -> None:
    entry = _effect(
        f"vibe.{SCRATCHPAD_TOOL_NAME}",
        arguments,
        result={"type": "success", "structured_content": result, "_meta": {}},
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert ScratchpadEffectOutput.model_validate(projected.state.output) == expected


def test_a_scratchpad_action_outside_the_union_stays_generic() -> None:
    entry = _effect(
        f"vibe.{SCRATCHPAD_TOOL_NAME}",
        {"action": "append", "path": "plan.md"},
        result={"structured_content": {"verb": "Appended", "path": "plan.md"}},
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)


def test_the_scratchpad_executor_result_projects_end_to_end(tmp_path: Path) -> None:
    arguments: JsonObject = {"action": "write", "path": "plan.md", "content": "ship it"}
    event = _execute(tmp_path, SCRATCHPAD_TOOL_NAME, arguments)

    assert isinstance(event, RustToolSucceededEvent)
    projected = project_unified_history_entry(
        _effect(
            f"vibe.{SCRATCHPAD_TOOL_NAME}",
            arguments,
            result={"structured_content": event.result.structured_content},
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Wrote"
    assert projected.state.display.message == "plan.md"
    assert ScratchpadEffectOutput.model_validate(
        projected.state.output
    ) == ScratchpadEffectOutput(path="plan.md", content="ship it")


def test_a_scratchpad_result_the_projector_cannot_read_is_left_alone() -> None:
    entry = _effect(
        f"vibe.{SCRATCHPAD_TOOL_NAME}",
        {"action": "list"},
        result={"structured_content": {"files": []}},
    )

    projected = project_unified_history_entry(entry)

    assert projected is entry


def _execute(storage_root: Path, tool_name: str, arguments: JsonObject) -> RustEvent:
    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            storage_root,
            max_todos=lambda: TodoConfig().max_todos,
            session_hosts=NO_SESSION_HOSTS,
        )
    )("session-1")
    action = RustProvidedToolCallAction(
        action_id="action-1",
        turn_id="turn-1",
        call_id="call-1",
        call=RustProvidedToolCall(
            group_name=VIBE_TOOL_GROUP, tool_name=tool_name, arguments=arguments
        ),
    )

    async def run() -> RustEvent:
        return await execute(action)

    return asyncio.run(run())


def _effect(
    name: str,
    input_value: object,
    *,
    result: object | None = None,
    error: str | None = None,
    output_text: str = "",
    warnings: list[str] | None = None,
    approval_note: str | None = None,
) -> PublicEffectEntry:
    completed_display: dict[str, object] = {
        "success": True,
        "message": f"{name} completed",
    }
    if warnings is not None:
        completed_display["warnings"] = warnings
    if approval_note is not None:
        completed_display["approvalNote"] = approval_note
    raw = {
        "type": "effect",
        "id": "effect-action-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 2,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "title": name,
        "detail": _generic_detail(name, input_value),
        "state": (
            {
                "status": "failed",
                "error": {"message": error},
                "display": {"success": False, "message": error},
            }
            if error is not None
            else {
                "status": "completed",
                "output": deepcopy(result),
                "outputText": output_text,
                "display": completed_display,
            }
        ),
    }
    entry = validate_history_entry(raw)
    assert isinstance(entry, PublicEffectEntry)
    return entry


def _generic_detail(name: str, input_value: object) -> dict[str, object]:
    return {
        "kind": "tool",
        "toolName": name,
        "input": deepcopy(input_value),
        "display": {
            "summary": name,
            "verb": "Running",
            "message": name,
            "settledVerb": "Ran",
            "settledMessage": name,
            "statusText": f"Running {name}",
        },
    }


@pytest.mark.parametrize(
    ("arguments", "verb", "settled", "message"),
    [
        (
            {"action": "schedule", "interval_seconds": 90, "prompt": "check CI"},
            "Scheduling",
            "Scheduled",
            "every 1 minute 30 seconds: check CI",
        ),
        (
            {"action": "schedule_cron", "cron": "0 9 * * 1-5", "prompt": "review CI"},
            "Scheduling",
            "Scheduled",
            "cron 0 9 * * 1-5 (local time): review CI",
        ),
        (
            {
                "action": "schedule",
                "interval_seconds": 60,
                "prompt": "CI watch\nCheck CI and report failures.",
            },
            "Scheduling",
            "Scheduled",
            "every 1 minute: CI watch",
        ),
        (
            {
                "action": "schedule",
                "interval_seconds": 60,
                "prompt": "\n  CI watch\nCheck CI and report failures.",
            },
            "Scheduling",
            "Scheduled",
            "every 1 minute: CI watch",
        ),
        ({"action": "list"}, "Listing", "Listed", "scheduled prompts"),
        (
            {"action": "cancel", "id": "abc"},
            "Cancelling",
            "Cancelled",
            "scheduled prompt abc",
        ),
        ({"action": "clear"}, "Clearing", "Cleared", "scheduled prompts"),
    ],
)
@pytest.mark.parametrize("running", [False, True])
def test_cron_calls_use_action_verbs_while_running_or_failed(
    arguments, verb, settled, message, running
):
    entry = _effect("vibe.cron", arguments, error="request failed")
    if running:
        entry = entry.model_copy(update={"state": RunningEffectState()})
    projected = project_unified_history_entry(entry)
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)
    assert projected.detail.tool_name == "vibe.cron"
    assert projected.detail.display.verb == verb
    assert projected.detail.display.settled_verb == settled
    assert projected.detail.display.message == message
    assert projected.state == entry.state
    assert unified_tool_category(entry) == "cron"


def test_cron_expanded_results_are_readable_without_mutating_model_output():
    result = {
        "structured_content": {
            "verb": "Listed",
            "message": "Listed 2 scheduled loops",
            "loops": [
                {
                    "id": "interval-1",
                    "interval_seconds": 90,
                    "prompt": "check CI\nand report failures",
                    "next_fire_at": 1790067600,
                    "created_at": 1,
                    "future_field": True,
                },
                {
                    "id": "calendar-1",
                    "cron": "0 9 * * 1-5",
                    "prompt": "review CI",
                    "next_fire_at": 1790067600,
                },
            ],
            "future_field": "ignored",
        }
    }
    entry = _effect(
        "vibe.cron",
        {"action": "list"},
        result=result,
        warnings=["a warning"],
        approval_note="approved",
    )
    projected = project_unified_history_entry(entry)
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Listed"
    assert projected.state.display.message == "2 scheduled prompts"
    assert projected.state.display.warnings == ["a warning"]
    assert projected.state.display.approval_note == "approved"
    body = projected.state.output
    assert isinstance(body, str)
    assert "Prompt: check CI\n  and report failures" in body
    assert "Schedule: every 1 minute 30 seconds" in body
    assert "Schedule: cron 0 9 * * 1-5 (local time)" in body
    assert body.count("Next run: ") == 2
    assert "ID: interval-1\n\nPrompt: review CI" in body
    assert "ID: calendar-1" in body
    assert "1790067600" not in body
    assert "structured_content" not in body
    assert projected.state.output_text == body
    assert isinstance(entry.state, CompletedEffectState)
    assert entry.state.output == result
    assert project_unified_history_entry(projected) == projected


@pytest.mark.parametrize(
    ("action", "verb", "message", "expected"),
    [
        ("list", "Listed", "Listed 0 scheduled loops", "No scheduled prompts."),
        ("clear", "Cleared", "Cleared 2 scheduled loops", "Cleared 2 scheduled loops"),
    ],
)
def test_cron_empty_results_have_plain_language_bodies(action, verb, message, expected):
    projected = project_unified_history_entry(
        _effect(
            "vibe.cron",
            {"action": action},
            result={
                "structured_content": {"verb": verb, "message": message, "loops": []}
            },
        )
    )
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == verb
    assert projected.state.output == expected


def test_cancelled_schedule_does_not_advertise_another_run():
    projected = project_unified_history_entry(
        _effect(
            "vibe.cron",
            {"action": "cancel", "id": "abc"},
            result={
                "structured_content": {
                    "verb": "Cancelled",
                    "message": "Cancelled loop abc",
                    "loops": [
                        {
                            "id": "abc",
                            "prompt": "check CI",
                            "interval_seconds": 60,
                            "next_fire_at": 1790067600,
                        }
                    ],
                }
            },
        )
    )
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Cancelled"
    assert projected.state.display.message == "check CI"
    assert isinstance(projected.state.output, str)
    assert "ID: abc" in projected.state.output
    assert "Next run" not in projected.state.output


@pytest.mark.parametrize(
    "output",
    [
        None,
        "hook replacement",
        {"structured_content": {}},
        {
            "structured_content": {
                "verb": "Listed",
                "message": "result",
                "loops": [
                    {
                        "id": "abc",
                        "prompt": "p",
                        "interval_seconds": 60,
                        "next_fire_at": 1e100,
                    }
                ],
            }
        },
    ],
)
def test_unreadable_cron_results_keep_the_original_generic_effect(output):
    entry = _effect("vibe.cron", {"action": "list"}, result=output)
    assert project_unified_history_entry(entry) is entry


@pytest.mark.asyncio
async def test_cron_executor_result_projects_through_the_public_boundary(
    tmp_path: Path,
):
    from vibe.app_server._unified_scheduled_loops import UnifiedScheduledLoops

    store = UnifiedScheduledLoops(tmp_path / "loops.json", persistent=lambda: False)

    async def resolve_loops(_session_id: str) -> UnifiedScheduledLoops:
        return store

    executor = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            scheduled_loops=resolve_loops,
            session_hosts=NO_SESSION_HOSTS,
        )
    )("session-1")
    arguments: JsonObject = {
        "action": "schedule",
        "interval_seconds": 60,
        "prompt": "check CI",
    }
    event = await executor(
        RustProvidedToolCallAction(
            action_id="action-1",
            turn_id="turn-1",
            call_id="call-1",
            call=RustProvidedToolCall(
                group_name="vibe", tool_name="cron", arguments=arguments
            ),
        )
    )
    assert isinstance(event, RustToolSucceededEvent)
    source = event.result.model_dump(mode="json")
    projected = project_unified_history_entry(
        _effect("vibe.cron", arguments, result=source)
    )
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == "Scheduled"
    assert projected.state.display.message == "every 1 minute: check CI"
    assert isinstance(projected.state.output, str)
    assert "Schedule: every 1 minute" in projected.state.output
    assert "ID: " in projected.state.output
    assert event.result.model_dump(mode="json") == source


@pytest.mark.parametrize("count", [0, 1, 2])
def test_cron_clear_display_uses_structured_count_not_result_prose(count):
    result = {
        "structured_content": {
            "verb": "Changed wording",
            "message": "Unrelated result text",
            "loops": [],
            "cleared_count": count,
        }
    }
    projected = project_unified_history_entry(
        _effect("vibe.cron", {"action": "clear"}, result=result)
    )
    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    noun = f"{count} scheduled loop{'s' if count != 1 else ''}"
    assert projected.state.display.message == noun
    assert projected.state.output == f"Cleared {noun}"


def _shell_result(
    command: str,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
    was_truncated: bool = False,
) -> dict[str, object]:
    return {
        "structured_content": {
            "command": command,
            "stdout": stdout,
            "stderr": stderr,
            "output": "",
            "returncode": returncode,
            "was_truncated": was_truncated,
        }
    }


def test_a_plain_bash_grep_projects_as_a_file_search() -> None:
    command = 'grep -rn "NEEDLE" src/'
    stdout = "src/a.ts:12:  needle here\nsrc/b.ts:3:NEEDLE\n"
    projected = project_unified_history_entry(
        _effect(
            "bash", {"command": command}, result=_shell_result(command, stdout=stdout)
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert projected.detail.tool_name == "grep"
    assert projected.detail.input == FileSearchEffectInput(
        pattern="NEEDLE", path="src/"
    )
    assert projected.detail.display.summary == "Grepping 'NEEDLE' in src/"
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.success is True
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    assert output.matches == stdout
    assert output.match_count == 2
    assert output.was_truncated is False
    assert [(match.path, match.line) for match in output.parsed_matches] == [
        ("src/a.ts", 12),
        ("src/b.ts", 3),
    ]
    # The model still sees the raw grep output.
    assert projected.state.output_text == stdout


def test_an_rg_invocation_projects_as_a_file_search() -> None:
    # Piped rg prints line numbers only with -n; with a directory target it
    # prints the path prefix on its own.
    command = "rg --no-ignore -n needle ."
    stdout = "./src/app.ts:42:const needle = 1;\n"
    projected = project_unified_history_entry(
        _effect(
            "bash", {"command": command}, result=_shell_result(command, stdout=stdout)
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert projected.detail.input == FileSearchEffectInput(pattern="needle", path=".")
    assert isinstance(projected.state, CompletedEffectState)
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    # The leading ./ from `grep -r .`-style output is stripped for the chips.
    assert [(match.path, match.line) for match in output.parsed_matches] == [
        ("src/app.ts", 42)
    ]


def test_an_rg_invocation_without_line_numbers_stays_a_shell_call() -> None:
    # Piped rg omits line numbers without -n, so the output shape is unknown.
    command = "rg --no-ignore needle ."
    projected = project_unified_history_entry(
        _effect("bash", {"command": command}, result=_shell_result(command))
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ShellEffectDetail)


def test_an_rg_invocation_on_a_single_file_stays_a_shell_call() -> None:
    # Piped rg omits the path prefix for a single file target without -H.
    command = "rg -n needle src/app.ts"
    projected = project_unified_history_entry(
        _effect("bash", {"command": command}, result=_shell_result(command))
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ShellEffectDetail)


def test_an_rg_invocation_with_with_filename_projects_as_a_file_search() -> None:
    command = "rg -nH needle src/app.ts"
    stdout = "src/app.ts:42:const needle = 1;\n"
    projected = project_unified_history_entry(
        _effect(
            "bash", {"command": command}, result=_shell_result(command, stdout=stdout)
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    assert [(match.path, match.line) for match in output.parsed_matches] == [
        ("src/app.ts", 42)
    ]


def test_a_recognized_grep_with_unparseable_output_falls_back_to_shell() -> None:
    # A recognized invocation whose output does not parse (e.g. a
    # RIPGREP_CONFIG_PATH override) falls back to the raw shell entry instead
    # of reporting "0 matches".
    command = "grep -rn foo src/"
    projected = project_unified_history_entry(
        _effect(
            "bash",
            {"command": command},
            result=_shell_result(command, stdout="some unparseable line\n"),
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, GenericEffectDetail)
    assert projected.detail.tool_name == "bash"


def test_a_grep_with_multiple_paths_searches_the_workspace_root() -> None:
    command = "grep -rn foo src tests"
    projected = project_unified_history_entry(
        _effect("bash", {"command": command}, result=_shell_result(command))
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert projected.detail.input is not None
    assert projected.detail.input.path == "."


def test_a_grep_without_line_numbers_stays_a_shell_call() -> None:
    command = "grep -r foo ."
    projected = project_unified_history_entry(
        _effect("bash", {"command": command}, result=_shell_result(command))
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ShellEffectDetail)


def test_a_grep_without_a_path_prefix_flag_stays_a_shell_call() -> None:
    command = "grep -n foo file.txt"
    projected = project_unified_history_entry(
        _effect("bash", {"command": command}, result=_shell_result(command))
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ShellEffectDetail)


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn foo . | head -3",
        "cd src && grep -rn foo .",
        "grep -rn foo > out.txt",
        "grep -rln foo src",
        "grep -rn foo",
        "grep -rn foo -",
        "grep -rn -B2 foo src",
        "rg needle .",
        "rg -n needle file.txt",
        "rg --no-line-number foo src",
        "grep -rn `date` .",
        "ls -la",
        "printf out; printf err >&2",
    ],
)
def test_an_ambiguous_bash_command_stays_a_shell_call(command: str) -> None:
    projected = project_unified_history_entry(
        _effect("bash", {"command": command}, result=_shell_result(command))
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, ShellEffectDetail)


def test_a_grep_without_matches_reports_zero_matches() -> None:
    command = "grep -rn nothing-here ."
    projected = project_unified_history_entry(
        _effect(
            "bash", {"command": command}, result=_shell_result(command, returncode=1)
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    # Exit 1 means "no matches", not an error.
    assert projected.state.display.success is True
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    assert output.match_count == 0
    assert output.parsed_matches == []


def test_a_grep_error_is_a_failed_search() -> None:
    command = "grep -rn foo missing-dir"
    stderr = "grep: missing-dir: No such file or directory\n"
    projected = project_unified_history_entry(
        _effect(
            "bash",
            {"command": command},
            result=_shell_result(command, stderr=stderr, returncode=2),
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileSearchEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.success is False
    # The model still sees the grep error.
    assert projected.state.output_text == stderr


def test_a_bash_grep_parses_binary_file_matches_without_a_line() -> None:
    command = "grep -rn logo ."
    stdout = "Binary file assets/logo.png matches\n"
    projected = project_unified_history_entry(
        _effect(
            "bash", {"command": command}, result=_shell_result(command, stdout=stdout)
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    assert [(match.path, match.line) for match in output.parsed_matches] == [
        ("assets/logo.png", None)
    ]


def test_a_bash_grep_caps_the_parsed_matches() -> None:
    command = "grep -rn foo ."
    stdout = "".join(f"src/f{index}.ts:{index}:foo\n" for index in range(1, 300))
    projected = project_unified_history_entry(
        _effect(
            "bash", {"command": command}, result=_shell_result(command, stdout=stdout)
        )
    )

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.state, CompletedEffectState)
    output = FileSearchEffectOutput.model_validate(projected.state.output)
    assert output.match_count == 200
    assert output.was_truncated is True
    assert projected.state.display.suffix == "(truncated)"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('grep -rn "TODO" src/', ("TODO", "src/")),
        ("rg -n pattern .", ("pattern", ".")),
        ("rg -n pattern src/", ("pattern", "src/")),
        ("rg --line-number pattern .", ("pattern", ".")),
        ("rg --vimgrep pattern .", ("pattern", ".")),
        ("rg -nH pattern src/app.ts", ("pattern", "src/app.ts")),
        ("rg -n pattern src/app.ts src/other.ts", ("pattern", ".")),
        ("grep -rn foo .", ("foo", ".")),
        ("grep -Hn foo file.txt", ("foo", "file.txt")),
        ("/usr/bin/grep -rn foo src", ("foo", "src")),
        ("grep -rnm5 foo src", ("foo", "src")),
        ('grep -rn --include="*.ts" foo src', ("foo", "src")),
        ('grep -rn "foo|bar" src', ("foo|bar", "src")),
        ('grep -rn "foo$" .', ("foo$", ".")),
        ('grep -rn "a b" "my dir/"', ("a b", "my dir/")),
        ("grep -rn foo src tests", ("foo", ".")),
    ],
)
def test_parse_grep_invocation_recognizes_plain_invocations(
    command: str, expected: tuple[str, str]
) -> None:
    parsed = _parse_grep_invocation(command)
    assert parsed is not None
    assert (parsed.pattern, parsed.path) == expected


def test_parse_grep_invocation_tokenizes_a_command_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A history projected again tokenizes each shell command only once."""
    lexers = 0
    shlex_class = _unified_tool_projection.shlex.shlex

    def counting(*args: object, **kwargs: object) -> object:
        nonlocal lexers
        lexers += 1
        return shlex_class(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_unified_tool_projection.shlex, "shlex", counting)
    command = 'grep -rn "tokenized once" src/'

    parsed = [_parse_grep_invocation(command) for _ in range(3)]

    assert lexers <= 1
    assert parsed[0] == parsed[1] == parsed[2]


@pytest.mark.parametrize(
    "command",
    [
        "grep -n foo file.txt",
        "grep -rn foo . | head -5",
        "grep -rn foo",
        "grep -e foo -e bar src",
        "grep -rln foo src",
        "rg --no-line-number foo src",
        "rg pattern src",
        "rg -n pattern src",
        "rg -n pattern src/app.ts",
        "grep -rn -C1 foo src",
        "rg -n --context=1 pattern .",
        "grep -rn --after-context=2 foo src",
        "grep -rnv foo src",
        "grep -rn --invert-match foo src",
        "rg -nv pattern .",
        "rg -rn pattern .",
        "rg -r foo pattern .",
        "grep -rn foo > out.txt",
        "grep -rn foo -",
        'grep -rn "unbalanced src',
        "ls -la",
    ],
)
def test_parse_grep_invocation_rejects_ambiguous_invocations(command: str) -> None:
    assert _parse_grep_invocation(command) is None


@pytest.mark.parametrize(
    ("name", "arguments", "verb", "settled", "message"),
    [
        ("vibe.get_goal", {}, "Reading", "Read", "the goal"),
        (
            "vibe.create_goal",
            {"objective": "Write  a.txt\nthen check it"},
            "Setting",
            "Set",
            "goal: Write a.txt then check it",
        ),
        (
            "vibe.create_goal",
            {"objective": "word " * 60},
            "Setting",
            "Set",
            f"goal: {' '.join(['word'] * 60)}",
        ),
        (
            "vibe.update_goal",
            {"status": "complete"},
            "Completing",
            "Completed",
            "the goal",
        ),
        (
            "vibe.update_goal",
            {"status": "blocked"},
            "Marking",
            "Marked",
            "the goal blocked",
        ),
        ("vibe.update_goal", {"status": "paused"}, "Pausing", "Paused", "the goal"),
    ],
)
def test_goal_tool_calls_read_as_actions(name, arguments, verb, settled, message):
    """*Prepare*: A completed goal tool call, as the Harness reports it.
    *Do*: Project it.
    *Assert*: The header reads as an action on the goal, not the raw tool key.
    """
    # Prepare
    entry = _effect(name, arguments, result={"structured_content": {"goal": None}})

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert isinstance(projected, PublicEffectEntry)
    assert projected.detail.tool_name == name
    assert projected.detail.display.verb == verb
    assert projected.detail.display.settled_verb == settled
    assert projected.detail.display.message == message
    assert isinstance(projected.state, CompletedEffectState)
    assert projected.state.display.verb == settled
    assert projected.state.display.message == message


def test_an_unknown_goal_status_stays_generic():
    """*Prepare*: An update_goal call with a status this surface does not know.
    *Do*: Project it.
    *Assert*: The entry is left as the Harness reported it.
    """
    # Prepare
    entry = _effect("vibe.update_goal", {"status": "active"}, error="refused")

    # Do
    projected = project_unified_history_entry(entry)

    # Assert
    assert projected == entry


def test_projects_unwrapped_read_file_result_with_string_content() -> None:
    entry = _effect(
        "file_system.read_file",
        {"path": "src/main.py", "offset": 0, "limit": None},
        result={
            "path": "/workspace/src/main.py",
            "content": "hello\nworld\n",
            "file_size_bytes": 12,
            "returned_bytes": 12,
            "offset": 0,
            "lines_read": 2,
            "was_truncated": False,
        },
    )

    projected = project_unified_history_entry(entry)

    assert isinstance(projected, PublicEffectEntry)
    assert isinstance(projected.detail, FileReadEffectDetail)
    assert isinstance(projected.state, CompletedEffectState)
    assert FileReadEffectOutput.model_validate(projected.state.output) == (
        FileReadEffectOutput(
            file_path="/workspace/src/main.py",
            content="hello\nworld\n",
            num_lines=2,
            start_line=1,
            requested_offset=None,
            requested_limit=None,
            was_truncated=False,
        )
    )


def test_unwrapped_tool_result_envelope_hoists_meta() -> None:
    envelope = _unified_tool_projection._ToolResultEnvelope.model_validate({
        "path": "/workspace/note.txt",
        "content": "hello",
        "_meta": {"source": "target"},
    })

    assert envelope.structured_content["content"] == "hello"
    assert envelope.meta == {"source": "target"}
    assert envelope.content == []
