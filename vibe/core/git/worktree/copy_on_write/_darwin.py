"""macOS (APFS) copy-on-write backend using `clonefile(2)`.

Apple discourages `clonefile(2)` on directories: the kernel blocks writers to
the source tree until the clone ends. The source here is the idle template,
and each call clones one top-level entry (0.4s at most on an 87k-file repo).
"""

from __future__ import annotations

import ctypes
from pathlib import Path
import shutil

from vibe.core.git.worktree.copy_on_write._backend import CopyOnWriteStrategy

_CLONE_NOFOLLOW = 0x0001


def _clone(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    if libc.clonefile(bytes(source), bytes(destination), _CLONE_NOFOLLOW) != 0:
        code = ctypes.get_errno()
        raise OSError(code, f"clonefile {source} -> {destination} failed", str(source))


class _ApfsStrategy:
    def populate(
        self,
        template_path: Path,
        target: Path,
        template_index: Path,
        target_index: Path,
    ) -> None:
        for entry in sorted(template_path.iterdir()):
            if entry.name != ".git":
                _clone(entry, target / entry.name)
        _clone(template_index, target_index)


_APFS = _ApfsStrategy()


def probe(scratch: Path) -> CopyOnWriteStrategy | None:
    source = scratch / "source"
    source.write_bytes(b"probe")
    _clone(source, scratch / "clone")
    return _APFS


def prepare_template(path: Path) -> None:
    del path


def flush_template(path: Path) -> None:
    del path


def remove_tree(path: Path) -> None:
    shutil.rmtree(path)
