"""Edit one ``[[hooks]]`` entry of a ``hooks.toml`` in place.

Only the edited entry's block is rewritten, and within it only the lines of
the keys whose value changed: comments, keys the form does not know and the
rest of the file are kept byte for byte. A file whose entries cannot be told
apart line by line (inline tables, an array assigned with ``hooks = [...]``)
is refused rather than rewritten.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import tomllib
from typing import Any

from pydantic import ValidationError

from vibe.core.hooks.config import StrictHookConfig, format_validation_error
from vibe.core.hooks.models import HookConfig
from vibe.core.utils.file_lock import file_lock, lock_path_for
from vibe.utils.io import atomic_write_bytes
from vibe.utils.toml_writer import toml_key_value

ABSENT_VERSION = "absent"
_BOM = "\ufeff"
_LOCK_WAIT_SECONDS = 5.0

_HOOK_HEADER = re.compile(r"^\s*\[\[\s*hooks\s*\]\]\s*(#.*)?$")
_ANY_HEADER = re.compile(r"^\s*\[")
_TRIVIA = re.compile(r"^\s*(#.*)?$")
_KEY_LINE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=")


class HookEditError(ValueError):
    """The edit was refused; the message says why, for the user."""


class HookVersionConflict(HookEditError):
    """The file changed since the client read it."""


@dataclass(frozen=True, slots=True)
class HookFileContent:
    """A ``hooks.toml`` as read for editing."""

    path: Path
    exists: bool
    version: str
    hooks: tuple[HookConfig, ...]
    # Why the file cannot be edited here; ``None`` when it can.
    problem: str | None
    # Entries the loader skips, and why; the file stays editable.
    issues: tuple[str, ...] = ()


def file_version(data: bytes | None) -> str:
    if data is None:
        return ABSENT_VERSION
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def read_hook_file(path: Path) -> HookFileContent:
    data = _read_bytes(path)
    if data is None:
        return HookFileContent(path, False, ABSENT_VERSION, (), None)
    version = file_version(data)
    try:
        doc = _Document.parse(data)
    except HookEditError as exc:
        return HookFileContent(path, True, version, (), str(exc))
    hooks: list[HookConfig] = []
    issues: list[str] = []
    for index, entry in enumerate(doc.entries):
        try:
            hook = HookConfig.model_validate(entry)
        except ValidationError as exc:
            label = entry.get("name") or f"hooks[{index}]"
            reason = format_validation_error(exc, root_label="hook")
            issues.append(f"{label} does not load: {reason}")
            continue
        # As written: the loader's default timeout is not part of the file.
        hooks.append(hook.model_copy(update={"timeout": entry.get("timeout")}))
    return HookFileContent(
        path, True, version, tuple(hooks), doc.problem, tuple(issues)
    )


def save_hook(
    path: Path,
    entry: dict[str, Any],
    *,
    expected_version: str,
    original_name: str | None,
) -> HookConfig:
    """Add *entry*, or replace the entry named *original_name*, and write the file."""
    hook = validate_entry(entry)
    with _locked(path):
        doc = _load_for_edit(path, expected_version)
        names = [str(e.get("name")) for e in doc.entries]
        if original_name is None:
            if hook.name in names:
                raise HookEditError(
                    f"A hook named {hook.name!r} already exists in {path}"
                )
            doc.append(entry)
        else:
            index = _only(names, original_name, path)
            if hook.name != original_name and hook.name in names:
                raise HookEditError(
                    f"A hook named {hook.name!r} already exists in {path}"
                )
            doc.replace(index, entry)
        doc.write(path)
    return hook


def delete_hook(path: Path, name: str, *, expected_version: str) -> None:
    with _locked(path):
        doc = _load_for_edit(path, expected_version)
        doc.delete(_only([str(e.get("name")) for e in doc.entries], name, path))
        doc.write(path)


def _only(names: list[str], name: str, path: Path) -> int:
    """The position of the one entry named *name*; two of that name are ambiguous."""
    positions = [i for i, entry in enumerate(names) if entry == name]
    if not positions:
        raise HookEditError(f"No hook named {name!r} in {path}")
    if len(positions) > 1:
        raise HookEditError(
            f"{path} declares {len(positions)} hooks named {name!r}. "
            "Rename one in your editor first."
        )
    return positions[0]


def lock_path(path: Path) -> Path:
    """The file whose lock guards edits of the hooks file at *path*."""
    return lock_path_for(path, "hooks")


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold *path*'s lock across a read-check-write, so two writers never both pass the version check.

    The lock lives under Vibe's home, not beside the file: a project's
    ``.vibe/`` sits in its repository.
    """
    target = path.resolve()
    with ExitStack() as stack:
        try:
            stack.enter_context(
                file_lock(lock_path(target), timeout=_LOCK_WAIT_SECONDS)
            )
        except TimeoutError as exc:
            raise HookEditError(
                f"{target} is being edited by another Vibe. Try again."
            ) from exc
        yield


def validate_entry(entry: dict[str, Any]) -> HookConfig:
    """The entry as a hook, checked as strictly as the loader would read it back."""
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HookEditError("Give the hook a name.")
    if name != name.strip():
        raise HookEditError("The name cannot start or end with spaces.")
    timeout = entry.get("timeout")
    if isinstance(timeout, int | float) and timeout <= 0:
        raise HookEditError("The timeout must be more than 0 seconds.")
    try:
        return StrictHookConfig.model_validate(entry)
    except ValidationError as exc:
        raise HookEditError(format_validation_error(exc, root_label="hook")) from exc


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HookEditError(f"Cannot read {path}: {exc.strerror or exc}") from exc


def _load_for_edit(path: Path, expected_version: str) -> _Document:
    data = _read_bytes(path)
    if file_version(data) != expected_version:
        raise HookVersionConflict(
            f"{path} changed since it was read. Reopen /hooks and try again."
        )
    doc = _Document.parse(data or b"")
    if doc.problem is not None:
        raise HookEditError(doc.problem)
    return doc


class _Document:
    """A ``hooks.toml`` as lines, with each ``[[hooks]]`` entry's line span."""

    def __init__(
        self,
        lines: list[str],
        newline: str,
        entries: list[dict[str, Any]],
        spans: list[tuple[int, int]],
        problem: str | None,
        bom: bool = False,
    ) -> None:
        self.lines = lines
        self.newline = newline
        self.bom = bom
        self.entries = entries
        self.spans = spans
        self.problem = problem

    @classmethod
    def parse(cls, data: bytes) -> _Document:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise HookEditError("The file is not UTF-8 text.") from exc
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise HookEditError(f"The file is not valid TOML: {exc}") from exc
        raw = parsed.get("hooks", [])
        if not isinstance(raw, list) or not all(isinstance(e, dict) for e in raw):
            raise HookEditError("`hooks` must be a list of [[hooks]] tables.")
        entries: list[dict[str, Any]] = list(raw)
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()
        spans = _spans(lines)
        problem = None
        # `hooks = [...]` (even empty) cannot take a `[[hooks]]` table beside it.
        assigned = "hooks" in parsed and not spans
        if (
            assigned
            or len(spans) != len(entries)
            or any(
                _parse_block(lines[start:end]) != entry
                for (start, end), entry in zip(spans, entries, strict=False)
            )
        ):
            problem = (
                "This file writes its hooks in a form /hooks cannot edit safely "
                "(for example inline tables). Edit it in your editor instead."
            )
        return cls(
            lines, newline, entries, spans, problem, data.startswith(b"\xef\xbb\xbf")
        )

    def append(self, entry: dict[str, Any]) -> None:
        while self.lines and not self.lines[-1].strip():
            self.lines.pop()
        separator = [""] if self.lines else []
        self.lines = [*self.lines, *separator, *_render(entry)]
        self.entries.append(entry)

    def replace(self, index: int, entry: dict[str, Any]) -> None:
        """Rewrite only the changed keys' lines, keeping keys the form does not know."""
        start, end = self.spans[index]
        old = self.entries[index]
        entry = {**{k: v for k, v in old.items() if _kept(k, v)}, **entry}
        block = _rewrite(self.lines[start:end], old, entry)
        if _parse_block(block) != entry:
            raise HookEditError(
                f"/hooks cannot rewrite {entry['name']!r} without changing more of "
                "the file than the edit. Edit it in your editor instead."
            )
        self.lines[start:end] = block
        self.entries[index] = entry

    def delete(self, index: int) -> None:
        start, end = self.spans[index]
        del self.lines[start:end]
        while self.lines and not self.lines[-1].strip():
            self.lines.pop()
        del self.entries[index]

    def write(self, path: Path) -> None:
        text = self.newline.join(self.lines) + (self.newline if self.lines else "")
        # The file must read back as exactly the entries meant, or nothing is written.
        try:
            reread = tomllib.loads(text).get("hooks", [])
        except tomllib.TOMLDecodeError:
            reread = None
        if reread != self.entries:
            raise HookEditError("The edit would not read back as written.")
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = _BOM if self.bom else ""
        atomic_write_bytes(path.resolve(), (prefix + text).encode("utf-8"))


def _kept(key: str, value: Any) -> bool:
    """Whether an edit keeps *key* the form leaves out: a key it does not know, or one written as its default (``strict = false``)."""
    field = HookConfig.model_fields.get(key)
    return field is None or (not field.is_required() and value == field.default)


def _spans(lines: list[str]) -> list[tuple[int, int]]:
    """Each ``[[hooks]]`` block's lines: the comments right above its header (unless they open the file), its keys, then the blank lines after it."""
    inside = _multi_line_rows(lines)
    headers = [
        i for i, line in enumerate(lines) if i not in inside and _ANY_HEADER.match(line)
    ]
    spans: list[tuple[int, int]] = []
    for position, header in enumerate(headers):
        if not _HOOK_HEADER.match(lines[header]):
            continue
        floor = headers[position - 1] + 1 if position else 0
        start = header
        while start > floor and lines[start - 1].strip().startswith("#"):
            start -= 1
        # Comments that open the file describe it, not its first hook.
        if start == 0:
            start = header
        end = headers[position + 1] if position + 1 < len(headers) else len(lines)
        while end - 1 > header and _TRIVIA.match(lines[end - 1]):
            end -= 1
        while end < len(lines) and not lines[end].strip():
            end += 1
        spans.append((start, end))
    return spans


def _multi_line_rows(lines: list[str]) -> set[int]:
    """The rows after a multi-line string's opening line, up to its closing quotes: text, never a header."""
    rows: set[int] = set()
    index = 0
    while index < len(lines):
        if not _KEY_LINE.match(lines[index]):
            index += 1
            continue
        stop = _value_end(lines, index)
        rows.update(range(index + 1, stop))
        index = stop
    return rows


def _parse_block(lines: list[str]) -> dict[str, Any] | None:
    try:
        hooks = tomllib.loads("\n".join(lines)).get("hooks")
    except tomllib.TOMLDecodeError:
        return None
    if not isinstance(hooks, list) or len(hooks) != 1:
        return None
    return hooks[0]


def _rewrite(block: list[str], old: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    """*block* with each changed key's value written again, removed keys dropped, new keys after the last key.

    Comments, and the lines of a multi-line value left as it is, are kept.
    """
    out: list[str] = []
    after_last_key = 0
    index = 0
    while index < len(block):
        line = block[index]
        match = _KEY_LINE.match(line)
        if match is None or _HOOK_HEADER.match(line):
            out.append(line)
            index += 1
            if _HOOK_HEADER.match(line):
                after_last_key = len(out)
            continue
        key = match.group(1)
        stop = _value_end(block, index)
        if key in entry and entry[key] == old.get(key):
            out.extend(block[index:stop])
        elif key in entry:
            comment = _inline_comment(block[stop - 1], multi_line=stop - index > 1)
            out.extend((toml_key_value(key, entry[key]) + comment).split("\n"))
        after_last_key = len(out) if key in entry else after_last_key
        index = stop
    added = [
        row
        for key, value in entry.items()
        if key not in old
        for row in toml_key_value(key, value).split("\n")
    ]
    return [*out[:after_last_key], *added, *out[after_last_key:]]


def _value_end(block: list[str], index: int) -> int:
    """The line after the value that starts on ``block[index]``: past a multi-line string's closing quotes."""
    value = block[index].split("=", 1)[1]
    for quote in ('"""', "'''"):
        if value.count(quote) % 2 == 1:
            for stop in range(index + 1, len(block)):
                if block[stop].count(quote) % 2 == 1:
                    return stop + 1
    return index + 1


def _inline_comment(line: str, *, multi_line: bool = False) -> str:
    """The ``# ...`` after a value, which a rewrite keeps; a ``#`` inside the value is not one.

    For a multi-line value, *line* is its closing line: the comment follows the last closing quotes.
    """
    if multi_line:
        tail = line[max(line.rfind('"""'), line.rfind("'''")) + 3 :].strip()
        return f"  {tail}" if tail.startswith("#") else ""
    for at in (i for i, ch in enumerate(line) if ch == "#"):
        try:
            tomllib.loads(line[:at])
        except tomllib.TOMLDecodeError:
            continue
        return "  " + line[at:].rstrip()
    return ""


def _render(entry: dict[str, Any]) -> list[str]:
    """``[[hooks]]`` then one ``key = value`` line per field."""
    lines = (toml_key_value(key, value) for key, value in entry.items())
    return ["[[hooks]]", *(row for line in lines for row in line.split("\n"))]
