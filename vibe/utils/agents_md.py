"""What the host and the sandbox lookups of subdirectory AGENTS.md docs share."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from vibe.utils.io import decode_file_start

if TYPE_CHECKING:
    from mistralai.vibe.harness._project_instructions import FoundFile


class AgentsMdDoc(NamedTuple):
    """A subdirectory AGENTS.md: its directory, the text the model reads, and
    the file as read, to tell whether the budget let all of it be shown.
    """

    directory: Path
    text: str
    file: FoundFile


class AgentsMdLookupError(RuntimeError):
    """A sandbox lookup that ran and failed: it exited with an error, such as
    in a sandbox without ``base64``, or printed what is not a whole lookup's
    output. A failure of its own kind, apart from a sandbox that is gone or a
    lookup that timed out.
    """


def agents_md_text(file: FoundFile) -> str:
    """The text the model reads for ``file``, decoded as Vibe decodes a file.

    A whole file as ``decode_safe`` decodes it; the start of a cut one in the
    encoding its byte-order mark names, else UTF-8. Empty when the text shown
    is blank space only.
    """
    # Imported here, as in the harness files manager: importing Vibe's config
    # must not import the ``mistralai`` package.
    from mistralai.vibe.harness._project_instructions import file_text

    return file_text(
        file, decode=partial(decode_file_start, whole=file.shown == file.size)
    )
