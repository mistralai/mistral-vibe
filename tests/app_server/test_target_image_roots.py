"""Where a target Session may read an image file from."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ImageContentBlock,
)
from mistralai_vibe_local_harness.vibe import SessionWorkspace
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_images import inline_image_files
from vibe.app_server._target_runtime_session import TargetRuntimeSession

_PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 8


def _image(path: Path) -> ImageContentBlock:
    return ImageContentBlock(uri=str(path), media_type="image/png")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "ws"
    folder.mkdir()
    (folder / "shot.png").write_bytes(_PNG)
    return folder


@pytest.mark.asyncio
async def test_a_file_in_a_root_is_inlined(workspace: Path) -> None:
    [block] = await inline_image_files([_image(workspace / "shot.png")], [workspace])

    assert cast(ImageContentBlock, block).uri == (
        "data:image/png;base64," + base64.b64encode(_PNG).decode()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", ["symlink-file", "symlink-dir", "dotdot", "sibling"])
async def test_a_file_that_escapes_the_roots_is_refused(
    tmp_path: Path, workspace: Path, escape: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(_PNG)
    (tmp_path / "ws-evil").mkdir()
    (tmp_path / "ws-evil" / "shot.png").write_bytes(_PNG)
    match escape:
        case "symlink-file":
            (workspace / "link.png").symlink_to(outside / "secret.png")
            path = workspace / "link.png"
        case "symlink-dir":
            (workspace / "dir").symlink_to(outside)
            path = workspace / "dir" / "secret.png"
        case "dotdot":
            path = workspace / ".." / "outside" / "secret.png"
        case _:
            path = tmp_path / "ws-evil" / "shot.png"

    with pytest.raises(SessionBackendError, match="outside the workspace"):
        await inline_image_files([_image(path)], [workspace])


@pytest.mark.asyncio
async def test_a_file_that_grows_past_the_limit_while_read_is_refused(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _target_images

    big = workspace / "big.png"
    big.write_bytes(b"x" * (_target_images.MAX_IMAGE_BYTES + 1))
    monkeypatch.setattr(_target_images, "_checked_media_type", lambda *_: "image/png")

    with pytest.raises(SessionBackendError, match="too large|larger|MB"):
        await inline_image_files([_image(big)], [workspace])


def _session(tmp_path: Path, workspace: Path) -> TargetRuntimeSession:
    session = object.__new__(TargetRuntimeSession)
    session._attachments_root = tmp_path / "sessions" / "s1" / "attachments"
    session._workspace = SessionWorkspace(
        cwd=workspace, roots=(workspace, tmp_path / "access")
    )
    session._widened_roots = ()
    return session


def test_the_image_roots_are_the_workspace_roots_the_widened_roots_and_the_attachments(
    tmp_path: Path, workspace: Path
) -> None:
    session = _session(tmp_path, workspace)

    roots = session.image_source_roots

    assert workspace in roots
    assert tmp_path / "access" in roots
    assert tmp_path / "sessions" / "s1" / "attachments" in roots


@pytest.mark.asyncio
async def test_a_widened_root_joins_the_image_roots_and_a_move_replaces_them(
    tmp_path: Path, workspace: Path
) -> None:
    session = _session(tmp_path, workspace)
    cache = tmp_path / "desktop-cache"
    await session.widen_workspace((cache,))
    assert cache in session.image_source_roots

    moved = tmp_path / "worktree"
    # Relocation folds carried widened roots into the new derivation's workspace.
    derivation = SimpleNamespace(
        adapter_config=SimpleNamespace(
            workspace=SimpleNamespace(roots=(moved, tmp_path / "access", cache))
        ),
        session_config=None,
    )

    session.moved_to(str(moved), cast(Any, None), cast(Any, derivation))
    roots = session.image_source_roots

    assert cache in roots
    assert moved in roots
    assert workspace not in roots
    assert session.widened_roots == ()


@pytest.mark.asyncio
async def test_a_worktree_entered_during_a_turn_drops_the_left_checkout(
    tmp_path: Path, workspace: Path
) -> None:
    session = _session(tmp_path, workspace)
    inside = workspace / "build"
    cache = tmp_path / "desktop-cache"
    await session.widen_workspace((inside, cache))
    worktree = tmp_path / "worktree"
    entered = SessionWorkspace(cwd=worktree, roots=(worktree, tmp_path / "access"))

    undo = session.entered(
        entered, keep_widened=lambda root: not root.is_relative_to(workspace)
    )
    roots = session.image_source_roots

    assert worktree in roots
    assert tmp_path / "access" in roots
    assert cache in roots
    assert workspace not in roots
    assert inside not in roots
    undo()
    assert workspace in session.image_source_roots
    assert inside in session.image_source_roots
