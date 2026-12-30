from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import stat

from vibe.core.git.worktree import read_git_path

_MAX_LINKS = 40


def _mode(path: Path) -> int | None:
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    return stat.S_IFLNK if stat.S_ISDIR(mode) and path.is_junction() else mode


def is_link(path: Path) -> bool:
    mode = _mode(path)
    return mode is not None and stat.S_ISLNK(mode)


@dataclass(slots=True)
class _Walk:
    entries: set[Path]
    source: Path | None = None
    active: set[Path] = field(default_factory=set)
    hops: int = 0

    def follow(self, path: Path) -> Path | None:
        """Keep each link and resolve '..' only after the preceding link."""
        current = Path(path.anchor).resolve()
        for part in path.parts[1:]:
            # Protect the entry from replacement, not unrelated files beneath it.
            if self.source is None or not self.source.is_relative_to(current):
                self.entries.add(current)
            if part == "..":
                current = current.parent
                continue
            current /= part
            mode = _mode(current)
            if mode is None:
                self.entries.add(current)
                continue
            if stat.S_ISLNK(mode):
                target = self._link(current)
                if target is None:
                    return None
                current = target
        return current

    def _link(self, link: Path) -> Path | None:
        self.entries.add(link)
        if link in self.active:
            return None
        if self.hops >= _MAX_LINKS:
            raise OSError(f"Too many links in metadata path: {link}")
        self.hops += 1
        self.active.add(link)
        target = self.follow(link.parent / link.readlink())
        self.active.remove(link)
        return target


@dataclass(slots=True)
class MetadataTargets:
    subtrees: set[Path] = field(default_factory=set)
    entries: set[Path] = field(default_factory=set)

    def _protect_target(self, path: Path) -> Path | None:
        target = _Walk(self.entries).follow(path)
        if target is not None:
            self.subtrees.add(target)
        return target

    def collect(self, marker: Path) -> None:
        self.subtrees.add(marker)
        mode = _mode(marker)
        if mode is None:
            return
        target = marker
        if stat.S_ISLNK(mode):
            target = self._protect_target(marker)
            if target is None:
                return
            mode = _mode(target)
        if marker.name != ".git" or mode is None:
            return
        if stat.S_ISREG(mode):
            pointer = read_git_path(target, gitfile=True)
            if pointer is None:
                return
            checkout = marker.parent
            gitdir = _Walk(self.entries, source=checkout).follow(checkout / pointer)
            if gitdir is None:
                return
            self.subtrees.add(gitdir)
        elif stat.S_ISDIR(mode):
            gitdir = target
        else:
            return
        if (common := self._common_dir(gitdir)) is not None:
            self.subtrees.add(common)

    def _common_dir(self, gitdir: Path) -> Path | None:
        common = gitdir / "commondir"
        mode = _mode(common)
        if mode is not None and stat.S_ISLNK(mode):
            target = self._protect_target(common)
            if target is None:
                return None
            common = target
            mode = _mode(common)
        if mode is not None and stat.S_ISREG(mode):
            pointer = read_git_path(common, gitfile=False)
            if pointer is not None:
                return _Walk(self.entries, source=gitdir).follow(gitdir / pointer)
        return None
