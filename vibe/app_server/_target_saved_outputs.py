"""Where a target Session saves a tool result too large to hand the model whole.

The policy and the file names are those of local Sessions, so the model reads one
receipt whichever runtime runs the Session.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import tempfile

from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime.tools.handler import FilesystemHandler

from vibe.app_server._large_output_limits import (
    LARGE_OUTPUT_MAX_TOKENS,
    LARGE_OUTPUT_VISIBLE_TOKENS,
)
from vibe.utils.platform import PRIVATE_DIRECTORY_MODE

_SAVED_FOLDER = "tool-results"
_FILE_MODE = 0o600


def target_large_output_policy() -> core_protocol.FilesystemLargeOutputPolicy:
    return core_protocol.FilesystemLargeOutputPolicy(
        max_output_tokens=LARGE_OUTPUT_MAX_TOKENS,
        model_visible_output_tokens=LARGE_OUTPUT_VISIBLE_TOKENS,
    )


def saved_outputs_dir(session_dir: Path) -> Path:
    return session_dir / _SAVED_FOLDER


class SessionSavedOutputs(FilesystemHandler):
    """Write the outputs the Harness Core saves into the Session's own folder.

    The Session's tools run on the same host, so the file the model is given is
    the record itself. The write is not the sandbox's ``write_file``, which
    refuses more than 64,000 bytes.
    """

    def __init__(self, session_dir: Path) -> None:
        self._session_dir = session_dir

    async def execute(self, action: core_protocol.FilesystemAction) -> str:
        operation = action.operation
        data = operation.content.encode()
        destination = self._destination(operation.workspace_path, data)
        await asyncio.to_thread(_write_once, destination, data)
        return str(destination)

    def _destination(self, workspace_path: str, data: bytes) -> Path:
        requested = Path(workspace_path)
        if requested.is_absolute():
            raise ValueError("filesystem write path must be relative")
        root = saved_outputs_dir(self._session_dir).resolve()
        destination = (self._session_dir.resolve() / requested).resolve()
        if not destination.is_relative_to(root):
            raise ValueError("filesystem write path must resolve under tool-results")
        return _content_addressed(destination, data)


def _content_addressed(path: Path, data: bytes) -> Path:
    """``path`` with a digest of ``data`` in its name, as local Sessions name it.

    Core names a saved output after the tool and the model's call ID, which a
    provider can reuse in a later turn while the earlier turn still points the
    model at its file. A digest keeps a different output out of that file, and
    a retried write of the same output lands on the same one.
    """
    digest = hashlib.sha256(data).hexdigest()[:16]
    return path.with_name(f"{path.stem}-{digest}{path.suffix}")


def _write_once(path: Path, data: bytes) -> None:
    """Save ``data`` at ``path`` owner-only, whole or not at all.

    A file of that name and size is taken for the same output saved before, which
    a reader may have open: it is left alone.
    """
    with suppress(OSError):
        if path.stat().st_size == len(data):
            return
    path.parent.mkdir(parents=True, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        Path(partial).chmod(_FILE_MODE)
        os.replace(partial, path)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise
