from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
from typing import Literal

from vibe.core.plugins._canonical import normalize_nfc

_CHUNK = 1024 * 1024
_POSIX_READONLY_CHECK = os.name != "nt" and os.geteuid() != 0


type _EntryKind = Literal["f", "l", "o"]
type TreeEntryStat = tuple[str, _EntryKind, int, int, int, int, int | str]
type DirStat = tuple[Path, int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class TreeStatFingerprint:
    entries: tuple[TreeEntryStat, ...]
    dirs: tuple[DirStat, ...]
    readonly: bool


type ScannedTreeItem = tuple[str, _EntryKind, Path, str]


def scan_tree_with_paths(
    root: Path,
    *,
    ignored_names: frozenset[str] = frozenset(),
    ignored_dir_names: frozenset[str] = frozenset(),
    max_entries: int | None = None,
) -> tuple[TreeStatFingerprint, list[ScannedTreeItem]] | None:
    """Collect a full recursive stat fingerprint and raw paths in one ``os.scandir`` pass.

    Returns ``None`` when ``max_entries`` is set and the tree holds more entries.
    """
    entries: list[TreeEntryStat] = []
    raw_items: list[ScannedTreeItem] = []
    dirs: list[DirStat] = []
    all_readonly = _POSIX_READONLY_CHECK
    root_st = root.lstat()
    dirs.append((
        root,
        root_st.st_dev,
        root_st.st_ino,
        root_st.st_mode,
        root_st.st_mtime_ns,
        root_st.st_ctime_ns,
    ))
    if all_readonly and (root_st.st_mode & 0o222) != 0:
        all_readonly = False

    pending: list[tuple[Path, str]] = [(root, "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as children:
            for child in children:
                if child.name in ignored_names:
                    continue
                relative = normalize_nfc(
                    f"{prefix}/{child.name}" if prefix else child.name
                )
                st = child.stat(follow_symlinks=False)
                child_path = Path(child.path)
                if child.is_symlink():
                    target = os.readlink(child.path)
                    entries.append((
                        relative,
                        "l",
                        st.st_dev,
                        st.st_ino,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        target,
                    ))
                    raw_items.append((relative, "l", child_path, target))
                elif child.is_dir(follow_symlinks=False):
                    if child.name in ignored_dir_names:
                        continue
                    dirs.append((
                        child_path,
                        st.st_dev,
                        st.st_ino,
                        st.st_mode,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                    ))
                    if all_readonly and (st.st_mode & 0o222) != 0:
                        all_readonly = False
                    pending.append((child_path, relative))
                    continue
                elif child.is_file(follow_symlinks=False):
                    if all_readonly and (st.st_mode & 0o222) != 0:
                        all_readonly = False
                    entries.append((
                        relative,
                        "f",
                        st.st_dev,
                        st.st_ino,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        st.st_size,
                    ))
                    raw_items.append((relative, "f", child_path, ""))
                else:
                    all_readonly = False
                    entries.append((
                        relative,
                        "o",
                        st.st_dev,
                        st.st_ino,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        0,
                    ))
                    raw_items.append((relative, "o", child_path, ""))
                if max_entries is not None and len(entries) > max_entries:
                    return None
    entries.sort(key=lambda item: item[0])
    raw_items.sort(key=lambda item: item[0])
    dirs.sort(key=lambda item: item[0])
    return (
        TreeStatFingerprint(
            entries=tuple(entries), dirs=tuple(dirs), readonly=all_readonly
        ),
        raw_items,
    )


def digest_scanned_tree(items: list[ScannedTreeItem]) -> str:
    digest = hashlib.sha256()
    for relative, kind, path, target in items:
        if kind == "l":
            _entry(digest, b"l", relative, _digest(target.encode()))
        elif kind == "o":
            _entry(digest, b"o", relative)
        else:
            _entry(digest, b"f", relative, _digest_file(path))
    return digest.hexdigest()


def _readonly_entry_matches(root: Path, entry: TreeEntryStat) -> bool:
    rel, kind, dev, ino, mtime_ns, ctime_ns, size_or_target = entry
    path = root / rel
    st = path.lstat()
    if (
        st.st_dev != dev
        or st.st_ino != ino
        or st.st_mtime_ns != mtime_ns
        or st.st_ctime_ns != ctime_ns
    ):
        return False
    if kind == "f":
        return st.st_size == size_or_target
    if kind == "l":
        return os.readlink(path) == size_or_target
    return True


def validate_readonly_tree_fingerprint(root: Path, cached: TreeStatFingerprint) -> bool:
    """Validate a hardened read-only tree using only ``lstat`` (zero ``listdir``)."""
    if not cached.readonly:
        return False
    try:
        for dir_path, dev, ino, mode, mtime_ns, ctime_ns in cached.dirs:
            st = dir_path.lstat()
            if (
                st.st_dev != dev
                or st.st_ino != ino
                or st.st_mode != mode
                or st.st_mtime_ns != mtime_ns
                or st.st_ctime_ns != ctime_ns
            ):
                return False
        return all(_readonly_entry_matches(root, entry) for entry in cached.entries)
    except OSError:
        return False


def digest_plugin_tree(
    root: Path, *, ignored_names: frozenset[str] = frozenset()
) -> str:
    """Digest a plugin tree with the framing the package store ingests.

    Each entry is ``<tag> NUL <posix relative path> NUL <sha256> NUL``, in
    path-sorted order. What is folded in is the digest of the content, never
    the content: a path and a symlink target cannot contain NUL, so the
    separator delimits them, but a file's bytes can, and a file spelling out
    the framing of the entries behind it would otherwise hash the same as the
    tree it imitates. A fixed-width hex digest is unambiguous whatever the
    bytes behind it.

    Paths are NFC-normalized, so one tree digests identically on macOS and
    Linux. Mode bits are excluded: Windows has no POSIX mode, and a plugin
    declares its interpreter rather than relying on the executable bit.
    """
    scanned = scan_tree_with_paths(root, ignored_names=ignored_names)
    assert scanned is not None
    return digest_scanned_tree(scanned[1])


def _entry(digest: hashlib._Hash, tag: bytes, relative: str, content: str = "") -> None:
    digest.update(tag)
    digest.update(b"\0")
    digest.update(relative.encode())
    digest.update(b"\0")
    if content:
        digest.update(content.encode())
        digest.update(b"\0")


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
