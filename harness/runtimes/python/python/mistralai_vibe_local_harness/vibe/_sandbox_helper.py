"""Workspace file and shell operations shared by every place a tool can run.

The local adapter calls these functions in its own process. A Sandbox Adapter
runs this file as a script under the sandbox's interpreter, so the file must
stay self-contained: standard library only, no imports from this package, and
syntax that Python 3.9 still accepts.

As a script it takes ``<operation> --request-base64 <payload>``, where the
payload is zlib-compressed JSON encoded as URL-safe base64, or
``<operation> --request-file <path>`` for a payload too large for one argument,
streamed into a file the helper deletes once read. It prints one JSON object:
``{"ok": true, "result": ...}`` or ``{"ok": false, "error": ...}``.

The ``process`` operation talks to a per-Session process server, which this
file also runs, detached, as ``process-server --session-id <id>``. The server
owns a Session's background processes so they outlive the helper call that
started them; later calls find it through a private state directory.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import codecs
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import IO, Any, Literal, NamedTuple, Protocol
import zlib

SNIFF_BYTES = 4_096
_FIRST_PRINTABLE = 0x20
_DEL = 0x7F
_C1_CONTROL_END = 0x9F
DEFAULT_LINE_LIMIT = 2_000
MAX_READ_BYTES = 64_000
"""The most bytes one ``read_file`` returns: the Agents SDK's ``MAX_FILE_BYTES``.

Bytes are counted once JSON-escaped, as the model receives them.
"""
MAX_COUNTED_FILE_BYTES = 32 * 1_024 * 1_024
"""The largest file ``read_file`` reads to the end to count its lines."""
MAX_DIRECTORY_ENTRIES = 500
"""The most entries one ``read_file`` of a directory lists."""
MAX_ENCODED_IMAGE_BYTES = 10 * 1_024 * 1_024
"""The largest base64-encoded image a provider accepts."""
MAX_IMAGE_BYTES = MAX_ENCODED_IMAGE_BYTES * 3 // 4
"""The largest image ``read_file`` returns: base64 grows it by 4/3."""
MAX_WRITE_BYTES = 64_000
MAX_WRITE_PREVIOUS_CONTENT_BYTES = 64_000
MAX_EDIT_FILE_SIZE_BYTES = 512 * 1_024 * 1_024
MAX_NEWLINE_SNIFF_BYTES = 1_024 * 1_024
# Bounds on choosing a new file's line ending, so a write stays cheap in a
# large repository.
_GIT_ATTRIBUTE_TIMEOUT_SECONDS = 5
_GIT_EOL_NEWLINES = {"crlf": "\r\n", "lf": "\n"}
_MAX_NEIGHBOR_ENTRIES = 2_000
_MAX_NEIGHBOR_FILES = 8
_MAX_NEIGHBOR_PARENTS = 3
_LINE_ENDING = re.compile(r"\r\n|\n|\r")
MAX_OUTPUT_BYTES = 512 * 1_024
"""The most of one output stream a command's result carries whole. Past it,
the result keeps the stream's first and last ``MAX_OUTPUT_BYTES // 2`` bytes."""
OUTPUT_HEAD_BYTES = MAX_OUTPUT_BYTES // 2
OUTPUT_TAIL_BYTES = MAX_OUTPUT_BYTES - OUTPUT_HEAD_BYTES
_OUTPUT_DRAIN_SECONDS = 2.0
LOGIN_ENV_TIMEOUT_SECONDS = 10.0
"""How long a shell's login profile may take to run before commands run without
what it sets. It is read once per session, ahead of the first command and
outside that command's own timeout, and again when one of its files changes.

The workflow Runtime reads login profiles the same way, in its own package; the
limit, the size cap, the capture command, the snapshot scripts, the snapshot
file and its source line, the profile files, the merge order and the failure
message must stay the same in both (ADR 0026)."""
COMMAND_OOM_SCORE_ADJ = 1_000
"""The ``oom_score_adj`` each command takes on Linux: the most a process can
have, so under memory pressure the kernel kills a runaway command before the
helper, the process server or the Host that started it."""
LOGIN_ENV_MAX_BYTES = 4 * 1_024 * 1_024
"""The most a login profile's capture may print before it counts as failed."""
_EDIT_HINT_MAX_LINES = 8
_EDIT_HINT_MAX_CHARS = 400
_EDIT_HINT_MAX_MATCH_LINES = 5
_EDIT_HINT_MIN_SIMILARITY = 0.6
# The closest-match search reads the file twice in one pass; above this many
# characters it is skipped, so a miss in a huge file still fails fast.
_EDIT_HINT_MAX_SCANNED_CHARS = 2_000_000
_REREAD_HINT = "read the file again and copy old_string exactly"
_EDIT_HINT_RERANKED_WINDOWS = 5
_EDIT_HINT_PIECE_CHARS = 3
_EDIT_HINT_SHIFTED_LINE_WEIGHT = 0.9
SESSION_DIRECTORY_PREFIX = "mistralai-vibe-session-"
TOOL_RESULTS_DIRECTORY = "tool-results"
_POSIX_SHELL_NAMES = ("zsh", "bash", "sh")
_POSIX_SHELL_PATHS = (
    "/bin/zsh",
    "/usr/bin/zsh",
    "/bin/bash",
    "/usr/bin/bash",
    "/bin/sh",
    "/usr/bin/sh",
)


FileToolName = Literal["read_file", "write_file", "edit"]
"""The file tools the helper runs."""

FILE_TOOL_PATH_KEYS: dict[FileToolName, str] = {
    "read_file": "path",
    "write_file": "path",
    "edit": "file_path",
}
"""The argument naming each file tool's target path."""


class ShellNotFoundError(LookupError):
    """No usable shell: the configured one is not executable, or none exists."""


# Paths


def normalize_windows_drive_path(path: str) -> str:
    """Spell a Git Bash drive path (``/c/Users``) as ``C:/Users``."""
    match = re.fullmatch(r"/([A-Za-z])(?:[/\\](.*))?", path)
    if match is None:
        return path
    suffix = match.group(2)
    return f"{match.group(1).upper()}:/{suffix or ''}"


def resolve_path(
    raw_path: str, *, cwd: str, roots: Sequence[str], roots_are_a_boundary: bool
) -> Path:
    """Resolve a model-supplied path against ``cwd`` and confine it to ``roots``.

    ``roots_are_a_boundary`` is False when the caller already lets commands
    read past the roots, so refusing here would only pick which tool is used.
    """
    if not raw_path.strip():
        raise ValueError("Path cannot be empty")
    if os.name == "nt":
        # Windows would anchor ``/c/Users`` to the current drive: ``C:\c\Users``.
        raw_path = normalize_windows_drive_path(raw_path)
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = Path(cwd) / path
    resolved = path.resolve()
    if not roots_are_a_boundary:
        return resolved
    resolved_roots = tuple(Path(root).expanduser().resolve() for root in roots)
    if not any(resolved.is_relative_to(root) for root in resolved_roots):
        raise ValueError(f"Path is outside the workspace: {resolved}")
    return resolved


# File tools


def read_file(
    path: Path, *, offset: int = 0, limit: int | None
) -> tuple[dict[str, Any], dict[str, str] | None]:
    """Read a text file window, trying each supported encoding in turn.

    ``was_truncated`` means the file has more past what was returned, and
    ``next_offset`` is where to read on, None once the window reached the end.
    An offset past the last line is an error, not an empty window. A directory
    reads as its listing; see :func:`_read_directory`.

    A PNG, JPEG, GIF or WebP file reads as the image itself: see
    :func:`_read_image`. The second value is that image, None for text. Any
    other file with a NUL byte in its start is binary and is refused. Control
    characters alone do not refuse a read, so a log with terminal colours
    still reads.
    """
    if _is_directory(path):
        return _read_directory(path, offset=offset, limit=limit), None
    handle, status = _open_file(path)
    with handle:
        file_size_bytes = status.st_size
        raw_prefix = handle.read(SNIFF_BYTES)
        mime_type = _image_mime_type(raw_prefix)
        if mime_type is not None:
            return _read_image(path, handle, raw_prefix, mime_type=mime_type)
    for encoding in _candidate_encodings(raw_prefix):
        if _has_binary_nul(raw_prefix, encoding):
            raise ValueError(f"Binary files are not supported: {path}")
        try:
            resolved_offset = _resolve_read_offset(
                path, encoding=encoding, offset=offset
            )
            window = _read_content(
                path,
                encoding=encoding,
                offset=resolved_offset,
                limit=limit,
                count_lines=file_size_bytes <= MAX_COUNTED_FILE_BYTES,
            )
        except UnicodeDecodeError:
            continue
        content = window.content
        return {
            "path": str(path),
            "content": content,
            "file_size_bytes": file_size_bytes,
            "returned_bytes": len(content.encode("utf-8")),
            "offset": resolved_offset,
            "lines_read": len(content.splitlines()),
            "total_lines": window.total_lines,
            "next_offset": window.next_offset,
            "was_truncated": window.next_offset is not None or window.line_cut,
        }, None
    raise ValueError(f"Could not decode text file with supported encodings: {path}")


def _image_mime_type(raw: bytes) -> str | None:
    """The image type ``raw``, a file's first bytes, starts with, if any."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_too_large_message(size: int) -> str:
    return (
        f"image too large ({size} bytes; max {MAX_IMAGE_BYTES / 1_048_576:.1f} MiB, "
        f"so it fits the provider's {MAX_ENCODED_IMAGE_BYTES // 1_048_576} MiB "
        "limit once base64-encoded). Resize or crop it, then use the smaller copy"
    )


# GIF block layout: the header and logical screen end at byte 13; then image
# descriptors and extensions follow, each starting with its introducer byte.
_GIF_SCREEN_END = 13
_GIF_IMAGE = 0x2C
_GIF_EXTENSION = 0x21
_GIF_TRAILER = 0x3B
ANIMATED_GIF_MESSAGE = (
    "animated GIFs are not supported by the model; use one frame as a PNG or JPEG"
)


def is_animated_gif(data: bytes) -> bool:
    """Whether ``data`` is a GIF with more than one frame, which the model refuses."""
    if not data.startswith((b"GIF87a", b"GIF89a")) or len(data) < _GIF_SCREEN_END:
        return False
    pos = _GIF_SCREEN_END
    if data[10] & 0x80:  # global color table
        pos += 3 << ((data[10] & 7) + 1)
    frames = 0
    while pos < len(data):
        if data[pos] == _GIF_IMAGE:
            frames += 1
            if frames > 1:
                return True
            if pos + 10 > len(data):
                return False
            flags = data[pos + 9]
            pos += 10
            if flags & 0x80:  # local color table
                pos += 3 << ((flags & 7) + 1)
            pos += 1  # LZW minimum code size
        elif data[pos] == _GIF_EXTENSION:  # introducer, then label
            pos += 2
        elif data[pos] == _GIF_TRAILER:
            return False
        else:  # stray byte between blocks: skip it, as decoders do
            pos += 1
            continue
        while pos < len(data) and data[pos]:  # data sub-blocks
            pos += data[pos] + 1
        pos += 1
    return False


def _read_image(
    path: Path, handle: IO[bytes], raw_prefix: bytes, *, mime_type: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Read a whole image, past the ``raw_prefix`` already read from ``handle``.

    The result describes the image and carries none of its bytes: a program
    receives only that. The image goes beside it, base64 encoded, for the model.
    """
    data = raw_prefix + handle.read(MAX_IMAGE_BYTES + 1 - len(raw_prefix))
    if len(data) > MAX_IMAGE_BYTES:
        size = max(len(data), os.fstat(handle.fileno()).st_size)
        raise ValueError(f"{path}: {image_too_large_message(size)}")
    if is_animated_gif(data):
        raise ValueError(f"{path}: {ANIMATED_GIF_MESSAGE}")
    return {
        "path": str(path),
        "content": f"Image file ({mime_type}, {len(data)} bytes).",
        "file_size_bytes": len(data),
        "returned_bytes": 0,
        "offset": 0,
        "lines_read": 0,
        "total_lines": None,
        "next_offset": None,
        "was_truncated": False,
    }, {"data": base64.b64encode(data).decode("ascii"), "mime_type": mime_type}


def _is_directory(path: Path) -> bool:
    """Whether ``path`` itself, not a link standing there, is a directory."""
    try:
        return stat.S_ISDIR(os.stat(path, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _read_directory(path: Path, *, offset: int, limit: int | None) -> dict[str, Any]:
    """List a directory's entries, sorted, one per line, ``/`` after directories.

    Windowed like a file read, one entry per line, at most
    ``MAX_DIRECTORY_ENTRIES`` entries and ``MAX_READ_BYTES`` bytes at a time.
    ``file_size_bytes`` is the size of the whole listing.
    """
    lines = [entry + "\n" for entry in _directory_entries(path)]
    if offset == -1:
        offset = max(len(lines) - 1, 0)
    elif offset < 0:
        raise ValueError(
            "offset must be greater than or equal to 0, or -1 to read the last line"
        )
    if offset > 0 and offset >= len(lines):
        raise ValueError(_past_listing_end_message(offset, len(lines)))
    cap = MAX_DIRECTORY_ENTRIES if limit is None else min(limit, MAX_DIRECTORY_ENTRIES)
    parts: list[str] = []
    model_bytes = 0
    for line in lines[offset : offset + cap]:
        line_bytes = _model_bytes(line)
        if parts and model_bytes + line_bytes > MAX_READ_BYTES:
            break
        parts.append(line)
        model_bytes += line_bytes
    end = offset + len(parts)
    next_offset = end if end < len(lines) else None
    content = "".join(parts)
    return {
        "path": str(path),
        "content": content,
        "file_size_bytes": sum(len(line.encode("utf-8")) for line in lines),
        "returned_bytes": len(content.encode("utf-8")),
        "offset": offset,
        "lines_read": len(parts),
        "total_lines": len(lines),
        "next_offset": next_offset,
        "was_truncated": next_offset is not None,
    }


def _directory_entries(path: Path) -> list[str]:
    """Entry names, sorted, with ``/`` after each directory.

    Opened without following a link swapped in at ``path`` since it was
    checked, where the platform can list an open directory.
    """
    if os.scandir in os.supports_fd:
        flags = os.O_RDONLY | _NO_FOLLOW | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(path, flags)
        try:
            with os.scandir(fd) as entries:
                return sorted(_entry_line(entry) for entry in entries)
        finally:
            os.close(fd)
    with os.scandir(path) as entries:
        return sorted(_entry_line(entry) for entry in entries)


def _entry_line(entry: os.DirEntry[str]) -> str:
    # A name is any bytes but "/" and NUL: keep each on its own line, and
    # bytes that are not UTF-8 visible but harmless.
    name = os.fsencode(entry.name).decode("utf-8", errors="replace")
    name = name.replace("\r", "?").replace("\n", "?")
    try:
        is_directory = entry.is_dir()
    except OSError:
        is_directory = False
    return name + "/" if is_directory else name


def _past_listing_end_message(offset: int, entries: int) -> str:
    if entries == 0:
        return f"offset {offset} is past the end of the listing: the directory is empty"
    return (
        f"offset {offset} is past the end of the listing: the directory has"
        f" {entries} entries, so the last offset is {entries - 1}"
    )


def write_file(
    path: Path, content: str, *, sandbox: bool = False, workspace: Path | None = None
) -> tuple[dict[str, Any], str | None]:
    """Write ``content`` atomically; also return the text it replaced, if small.

    Every ``\\n``, ``\\r\\n`` and ``\\r`` in ``content`` is a line break, and the
    file is written with one line ending: the replaced file's dominant one, or
    :func:`new_file_newline` for a new file or one without a line break.
    """
    if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError(f"Content exceeds {MAX_WRITE_BYTES} bytes limit")
    if path.exists() and path.is_dir():
        raise ValueError(f"Path is a directory, not a file: {path}")

    file_existed = path.exists()
    previous_content = _replaced_content(path) if file_existed else None
    newline = (_existing_newline(path) if file_existed else None) or new_file_newline(
        path, sandbox=sandbox, workspace=workspace
    )
    content = _from_lf(_to_lf(content), newline)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(path, content, "utf-8", new_file_mode=0o666)
    result = {
        "path": str(path),
        "bytes_written": len(content.encode("utf-8")),
        "file_existed": file_existed,
    }
    return result, previous_content


def edit(
    path: Path,
    old_string: str,
    new_string: str,
    *,
    replace_all: bool = False,
    sandbox: bool = False,
    workspace: Path | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
    """Replace ``old_string`` with ``new_string``; return the result, line
    previews and the text the edit replaced.

    The strings and the file match with their line endings normalized to
    ``\\n``, so an edit written with either ``\\n`` or ``\\r\\n`` edits a CRLF
    file. Only the replaced passages are rewritten, with the line endings
    :func:`_replace_passages` picks; a file without a line break falls back
    to :func:`new_file_newline`.
    """
    handle, status = _open_file(path)
    with handle:
        if status.st_size > MAX_EDIT_FILE_SIZE_BYTES:
            raise ValueError(
                f"File exceeds {MAX_EDIT_FILE_SIZE_BYTES} byte edit limit: {path}"
            )
        raw = handle.read()
    decoded, encoding = _decode_editable_text(raw, path)
    previews: list[dict[str, Any]] = []
    warnings: list[str] = []

    updated, lines_changed = _replace(
        decoded,
        old_string,
        new_string,
        replace_all,
        path,
        previews,
        default_newline=lambda: (
            _dominant_newline(decoded)
            or new_file_newline(path, sandbox=sandbox, workspace=workspace)
        ),
    )

    if updated == decoded:
        warnings.append("the edit leaves the file unchanged")
    else:
        _atomic_write_text(path, updated, encoding, new_file_mode=0o666)

    result = {"file": str(path), "lines_changed": lines_changed, "warnings": warnings}
    # Carried text is exact only when re-encoding it as UTF-8 reproduces the
    # file's bytes and it fits the cap, so other codecs carry nothing.
    # utf-8-sig strips the BOM on decode; keep it so the carried text still
    # re-encodes to the file's exact bytes. The text is the decoded file, not
    # its LF form, so it keeps the file's line endings.
    if len(raw) > MAX_WRITE_PREVIOUS_CONTENT_BYTES:
        previous_content = None
    elif encoding == "utf-8":
        previous_content = decoded
    elif encoding == "utf-8-sig":
        previous_content = "\ufeff" + decoded
    else:
        previous_content = None
    return result, previews, previous_content


def _replace(
    original: str,
    old_string: str,
    new_string: str,
    replace_all: bool,
    path: Path,
    previews: list[dict[str, Any]],
    *,
    default_newline: Callable[[], str],
) -> tuple[str, int]:
    if not old_string.removesuffix("\r"):
        raise ValueError("old_string cannot be empty")
    old_str, new_str = _edit_strings_to_lf(old_string, new_string)
    if old_str == new_str:
        raise ValueError("old_string and new_string must differ")
    text = _to_lf(original)
    matches = text.count(old_str)
    if matches == 0:
        raise ValueError(_not_found_message(text, old_str, path))
    if matches > 1 and not replace_all:
        raise ValueError(_not_unique_message(text, old_str, path, matches))

    replacement_count = matches if replace_all else 1
    updated, passages = _replace_passages(
        original, old_str, new_str, replacement_count, default_newline
    )
    old_line_count = len(old_str.splitlines())
    new_line_count = len(new_str.splitlines())
    line_delta = 0
    for match_start, (passage, replacement) in zip(
        _find_matches(text, old_str, limit=replacement_count), passages, strict=True
    ):
        old_start_line = text.count("\n", 0, match_start) + 1
        # Previews carry the lines as written, so a reader that splices them
        # back into the file restores its own line endings.
        previews.append({
            "old_start_line": old_start_line,
            "new_start_line": old_start_line + line_delta,
            "old_lines": passage.splitlines(keepends=True),
            "new_lines": replacement.splitlines(keepends=True),
        })
        line_delta += new_line_count - old_line_count
    lines_changed = max(old_line_count, new_line_count) * replacement_count
    return updated, lines_changed


def _replace_passages(
    original: str, old: str, new: str, count: int, default_newline: Callable[[], str]
) -> tuple[str, list[tuple[str, str]]]:
    """Replace the first ``count`` matches of ``old`` in ``original``, leaving
    every other byte as it was.

    ``old`` and ``new`` use ``\\n`` line breaks, and match ``original`` with its
    line endings read as ``\\n``. Each replacement takes the dominant line
    ending of the passage it replaces, else the line ending of the line that
    passage ends on, else ``default_newline()``. Returns the new text and each
    (replaced passage, replacement) pair, both as written.
    """
    text = _to_lf(original)
    positions = _OriginalPositions(original)
    pieces: list[str] = []
    passages: list[tuple[str, int]] = []
    cursor = 0
    search = 0
    for _ in range(count):
        start = text.find(old, search)
        if start < 0:
            break
        search = start + len(old)
        passage_start = positions.at(start)
        passage_end = positions.at(search)
        passage = original[passage_start:passage_end]
        line_end = _LINE_ENDING.search(original, passage_end)
        newline = (
            _dominant_newline(passage)
            or (line_end.group() if line_end is not None else None)
            or default_newline()
        )
        pieces += [original[cursor:passage_start], _from_lf(new, newline)]
        passages.append((passage, len(pieces) - 1))
        cursor = passage_end
    pieces.append(original[cursor:])
    _keep_line_breaks_apart(pieces)
    return "".join(pieces), [(passage, pieces[index]) for passage, index in passages]


def _keep_line_breaks_apart(pieces: list[str]) -> None:
    """Make a CR that ends a piece a CRLF when the next piece starts with LF.

    A lone CR next to an LF would otherwise read as one CRLF line break
    instead of two line breaks.
    """
    previous: int | None = None
    for index, piece in enumerate(pieces):
        if not piece:
            continue
        if (
            previous is not None
            and pieces[previous].endswith("\r")
            and piece.startswith("\n")
        ):
            pieces[previous] += "\n"
        previous = index


class _OriginalPositions:
    """Maps positions in ``_to_lf(original)`` back to ``original``, for
    positions that never decrease.

    Only a CRLF changes length when read as LF, so a position moves by the
    CRLFs before it.
    """

    def __init__(self, original: str) -> None:
        self._original = original
        self._next_crlf = original.find("\r\n")
        self._crlfs_before = 0

    def at(self, position: int) -> int:
        # A CRLF whose LF form sits before ``position`` shifts it by one.
        while self._next_crlf >= 0 and self._next_crlf - self._crlfs_before < position:
            self._crlfs_before += 1
            self._next_crlf = self._original.find("\r\n", self._next_crlf + 2)
        return position + self._crlfs_before


def _not_found_message(text: str, old_str: str, path: Path) -> str:
    # Texts over the scanned-size limit get the reread hint before they are
    # split into lines or normalized, so a failed edit on a huge file makes no
    # copies of it.
    if len(text) + len(old_str) > _EDIT_HINT_MAX_SCANNED_CHARS:
        return f"old_string not found in {path}; {_REREAD_HINT}"
    # Lines end at "\n" only, as in the edit previews and match line numbers.
    hint, _ = _missing_old_str_hint(_lf_lines(text), _lf_lines(old_str) or [""])
    return f"old_string not found in {path}; {hint}"


def _lf_lines(text: str) -> list[str]:
    lines = [f"{line}\n" for line in text.split("\n")]
    lines[-1] = lines[-1][:-1]
    return lines if lines[-1] else lines[:-1]


def _not_unique_message(text: str, old_str: str, path: Path, matches: int) -> str:
    starts = _find_matches(text, old_str, limit=_EDIT_HINT_MAX_MATCH_LINES)
    lines = ", ".join(str(text.count("\n", 0, start) + 1) for start in starts)
    if matches > len(starts):
        lines += f" and {matches - len(starts)} more"
    return (
        f"old_string is not unique; found {matches} matches in {path} "
        f"at lines {lines}. Add surrounding lines to old_string to pick one, or set "
        "replace_all to replace every match"
    )


def _missing_old_str_hint(
    lines: list[str], wanted: list[str]
) -> tuple[str, int | None]:
    """Say where the text ``wanted`` was probably meant to match is in ``lines``.

    Both take whole lines with their line breaks. Returns the hint and the
    1-based line it points at, if any: lines equal to ``wanted`` but for
    whitespace, else the most similar region, if it is at least
    60% similar. The Vibe CLI and agents_sdk sandbox helpers carry this same
    code, so the model sees the same hint on both hosts.
    """
    match = _whitespace_insensitive_match(lines, wanted)
    if match is not None:
        start, count = match
        snippet = _edit_hint_snippet(lines[start - 1 : start - 1 + count])
        return (
            f"the text at line {start} differs from it only in whitespace or "
            f"indentation. Copy it exactly, including indentation:\n{snippet}",
            start,
        )
    closest = _closest_match(lines, wanted)
    if closest is None:
        return _REREAD_HINT, None
    start, count, similarity = closest
    snippet = _edit_hint_snippet(lines[start - 1 : start - 1 + count])
    # Capped at 99%, so a region that differs never reads as 100% similar.
    percent = min(round(similarity * 100), 99)
    return (
        f"the closest match ({percent}% similar) starts at line {start}:\n{snippet}",
        start,
    )


def _whitespace_insensitive_match(
    lines: list[str], wanted: list[str]
) -> tuple[int, int] | None:
    """Return the line where ``wanted`` matches whole lines once whitespace
    runs are collapsed and every line is stripped, and how many lines it spans.
    """
    needle = [" ".join(line.split()) for line in wanted]
    while needle and not needle[0]:
        needle.pop(0)
    while needle and not needle[-1]:
        needle.pop()
    if not needle:
        return None
    # Both ends are newlines, so the match covers whole lines only.
    haystack = "\n" + "\n".join(" ".join(line.split()) for line in lines) + "\n"
    found = haystack.find("\n" + "\n".join(needle) + "\n")
    if found < 0:
        return None
    return haystack.count("\n", 0, found) + 1, len(needle)


def _closest_match(
    lines: list[str], wanted: list[str]
) -> tuple[int, int, float] | None:
    """Return the start line, line count and similarity of the region most
    like ``wanted``, if any reaches the similarity floor.

    Similarity counts shared three-character pieces of the stripped lines, so
    indentation does not matter. One pass slides the window over the file,
    adding the line that enters and removing the line that leaves, so the cost
    grows with the file's length only. The few best windows are then ranked
    again with each line compared to its counterpart (or, at a discount, the
    line next to it), which settles windows that differ by one line. The region
    also takes in the lines that the first and last lines of ``wanted`` matched,
    so a line old_str drops at either end is quoted too. Both texts count toward
    the scanned-size limit, so a huge old_str is not split into pieces either.
    """
    line_count = len(wanted)
    scanned = sum(map(len, lines)) + sum(map(len, wanted))
    if len(lines) < line_count or scanned > _EDIT_HINT_MAX_SCANNED_CHARS:
        return None
    # Each distinct piece is stored once, so a piece costs a list slot only.
    canonical: dict[str, str] = {}
    wanted_pieces = [_line_pieces(line, canonical) for line in wanted]
    scores = _window_scores(lines, wanted_pieces, canonical)
    best: tuple[int, int, float] | None = None
    candidates = sorted(range(len(scores)), key=lambda start: (-scores[start], start))
    line_pieces: dict[int, list[str]] = {}
    for start in candidates[:_EDIT_HINT_RERANKED_WINDOWS]:
        matches = [
            _aligned_similarity(lines, start + offset, pieces, line_pieces, canonical)
            for offset, pieces in enumerate(wanted_pieces)
        ]
        similarity = (
            scores[start] + sum(score for score, _ in matches) / line_count
        ) / 2
        if similarity >= _EDIT_HINT_MIN_SIMILARITY and (
            best is None or similarity > best[2]
        ):
            first = min(start, matches[0][1])
            last = max(start + line_count - 1, matches[-1][1])
            best = (first + 1, last - first + 1, similarity)
    return best


def _window_scores(
    lines: list[str], wanted_pieces: list[list[str]], canonical: dict[str, str]
) -> list[float]:
    """Return how many pieces each run of ``len(wanted_pieces)`` lines shares
    with ``wanted_pieces``, as a Dice score, in one pass over ``lines``.
    """
    line_count = len(wanted_pieces)
    limits: dict[str, int] = {}
    for pieces in wanted_pieces:
        for piece in pieces:
            limits[piece] = limits.get(piece, 0) + 1
    wanted_total = sum(map(len, wanted_pieces))
    held: dict[str, int] = {}
    shared = 0
    total = 0
    scores: list[float] = []
    for index, line in enumerate(lines):
        for piece in _line_pieces(line, canonical):
            total += 1
            limit = limits.get(piece, 0)
            if limit:
                count = held.get(piece, 0)
                if count < limit:
                    shared += 1
                held[piece] = count + 1
        if index >= line_count:
            for piece in _line_pieces(lines[index - line_count], canonical):
                total -= 1
                limit = limits.get(piece, 0)
                if limit:
                    count = held[piece] - 1
                    held[piece] = count
                    if count < limit:
                        shared -= 1
        if index >= line_count - 1:
            scores.append(2 * shared / (total + wanted_total))
    return scores


def _aligned_similarity(
    lines: list[str],
    index: int,
    wanted: list[str],
    line_pieces: dict[int, list[str]],
    canonical: dict[str, str],
) -> tuple[float, int]:
    """Return how like ``wanted`` the line at ``index`` is, or the line above
    or below it at a discount, and which line that is, so a line that old_str
    drops or adds does not misalign every line after it, and a window in place
    still wins a tie.
    """
    best = (0.0, index)
    for at in range(max(index - 1, 0), min(index + 2, len(lines))):
        weight = 1.0 if at == index else _EDIT_HINT_SHIFTED_LINE_WEIGHT
        pieces = line_pieces.get(at)
        if pieces is None:
            pieces = line_pieces[at] = _line_pieces(lines[at], canonical)
        score = weight * _piece_similarity(pieces, wanted)
        if score > best[0]:
            best = (score, at)
    return best


def _line_pieces(line: str, canonical: dict[str, str]) -> list[str]:
    content = line.strip()
    if len(content) < _EDIT_HINT_PIECE_CHARS:
        return [canonical.setdefault(content, content)]
    return [
        canonical.setdefault(piece, piece)
        for piece in (
            content[index : index + _EDIT_HINT_PIECE_CHARS]
            for index in range(len(content) - _EDIT_HINT_PIECE_CHARS + 1)
        )
    ]


def _piece_similarity(left: list[str], right: list[str]) -> float:
    counts: dict[str, int] = {}
    for piece in left:
        counts[piece] = counts.get(piece, 0) + 1
    shared = 0
    for piece in right:
        count = counts.get(piece, 0)
        if count:
            counts[piece] = count - 1
            shared += 1
    return 2 * shared / (len(left) + len(right))


def _edit_hint_snippet(lines: list[str]) -> str:
    snippet = "".join(lines[:_EDIT_HINT_MAX_LINES]).rstrip("\n")
    truncated = len(lines) > _EDIT_HINT_MAX_LINES
    if len(snippet) > _EDIT_HINT_MAX_CHARS:
        snippet = snippet[:_EDIT_HINT_MAX_CHARS]
        truncated = True
    return f"{snippet}\n[...]" if truncated else snippet


def run_file_tool(request: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve the target path, then run one file tool.

    ``request`` carries ``tool`` (``read_file``, ``write_file`` or ``edit``),
    its validated ``arguments``, the path ``policy``, and ``sandbox``, true
    when the tool runs in a sandbox rather than on the user's machine. Returns
    ``{"result": ..., "annotations": ...}``, plus ``image`` when the tool is
    ``read_file`` and ``previous_content`` with the pre-edit text when it is
    ``edit``.
    """
    tool = request["tool"]
    arguments = request["arguments"]
    policy = request["policy"]
    if tool not in FILE_TOOL_PATH_KEYS:
        raise ValueError(f"Unsupported file tool: {tool}")
    raw_path = arguments[FILE_TOOL_PATH_KEYS[tool]]
    authorized = policy.get("authorized")
    if authorized is None:
        path = resolve_path(
            raw_path,
            cwd=policy["cwd"],
            roots=policy["roots"],
            roots_are_a_boundary=policy["roots_are_a_boundary"],
        )
    else:
        path = Path(authorized).expanduser()
    if authorized is not None and policy.get("authorized_as_written"):
        # Approved as written, by a resolver that cannot see this file
        # system's links, such as the Host's for a sandbox. Follow them here,
        # as that resolver does on its own file system; the roots are not
        # checked, since the approval may be for a path outside them. A path
        # the resolver already resolved is used as given, so a link planted
        # there since is refused when opened.
        path = path.resolve()
    if tool == "read_file":
        result, image = read_file(
            path, offset=arguments["offset"], limit=arguments["limit"]
        )
        return {"result": result, "annotations": None, "image": image}
    sandbox = bool(request.get("sandbox", False))
    workspace = Path(policy["cwd"]).expanduser().resolve()
    if tool == "write_file":
        result, previous_content = write_file(
            path, arguments["content"], sandbox=sandbox, workspace=workspace
        )
        return {"result": result, "annotations": previous_content}
    result, previews, previous_content = edit(
        path,
        arguments["old_string"],
        arguments["new_string"],
        replace_all=bool(arguments.get("replace_all", False)),
        sandbox=sandbox,
        workspace=workspace,
    )
    return {
        "result": result,
        "annotations": previews,
        "previous_content": previous_content,
    }


def _replaced_content(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_WRITE_PREVIOUS_CONTENT_BYTES:
            return None
        # Decoded without newline translation, so a restore writes the file's
        # own line endings back.
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return None


def _find_matches(text: str, needle: str, *, limit: int) -> list[int]:
    starts: list[int] = []
    start = 0
    while len(starts) < limit:
        index = text.find(needle, start)
        if index < 0:
            return starts
        starts.append(index)
        start = index + len(needle)
    return starts


_NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _no_follow_opener(path: str, flags: int) -> int:
    return os.open(path, flags | _NO_FOLLOW)


def _open_bytes(path: Path) -> IO[bytes]:
    """Open for binary reading, refusing a symlinked final component.

    Every path reaching these tools is already resolved, so a link standing
    there is a swap made since. Guards that component only, and is a no-op on
    Windows, which has no ``O_NOFOLLOW``.
    """
    return open(path, "rb", opener=_no_follow_opener)


def _open_file(path: Path) -> tuple[IO[bytes], os.stat_result]:
    """Open a file for binary reading and return (handle, status).

    Raises ValueError for missing files, directories, and non-regular files.
    """
    try:
        handle = _open_bytes(path)
    except FileNotFoundError as exc:
        raise ValueError(f"File not found at: {path}") from exc
    status = os.fstat(handle.fileno())
    if stat.S_ISDIR(status.st_mode):
        handle.close()
        raise ValueError(f"Path is a directory, not a file: {path}")
    if not stat.S_ISREG(status.st_mode):
        handle.close()
        raise ValueError(f"Path is not a regular file: {path}")
    return handle, status


def _open_text(path: Path, encoding: str) -> IO[str]:
    """Text counterpart of :func:`_open_bytes`."""
    return open(
        path, encoding=encoding, errors="strict", newline="", opener=_no_follow_opener
    )


def _resolve_read_offset(path: Path, *, encoding: str, offset: int) -> int:
    if offset >= 0:
        return offset
    if offset != -1:
        raise ValueError(
            "offset must be greater than or equal to 0, or -1 to read the last line"
        )

    line_count = 0
    with _open_text(path, encoding) as handle:
        for line_count, _line in enumerate(handle, start=1):  # noqa: B007 - counting only
            pass
    return max(line_count - 1, 0)


class _ReadWindow:
    def __init__(
        self,
        content: str,
        *,
        next_offset: int | None,
        total_lines: int | None,
        line_cut: bool,
    ) -> None:
        self.content = content
        self.next_offset = next_offset
        self.total_lines = total_lines
        self.line_cut = line_cut


def _read_content(
    path: Path, *, encoding: str, offset: int, limit: int | None, count_lines: bool
) -> _ReadWindow:
    """Read up to ``limit`` whole lines from ``offset``, within ``MAX_READ_BYTES``.

    A first line longer than the byte cap is cut, and the window moves past it.
    With ``count_lines``, the rest of the file is read to count its lines;
    otherwise ``total_lines`` is known only when the window reaches the end.
    """
    parts: list[str] = []
    bytes_written = 0
    lines = 0
    next_offset: int | None = None
    line_cut = False

    with _open_text(path, encoding) as handle:
        for line in handle:
            index = lines
            lines += 1
            if index < offset:
                continue
            yielded = index - offset
            if limit is not None and yielded >= limit:
                next_offset = index
                break
            line_bytes = _model_bytes(line)
            if bytes_written + line_bytes <= MAX_READ_BYTES:
                parts.append(line)
                bytes_written += line_bytes
                continue
            if yielded > 0:
                next_offset = index
                break
            # One line longer than the whole budget: return its start.
            parts.append(_model_prefix(line, MAX_READ_BYTES))
            line_cut = True
            next_offset = lines
            break
        else:
            if offset > 0 and offset >= lines:
                raise ValueError(_past_end_message(offset, lines))
            return _ReadWindow(
                "".join(parts), next_offset=None, total_lines=lines, line_cut=False
            )
        if count_lines:
            total_lines = _count_remaining(handle, lines)
        else:
            total_lines = None
            if line_cut and next(handle, None) is None:
                total_lines = lines

    if line_cut and total_lines is not None and lines >= total_lines:
        next_offset = None
    return _ReadWindow(
        "".join(parts),
        next_offset=next_offset,
        total_lines=total_lines,
        line_cut=line_cut,
    )


def _model_bytes(text: str) -> int:
    """The bytes ``text`` costs the model once its tool result is JSON."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2


def _model_prefix(text: str, budget: int) -> str:
    """The longest start of ``text`` whose ``_model_bytes`` fit in ``budget``."""
    # Each character costs at least one byte, so the prefix has at most ``budget``.
    low, high = 0, min(len(text), budget)
    while low < high:
        middle = (low + high + 1) // 2
        if _model_bytes(text[:middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _count_remaining(handle: IO[str], counted: int) -> int | None:
    """``counted`` plus the lines left in ``handle``, or None if they do not
    decode: the window read fine, so it is still returned.
    """
    try:
        for _line in handle:
            counted += 1
    except UnicodeDecodeError:
        return None
    return counted


def _past_end_message(offset: int, lines: int) -> str:
    if lines == 0:
        return f"offset {offset} is past the end of the file: the file is empty"
    return (
        f"offset {offset} is past the end of the file: it has {lines} lines,"
        f" so the last offset is {lines - 1}"
    )


def _decode_editable_text(raw: bytes, path: Path) -> tuple[str, str]:
    for encoding in _candidate_encodings(raw[:SNIFF_BYTES]):
        try:
            text = raw.decode(encoding, errors="strict")
        except UnicodeDecodeError:
            continue
        if _looks_binary(text, raw, encoding):
            raise ValueError(f"Binary files are not supported: {path}")
        return text, encoding
    raise ValueError(f"Could not decode text file with supported encodings: {path}")


def _existing_newline(
    path: Path, *, limit: int = MAX_NEWLINE_SNIFF_BYTES
) -> str | None:
    """The dominant line ending of the file's start, if it has one.

    Reads the whole file, or its first ``limit`` bytes, so line endings past
    the first ones still count.
    """
    try:
        with _open_bytes(path) as handle:
            prefix = handle.read(limit)
            truncated = len(prefix) == limit
            if truncated:
                # Up to one more code unit, so a CRLF the boundary splits is
                # read whole in any encoding.
                prefix += handle.read(4)
    except OSError:
        return None
    # The first candidate is the BOM's encoding, which decodes UTF-16 and
    # UTF-32, or UTF-8, which every BOM-less candidate shares line endings with.
    encoding = _candidate_encodings(prefix)[0]
    text = prefix.decode(encoding, errors="ignore")
    if truncated:
        # A CR the extended read still ends on may be half of a CRLF.
        text = text.removesuffix("\r")
    return _dominant_newline(text)


def new_file_newline(
    path: Path, *, sandbox: bool, workspace: Path | None = None
) -> str:
    """The line ending of a new file at ``path``.

    The ``eol`` attribute git gives the path comes first, then the dominant
    line ending of nearby files with the same extension, then the default:
    ``\\n`` in a sandbox, whose platform says nothing about the user's
    project, and the platform's line ending elsewhere.
    """
    repository = _git_repository(path.parent)
    newline = _git_eol(path, repository) if repository is not None else None
    if newline is None:
        # Nearby files never come from above the workspace.
        root = (
            repository
            if repository is not None
            and (workspace is None or repository.is_relative_to(workspace))
            else workspace
        )
        newline = _neighbor_newline(path, root)
    if newline is not None:
        return newline
    return "\n" if sandbox else os.linesep


def _git_repository(directory: Path) -> Path | None:
    """The work tree root containing ``directory``, without running git."""
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _git_eol(path: Path, repository: Path) -> str | None:
    """The line ending git's ``eol`` attribute gives ``path``, if any.

    git only runs when an attributes file could apply, so most writes cost a
    few ``stat`` calls.
    """
    if not _has_git_attributes(path, repository):
        return None
    git = shutil.which("git")
    if git is None:
        return None
    try:
        relative = path.relative_to(repository).as_posix()
        completed = subprocess.run(
            [
                git,
                # No fsmonitor hook from the repository's own config, which
                # could run a command, and no optional locks.
                "-c",
                "core.fsmonitor=",
                "--no-optional-locks",
                "-C",
                str(repository),
                "check-attr",
                "eol",
                "--",
                relative,
            ],
            capture_output=True,
            # On Windows, git stalls at startup while another thread reads an
            # inherited stdin pipe, and the timeout cannot kill its child.
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=_GIT_ATTRIBUTE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    value = completed.stdout.rsplit(": ", 1)[-1].strip()
    return _GIT_EOL_NEWLINES.get(value) if completed.returncode == 0 else None


def _has_git_attributes(path: Path, repository: Path) -> bool:
    directories = (path.parent, *path.parent.parents)
    for directory in directories:
        if (directory / ".gitattributes").is_file():
            return True
        if directory == repository:
            break
    git_directory = repository / ".git"
    # A linked worktree or a submodule has a `.git` file pointing at a Git
    # directory elsewhere, whose `info/attributes` only git resolves.
    return (
        not git_directory.is_dir() or (git_directory / "info" / "attributes").is_file()
    )


def _neighbor_newline(path: Path, root: Path | None) -> str | None:
    """The dominant line ending of files with ``path``'s extension nearby.

    Looks in ``path``'s folder, then in each parent up to ``root`` or
    :data:`_MAX_NEIGHBOR_PARENTS` folders up, and stops at the first folder with
    such a file. Reads the start of at most :data:`_MAX_NEIGHBOR_FILES` files
    per folder.
    """
    suffix = path.suffix.lower()
    if not suffix:
        return None
    directories = _directories_up_to(path.parent, root)[: _MAX_NEIGHBOR_PARENTS + 1]
    for directory in directories:
        newlines = _neighbor_newlines(directory, path.name, suffix)
        if newlines:
            # Tied counts go to the first key, so CRLF wins a tie, then LF.
            counts = {
                newline: newlines.count(newline) for newline in ("\r\n", "\n", "\r")
            }
            return max(counts, key=counts.__getitem__)
    return None


def _directories_up_to(directory: Path, root: Path | None) -> list[Path]:
    directories: list[Path] = []
    for candidate in (directory, *directory.parents):
        if root is not None and not candidate.is_relative_to(root):
            break
        directories.append(candidate)
        if candidate == root:
            break
    return directories


def _neighbor_newlines(directory: Path, name: str, suffix: str) -> list[str]:
    """The dominant line ending of each file with ``suffix`` in ``directory``."""
    newlines: list[str] = []
    read = 0
    try:
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_NEIGHBOR_ENTRIES or read >= _MAX_NEIGHBOR_FILES:
                    break
                if entry.name == name or not entry.name.lower().endswith(suffix):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                read += 1
                newline = _existing_newline(Path(entry.path), limit=SNIFF_BYTES)
                if newline is not None:
                    newlines.append(newline)
    except OSError:
        return []
    return newlines


def _dominant_newline(text: str) -> str | None:
    """The line ending ``text`` uses most, or None when it has none."""
    crlf = text.count("\r\n")
    counts = {
        "\r\n": crlf,
        "\n": text.count("\n") - crlf,
        "\r": text.count("\r") - crlf,
    }
    dominant = max(counts, key=counts.__getitem__)
    return dominant if counts[dominant] > 0 else None


def _to_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _edit_strings_to_lf(old: str, new: str) -> tuple[str, str]:
    """:func:`_to_lf` for an edit's old and new text.

    A trailing lone CR is the first half of a CRLF copied from a
    :func:`read_file` line. On ``old`` it becomes LF, so the text still only
    matches at the end of a line, and ``new`` then ends with LF too, so the
    replacement keeps that line break. On ``new`` alone it is dropped, unless
    ``old`` ends a line.
    """
    old_ends_with_cr = old.endswith("\r")
    old = _to_lf(old)
    if not old.endswith("\n"):
        new = new.removesuffix("\r")
    new = _to_lf(new)
    if old_ends_with_cr and not new.endswith("\n"):
        new += "\n"
    return old, new


def _from_lf(text: str, newline: str) -> str:
    return text if newline == "\n" else text.replace("\n", newline)


def _has_binary_nul(raw: bytes, encoding: str) -> bool:
    """Whether ``raw`` holds a NUL byte that ``encoding`` does not explain."""
    return b"\x00" in raw and not encoding.startswith(("utf-16", "utf-32"))


def _looks_binary(text: str, raw: bytes, encoding: str) -> bool:
    if _has_binary_nul(raw, encoding):
        return True
    return any(
        character not in "\t\n\r\v\f\x1c\x1d\x1e\x85"
        and (
            ord(character) < _FIRST_PRINTABLE
            or _DEL <= ord(character) <= _C1_CONTROL_END
        )
        for character in text[:SNIFF_BYTES]
    )


def _atomic_write_text(
    path: Path, content: str, encoding: str, *, new_file_mode: int
) -> None:
    temporary_path: Path | None = None
    try:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
        candidate = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
        # A new file gets ``new_file_mode`` less the umask; 0o666 matches a
        # file the shell creates. A replaced file starts from its own
        # mode, so the temporary file is never more open than the target, and
        # the chmod below restores any bits the umask dropped.
        descriptor = os.open(
            candidate,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            new_file_mode if mode is None else mode,
        )
        temporary_path = candidate
        with open(
            descriptor, "w", encoding=encoding, errors="strict", newline=""
        ) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        if mode is not None:
            temporary_path.chmod(mode)
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def _candidate_encodings(raw: bytes) -> list[str]:
    candidates = [_encoding_from_bom(raw), "utf-8", "cp1252", "latin-1"]
    return list(dict.fromkeys(encoding for encoding in candidates if encoding))


def _encoding_from_bom(raw: bytes) -> str | None:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    return None


# Saved tool results


def save_tool_result(request: Mapping[str, Any]) -> dict[str, Any]:
    """Save an offloaded tool result where the session's commands can read it.

    The file goes into an owner-only directory for the session under the
    temporary directory. Other users may share that directory, so a session
    directory found there as a symlink, owned by someone else or open to others
    is refused rather than written through.
    """
    name = _path_segment(request["name"])
    content = request["content"]
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    directory = session_directory(request["session_id"])
    results = os.path.join(directory, TOOL_RESULTS_DIRECTORY)
    _make_private_directory(directory)
    _make_private_directory(results)
    path = Path(results) / name
    _atomic_write_text(path, content, "utf-8", new_file_mode=0o600)
    return {"path": str(path)}


def session_directory(session_id: object) -> str:
    """The session's directory under the temporary directory; not created."""
    return os.path.join(
        tempfile.gettempdir(), SESSION_DIRECTORY_PREFIX + _path_segment(session_id)
    )


def _path_segment(value: object) -> str:
    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or any(character in value for character in "/\\\0")
    ):
        raise ValueError(f"Not a single path segment: {value!r}")
    return value


def _make_private_directory(path: str) -> None:
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    _check_private_directory(path)


def _check_private_directory(path: str) -> None:
    status = os.lstat(path)
    if not stat.S_ISDIR(status.st_mode):
        raise ValueError(f"Refusing a directory other users can reach: {path}")
    # Windows reports neither POSIX permission bits nor an owner uid; there the
    # temporary directory is already private to the user.
    if sys.platform == "win32":
        return
    owner = getattr(os, "geteuid", None)
    if stat.S_IMODE(status.st_mode) & 0o077 or (
        owner is not None and status.st_uid != owner()
    ):
        raise ValueError(f"Refusing a directory other users can reach: {path}")


# Skill copies


SKILLS_DIRECTORY = "mistralai-vibe-skills"
_SKILL_ENTRY_FILE = "SKILL.md"


def scan_skills(request: Mapping[str, Any]) -> dict[str, Any]:
    """Report the skill copies already here, and the open roots' own skills.

    ``request`` carries the ``digests`` of the wanted copies, the open
    ``roots``, and the caller's skill rules: the ``project_dirs`` of a root
    that hold its skills, the ``markdown_limit`` and ``metadata_limit`` in
    bytes, and the ``sample`` of files the skill tool lists. Returns the
    copies' ``root``, the digests ``present`` there intact, and one
    ``project`` item per skill found in a root.
    """
    root = os.path.join(tempfile.gettempdir(), SKILLS_DIRECTORY)
    present: list[str] = []
    # An unusable directory holds no copy to reuse; installing reports why.
    with contextlib.suppress(OSError, ValueError):
        if os.path.lexists(root):
            _check_private_directory(root)
            present = [
                digest for digest in request["digests"] if _is_intact(root, digest)
            ]
    project = [
        _read_project_skill(directory, request)
        for directory in _project_skill_directories(
            request["roots"], request["project_dirs"]
        )
    ]
    return {"root": root, "present": present, "project": project}


def install_skills(request: Mapping[str, Any]) -> dict[str, Any]:
    """Write each skill copy that is missing or broken; return the failures.

    ``request["skills"]`` maps each copy's digest to its ``[path, content]``
    files, contents in URL-safe base64. A copy is written into a staging
    directory, checked against its digest and renamed into place, inside a
    directory private to the user. An intact copy is kept, a broken one
    replaced, and one that another run moved in first is reused.
    """
    root = os.path.join(tempfile.gettempdir(), SKILLS_DIRECTORY)
    _make_private_directory(root)
    failures: dict[str, str] = {}
    for digest, files in request["skills"].items():
        try:
            _install_skill(root, _path_segment(digest), files)
        except (OSError, ValueError) as error:
            failures[digest] = str(error)
    return {"root": root, "failures": failures}


def _install_skill(root: str, digest: str, files: Sequence[Sequence[str]]) -> None:
    target = os.path.join(root, digest)
    if os.path.lexists(target):
        if _skill_digest(target) == digest:
            return
        stale = tempfile.mkdtemp(prefix=".stale-", dir=root)
        os.rename(target, os.path.join(stale, "skill"))
        shutil.rmtree(stale)
    staging = tempfile.mkdtemp(prefix=".staging-", dir=root)
    try:
        for relative, content in files:
            parts = [_path_segment(part) for part in relative.split("/")]
            path = os.path.join(staging, *parts)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "xb") as handle:
                handle.write(base64.urlsafe_b64decode(content.encode("ascii")))
        if _skill_digest(staging) != digest:
            raise ValueError("the copy does not match its digest")
        try:
            os.rename(staging, target)
        except OSError:
            if not os.path.lexists(target) or _skill_digest(target) != digest:
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _is_intact(root: str, digest: str) -> bool:
    try:
        return _skill_digest(os.path.join(root, _path_segment(digest))) == digest
    except (OSError, ValueError):
        return False


def _skill_digest(root: str) -> str | None:
    """The digest of a copy's files and paths, or None when it holds a link."""
    status = os.lstat(root)
    if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
        return None
    found: list[tuple[str, str]] = []
    for current, directories, names in os.walk(root, followlinks=False):
        if any(os.path.islink(os.path.join(current, name)) for name in directories):
            return None
        for name in names:
            path = os.path.join(current, name)
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return None
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            found.append((relative, path))
    digest = hashlib.sha256()
    for relative, path in sorted(found, key=lambda item: item[0].encode()):
        with open(path, "rb") as handle:
            content = handle.read()
        encoded = relative.encode()
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _project_skill_directories(
    roots: Sequence[str], project_dirs: Sequence[str]
) -> list[str]:
    found: list[str] = []
    for root in roots:
        for relative in project_dirs:
            base = os.path.join(root, relative)
            try:
                names = sorted(os.listdir(base))
            except OSError:
                continue
            for name in names:
                directory = os.path.join(base, name)
                if os.path.isdir(directory) and os.path.isfile(
                    os.path.join(directory, _SKILL_ENTRY_FILE)
                ):
                    found.append(directory)
    return found


def _read_project_skill(directory: str, request: Mapping[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "directory": directory,
        "markdown": None,
        "openai": None,
        "files": [],
        "error": None,
    }
    try:
        item["markdown"] = _read_limited_text(
            os.path.join(directory, _SKILL_ENTRY_FILE), request["markdown_limit"]
        )
        metadata = os.path.join(directory, "agents", "openai.yaml")
        if os.path.isfile(metadata):
            item["openai"] = _read_limited_text(metadata, request["metadata_limit"])
        item["files"] = sample_skill_files(directory, request["sample"])
    except (OSError, ValueError) as error:
        item["error"] = str(error)
    return item


def _read_limited_text(path: str, limit: int) -> str:
    with open(path, "rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"{path} is larger than {limit} bytes")
    return content.decode("utf-8", "replace")


def sample_skill_files(directory: str, sample: Mapping[str, Any]) -> list[str]:
    """The files the skill tool lists for a skill, as it samples them.

    ``sample`` carries the ``skipped_dirs`` it never enters, the ``walk_limit``
    of files after which it stops walking, and the ``count`` it lists.
    """
    skipped = set(sample["skipped_dirs"])
    files: list[str] = []
    for current, directories, names in os.walk(directory, followlinks=False):
        directories[:] = [name for name in directories if name not in skipped]
        for name in names:
            if name == _SKILL_ENTRY_FILE:
                continue
            relative = os.path.relpath(os.path.join(current, name), directory)
            files.append(relative.replace(os.sep, "/"))
        if len(files) >= sample["walk_limit"]:
            break
    return sorted(files)[: sample["count"]]


# Shell


def shell_env(
    base: Mapping[str, str], extra: Mapping[str, str], *, windows: bool
) -> dict[str, str]:
    """The environment a non-interactive bash command runs with.

    It sets no ``CI``: tools read it as running in CI and change behavior, such
    as a CLI that then keeps its credentials out of the OS keychain. A ``CI``
    in ``base`` reaches the command unchanged.
    """
    env = {**base, "NONINTERACTIVE": "1", "NO_TTY": "1", **extra}
    if windows:
        return {**env, "GIT_PAGER": "more", "PAGER": "more"}
    # LC_ALL overrides every LC_* category, so an inherited LC_ALL=C (common in
    # containers) would defeat LC_CTYPE below and yield non-UTF-8 output.
    env.pop("LC_ALL", None)
    return {
        **env,
        "TERM": "dumb",
        "DEBIAN_FRONTEND": "noninteractive",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "LESS": "-FX",
        "LC_CTYPE": "C.UTF-8",
    }


def resolve_posix_shell(configured: str | None, env: Mapping[str, str]) -> str:
    """The configured shell if executable, else the first of zsh, bash and sh."""
    search_path = env.get("PATH", "")
    if configured is not None:
        resolved = _resolve_executable(configured, search_path)
        if resolved is None:
            raise ShellNotFoundError("configured shell is not executable")
        return resolved
    for candidate in _POSIX_SHELL_NAMES:
        if found := shutil.which(candidate, path=search_path):
            return found
    for candidate in _POSIX_SHELL_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise ShellNotFoundError("no POSIX shell found")


def _resolve_executable(candidate: str, search_path: str) -> str | None:
    expanded = Path(candidate).expanduser()
    if os.sep in candidate or (os.altsep is not None and os.altsep in candidate):
        return (
            str(expanded)
            if expanded.is_file() and os.access(expanded, os.X_OK)
            else None
        )
    return shutil.which(candidate, path=search_path)


class LoginShell(NamedTuple):
    """How one command runs after ``shell``'s login profile.

    ``env`` is the command's environment; see ``merge_login_env``.
    ``snapshot`` is the file holding the functions and aliases the profile
    defined, or None when there are none or they could not be kept;
    ``command`` sources it ahead of a command.
    """

    shell: str
    env: dict[str, str]
    snapshot: str | None

    def command(self, command: str) -> str:
        return login_snapshot_command(self.shell, command, self.snapshot)


def login_shell(
    shell: str,
    base: Mapping[str, str],
    request: Mapping[str, str] | None = None,
    *,
    session_id: str | None = None,
    on_failure: Callable[[str], None] | None = None,
) -> LoginShell:
    """The environment and the function snapshot of one command run as
    ``shell -c``, after ``shell``'s login profile.

    The profile runs once per shell and ``base``, not once per command, with
    ``base`` as its environment: this process keeps what it set, and so does
    the session's directory under the temporary directory when ``session_id``
    is given, for later processes that each run one command. A missing or
    unreadable copy there is captured again, and so is one taken before a
    profile file changed (see ``login_profile_stamp``). A profile that fails,
    or runs past ``LOGIN_ENV_TIMEOUT_SECONDS``, leaves ``base`` as it is, and
    ``on_failure`` gets ``login_env_failure_message`` when this call ran it.
    """
    captured = _login_env(shell, base, session_id=session_id, on_failure=on_failure)
    return LoginShell(
        shell, merge_login_env(base, captured.env, request or {}), captured.snapshot
    )


def login_shell_env(
    shell: str,
    base: Mapping[str, str],
    request: Mapping[str, str] | None = None,
    *,
    session_id: str | None = None,
    on_failure: Callable[[str], None] | None = None,
) -> dict[str, str]:
    """The environment of one command run as ``shell -c``; see ``login_shell``."""
    return login_shell(
        shell, base, request, session_id=session_id, on_failure=on_failure
    ).env


def read_login_env(
    shell: str, env: Mapping[str, str], *, session_id: str | None = None
) -> bool:
    """Run ``shell``'s login profile now, unless it already ran, and say
    whether what it set was captured.

    Lets a caller read the profile ahead of a command, so the profile's time
    does not count against the command's; ``login_shell`` reuses it.
    """
    return _login_env(shell, env, session_id=session_id).env is not None


class _LoginCapture(NamedTuple):
    env: dict[str, str] | None
    snapshot: str | None
    stamp: list[list[Any]]


def _login_env(
    shell: str,
    env: Mapping[str, str],
    *,
    session_id: str | None,
    on_failure: Callable[[str], None] | None = None,
) -> _LoginCapture:
    key = _login_env_key(shell, env)
    stamp = login_profile_stamp(env)
    cached = _login_envs.get(key)
    if cached is None or cached.stamp != stamp:
        cached = _load_login_env(
            shell, env, key=key, session_id=session_id, stamp=stamp
        )
        _login_envs[key] = cached
        if cached.env is None and on_failure is not None:
            on_failure(login_env_failure_message(shell))
    return cached


def login_env_failure_message(shell: str) -> str:
    return (
        f"The login profile of {shell} failed or ran past"
        f" {LOGIN_ENV_TIMEOUT_SECONDS:g}s; commands run without what it sets."
    )


def read_sandbox_login_env(request: Mapping[str, Any]) -> dict[str, Any]:
    """The ``login-env`` operation: read the login profile of the shell
    ``bash`` runs for the Session ``session_id``, ahead of its first command.

    Returns ``{"shell": ..., "captured": ...}``. The capture, or its failure,
    is kept with the Session, where ``bash`` finds it.
    """
    base = dict(os.environ)
    resolved = resolve_posix_shell(request.get("shell"), base)
    captured = read_login_env(resolved, base, session_id=request.get("session_id"))
    return {"shell": resolved, "captured": captured}


def capture_login_env(shell: str, env: Mapping[str, str]) -> dict[str, str] | None:
    """The environment ``shell``'s login profile leaves, or None if it fails."""
    return capture_login_shell(shell, env)[0]


def capture_login_shell(
    shell: str, env: Mapping[str, str]
) -> tuple[dict[str, str] | None, bytes | None]:
    """The environment ``shell``'s login profile leaves, and the snapshot of
    the functions and aliases it defined; ``(None, None)`` if it fails.

    Standard input is a pipe closed at once, not ``/dev/null``, which a
    command may have deleted. The shell runs in its own process group, killed
    afterwards with whatever the profile left running in it.
    """
    marker = new_login_env_marker()
    try:
        process = subprocess.Popen(
            login_env_capture_command(shell, marker),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=dict(env),
            start_new_session=True,
        )
    except OSError:
        return None, None
    try:
        if process.stdin is not None:
            process.stdin.close()
        output = _read_login_output(process)
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        if process.stdout is not None:
            process.stdout.close()
    if output is None or process.returncode != 0:
        return None, None
    captured = parse_login_env_output(output, marker)
    if captured is None:
        return None, None
    return captured, parse_login_snapshot_output(shell, output, marker)


def new_login_env_marker() -> str:
    return "mistralai-vibe-login-env-" + secrets.token_hex(8)


def login_env_capture_command(shell: str, marker: str) -> list[str]:
    """A login shell that prints ``marker``, the snapshot of its functions and
    aliases, ``marker`` again, then its environment, NUL-separated.

    Whatever the profile prints comes before the first marker, so the parse
    skips it. Only bash and zsh, by the shell's file name, print a snapshot
    (see ``_LOGIN_SNAPSHOT_SCRIPTS``); its errors are dropped, so they cannot
    reach it. ``env`` runs by its path, ``/usr/bin/env`` else ``/bin/env``,
    since the profile may leave a ``PATH`` without it; plain ``env`` only when
    neither exists. The shell resolves the path where it runs, and ``exec``
    keeps a logout script from printing after the dump.
    """
    return [
        shell,
        "-lc",
        _LOGIN_ENV_CAPTURE_SCRIPT.format(
            marker=marker,
            snapshot=_LOGIN_SNAPSHOT_SCRIPTS.get(os.path.basename(shell), ""),
        ),
    ]


def parse_login_env_output(output: bytes, marker: str) -> dict[str, str] | None:
    """The environment printed after the last ``marker``, or None if the
    capture did not finish.

    ``env -0`` ends every variable with a NUL, so output that does not end
    with one is an error message or a cut dump, not an environment. Bytes
    that are not ``NAME=value`` are skipped.
    """
    _, found, dump = output.rpartition(marker.encode("ascii"))
    if not found or not dump.endswith(b"\0"):
        return None
    env: dict[str, str] = {}
    for entry in dump[:-1].split(b"\0"):
        name, separator, value = entry.partition(b"=")
        if separator and name:
            env[os.fsdecode(name)] = os.fsdecode(value)
    return env


def parse_login_snapshot_output(shell: str, output: bytes, marker: str) -> bytes | None:
    """The file to source ahead of each command of ``shell``: the snapshot
    printed between the last two ``marker``s, or None when it defines
    nothing.

    bash expands aliases only when told to, so its snapshot first turns that
    on; a lone ``shopt -s extglob`` defines nothing.
    """
    kind = _login_snapshot_kind(shell)
    encoded = marker.encode("ascii")
    head, found, _ = output.rpartition(encoded)
    _, found_before, snapshot = head.rpartition(encoded)
    if kind is None or not found or not found_before:
        return None
    if not any(
        line.strip() and line != b"shopt -s extglob" for line in snapshot.splitlines()
    ):
        return None
    if kind == "bash":
        return b"shopt -s expand_aliases\n" + snapshot
    return snapshot


def login_snapshot_command(shell: str, command: str, snapshot: str | None) -> str:
    """``command``, run after ``shell`` sources ``snapshot``.

    The snapshot is sourced on a line of its own, with errors dropped, and
    only if it is still there, so it cannot stop the command. bash reads a
    ``-c`` string line by line, so the next line already sees the aliases;
    zsh parses the whole string first, so there the command runs through
    ``eval``. Without a snapshot the command is unchanged, except in zsh.

    zsh first turns ``nomatch`` and ``equals`` off, as bash has neither: a
    glob that matches no file, such as ``--include=*.ts``, stays as written
    instead of failing the command, and a word starting with ``=`` is not
    looked up as a command.
    """
    kind = _login_snapshot_kind(shell)
    options = _ZSH_BASH_OPTIONS if kind == "zsh" else ""
    if snapshot is None or kind is None:
        return options + command
    path = _shell_quote(snapshot)
    prefix = f"{{ [ -r {path} ] && . {path}; }} 2>&-\n"
    if kind == "zsh":
        return f"{options}{prefix}eval {_shell_quote(command)}"
    return prefix + command


def login_profile_stamp(env: Mapping[str, str]) -> list[list[Any]]:
    """The path, modification time and size of each login profile file that
    exists, for ``env``'s ``HOME`` and ``ZDOTDIR``.

    A capture taken under another stamp is taken again. Files a profile
    sources from elsewhere are not part of it.
    """
    home = env.get("HOME", "")
    roots = {"/": "/", "HOME": home, "ZDOTDIR": env.get("ZDOTDIR") or home}
    stamp: list[list[Any]] = []
    for root, name in LOGIN_PROFILE_FILES:
        if not roots[root]:
            continue
        path = os.path.join(roots[root], name)
        try:
            status = os.stat(path)
        except (OSError, ValueError):
            continue
        stamp.append([path, status.st_mtime_ns, status.st_size])
    return stamp


def merge_login_env(
    base: Mapping[str, str], login: Mapping[str, str] | None, request: Mapping[str, str]
) -> dict[str, str]:
    """The environment of one command.

    ``base`` is what the shell gets without a profile, and what the profile
    ran with. Variables the profile sets win over ``base``, as in a login
    shell, except that ``PATH`` keeps the ``base`` entries the profile
    dropped, ahead of the profile's own: a caller that put a directory on
    ``PATH`` meant its commands to be found. ``request``'s variables win over
    both, ``PATH`` included, since the caller set them for this command.
    Without a login environment, this is ``base`` updated with ``request``.
    """
    merged = dict(base)
    if login is not None:
        merged.update(
            (name, value)
            for name, value in login.items()
            if name not in _LOGIN_SHELL_VARIABLES
        )
        if "PATH" in base and "PATH" in login:
            merged["PATH"] = _merge_search_paths(base["PATH"], login["PATH"])
    merged.update(request)
    return merged


LOGIN_PROFILE_FILES = (
    ("/", "etc/profile"),
    ("/", "etc/bashrc"),
    ("/", "etc/bash.bashrc"),
    ("/", "etc/zshenv"),
    ("/", "etc/zprofile"),
    ("/", "etc/zshrc"),
    ("/", "etc/zlogin"),
    ("/", "etc/zsh/zshenv"),
    ("/", "etc/zsh/zprofile"),
    ("/", "etc/zsh/zshrc"),
    ("/", "etc/zsh/zlogin"),
    ("HOME", ".bash_profile"),
    ("HOME", ".bash_login"),
    ("HOME", ".profile"),
    ("HOME", ".bashrc"),
    ("ZDOTDIR", ".zshenv"),
    ("ZDOTDIR", ".zprofile"),
    ("ZDOTDIR", ".zshrc"),
    ("ZDOTDIR", ".zlogin"),
)
"""The files a bash or zsh login profile starts from, by root: ``/``,
``$HOME``, or ``$ZDOTDIR`` (``$HOME`` when unset). A change to any of them
captures the profile again before the next command. Other readers of the login
profile must follow this list (ADR 0026)."""
# Variables a shell sets for itself, which describe the capture, not a command.
_LOGIN_SHELL_VARIABLES = frozenset({"PWD", "OLDPWD", "SHLVL", "_"})
_LOGIN_ENV_FORMAT = 2
_LOGIN_ENV_CAPTURE_SCRIPT = (
    "printf '%s' {marker}; "
    "{snapshot}"
    "printf '%s' {marker}; "
    "[ -x /usr/bin/env ] && exec /usr/bin/env -0; "
    "[ -x /bin/env ] && exec /bin/env -0; "
    "exec env -0"
)
# What each shell prints for its snapshot, between the two markers.
_LOGIN_SNAPSHOT_SCRIPTS = {
    "bash": (
        "{ shopt -q extglob && printf '%s\\n' 'shopt -s extglob'; "
        "declare -f; alias -p; } 2>&-; "
    ),
    "zsh": "{ functions; alias -L; } 2>&-; ",
}
_ZSH_BASH_OPTIONS = "setopt no_nomatch no_equals; "
_login_envs: dict[str, _LoginCapture] = {}
_snapshot_directory: list[str] = []


def _login_snapshot_kind(shell: str) -> str | None:
    name = os.path.basename(shell)
    return name if name in _LOGIN_SNAPSHOT_SCRIPTS else None


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _merge_search_paths(base: str, login: str) -> str:
    login_entries = login.split(os.pathsep)
    dropped = [
        entry
        for entry in base.split(os.pathsep)
        if entry and entry not in login_entries
    ]
    return os.pathsep.join(dict.fromkeys([*dropped, *login_entries]))


def _login_env_key(shell: str, env: Mapping[str, str]) -> str:
    material = json.dumps([_LOGIN_ENV_FORMAT, shell, sorted(env.items())])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _load_login_env(
    shell: str,
    env: Mapping[str, str],
    *,
    key: str,
    session_id: str | None,
    stamp: list[list[Any]],
) -> _LoginCapture:
    directory = None
    if session_id is not None:
        try:
            directory = session_directory(session_id)
            _make_private_directory(directory)
        except (OSError, ValueError):
            directory = None
    path = (
        None if directory is None else os.path.join(directory, f"login-env-{key}.json")
    )
    if path is not None:
        with contextlib.suppress(OSError, ValueError):
            saved = _read_login_env(path)
            if saved.stamp == stamp:
                return saved
    captured, snapshot = capture_login_shell(shell, env)
    snapshot_path = None
    if snapshot is not None:
        with contextlib.suppress(OSError, ValueError):
            snapshot_path = os.path.join(
                directory or _private_snapshot_directory(), f"login-shell-{key}.sh"
            )
            _write_private_bytes(snapshot_path, snapshot)
    loaded = _LoginCapture(captured, snapshot_path, stamp)
    if path is not None:
        with contextlib.suppress(OSError, ValueError):
            _write_private_json(
                path, {"env": captured, "snapshot": snapshot_path, "stamp": stamp}
            )
    return loaded


def _private_snapshot_directory() -> str:
    """This process's own directory for snapshots of a capture no Session
    keeps; removed when the process exits.
    """
    if not _snapshot_directory:
        directory = tempfile.mkdtemp(prefix="mistralai-vibe-login-shell-")
        atexit.register(shutil.rmtree, directory, True)
        _snapshot_directory.append(directory)
    return _snapshot_directory[0]


def _write_private_bytes(path: str, content: bytes) -> None:
    temporary = f"{path}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NO_FOLLOW, 0o600
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _read_login_env(path: str) -> _LoginCapture:
    """A saved capture; raises ``OSError`` or ``ValueError`` when there is none."""
    descriptor = os.open(path, os.O_RDONLY | _NO_FOLLOW)
    with os.fdopen(descriptor, encoding="utf-8") as handle:
        saved = json.load(handle)
    if not isinstance(saved, dict) or not {"env", "snapshot", "stamp"} <= saved.keys():
        raise ValueError(f"Not a saved login environment: {path}")
    captured, snapshot, stamp = saved["env"], saved["snapshot"], saved["stamp"]
    if not (
        captured is None
        or (
            isinstance(captured, dict)
            and all(
                isinstance(name, str) and isinstance(value, str)
                for name, value in captured.items()
            )
        )
    ):
        raise ValueError(f"Not a saved login environment: {path}")
    if not (snapshot is None or isinstance(snapshot, str)) or not isinstance(
        stamp, list
    ):
        raise ValueError(f"Not a saved login environment: {path}")
    if snapshot is not None and not os.path.isfile(snapshot):
        raise ValueError(f"The saved snapshot is gone: {snapshot}")
    return _LoginCapture(captured, snapshot, stamp)


def _read_login_output(process: subprocess.Popen[bytes]) -> bytes | None:
    """Everything the capture printed by the time it exited, or None.

    Reading stops when the shell exits, not at end of file: a process the
    profile started in the background may hold the pipe open for good.
    """
    assert process.stdout is not None
    descriptor = process.stdout.fileno()
    deadline = time.monotonic() + LOGIN_ENV_TIMEOUT_SECONDS
    chunks: list[bytes] = []
    size = 0
    while (remaining := deadline - time.monotonic()) > 0:
        exited = process.poll() is not None
        readable, _, _ = select.select(
            [descriptor], [], [], 0 if exited else min(remaining, 0.1)
        )
        if not readable:
            if exited:
                return b"".join(chunks)
            continue
        chunk = os.read(descriptor, 65_536)
        if not chunk:
            # GNU env closes its output before it exits: wait for the exit
            # within the deadline, or the kill after the read would fail a
            # complete capture.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=deadline - time.monotonic())
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > LOGIN_ENV_MAX_BYTES:
            return None
    return None


# Raises the shell's own OOM score, then becomes the command: sh -c PRELUDE
# ARGV0 ARGS... runs it with ARGV0 as $0. Stderr is closed for the write rather
# than sent to /dev/null, which a command may have deleted; a failed redirection
# there would stop the shell, a failed write is ignored.
_OOM_SCORE_PRELUDE = (
    f"{{ echo {COMMAND_OOM_SCORE_ADJ} >/proc/self/oom_score_adj; }} 2>&-; "
    'exec "$0" "$@"'
)


def with_raised_oom_score(argv: Sequence[str]) -> list[str]:
    """``argv``, run on Linux so the OOM killer picks it first.

    A ``/bin/sh`` prelude raises its own ``oom_score_adj`` to
    ``COMMAND_OOM_SCORE_ADJ``, then ``exec``s ``argv``, which keeps the
    process, its group and its session. ``preexec_fn`` would do it in one
    step, but is unsafe in a process with threads. Elsewhere, or without
    ``/bin/sh``, ``argv`` is returned as it is.
    """
    if not sys.platform.startswith("linux") or not os.access("/bin/sh", os.X_OK):
        return list(argv)
    return ["/bin/sh", "-c", _OOM_SCORE_PRELUDE, *argv]


class ShellProcess(Protocol):
    """What the shell tool uses of a started command: an
    ``asyncio.subprocess.Process`` or a ``SpawnedProcess``.
    """

    @property
    def pid(self) -> int: ...
    @property
    def returncode(self) -> int | None: ...
    @property
    def stdout(self) -> asyncio.StreamReader | None: ...
    @property
    def stderr(self) -> asyncio.StreamReader | None: ...
    async def wait(self) -> int: ...
    def terminate(self) -> None: ...


async def spawn_shell(
    argv: Sequence[str], *, cwd: str | Path, env: Mapping[str, str]
) -> ShellProcess:
    """Start a shell command with piped output, in its own process group.

    On POSIX, standard input is a pipe closed at once rather than
    ``/dev/null``, which a command may have deleted. On Linux the command
    is the OOM killer's first pick (see ``with_raised_oom_score``). On
    POSIX the command starts with ``posix_spawn`` (see ``SpawnedProcess``).
    """
    if sys.platform == "win32":
        return await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            cwd=cwd,
            env=dict(env),
        )
    stdin = closed_input()
    try:
        # With fd 0-2 closed, a pipe could land on them, and duplicating a
        # descriptor onto itself would keep it close-on-exec: subprocess
        # handles that. The newest pipe above 2 means they are open.
        if stdin > _STDERR_DESCRIPTOR and _posix_spawn_usable():
            try:
                return await SpawnedProcess.start(
                    with_raised_oom_score(argv), cwd=cwd, env=env, stdin=stdin
                )
            except NotImplementedError:
                # A libc without POSIX_SPAWN_SETSID.
                global _posix_spawn_refused
                _posix_spawn_refused = True
        return await asyncio.create_subprocess_exec(
            *with_raised_oom_score(argv),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=stdin,
            cwd=cwd,
            env=dict(env),
            start_new_session=True,
        )
    finally:
        os.close(stdin)


_STDERR_DESCRIPTOR = 2
_posix_spawn_refused = False


def _posix_spawn_usable() -> bool:
    return (
        not _posix_spawn_refused
        and hasattr(os, "posix_spawn")
        and os.access("/bin/sh", os.X_OK)
    )


# sh -c PRELUDE CWD ARGV... runs ARGV in CWD: posix_spawn has no portable way
# to set the folder.
_CHDIR_PRELUDE = 'cd -- "$0" && exec "$@"'


class SpawnedProcess:
    """A command started with ``posix_spawn``. ``subprocess`` forks for a
    command with a folder, a new session, or descriptors to close, and a fork
    copies this process's whole memory map while it holds the GIL: about
    25 ms for a large app server, with every other thread waiting. As
    ``close_fds`` does, the descriptors this process could pass on are closed
    in the command. A thread waits for the exit, as asyncio's own child
    watcher does.
    """

    def __init__(
        self,
        pid: int,
        stdout: asyncio.StreamReader,
        stderr: asyncio.StreamReader,
        exited: asyncio.Future[int],
    ) -> None:
        self.pid = pid
        self.stdout = stdout
        self.stderr = stderr
        self._exited = exited

    @classmethod
    async def start(
        cls, argv: Sequence[str], *, cwd: str | Path, env: Mapping[str, str], stdin: int
    ) -> SpawnedProcess:
        folder = os.path.abspath(cwd)
        executable = _executable(argv[0], folder, env)
        loop = asyncio.get_running_loop()
        stdout_read, stdout_write = os.pipe()
        stderr_read, stderr_write = os.pipe()
        try:
            pid = _spawn_shell_prelude(
                [folder, executable, *argv[1:]],
                env,
                [(stdin, 0), (stdout_write, 1), (stderr_write, 2)],
            )
        except BaseException:
            os.close(stdout_read)
            os.close(stderr_read)
            raise
        finally:
            os.close(stdout_write)
            os.close(stderr_write)
        exited: asyncio.Future[int] = loop.create_future()
        threading.Thread(
            target=_reap, args=(pid, loop, exited), name=f"reap-{pid}", daemon=True
        ).start()
        readers: list[asyncio.StreamReader] = []
        try:
            for descriptor in (stdout_read, stderr_read):
                readers.append(await _pipe_reader(loop, descriptor))
        except BaseException:
            # Cancelled while connecting: nobody could stop the command then.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
            if not readers:
                os.close(stderr_read)
            raise
        return cls(pid, readers[0], readers[1], exited)

    @property
    def returncode(self) -> int | None:
        return self._exited.result() if self._exited.done() else None

    async def wait(self) -> int:
        return await asyncio.shield(self._exited)

    def terminate(self) -> None:
        if self.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGTERM)


def _spawn_shell_prelude(
    arguments: list[str], env: Mapping[str, str], streams: list[tuple[int, int]]
) -> int:
    for attempt in range(2):
        kept = {source for source, _ in streams}
        try:
            return os.posix_spawn(
                "/bin/sh",
                ["/bin/sh", "-c", _CHDIR_PRELUDE, *arguments],
                dict(env),
                file_actions=[
                    *(
                        (os.POSIX_SPAWN_DUP2, source, target)
                        for source, target in streams
                    ),
                    *(
                        (os.POSIX_SPAWN_CLOSE, descriptor)
                        for descriptor in _inheritable_descriptors()
                        if descriptor not in kept
                    ),
                ],
                setsid=True,
                setsigdef=(signal.SIGPIPE, signal.SIGXFSZ),
            )
        except OSError as error:
            # macOS fails the spawn when a descriptor to close was closed
            # since it was listed: list them again.
            if error.errno != errno.EBADF or attempt:
                raise
    raise AssertionError("unreachable")


def _executable(name: str, folder: str, env: Mapping[str, str]) -> str:
    """``name`` as the command's shell finds it from ``folder``; it fails
    before anything runs, as ``subprocess`` reports it.
    """
    if not os.path.isdir(folder):
        raise FileNotFoundError(2, "No such file or directory", folder)
    if not os.access(folder, os.X_OK):
        raise PermissionError(13, "Permission denied", folder)
    if os.sep in name:
        path = os.path.join(folder, name)
        if os.access(path, os.X_OK) and not os.path.isdir(path):
            return path
    else:
        found = shutil.which(name, path=os.pathsep.join(os.get_exec_path(env)))
        if found is not None:
            return found
    raise FileNotFoundError(2, "No such file or directory", name)


def _inheritable_descriptors() -> list[int]:
    """This process's descriptors above 2 that a command would inherit."""
    listing = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    descriptors: list[int] = []
    for entry in os.listdir(listing):
        descriptor = int(entry)
        if descriptor <= _STDERR_DESCRIPTOR:
            continue
        with contextlib.suppress(OSError):  # the listing's own, now closed
            if os.get_inheritable(descriptor):
                descriptors.append(descriptor)
    return descriptors


def _reap(
    pid: int, loop: asyncio.AbstractEventLoop, exited: asyncio.Future[int]
) -> None:
    try:
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
    except ChildProcessError:
        code = 255  # reaped elsewhere, as asyncio reports it
    with contextlib.suppress(RuntimeError):  # the loop closed meanwhile
        loop.call_soon_threadsafe(lambda: exited.done() or exited.set_result(code))


async def _pipe_reader(
    loop: asyncio.AbstractEventLoop, descriptor: int
) -> asyncio.StreamReader:
    reader = asyncio.StreamReader(loop=loop)
    try:
        pipe = os.fdopen(descriptor, "rb", buffering=0)
    except BaseException:
        os.close(descriptor)
        raise
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader, loop=loop), pipe
    )
    return reader


def closed_input() -> int:
    """The read end of a pipe whose write end is closed: input that is empty.

    Unlike ``/dev/null``, it does not depend on a file a command can delete.
    The caller closes it once the child holds its own copy.
    """
    reader, writer = os.pipe()
    os.close(writer)
    return reader


async def collect_bash(
    process: ShellProcess,
    *,
    command: str,
    timeout_seconds: int,
    output_encoding: str = "utf-8",
    timeout_advice: str = "",
    on_output: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Wait for a spawned command and return its decoded output.

    A stream longer than ``MAX_OUTPUT_BYTES`` comes back as its first and last
    bytes around a notice of how much was left out. Output long enough to
    crowd the model's context is saved to a file by the Harness Core, which
    gives the model the start and end of it and the file's path.

    A non-zero exit is a result, not an error: the caller reports the code. So
    is a timeout: the command is stopped, and the result carries what it
    printed until then, with ``timed_out`` set, and its note ends with
    ``timeout_advice``, if any. The process group is always killed, on
    success, timeout or cancellation.

    ``on_output``, when given, receives the output while the command runs, as
    it is read: stdout and stderr in the order their reads return, each
    decoded with ``output_encoding`` and whole, as a character split across
    two reads arrives with the second. Text of one stream that follows the
    other's unterminated line starts on a line of its own, as the result
    keeps the streams apart. It sees every byte, also past
    ``MAX_OUTPUT_BYTES``, and must not raise. The result is the same with or
    without it.
    """
    stdout = _OutputCapture("stdout")
    stderr = _OutputCapture("stderr")
    joined = None if on_output is None else _JoinedOutput(on_output)
    readers = asyncio.ensure_future(
        asyncio.gather(
            _capture(
                process.stdout,
                stdout,
                None if joined is None else joined.stdout,
                output_encoding,
            ),
            _capture(
                process.stderr,
                stderr,
                None if joined is None else joined.stderr,
                output_encoding,
            ),
        )
    )
    exited = asyncio.ensure_future(process.wait())
    timed_out = False
    left_running = False
    try:
        # A command ends once it exited and its output reached its end: a
        # child left with ``&`` that keeps the output open keeps it running.
        # ``wait`` alone returns at the exit on Python 3.14 (gh-119710).
        await asyncio.wait({exited, readers}, timeout=timeout_seconds)
        if exited.done():
            exited.result()
        if not (exited.done() and readers.done()):
            timed_out = True
            # Windows stops a process tree from its root: once the shell
            # exited, what it left with ``&`` runs on.
            left_running = sys.platform == "win32" and process.returncode is not None
            await kill(process)
        # Output written just before the exit may still be in the pipes, and a
        # process that left the group may hold them open: wait only briefly.
        await asyncio.wait({readers}, timeout=_OUTPUT_DRAIN_SECONDS)
        stderr_text = stderr.render(output_encoding)
        if timed_out:
            advice = f" {timeout_advice}" if timeout_advice else ""
            outcome = (
                "; it exited, but a process it started still holds its output"
                " and was not stopped"
                if left_running
                else " and was stopped"
            )
            stderr_text += (
                f"\n[The command timed out after {timeout_seconds}s{outcome}."
                f" The output above is what it printed until then.{advice}]"
            )
        return {
            "command": command,
            "stdout": stdout.render(output_encoding),
            "stderr": stderr_text,
            "returncode": -1 if process.returncode is None else process.returncode,
            "was_truncated": stdout.truncated or stderr.truncated,
            "timed_out": timed_out,
        }
    finally:
        await kill(process)
        for task in (exited, readers):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def run_bash(
    command: str,
    *,
    timeout_seconds: int,
    cwd: str,
    shell: str | None,
    session_id: str | None,
    login_env: bool = True,
    timeout_advice: str = "",
) -> dict[str, Any]:
    """Run ``command`` with this process's environment, after the shell's
    login profile.

    The profile is read once per session (see ``login_shell``), usually
    by an earlier ``login-env`` operation, and again after a profile file
    changed. The command runs in a non-login shell, after it sources the
    functions and aliases the profile defined, so a profile that resets
    ``PATH`` cannot drop the directories this environment put on it. A profile
    read here that fails adds ``login_env_warning`` to the result. Without
    ``login_env`` the profile is not read. The shell runs
    under ``_SESSION_GUARD``, so a sandbox that kills this helper, as one does
    to a command it stops at its own time limit, kills the command too. On
    Linux the shell, not the guard, is the OOM killer's first pick: a guard
    killed first would leave the command running.
    """
    base = dict(os.environ)
    resolved = resolve_posix_shell(shell, base)
    warnings: list[str] = []
    if login_env:
        login = login_shell(
            resolved, base, session_id=session_id, on_failure=warnings.append
        )
        base = login.env
        command_line = login.command(command)
    else:
        command_line = login_snapshot_command(resolved, command, None)
    env = shell_env(base, {}, windows=False)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-S",
        "-c",
        _SESSION_GUARD,
        *with_raised_oom_score([resolved, "-c", command_line]),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    result = await collect_bash(
        process,
        command=command,
        timeout_seconds=timeout_seconds,
        timeout_advice=timeout_advice,
    )
    if warnings:
        # The profile changed since the Host read it, and failed this time.
        result["login_env_warning"] = warnings[0]
    return result


# Leads the session a sandboxed command runs in, and kills the session's process
# group once the helper is gone. A sandbox stops a command that outlives its time
# limit by killing the helper's process group, which the command's own session is
# not in, so without it the command would run on until the sandbox is deleted.
# The guard's stdin is a pipe that only the helper holds open: end of file means
# the helper is gone. Otherwise the guard exits as the shell did. The shell's own
# stdin is an empty pipe rather than /dev/null, which a command may have deleted.
_SESSION_GUARD = """
import os, signal, subprocess, sys, threading
signal.signal(signal.SIGINT, signal.SIG_DFL)
empty, writer = os.pipe()
os.close(writer)
shell = subprocess.Popen(sys.argv[1:], stdin=empty)
os.close(empty)
def guard():
    try:
        while os.read(0, 4096):
            pass
    finally:
        os.killpg(0, signal.SIGKILL)
threading.Thread(target=guard, daemon=True).start()
code = shell.wait()
if code < 0:
    try:
        signal.signal(-code, signal.SIG_DFL)
    except (OSError, ValueError):
        pass
    os.kill(os.getpid(), -code)
sys.exit(code)
"""


def decode_output(raw: bytes, encoding: str) -> str:
    return raw.decode(encoding, errors="replace")


async def kill(process: ShellProcess) -> None:
    """Kill the process and its group, tolerating one that already exited.

    The process must lead its own group (``start_new_session``). On POSIX the
    group is killed even once the process has exited: what it started with
    ``&`` stays in the group and must not outlive the command. Long-lived work
    goes through background processes instead.

    On POSIX the process is only terminated directly when its group could not
    be killed: a second signal after a delivered SIGKILL can still win on
    macOS for a multi-threaded process, which then reports -15 instead of -9.
    """
    if process.returncode is not None:
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(process.pid, signal.SIGKILL)
        return
    if sys.platform == "win32":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(process.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            process.terminate()
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                process.terminate()
    # Briefly: up to Python 3.13 an asyncio process's ``wait`` also waits for
    # its output pipes, which a child that left the group can keep open.
    with contextlib.suppress(
        ProcessLookupError, PermissionError, OSError, TimeoutError
    ):
        await asyncio.wait_for(process.wait(), timeout=_OUTPUT_DRAIN_SECONDS)


class _OutputCapture:
    """One output stream: kept whole up to ``MAX_OUTPUT_BYTES``; past that,
    only its first and last bytes are kept.
    """

    def __init__(self, stream: str) -> None:
        self.stream = stream
        self.truncated = False
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def feed(self, chunk: bytes) -> None:
        self._total += len(chunk)
        if not self.truncated:
            self._head += chunk
            if len(self._head) <= MAX_OUTPUT_BYTES:
                return
            self.truncated = True
            chunk = bytes(self._head[OUTPUT_HEAD_BYTES:])
            del self._head[OUTPUT_HEAD_BYTES:]
        self._tail += chunk
        del self._tail[:-OUTPUT_TAIL_BYTES]

    def render(self, encoding: str) -> str:
        if not self.truncated:
            return decode_output(bytes(self._head), encoding)
        head = _decode_head(bytes(self._head), encoding)
        tail = _decode_tail(bytes(self._tail), encoding)
        omitted = self._total - len(self._head) - len(self._tail)
        return (
            f"{head}\n\n[... {omitted:,} of {self._total:,} bytes of {self.stream}"
            " omitted. Narrow the command, or send its output to a file and"
            f" search that. ...]\n\n{tail}"
        )


class _JoinedOutput:
    """Passes stdout and stderr on to one ``on_output`` as their reads return.

    Text of one stream that follows the other's unterminated line starts on a
    line of its own: joined bare, the two would show a line the command never
    printed.
    """

    def __init__(self, on_output: Callable[[str], None]) -> None:
        self._on_output = on_output
        self._last_stream: str | None = None
        self._ends_line = True

    def stdout(self, text: str) -> None:
        self._pass_on("stdout", text)

    def stderr(self, text: str) -> None:
        self._pass_on("stderr", text)

    def _pass_on(self, stream: str, text: str) -> None:
        switched = self._last_stream is not None and self._last_stream != stream
        if switched and not self._ends_line:
            text = f"\n{text}"
        self._last_stream = stream
        self._ends_line = text.endswith("\n")
        self._on_output(text)


async def _capture(
    reader: asyncio.StreamReader | None,
    capture: _OutputCapture,
    on_output: Callable[[str], None] | None = None,
    encoding: str = "utf-8",
) -> None:
    if reader is None:
        return
    decoder = (
        None
        if on_output is None
        else codecs.getincrementaldecoder(encoding)(errors="replace")
    )
    while chunk := await reader.read(65_536):
        capture.feed(chunk)
        if on_output is not None and decoder is not None:
            text = decoder.decode(chunk)
            if text:
                on_output(text)
    if on_output is not None and decoder is not None:
        text = decoder.decode(b"", final=True)
        if text:
            on_output(text)


def _decode_head(raw: bytes, encoding: str) -> str:
    """Decode ``raw`` without the partial character it may end in."""
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    return decoder.decode(raw, final=False)


def _decode_tail(raw: bytes, encoding: str) -> str:
    """Decode ``raw`` without the partial UTF-8 character it may start with."""
    if codecs.lookup(encoding).name == "utf-8":
        start = 0
        while start < min(3, len(raw)) and 0x80 <= raw[start] <= 0xBF:  # noqa: PLR2004
            start += 1
        raw = raw[start:]
    return decode_output(raw, encoding)


# Background processes
#
# A process started in a sandbox must outlive the helper call that started it,
# so one server per Session owns the processes and their terminals. Each helper
# call is a client: it finds the server through files in a private state
# directory, starts one when none answers, sends one request and exits. The
# server leaves when its client is gone for good, or when nothing runs and no
# request came for a while.
#
# Another Harness runtime has a sibling server. This one is separate because
# the helper must stay one self-contained file. Its framing and stop sequence
# differ on purpose, but a fix to the token check, the stop's signals and
# grace, or the reaping of a group's processes in one likely applies to the
# other.

PROCESS_ENV_DEFAULTS = {
    "TERM": "xterm-256color",
    "COLUMNS": "120",
    "LINES": "40",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "LESS": "-FX",
    "DEBIAN_FRONTEND": "noninteractive",
}
"""Variables a background process gets unless its environment sets them."""

PROCESS_SERVER_ARGUMENT = "process-server"
"""The script argument that runs the process server instead of an operation."""

_PROCESS_TOKEN_ENV = "MISTRALAI_VIBE_PROCESS_SERVER_TOKEN"
_PROCESS_PROTOCOL_VERSION = 1
_PROCESS_SERVER_HOST = "127.0.0.1"
_PROCESS_STATE_ROOT = os.path.join("mistralai-vibe-harness", "processes")
_PROCESS_FALLBACK_STATE_ROOT = "mistralai-vibe-harness-processes"
_PROCESS_FRAME_BYTES = 8 * 1_024 * 1_024
_PROCESS_STARTUP_SECONDS = 10.0
_PROCESS_CONNECT_SECONDS = 5.0
_PROCESS_RESPONSE_SECONDS = 30.0
_PROCESS_REQUEST_READ_SECONDS = 10.0
_PROCESS_STOP_GRACE_SECONDS = 2.0
_PROCESS_IDLE_SECONDS = 600.0
_PROCESS_ABANDONED_SECONDS = 3_600.0
_PROCESS_MAX_WAIT_MS = 5_000
_PROCESS_MAX_POLL_BYTES = 1_024 * 1_024
_PROCESS_MAX_GRACE_MS = 30_000
_PROCESS_TRACK_SECONDS = 0.5
_PROCESS_UNREAD_LIMIT = 16 * 1_024 * 1_024
_PROCESS_WRITE_SECONDS = 1.0
_PR_SET_CHILD_SUBREAPER = 36

# The monotonic time a process table's read began, and the table: each pid's
# parent pid, group id and whether it exited.
_ProcessSnapshot = tuple[float, dict[int, tuple[int, int, bool]]]

# Runs in the child before the shell: makes the terminal the controlling one,
# undoes the signal state a Python parent leaves behind and, on Linux, makes the
# process the OOM killer's first pick (see COMMAND_OOM_SCORE_ADJ), then becomes
# the shell, so the shell keeps this process's pid and group.
_PROCESS_BOOTSTRAP = f"""
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
if sys.platform.startswith("linux"):
    try:
        with open("/proc/self/oom_score_adj", "w") as oom_score_adj:
            oom_score_adj.write("{COMMAND_OOM_SCORE_ADJ}")
    except OSError:
        pass
if hasattr(signal, "pthread_sigmask"):
    signal.pthread_sigmask(signal.SIG_SETMASK, [])
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
    number = getattr(signal, name, None)
    if number is not None:
        signal.signal(number, signal.SIG_DFL)
os.execv(sys.argv[1], [sys.argv[1], "-c", sys.argv[2]])
"""


class _RefusedAtConnectError(ConnectionRefusedError):
    """Nothing listens at the recorded endpoint: the server is gone."""


def run_process_operation(request: Mapping[str, Any]) -> dict[str, Any]:
    """Send one background-process operation to the Session's process server.

    Starts the server first when none answers. Returns the server's outcome:
    ``{"outcome": "succeeded", "value": ...}`` or ``{"outcome": "failed",
    "code": ..., "message": ...}``. Raises ``OSError`` when the server cannot
    be reached or started.
    """
    if os.name == "nt":
        return _process_failure(
            "unsupported_platform", "Background processes need a POSIX sandbox"
        )
    session_id = str(request["sessionId"])
    operation = str(request["operation"])
    payload = request.get("payload") or {}
    directory = _process_state_directory(session_id)
    frame = {
        "type": "operation",
        "sessionId": session_id,
        "owner": str(request["owner"]),
        "operation": operation,
        "payload": payload,
    }
    timeout = (
        _PROCESS_RESPONSE_SECONDS
        + min(int(payload.get("waitMs", 0)), _PROCESS_MAX_WAIT_MS) / 1_000
    )
    if operation == "stop":
        # The server answers a stop once its processes are gone, which takes
        # up to two graces: one after SIGTERM, one after SIGKILL.
        timeout += (
            2 * min(int(payload.get("graceMs", 0)), _PROCESS_MAX_GRACE_MS) / 1_000
        )
    if operation == "shutdown":
        return _shut_down_process_server(directory, frame, timeout)
    for attempt in range(2):
        endpoint = _process_server_endpoint(directory, session_id)
        try:
            return _send_process_frame(endpoint, frame, timeout)
        except _RefusedAtConnectError:
            with _startup_lock(directory):
                _remove_unowned_endpoint(directory)
            if attempt:
                raise
    raise AssertionError("unreachable")


def serve_processes(argv: Sequence[str]) -> int:
    """Run the process server for the Session named in ``argv``."""
    if len(argv) != 3 or argv[1] != "--session-id":  # noqa: PLR2004
        return _usage()
    token = os.environ.pop(_PROCESS_TOKEN_ENV, "")
    if not token:
        sys.stderr.write("process server needs its token\n")
        return 2
    import fcntl

    session_id = argv[2]
    directory = _process_state_directory(session_id)
    become_subreaper()
    lock = os.open(
        os.path.join(directory, "server.lock"), os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.stderr.write("process server is already running\n")
            return 1
        server = ProcessServer(session_id, token)
        with _ProcessTCPServer(
            (_PROCESS_SERVER_HOST, 0), _ProcessRequestHandler
        ) as tcp:
            tcp.process_server = server
            server.network = tcp
            endpoint_path = os.path.join(directory, "endpoint.json")
            endpoint = {
                "host": _PROCESS_SERVER_HOST,
                "port": tcp.server_address[1],
                "token": token,
                "pid": os.getpid(),
                "protocolVersion": _PROCESS_PROTOCOL_VERSION,
            }
            _write_private_json(endpoint_path, endpoint)
            threading.Thread(target=server.watch_idle, daemon=True).start()
            try:
                tcp.serve_forever(poll_interval=0.05)
            finally:
                server.stop_all()
                _remove_own_endpoint(endpoint_path, os.getpid())
    finally:
        os.close(lock)
    return 0


class ProcessTree:
    """A process started in a new session, and the descendants that left its group.

    The process called setsid before exec, so its pid names its group, and a
    pid is not reused while a group of that id exists. A descendant can still
    leave the group with setsid or setpgid: :meth:`track` and :meth:`signal`
    find those that descend from the process, or from one found earlier, by
    walking the process table. One reparented away before any walk saw it is
    out of reach.
    """

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self._reap_lock = threading.Lock()
        self._outside_lock = threading.Lock()
        self._outside: dict[int, int] = {}
        self._tracked_read_at = float("-inf")

    def group_is_alive(self) -> bool:
        """Whether a process of the group runs: the root or what it left behind."""
        self._reap_group_orphans()
        self.process.poll()
        try:
            os.killpg(self.process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def is_alive(self) -> bool:
        """Whether the group, or a descendant found outside it, still runs."""
        if self.group_is_alive():
            return True
        with self._outside_lock:
            outside = dict(self._outside)
        if not outside:
            return False
        table = read_process_table()
        _reap_adopted(table, outside)
        return bool(_live_processes(table, outside))

    def track(self, snapshot: _ProcessSnapshot | None = None) -> None:
        """Record the descendants now outside the group; forget those that exited.

        Walks ``snapshot`` when given, else a process table read now. A table
        read before the last one walked is skipped: it would forget the
        descendants that one found.
        """
        read_at, table = snapshot or read_process_snapshot()
        with self._outside_lock:
            if read_at < self._tracked_read_at:
                return
            self._tracked_read_at = read_at
            _reap_adopted(table, self._outside)
            live = _live_processes(table, self._outside)
            live.update(_descendants_outside_group(table, self.process.pid, live))
            self._outside = live

    def signal(self, number: int) -> None:
        """Send ``number`` to the group and to every descendant outside it."""
        self.track()
        if self.group_is_alive():
            try:
                os.killpg(self.process.pid, number)
            except ProcessLookupError:
                pass
            except OSError:
                with contextlib.suppress(OSError):
                    os.kill(self.process.pid, number)
        with self._outside_lock:
            outside = dict(self._outside)
        own_group = os.getpgrp()
        signalled: set[int] = set()
        for pid, group in outside.items():
            if group in outside and group not in {own_group, self.process.pid}:
                # The group's leader descends from the process: so does the group.
                if group not in signalled:
                    signalled.add(group)
                    with contextlib.suppress(OSError):
                        os.killpg(group, number)
            elif pid != os.getpid():
                with contextlib.suppress(OSError):
                    os.kill(pid, number)

    def _reap_group_orphans(self) -> None:
        # As a subreaper, this process adopts the group's orphans and must reap
        # them, or their zombies would keep the group alive.
        if sys.platform != "linux" or not hasattr(os, "waitid"):
            return
        root = self.process.pid
        with self._reap_lock:
            while True:
                try:
                    child = os.waitid(
                        os.P_PGID, root, os.WEXITED | os.WNOHANG | os.WNOWAIT
                    )
                except ChildProcessError:
                    return
                if child is None:
                    return
                if child.si_pid == root:
                    if self.process.poll() is None:
                        return
                    continue
                with contextlib.suppress(ChildProcessError):
                    os.waitid(os.P_PID, child.si_pid, os.WEXITED | os.WNOHANG)


def stop_process_trees(
    trees: Sequence[ProcessTree], grace_seconds: float
) -> list[bool]:
    """Stop each tree: SIGTERM, then SIGKILL to what is left after a grace.

    Returns, for each tree, whether nothing of it was left once a second grace
    ran out.
    """
    for tree in trees:
        tree.track()
    for number in (signal.SIGTERM, signal.SIGKILL):
        live = [tree for tree in trees if tree.is_alive()]
        for tree in live:
            tree.signal(number)
        deadline = time.monotonic() + grace_seconds
        while live and time.monotonic() < deadline:
            time.sleep(0.02)
            live = [tree for tree in live if tree.is_alive()]
    return [not tree.is_alive() for tree in trees]


def become_subreaper() -> None:
    """Adopt orphaned descendants on Linux instead of leaving them to init.

    For a process that owns background processes and nothing else: a
    container's init may never reap the orphans, and their zombies would keep a
    stopped group alive. Best effort: without it, init still adopts them.
    """
    if sys.platform != "linux":
        return
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    except (AttributeError, OSError):
        return


def read_process_snapshot() -> _ProcessSnapshot:
    """A process table, and the monotonic time its read began."""
    read_at = time.monotonic()
    return read_at, read_process_table()


def read_process_table() -> dict[int, tuple[int, int, bool]]:
    """Map each visible pid to its parent pid, group id and whether it exited.

    Reads ``/proc`` where there is one, else asks ``ps``; empty when neither
    answers, so no descendant outside a group is found.
    """
    if os.path.isdir("/proc/self/task"):
        return _proc_process_table()
    return _ps_process_table()


def _proc_process_table() -> dict[int, tuple[int, int, bool]]:
    table: dict[int, tuple[int, int, bool]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join("/proc", name, "stat"), "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        # The command name may hold spaces and parentheses: fields follow the last.
        fields = raw[raw.rfind(b")") + 2 :].split()
        if len(fields) < 3:  # noqa: PLR2004
            continue
        table[int(name)] = (int(fields[1]), int(fields[2]), fields[0] in {b"Z", b"X"})
    return table


def _ps_process_table() -> dict[int, tuple[int, int, bool]]:
    try:
        completed = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="],
            input=b"",
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, tuple[int, int, bool]] = {}
    for line in completed.stdout.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) < 4:  # noqa: PLR2004
            continue
        with contextlib.suppress(ValueError):
            table[int(fields[0])] = (
                int(fields[1]),
                int(fields[2]),
                fields[3].startswith("Z"),
            )
    return table


def _descendants_outside_group(
    table: Mapping[int, tuple[int, int, bool]], root: int, known: Mapping[int, int]
) -> dict[int, int]:
    """The live processes under ``root``, its group or ``known`` but not in the group."""
    children: dict[int, list[int]] = {}
    for pid, (parent, _, _) in table.items():
        children.setdefault(parent, []).append(pid)
    pending = [root, *known]
    pending.extend(pid for pid, (_, group, _) in table.items() if group == root)
    seen: set[int] = set()
    found: dict[int, int] = {}
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        row = table.get(pid)
        if row is not None and row[1] != root and not row[2]:
            found[pid] = row[1]
        pending.extend(children.get(pid, ()))
    return found


def _live_processes(
    table: Mapping[int, tuple[int, int, bool]], known: Mapping[int, int]
) -> dict[int, int]:
    # A pid still in its recorded group is taken to be the same process.
    live: dict[int, int] = {}
    for pid, group in known.items():
        row = table.get(pid)
        if row is not None and row[1] == group and not row[2]:
            live[pid] = group
    return live


def _reap_adopted(
    table: Mapping[int, tuple[int, int, bool]], known: Mapping[int, int]
) -> None:
    # Reaps the exited ones this process adopted as a subreaper. The table
    # must show each as this process's exited child: its pid cannot be reused
    # before it is reaped, so no other child's exit status is taken.
    parent = os.getpid()
    for pid, group in known.items():
        if table.get(pid) == (parent, group, True):
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)


class _ProcessRecord:
    """One process the server started, and what its client has not read yet."""

    def __init__(
        self, owner: str, process: subprocess.Popen[bytes], master_fd: int
    ) -> None:
        self.owner = owner
        self.process = process
        self.tree = ProcessTree(process)
        self.master_fd = master_fd
        self.terminal_lock = threading.Lock()
        self.terminal_closed = False
        self.unread = bytearray()
        self.unread_start = 0
        self.version = 0
        self.root_exit_code: int | None = None
        self.group_alive = True
        self.ended = False
        self.discarded = False
        self.tracked_at = 0.0

    @property
    def end_cursor(self) -> int:
        return self.unread_start + len(self.unread)

    def close_terminal(self) -> None:
        # Under the lock a write holds: once closed, the descriptor's number
        # may name another process's terminal.
        with self.terminal_lock:
            if self.terminal_closed:
                return
            self.terminal_closed = True
            os.close(self.master_fd)


class ProcessServer:
    """Starts, reads, writes and stops a Session's processes for its client.

    ``unread_limit`` bounds each process's output the client has not
    acknowledged: past it the server stops reading the process's terminal, and
    the process blocks on output as on a full pipe until a poll acknowledges
    some. The server leaves once nothing runs and no request came for
    ``idle_seconds``, and stops everything and leaves when none came for
    ``abandoned_seconds``, both measured on ``clock``.
    """

    def __init__(
        self,
        session_id: str,
        token: str,
        *,
        unread_limit: int = _PROCESS_UNREAD_LIMIT,
        idle_seconds: float = _PROCESS_IDLE_SECONDS,
        abandoned_seconds: float = _PROCESS_ABANDONED_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session_id = session_id
        self.token = token
        self.unread_limit = unread_limit
        self.idle_seconds = idle_seconds
        self.abandoned_seconds = abandoned_seconds
        self.clock = clock
        self.network: socketserver.BaseServer | None = None
        self.condition = threading.Condition()
        self.records: dict[str, _ProcessRecord] = {}
        self.owner: str | None = None
        # The clients a later one replaced: their late requests stop nothing.
        self.past_owners: set[str] = set()
        self.last_request = clock()
        self.closing = False
        self._snapshot_lock = threading.Lock()
        self._snapshot: _ProcessSnapshot | None = None

    def dispatch(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        """Answer one request frame from a client."""
        token = frame.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(
            token.encode("utf-8"), self.token.encode("utf-8")
        ):
            return _process_failure("authentication_failed", "Invalid server token")
        if frame.get("sessionId") != self.session_id:
            return _process_failure("foreign_session", "Server runs another Session")
        with self.condition:
            self.last_request = self.clock()
        if frame.get("type") == "handshake":
            return _process_success({"protocolVersion": _PROCESS_PROTOCOL_VERSION})
        owner = str(frame.get("owner"))
        operation = frame.get("operation")
        payload = frame.get("payload") or {}
        if operation == "shutdown":
            return self.shut_down(owner)
        handlers = {
            "start": lambda: self.start(owner, payload),
            "poll": lambda: self.poll(payload),
            "write": lambda: self.write(payload),
            "stop": lambda: self.stop(payload),
        }
        handler = handlers.get(str(operation))
        if handler is None:
            return _process_failure(
                "invalid_request", f"Unknown operation: {operation}"
            )
        self.take_over(owner)
        return handler()

    def take_over(self, owner: str) -> None:
        """Stop what an earlier client started: only one client drives a Session."""
        with self.condition:
            if self.owner == owner:
                return
            if self.owner is not None:
                self.past_owners.add(self.owner)
            self.owner = owner
            previous = [
                record for record in self.records.values() if record.owner != owner
            ]
            self.records = {
                key: record
                for key, record in self.records.items()
                if record.owner == owner
            }
            for record in previous:
                record.discarded = True
                record.unread.clear()
            self.condition.notify_all()
        stop_process_trees(
            [record.tree for record in previous], _PROCESS_STOP_GRACE_SECONDS
        )

    def start(self, owner: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        import pty

        terminal_id = str(payload["terminalId"])
        cwd = os.path.expanduser(str(payload["cwd"]))
        if not os.path.isdir(cwd):
            return _process_failure(
                "invalid_working_directory",
                "Working directory must exist and be a directory",
            )
        env = dict(os.environ)
        for name, value in PROCESS_ENV_DEFAULTS.items():
            env.setdefault(name, value)
        env.update({str(key): str(value) for key, value in payload["env"].items()})
        try:
            shell = resolve_posix_shell(payload.get("shell"), env)
        except ShellNotFoundError as exc:
            return _process_failure("shell_not_found", str(exc))
        login = login_shell(shell, env, session_id=self.session_id)
        env = login.env
        master_fd, slave_fd = pty.openpty()
        try:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    _PROCESS_BOOTSTRAP,
                    shell,
                    login.command(payload["command"]),
                ],
                cwd=cwd,
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            os.close(master_fd)
            return _process_failure("spawn_failed", str(exc))
        except BaseException:
            os.close(master_fd)
            raise
        finally:
            os.close(slave_fd)
        os.set_blocking(master_fd, False)
        record = _ProcessRecord(owner, process, master_fd)
        with self.condition:
            self.records[terminal_id] = record
        threading.Thread(target=self.drain, args=(record,), daemon=True).start()
        return _process_success({"pid": process.pid})

    def poll(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Wait until a polled process changed or printed, then report each one.

        ``processes`` maps each terminal to the cursor and version its client
        holds; output before a cursor was received and is dropped here. The
        ``maxBytes`` budget is shared fairly among the processes with output.
        """
        wanted: Mapping[str, Mapping[str, int]] = payload["processes"]
        wait_seconds = min(int(payload.get("waitMs", 0)), _PROCESS_MAX_WAIT_MS) / 1_000
        budget = min(int(payload.get("maxBytes", 0)), _PROCESS_MAX_POLL_BYTES)
        deadline = time.monotonic() + wait_seconds
        with self.condition:
            for terminal_id, held in wanted.items():
                record = self.records.get(terminal_id)
                if record is not None:
                    _drop_read_output(record, int(held["cursor"]))
            # Acknowledged output makes room for processes that were held back.
            self.condition.notify_all()
            while not self._changed(wanted):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(remaining)
            cursors = {
                terminal_id: max(int(held["cursor"]), record.unread_start)
                for terminal_id, held in wanted.items()
                if (record := self.records.get(terminal_id)) is not None
            }
            shares = _fair_shares(
                {
                    terminal_id: max(0, self.records[terminal_id].end_cursor - cursor)
                    for terminal_id, cursor in cursors.items()
                },
                budget,
            )
            processes: dict[str, Any] = {}
            for terminal_id in wanted:
                record = self.records.get(terminal_id)
                if record is None:
                    processes[terminal_id] = {"state": "missing"}
                    continue
                cursor = cursors[terminal_id]
                offset = cursor - record.unread_start
                chunk = bytes(record.unread[offset : offset + shares[terminal_id]])
                next_cursor = cursor + len(chunk)
                processes[terminal_id] = {
                    "state": "live",
                    "outputBase64": base64.b64encode(chunk).decode("ascii"),
                    "cursor": next_cursor,
                    "version": record.version,
                    "rootExitCode": record.root_exit_code,
                    "groupAlive": record.group_alive,
                    "ended": record.ended and next_cursor == record.end_cursor,
                }
        return _process_success({"processes": processes})

    def _changed(self, wanted: Mapping[str, Mapping[str, int]]) -> bool:
        for terminal_id, held in wanted.items():
            record = self.records.get(terminal_id)
            if (
                record is None
                or record.version != int(held["version"])
                or record.end_cursor > int(held["cursor"])
            ):
                return True
        return False

    def write(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self.condition:
            record = self.records.get(str(payload["terminalId"]))
        if record is None:
            return _process_failure("not_running", "Process is not running")
        data = base64.b64decode(str(payload["dataBase64"]))
        with record.terminal_lock:
            if record.terminal_closed:
                return _process_failure("not_running", "Process is not running")
            try:
                written = _write_terminal(record.master_fd, data)
            except OSError as exc:
                return _process_failure("write_failed", str(exc))
        return _process_success({"bytesWritten": written})

    def stop(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Stop processes and what descends from them, all in this one request.

        Sends SIGTERM, then SIGKILL to what is left after ``graceMs``, and
        answers once everything is gone or a second grace ran out.
        """
        grace_seconds = min(int(payload["graceMs"]), _PROCESS_MAX_GRACE_MS) / 1_000
        with self.condition:
            found = {
                str(terminal_id): self.records[str(terminal_id)]
                for terminal_id in payload["terminalIds"]
                if str(terminal_id) in self.records
            }
        contained = stop_process_trees(
            [record.tree for record in found.values()], grace_seconds
        )
        processes: dict[str, Any] = {
            str(terminal_id): {"state": "missing"}
            for terminal_id in payload["terminalIds"]
        }
        for index, (terminal_id, record) in enumerate(found.items()):
            self._observe(record)
            with self.condition:
                processes[terminal_id] = {
                    "state": "live",
                    "version": record.version,
                    "rootExitCode": record.root_exit_code,
                    "groupAlive": record.group_alive,
                    "stopped": contained[index],
                }
        return _process_success({"processes": processes})

    def shut_down(self, owner: str) -> dict[str, Any]:
        """Stop everything and leave, unless a later client replaced ``owner``.

        A client the server never heard from takes over first: a run that
        resumes a Session and starts nothing still stops what the run before
        it left. A replaced client's late shutdown stops nothing.
        """
        with self.condition:
            if owner in self.past_owners:
                return _process_success({})
            self.closing = True
        self.take_over(owner)
        self.stop_all()
        self._leave()
        return _process_success({})

    def stop_all(self) -> None:
        with self.condition:
            records = list(self.records.values())
        stop_process_trees(
            [record.tree for record in records], _PROCESS_STOP_GRACE_SECONDS
        )

    def watch_idle(self) -> None:
        """Check :meth:`leave_if_idle` every second until the server leaves."""
        while not self.leave_if_idle():
            time.sleep(1.0)

    def leave_if_idle(self) -> bool:
        """Leave if no request came for long enough; return whether it is leaving.

        Leaves once nothing runs and the client was quiet for ``idle_seconds``.
        A client quiet for ``abandoned_seconds`` is gone for good: its
        processes are stopped first.
        """
        with self.condition:
            if self.closing:
                return True
            quiet = self.clock() - self.last_request
            running = any(not record.ended for record in self.records.values())
            abandoned = quiet >= self.abandoned_seconds
            if not abandoned and (running or quiet < self.idle_seconds):
                return False
            self.closing = True
        if abandoned:
            self.stop_all()
        self._leave()
        return True

    def _leave(self) -> None:
        network = self.network
        if network is not None:
            threading.Thread(target=network.shutdown, daemon=True).start()

    def drain(self, record: _ProcessRecord) -> None:
        """Collect a process's output until it and all its group have exited.

        Holds off while the client has ``unread_limit`` bytes of it to read.
        """
        import select

        exited = False
        while True:
            if self._backlog_is_full(record):
                self._observe(record)
                continue
            readable, _, _ = select.select(
                [record.master_fd], [], [], 0 if exited else 0.1
            )
            if readable:
                try:
                    chunk = os.read(record.master_fd, 64 * 1_024)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if chunk:
                    self._append(record, chunk)
                    continue
            if exited:
                break
            if not self._observe(record):
                # The process may have printed and exited since the select:
                # its terminal still holds that output, so read it first.
                exited = True
                continue
            if readable:
                # Every terminal end is closed, but the process still runs.
                time.sleep(0.1)
        record.close_terminal()
        with self.condition:
            record.ended = True
            record.version += 1
            self.condition.notify_all()

    def _backlog_is_full(self, record: _ProcessRecord) -> bool:
        with self.condition:
            if record.discarded or len(record.unread) < self.unread_limit:
                return False
            self.condition.wait(0.1)
            return True

    def _append(self, record: _ProcessRecord, chunk: bytes) -> None:
        with self.condition:
            if record.discarded:
                return
            record.unread.extend(chunk)
            self.condition.notify_all()

    def _observe(self, record: _ProcessRecord) -> bool:
        """Record whether the process runs, and return it."""
        now = time.monotonic()
        if now - record.tracked_at >= _PROCESS_TRACK_SECONDS:
            record.tracked_at = now
            record.tree.track(self._recent_snapshot())
        root_exit_code = record.process.poll()
        group_alive = record.tree.group_is_alive()
        with self.condition:
            if (
                record.root_exit_code != root_exit_code
                or record.group_alive != group_alive
            ):
                record.root_exit_code = root_exit_code
                record.group_alive = group_alive
                record.version += 1
                self.condition.notify_all()
        return root_exit_code is None or group_alive

    def _recent_snapshot(self) -> _ProcessSnapshot:
        # One process table serves every process's periodic track: reading it
        # is a /proc scan, or a ps run where there is no /proc. Stops read
        # their own, so they see descendants started since.
        with self._snapshot_lock:
            if (
                self._snapshot is None
                or time.monotonic() - self._snapshot[0] >= _PROCESS_TRACK_SECONDS
            ):
                self._snapshot = read_process_snapshot()
            return self._snapshot


class _ProcessTCPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    process_server: ProcessServer


class _ProcessRequestHandler(socketserver.StreamRequestHandler):
    def setup(self) -> None:
        self.request.settimeout(_PROCESS_REQUEST_READ_SECONDS)
        super().setup()

    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _ProcessTCPServer)
        try:
            raw = self.rfile.readline(_PROCESS_FRAME_BYTES + 1)
            frame = json.loads(raw.decode("utf-8"))
            if not raw.endswith(b"\n") or not isinstance(frame, dict):
                raise ValueError("frame must be one JSON object and a newline")
            self.request.settimeout(None)
            response = server.process_server.dispatch(frame)
        except (OSError, ValueError) as exc:
            response = _process_failure("invalid_request", str(exc))
        except (KeyError, TypeError) as exc:
            response = _process_failure("invalid_request", f"Malformed request: {exc}")
        self.wfile.write(
            json.dumps(response, ensure_ascii=True).encode("ascii") + b"\n"
        )
        self.wfile.flush()


def _process_success(value: Any) -> dict[str, Any]:
    return {"outcome": "succeeded", "value": value}


def _process_failure(code: str, message: str) -> dict[str, Any]:
    return {"outcome": "failed", "code": code, "message": message}


def _drop_read_output(record: _ProcessRecord, cursor: int) -> None:
    received = min(cursor, record.end_cursor) - record.unread_start
    if received > 0:
        del record.unread[:received]
        record.unread_start += received


def _fair_shares(available: Mapping[str, int], budget: int) -> dict[str, int]:
    """Split ``budget`` so no process's output waits behind another's."""
    shares: dict[str, int] = {}
    remaining = budget
    ordered = sorted(available, key=available.__getitem__)
    for position, key in enumerate(ordered):
        share = min(available[key], remaining // (len(ordered) - position))
        shares[key] = share
        remaining -= share
    return shares


def _write_terminal(master_fd: int, data: bytes) -> int:
    import select

    remaining = memoryview(data)
    total = 0
    deadline = time.monotonic() + _PROCESS_WRITE_SECONDS
    while remaining:
        try:
            written = os.write(master_fd, remaining)
        except BlockingIOError:
            written = 0
        total += written
        remaining = remaining[written:]
        timeout = deadline - time.monotonic()
        if not remaining or timeout <= 0:
            break
        _, writable, _ = select.select([], [master_fd], [], timeout)
        if not writable:
            break
    return total


def _process_server_endpoint(directory: str, session_id: str) -> dict[str, Any]:
    endpoint = _read_endpoint(directory)
    if endpoint is not None and _answers(endpoint, session_id):
        return endpoint
    with _startup_lock(directory):
        endpoint = _read_endpoint(directory)
        if endpoint is not None and _answers(endpoint, session_id):
            return endpoint
        _remove_unowned_endpoint(directory)
        return _start_process_server(directory, session_id)


def _start_process_server(directory: str, session_id: str) -> dict[str, Any]:
    token = secrets.token_urlsafe(32)
    log = os.open(
        os.path.join(directory, "server.log"),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    stdin = closed_input()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                os.path.abspath(__file__),
                PROCESS_SERVER_ARGUMENT,
                "--session-id",
                session_id,
            ],
            cwd=directory,
            env={**os.environ, _PROCESS_TOKEN_ENV: token},
            stdin=stdin,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
    finally:
        os.close(stdin)
        os.close(log)
    deadline = time.monotonic() + _PROCESS_STARTUP_SECONDS
    while time.monotonic() < deadline:
        endpoint = _read_endpoint(directory)
        if (
            endpoint is not None
            and endpoint.get("pid") == process.pid
            and _answers(endpoint, session_id)
        ):
            return endpoint
        if process.poll() is not None:
            break
        time.sleep(0.02)
    if process.poll() is None:
        process.kill()
        process.wait()
    raise OSError(f"Background process server did not start: {_log_tail(directory)}")


def _shut_down_process_server(
    directory: str, frame: Mapping[str, Any], timeout: float
) -> dict[str, Any]:
    endpoint = _read_endpoint(directory)
    if endpoint is None:
        return _process_success({})
    try:
        response = _send_process_frame(endpoint, frame, timeout)
    except _RefusedAtConnectError:
        with _startup_lock(directory):
            _remove_unowned_endpoint(directory)
        return _process_success({})
    deadline = time.monotonic() + _PROCESS_STARTUP_SECONDS
    while time.monotonic() < deadline:
        current = _read_endpoint(directory)
        if current is None or current.get("pid") != endpoint.get("pid"):
            break
        time.sleep(0.02)
    return response


def _answers(endpoint: Mapping[str, Any], session_id: str) -> bool:
    if endpoint.get("protocolVersion") != _PROCESS_PROTOCOL_VERSION:
        return False
    try:
        response = _send_process_frame(
            endpoint,
            {"type": "handshake", "sessionId": session_id},
            _PROCESS_CONNECT_SECONDS,
        )
    except (OSError, ValueError):
        return False
    return response.get("outcome") == "succeeded"


def _send_process_frame(
    endpoint: Mapping[str, Any], frame: Mapping[str, Any], timeout: float
) -> dict[str, Any]:
    try:
        connection = socket.create_connection(
            (str(endpoint["host"]), int(endpoint["port"])),
            timeout=_PROCESS_CONNECT_SECONDS,
        )
    except ConnectionRefusedError as exc:
        raise _RefusedAtConnectError(exc.errno, str(exc)) from exc
    with connection:
        connection.settimeout(timeout)
        message = {**frame, "token": endpoint["token"]}
        connection.sendall(json.dumps(message).encode("utf-8") + b"\n")
        with connection.makefile("rb") as stream:
            raw = stream.readline(_PROCESS_FRAME_BYTES + 1)
    if not raw.endswith(b"\n"):
        raise OSError("Background process server closed the connection")
    response = json.loads(raw.decode("utf-8"))
    if not isinstance(response, dict):
        raise ValueError("Background process server sent a malformed response")
    return response


@contextlib.contextmanager
def _startup_lock(directory: str) -> Iterator[None]:
    import fcntl

    descriptor = os.open(
        os.path.join(directory, "startup.lock"), os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _remove_unowned_endpoint(directory: str) -> None:
    """Forget the recorded endpoint unless a running server holds its lock.

    Only under the startup lock: a server starting meanwhile would lose its
    endpoint.
    """
    import fcntl

    descriptor = os.open(
        os.path.join(directory, "server.lock"), os.O_RDWR | os.O_CREAT, 0o600
    )
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(directory, "endpoint.json"))
    finally:
        os.close(descriptor)


def _read_endpoint(directory: str) -> dict[str, Any] | None:
    try:
        with open(os.path.join(directory, "endpoint.json"), encoding="utf-8") as handle:
            endpoint = json.load(handle)
    except (OSError, ValueError):
        return None
    return endpoint if isinstance(endpoint, dict) else None


def _remove_own_endpoint(path: str, pid: int) -> None:
    try:
        with open(path, encoding="utf-8") as handle:
            endpoint = json.load(handle)
    except (OSError, ValueError):
        return
    if isinstance(endpoint, dict) and endpoint.get("pid") == pid:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


def _write_private_json(path: str, value: Mapping[str, Any]) -> None:
    temporary = f"{path}.{os.getpid()}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _log_tail(directory: str) -> str:
    try:
        with open(
            os.path.join(directory, "server.log"), encoding="utf-8", errors="replace"
        ) as handle:
            return handle.read()[-2_000:].strip() or "no output"
    except OSError:
        return "no output"


def _process_state_directory(session_id: str) -> str:
    """The Session's private state directory, created if needed.

    Under ``$XDG_STATE_HOME`` (or ``~/.local/state``), else under the temporary
    directory; owned by this user and closed to everyone else.
    """
    name = "session-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    try:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(
            str(Path.home()), ".local", "state"
        )
        root = _private_directory(os.path.join(base, _PROCESS_STATE_ROOT))
    except (OSError, KeyError, RuntimeError):
        root = _private_directory(
            os.path.join(tempfile.gettempdir(), _PROCESS_FALLBACK_STATE_ROOT)
        )
    return _private_directory(os.path.join(root, name))


def _private_directory(path: str) -> str:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid():
            raise PermissionError(f"State directory is not this user's: {path}")
        os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    return path


# Script entry point


def encode_request(request: Mapping[str, Any]) -> str:
    """Encode a request for the ``--request-base64`` argument."""
    payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(zlib.compress(payload)).decode("ascii")


def decode_request(encoded: str) -> dict[str, Any]:
    payload = zlib.decompress(base64.urlsafe_b64decode(encoded.encode("ascii")))
    request = json.loads(payload.decode("utf-8"))
    if not isinstance(request, dict):
        raise TypeError("request must be a JSON object")
    return request


def _run_operation(operation: str, request: Mapping[str, Any]) -> Any:
    operations: dict[str, Callable[[Mapping[str, Any]], Any]] = {
        "file": run_file_tool,
        "save-tool-result": save_tool_result,
        "skills-scan": scan_skills,
        "skills-install": install_skills,
        "bash": _run_bash_request,
        "login-env": read_sandbox_login_env,
        "process": run_process_operation,
    }
    run = operations.get(operation)
    if run is None:
        raise ValueError(f"Unsupported sandbox helper operation: {operation}")
    return run(request)


def _run_bash_request(request: Mapping[str, Any]) -> dict[str, Any]:
    return asyncio.run(
        run_bash(
            request["command"],
            timeout_seconds=request["timeout_seconds"],
            cwd=request["cwd"],
            shell=request.get("shell"),
            session_id=request.get("session_id"),
            login_env=request.get("login_env", True),
            timeout_advice=request.get("timeout_advice", ""),
        )
    )


def take_request_file(path: str) -> str:
    """Read a payload streamed into ``path``, and delete the file."""
    try:
        with open(path, encoding="ascii") as handle:
            return handle.read()
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def main(argv: Sequence[str]) -> int:
    """Run one operation and print its JSON response; exit 0 unless unusable."""
    if argv and argv[0] == PROCESS_SERVER_ARGUMENT:
        return serve_processes(argv)
    if len(argv) != 3:  # noqa: PLR2004
        return _usage()
    if argv[1] == "--request-base64":
        encoded = argv[2]
    elif argv[1] == "--request-file":
        encoded = take_request_file(argv[2])
    else:
        return _usage()
    request = decode_request(encoded)
    try:
        response: dict[str, Any] = {
            "ok": True,
            "result": _run_operation(argv[0], request),
        }
    except (OSError, UnicodeError, ValueError, ShellNotFoundError, TimeoutError) as exc:
        response = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(response, ensure_ascii=True))
    sys.stdout.flush()
    return 0


def _usage() -> int:
    sys.stderr.write(
        "usage: <operation> (--request-base64 <payload> | --request-file <path>)\n"
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
