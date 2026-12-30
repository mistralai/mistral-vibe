"""A ``.env`` file's values as they are now, read again when the file changes.

A process loads ``$VIBE_HOME/.env`` into its environment once, at start. A
long-lived app server must also see what setup writes there later, from this
process or another, and never writes its environment to follow it: credential
resolution reads the file through here instead.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
import stat
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vibe.utils.io import FileSignature

_NO_VALUES: Mapping[str, str] = MappingProxyType({})


class DotenvFile:
    """One file's values, parsed again only when its signature changes."""

    def __init__(self, *, interpolate: bool = True) -> None:
        self._interpolate = interpolate
        self._lock = Lock()
        self._read: tuple[Path, FileSignature, Mapping[str, str] | None] | None = None

    def values(self, path: Path) -> Mapping[str, str] | None:
        """The current values (including empty assignments in raw mode),
        or ``None`` when they cannot be read. A file that is not a regular file
        (a FIFO, which a read would block on or drain) is never read; one that
        cannot be decoded is not parsed again until it changes, while a failed
        read (an I/O error) is tried again on the next call. The caller then
        keeps what it loaded at start.
        """
        from vibe.utils.io import file_signature

        signature = file_signature(path)
        if signature is None:
            return _NO_VALUES
        if not stat.S_ISREG(signature.mode):
            return None
        with self._lock:
            read = self._read
        if read is not None and read[0] == path and read[1] == signature:
            return read[2]
        # Parsed outside the lock: a read that never returns (a wedged network
        # mount) holds up only its own caller, never every later one.
        values, lasting = _parse(path, interpolate=self._interpolate)
        # Kept only while the file is still the one parsed: a slow parse of an
        # older version never replaces a newer read, and a passing I/O error is
        # not kept at all.
        if lasting and file_signature(path) == signature:
            with self._lock:
                self._read = (path, signature, values)
        return values


def _parse(path: Path, *, interpolate: bool) -> tuple[Mapping[str, str] | None, bool]:
    """The file's values (``None`` when unreadable), and whether that answer
    lasts until the file changes: a decode error does, an I/O error may not.
    """
    from dotenv import dotenv_values

    try:
        parsed = dotenv_values(path, interpolate=interpolate)
    except OSError:
        return None, False
    except ValueError:
        # ``dotenv_values`` raises UnicodeDecodeError (a ValueError) on a file
        # that is not UTF-8.
        return None, True
    # Raw assignments must shadow shell values even when empty.
    values = MappingProxyType({
        key: value or "" for key, value in parsed.items() if value or not interpolate
    })
    return values, True


def expand_without_mistral_key(
    entries: Iterable[tuple[str, str | None]], shell: Mapping[str, str]
) -> dict[str, str]:
    """Expand file aliases in order, excluding the ambient key from both sources."""
    from dotenv.variables import parse_variables

    from vibe.utils.env_names import names_ignore_case, without

    variables = without(shell, "MISTRAL_API_KEY")
    expanded: dict[str, str] = {}
    for key, raw in entries:
        if (key.upper() if names_ignore_case() else key) == "MISTRAL_API_KEY":
            continue
        value = "".join(atom.resolve(variables) for atom in parse_variables(raw or ""))
        expanded[key] = variables[key] = value
    return expanded


__all__ = ["DotenvFile", "expand_without_mistral_key"]
