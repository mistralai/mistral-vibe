from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
import contextlib
from contextlib import asynccontextmanager
from functools import lru_cache
import locale
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
from typing import NamedTuple

import anyio

from vibe.observability.logging import logger
from vibe.utils.platform import PRIVATE_DIRECTORY_MODE, is_windows

_GROUP_OTHER = 0o077


def ensure_private_dir(directory: Path) -> None:
    """Create ``directory`` owner-only and strip group/other permission bits on POSIX."""
    directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    if is_windows():
        return
    mode = stat.S_IMODE(os.lstat(directory).st_mode)
    if mode & _GROUP_OTHER:
        os.chmod(directory, mode & ~_GROUP_OTHER)


class ReadSafeResult(NamedTuple):
    r"""Text decoded from a file, the codec used, and the detected newline style.

    ``text`` is always normalized to use ``\n`` line endings regardless of the
    original file. ``newline`` records the original style (``"\n"``, ``"\r\n"``,
    or ``"\r"``) so callers can round-trip writes via ``open(..., newline=...)``.
    When no newline is present, defaults to ``os.linesep`` to match Python's
    default text-mode write behavior.
    """

    text: str
    encoding: str
    newline: str = os.linesep


def _detect_newline(text: str) -> str:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    counts = {"\r\n": crlf, "\n": lf, "\r": cr}
    best = max(counts, key=lambda nl: counts[nl])
    return best if counts[best] > 0 else os.linesep


def _encodings_from_bom(raw: bytes) -> str | None:
    # Endianless codecs (utf-16/utf-32) auto-detect byte order from the BOM and
    # strip it, symmetric with utf-8-sig; the explicit -le/-be variants leave a
    # stray U+FEFF in the decoded text. Check the 32-bit BOMs first: the
    # utf-32-le BOM has the utf-16-le BOM as a prefix.
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    return None


def has_bom(raw: bytes) -> bool:
    """Whether ``raw`` starts with a UTF-8, UTF-16 or UTF-32 byte-order mark."""
    return _encodings_from_bom(raw) is not None


def decode_bom_or_utf8(raw: bytes) -> str:
    """Decode UTF-8 text, accepting a UTF-8, UTF-16 or UTF-32 byte-order mark.

    Unlike `decode_safe`, nothing is guessed: other bytes raise
    `UnicodeDecodeError`.
    """
    return raw.decode(_encodings_from_bom(raw) or "utf-8")


def _encoding_from_best_match(raw: bytes) -> str | None:
    from charset_normalizer import from_bytes

    if not (match := from_bytes(raw).best()):
        return None
    return match.encoding


@lru_cache(maxsize=1)
def _windows_oem_encoding() -> str | None:
    # Windows console output is OEM (cp850), not ANSI (cp1252 from locale).
    # Only correct for console output (see ``decode_console_safe``); file reads
    # must not use it.
    if sys.platform != "win32":
        return None
    import ctypes

    return f"cp{ctypes.windll.kernel32.GetOEMCP()}"


def _get_candidate_encodings(
    raw: bytes, preferred_encoding: str | None = None
) -> Iterator[str]:
    """Yield candidate encodings lazily — expensive detection runs only if needed."""
    seen: set[str] = set()

    def _emit(encoding: str | None) -> Iterator[str]:
        if encoding and (key := encoding.lower()) not in seen:
            seen.add(key)
            yield encoding

    yield from _emit(_encodings_from_bom(raw))
    yield from _emit("utf-8")
    yield from _emit(preferred_encoding)
    yield from _emit(locale.getpreferredencoding(False))
    yield from _emit(_encoding_from_best_match(raw))


def normalize_newlines(text: str) -> tuple[str, str]:
    r"""Return ``text`` with ``\n`` newlines and the detected original style."""
    if "\r" not in text:
        newline = "\n" if "\n" in text else os.linesep
        return text, newline
    newline = _detect_newline(text)
    return text.replace("\r\n", "\n").replace("\r", "\n"), newline


def normalize_edit_strings(old: str, new: str) -> tuple[str, str]:
    r"""Return an edit's old and new text with ``\n`` line endings.

    A trailing lone ``\r`` is the first half of a CRLF copied from a
    ``read_file`` line. On ``old`` it becomes ``\n``, so the text still only
    matches at the end of a line, and ``new`` then ends with ``\n`` too, so the
    replacement keeps that line break. On ``new`` alone it is dropped, unless
    ``old`` ends a line.
    """
    old_ends_with_cr = old.endswith("\r")
    old = normalize_newlines(old)[0]
    if not old.endswith("\n"):
        new = new.removesuffix("\r")
    new = normalize_newlines(new)[0]
    if old_ends_with_cr and not new.endswith("\n"):
        new += "\n"
    return old, new


def _decode(
    raw: bytes, *, raise_on_error: bool, preferred: str | None
) -> tuple[str, str]:
    for encoding in _get_candidate_encodings(raw, preferred):
        try:
            return raw.decode(encoding), encoding
        except (LookupError, UnicodeDecodeError, ValueError):
            pass
    errors = "strict" if raise_on_error else "replace"
    return raw.decode("utf-8", errors=errors), "utf-8"


def decode_safe(raw: bytes, *, raise_on_error: bool = False) -> ReadSafeResult:
    """Decode file ``raw`` like :func:`read_safe` after ``read_bytes``.

    Tries BOM, UTF-8, locale, charset-normalizer, then UTF-8 (strict or
    replace). ``UnicodeDecodeError`` can only occur in that last step when
    ``raise_on_error`` is true.
    """
    text, encoding = _decode(raw, raise_on_error=raise_on_error, preferred=None)
    text, newline = normalize_newlines(text)
    return ReadSafeResult(text, encoding, newline)


def decode_file_start(raw: bytes, *, whole: bool) -> str:
    r"""Decode the first bytes of a file, or all of them when ``whole``.

    A whole file is decoded as :func:`decode_safe` decodes it. A start is not
    guessed at: it could end inside a character, and a guess would then take
    a UTF-8 file for another encoding. It is decoded in the encoding its
    byte-order mark names, else UTF-8, with a replacement character for each
    byte that does not decode, and ``\n`` line endings.
    """
    if whole:
        return decode_safe(raw).text
    text = raw.decode(_encodings_from_bom(raw) or "utf-8", errors="replace")
    return normalize_newlines(text)[0]


def decode_console_safe(raw: bytes, *, raise_on_error: bool = False) -> str:
    r"""Decode console output with the same fallback chain as :func:`decode_safe`.

    Prefers the Windows OEM code page over the ANSI locale. Newlines are left
    verbatim: a lone ``\r`` redraws the line rather than ending one, and folding
    ``\r\n`` here would break a reader that pages the output in byte windows,
    because a window can end between the two bytes. Collapsing carriage returns
    is a rendering decision, so it belongs to whoever draws the text.
    """
    text, _encoding = _decode(
        raw, raise_on_error=raise_on_error, preferred=_windows_oem_encoding()
    )
    return text


def encode_safe(text: str, *, encoding: str = "utf-8", newline: str = "\n") -> bytes:
    r"""Inverse of :func:`decode_safe`: translate ``\n`` line endings to
    ``newline`` and encode with ``encoding``, falling back to UTF-8 when the codec
    cannot represent the text.
    """
    body = _translate_newlines(text, newline)
    try:
        return body.encode(encoding)
    except (LookupError, UnicodeError):
        return body.encode("utf-8")


def _translate_newlines(text: str, newline: str) -> str:
    # "" leaves newlines untranslated, as open(newline="") does.
    return text if newline in {"", "\n"} else text.replace("\n", newline)


class FileStat(NamedTuple):
    dev: int
    ino: int
    mode: int
    mtime_ns: int
    size: int


type FileSignature = FileStat | None


def file_signature(path: Path) -> FileSignature:
    """Identifies a file's bytes only if it is replaced by rename, never edited."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return FileStat(
        stat.st_dev, stat.st_ino, stat.st_mode, stat.st_mtime_ns, stat.st_size
    )


def read_safe(path: Path, *, raise_on_error: bool = False) -> ReadSafeResult:
    """Read ``path`` and decode with :func:`decode_safe`."""
    return decode_safe(path.read_bytes(), raise_on_error=raise_on_error)


async def read_safe_async(
    path: Path, *, raise_on_error: bool = False
) -> ReadSafeResult:
    """Async :func:`read_safe` (``anyio``)."""
    raw = await anyio.Path(path).read_bytes()
    return decode_safe(raw, raise_on_error=raise_on_error)


def split_lines_verbatim(text: str) -> list[str]:
    r"""Split ``text`` on ``\n`` only, keeping any ``\r`` inside its line.

    A CRLF line keeps its trailing ``\r``, so the caller sees the file's line
    endings as shell commands show them.
    """
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


class BoundedReadResult(NamedTuple):
    r"""A bounded slice of a file's lines plus truncation metadata.

    ``lines`` are decoded, without trailing newlines. They are
    ``\n``-normalized unless the read kept carriage returns.
    ``total_lines`` is ``None`` when the read stopped early at the line or byte
    budget (the true total is unknown without scanning the rest of the file);
    otherwise it is the number of lines in the file. ``was_truncated`` is true
    when the read stopped before reaching end of file.
    """

    lines: list[str]
    total_lines: int | None
    was_truncated: bool


def read_lines_safe(
    path: Path,
    *,
    start_line: int = 1,
    limit: int,
    max_bytes: int,
    keep_carriage_returns: bool = False,
) -> BoundedReadResult:
    r"""Read up to ``limit`` lines from ``start_line`` (1-indexed) bounded by bytes.

    Streams the file line-by-line in binary and stops once ``limit`` lines or
    ``max_bytes`` of selected content have been collected, so large files are
    never loaded whole. The collected bytes are decoded once with the
    :func:`decode_safe` fallback chain, and ``\r\n``/``\r`` are normalized to
    ``\n`` unless ``keep_carriage_returns`` is set, in which case they are
    split by :func:`split_lines_verbatim`.
    """
    raw_lines: list[bytes] = []
    bytes_read = 0
    line_number = 0
    was_truncated = True

    with path.open("rb") as f:
        while raw_line := f.readline():
            line_number += 1
            if line_number < start_line:
                continue
            if len(raw_lines) >= limit:
                break
            if bytes_read + len(raw_line) > max_bytes:
                remaining = max_bytes - bytes_read
                if remaining > 0:
                    raw_lines.append(raw_line[:remaining])
                break
            raw_lines.append(raw_line)
            bytes_read += len(raw_line)
        else:
            was_truncated = False

    total_lines = None if was_truncated else line_number
    raw = b"".join(raw_lines)
    if keep_carriage_returns:
        text, _encoding = _decode(raw, raise_on_error=False, preferred=None)
        lines = split_lines_verbatim(text)
    else:
        lines = decode_safe(raw).text.splitlines()
    return BoundedReadResult(lines, total_lines, was_truncated)


async def read_lines_safe_async(
    path: Path,
    *,
    start_line: int = 1,
    limit: int,
    max_bytes: int,
    keep_carriage_returns: bool = False,
) -> BoundedReadResult:
    """Async :func:`read_lines_safe` (runs the blocking read in a thread)."""
    return await asyncio.to_thread(
        read_lines_safe,
        path,
        start_line=start_line,
        limit=limit,
        max_bytes=max_bytes,
        keep_carriage_returns=keep_carriage_returns,
    )


_FILE_WRITE_LOCKS: dict[str, asyncio.Lock] = {}
_FILE_WRITE_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


def _get_lock(path: Path) -> asyncio.Lock:
    global _FILE_WRITE_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _FILE_WRITE_LOCK_LOOP is not loop:
        _FILE_WRITE_LOCKS.clear()
        _FILE_WRITE_LOCK_LOOP = loop
    # Not resolve(): a syscall on the event loop. Callers build each path
    # from one already resolved root.
    key = os.path.abspath(path)
    lock = _FILE_WRITE_LOCKS.get(key)
    if lock is None:
        lock = _FILE_WRITE_LOCKS[key] = asyncio.Lock()
    return lock


@asynccontextmanager
async def file_write_lock(path: Path) -> AsyncIterator[None]:
    async with _get_lock(path):
        yield


ATOMIC_WRITE_TEMP = re.compile(r"\.vibe-[0-9a-f]{16}\.tmp")


def _temp_path(path: Path) -> Path:
    # Short name: a 255-byte target name would overflow a name derived from it.
    return path.parent / f".vibe-{secrets.token_hex(8)}.tmp"


def _discard(tmp: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()


def _write_temp(
    tmp: Path,
    data: bytes,
    *,
    mode: int | None = None,
    create: Callable[[Path], None] | None = None,
) -> None:
    opener = None if mode is None else (lambda path, flags: os.open(path, flags, mode))
    try:
        if create is not None:
            create(tmp)
        # Not mkstemp: when mode is None, 0o600 would hide a new file from other users.
        with (
            open(tmp, "xb", opener=opener)
            if create is None
            else open(tmp, "r+b") as handle
        ):
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        _discard(tmp)
        raise


def _commit_temp(tmp: Path, path: Path, *, mode: int | None = None) -> None:
    try:
        if mode is None:
            with contextlib.suppress(FileNotFoundError):
                shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        _discard(tmp)
        raise


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int | None = None,
    create: Callable[[Path], None] | None = None,
) -> None:
    """Replace ``path`` with ``data`` whole. ``create``, when given, makes the
    empty temporary file before anything is written to it, such as with an
    owner-only DACL on Windows, which the rename keeps.
    """
    tmp = _temp_path(path)
    _write_temp(tmp, data, mode=mode, create=create)
    _commit_temp(tmp, path, mode=mode)


async def atomic_replace(
    path: Path, content: str, *, encoding: str = "utf-8", newline: str | None = None
) -> None:
    content = _translate_newlines(content, os.linesep if newline is None else newline)
    target = Path(path)
    tmp = _temp_path(target)
    write = asyncio.create_task(
        asyncio.to_thread(_write_temp, tmp, content.encode(encoding))
    )
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        # The thread outlives the cancel: drop its temp file once it is done.
        write.add_done_callback(_discard_after(tmp))
        raise
    # Renamed once the write is done, so a write cancelled before then never
    # lands; in a thread, since a rename on the event loop stalls every session.
    # A cancel during the rename waits for it: the caller's write lock covers it.
    commit = asyncio.ensure_future(asyncio.to_thread(_commit_temp, tmp, target))
    try:
        await asyncio.shield(commit)
    except asyncio.CancelledError:
        while not commit.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({commit})
        if not commit.cancelled() and (error := commit.exception()) is not None:
            logger.warning(
                "A cancelled write failed to rename %s", target, exc_info=error
            )
        raise


def _discard_after(tmp: Path) -> Callable[[asyncio.Future[None]], None]:
    def callback(done: asyncio.Future[None]) -> None:
        if not done.cancelled():
            done.exception()
        _discard(tmp)

    return callback
