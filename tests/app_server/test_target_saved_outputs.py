"""Where a target Session writes the outputs the Harness Core saves."""

from __future__ import annotations

import hashlib
from pathlib import Path
import stat
import sys

from mistralai.vibe.harness.core import protocol as core_protocol
import pytest

from vibe.app_server._large_output_limits import (
    LARGE_OUTPUT_MAX_TOKENS,
    LARGE_OUTPUT_VISIBLE_TOKENS,
)
from vibe.app_server._target_saved_outputs import (
    SessionSavedOutputs,
    target_large_output_policy,
)


def _write(path: str, content: str) -> core_protocol.FilesystemAction:
    return core_protocol.FilesystemAction(
        action_id="a1",
        turn_id="t1",
        operation=core_protocol.FilesystemWriteOperation(
            workspace_path=path, content=content
        ),
    )


@pytest.mark.asyncio
async def test_the_name_holds_a_digest_of_the_saved_text(tmp_path: Path) -> None:
    """*Prepare*: An output Core asks to save as ``tool-results/bash-call.json``.
    *Do*: Write it.
    *Assert*: The file is named after the tool, the call and a digest of the
    text, and holds the text. The 200 KB contract test pins the name to local's.
    """
    # Prepare
    content = "x" * 300_000
    handler = SessionSavedOutputs(tmp_path)

    # Do
    model_path = await handler.execute(_write("tool-results/bash-call.json", content))

    # Assert
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    expected = tmp_path.resolve() / "tool-results" / f"bash-call-{digest}.json"
    assert Path(model_path) == expected
    assert expected.read_text(encoding="utf-8") == content


@pytest.mark.asyncio
async def test_the_text_is_saved_verbatim_with_its_line_endings(tmp_path: Path) -> None:
    """*Prepare*: An output with Windows line endings.
    *Do*: Write it.
    *Assert*: The file holds the same bytes, on every platform.
    """
    # Prepare
    content = "one\r\ntwo\nthree\r\n"

    # Do
    model_path = await SessionSavedOutputs(tmp_path).execute(
        _write("tool-results/o.json", content)
    )

    # Assert
    assert Path(model_path).read_bytes() == content.encode()


@pytest.mark.asyncio
async def test_the_same_output_saved_twice_leaves_the_file_alone(
    tmp_path: Path,
) -> None:
    """*Prepare*: An output already saved.
    *Do*: Save it again.
    *Assert*: The file is the same one, not replaced.
    """
    handler = SessionSavedOutputs(tmp_path)
    path = Path(await handler.execute(_write("tool-results/o.json", "same")))
    before = path.stat().st_ino

    again = Path(await handler.execute(_write("tool-results/o.json", "same")))

    assert (again, again.stat().st_ino) == (path, before)


@pytest.mark.asyncio
async def test_a_short_file_under_the_name_is_replaced_by_the_whole_output(
    tmp_path: Path,
) -> None:
    """*Prepare*: A file of the output's name that holds only its start.
    *Do*: Save the output.
    *Assert*: The file holds the whole output.
    """
    handler = SessionSavedOutputs(tmp_path)
    path = Path(await handler.execute(_write("tool-results/o.json", "whole output")))
    path.write_text("whole")

    await handler.execute(_write("tool-results/o.json", "whole output"))

    assert path.read_text() == "whole output"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "../outside.json",
        "tool-results/../outside.json",
        "target/session.json",
        "o.json",
    ],
)
async def test_a_path_outside_tool_results_is_refused(
    tmp_path: Path, path: str
) -> None:
    """*Prepare*: A write whose path leaves the Session's ``tool-results`` folder.
    *Do*: Write it.
    *Assert*: It is refused and nothing is written.
    """
    # Do
    with pytest.raises(ValueError, match="tool-results"):
        await SessionSavedOutputs(tmp_path / "session").execute(_write(path, "x"))

    # Assert
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.asyncio
async def test_an_absolute_path_is_refused(tmp_path: Path) -> None:
    """*Do*: Write to an absolute path.
    *Assert*: It is refused.
    """
    absolute = str(tmp_path / "tool-results" / "o.json")

    with pytest.raises(ValueError, match="relative"):
        await SessionSavedOutputs(tmp_path).execute(_write(absolute, "x"))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
async def test_the_file_and_its_folder_are_owner_only(tmp_path: Path) -> None:
    """*Do*: Save an output.
    *Assert*: The folder is ``0700`` and the file ``0600``, with no temporary
    file left beside it.
    """
    model_path = Path(
        await SessionSavedOutputs(tmp_path).execute(_write("tool-results/o.json", "x"))
    )

    assert stat.S_IMODE(model_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(model_path.parent.stat().st_mode) == 0o700
    assert list(model_path.parent.iterdir()) == [model_path]


@pytest.mark.asyncio
async def test_a_failed_write_leaves_no_temporary_file(tmp_path: Path) -> None:
    """*Prepare*: A folder whose name is taken by a file.
    *Do*: Save an output.
    *Assert*: The write fails and nothing else appears in the Session folder.
    """
    (tmp_path / "tool-results").write_text("")

    with pytest.raises(OSError):
        await SessionSavedOutputs(tmp_path).execute(_write("tool-results/o.json", "x"))

    assert list(tmp_path.iterdir()) == [tmp_path / "tool-results"]


def test_the_policy_is_the_one_local_sessions_use() -> None:
    """*Assert*: 4,000 tokens before saving, 2,000 shown, as local Sessions."""
    assert target_large_output_policy() == core_protocol.FilesystemLargeOutputPolicy(
        max_output_tokens=LARGE_OUTPUT_MAX_TOKENS,
        model_visible_output_tokens=LARGE_OUTPUT_VISIBLE_TOKENS,
    )
    assert (LARGE_OUTPUT_MAX_TOKENS, LARGE_OUTPUT_VISIBLE_TOKENS) == (4_000, 2_000)
