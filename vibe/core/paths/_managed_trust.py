from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from vibe.core.paths._vibe_home import default_local_managed_dir
from vibe.core.utils._windows_file_security import (
    INHERIT_ONLY_ACE,
    DirectoryState,
    directory_state,
)
from vibe.utils.platform import is_windows

SYSTEM_SID: Final = "S-1-5-18"
ADMINISTRATORS_SID: Final = "S-1-5-32-544"
TRUSTED_INSTALLER_SID: Final = (
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
)
TRUSTED_MANAGED_OWNER_SIDS: Final = frozenset({
    SYSTEM_SID,
    ADMINISTRATORS_SID,
    TRUSTED_INSTALLER_SID,
})

# Rights that let a non-admin modify, delete, or take ownership of a file.
_FILE_WRITE_RIGHTS: Final = (0x2 | 0x4 | 0x10 | 0x100 | 0x10000 | 0x40000 | 0x80000) | (
    0x10000000 | 0x40000000
)
# Rights that let a non-admin delete/replace admin files or alter a directory ACL.
# ProgramData's default inherited Users create-children bits (0x2 | 0x4 | 0x100)
# do not allow deleting or replacing admin-owned files, and every file inside is
# independently verified to be owned by a trusted system/admin SID.
_DIR_REPLACE_RIGHTS: Final = (0x40 | 0x10000 | 0x40000 | 0x80000) | (
    0x10000000 | 0x40000000
)


def is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _untrusted_can_replace(state: DirectoryState) -> bool:
    if state.is_reparse_point:
        return True
    if state.security.owner not in TRUSTED_MANAGED_OWNER_SIDS:
        return True
    if state.security.dacl is None:
        return True
    disallowed = _DIR_REPLACE_RIGHTS if state.is_directory else _FILE_WRITE_RIGHTS
    for ace in state.security.dacl:
        if ace.denies or (ace.flags & INHERIT_ONLY_ACE):
            continue
        if ace.sid in TRUSTED_MANAGED_OWNER_SIDS:
            continue
        if ace.mask & disallowed:
            return True
    return False


def _is_under_default_managed_dir(path: Path) -> bool:
    default_dir = default_local_managed_dir()
    norm_default = os.path.normpath(os.path.abspath(str(default_dir))).lower()
    norm_path = os.path.normpath(os.path.abspath(str(path))).lower()
    return norm_path == norm_default or norm_path.startswith(norm_default + os.sep)


def _path_chain(path: Path, managed_dir: Path | None) -> list[Path]:
    root = managed_dir if managed_dir is not None else path.parent
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        if root == path:
            return [path]
        return [root, path]
    chain = [root]
    current = root
    for part in rel_parts:
        current /= part
        chain.append(current)
    return chain


def managed_path_refusal(path: Path, *, managed_dir: Path | None = None) -> str | None:
    """Return a refusal reason if a local managed file or directory is untrusted."""
    chain = _path_chain(path, managed_dir)
    for component in chain:
        if is_link_or_junction(component):
            return "it or its managed directory is a symlink or junction"
    if is_windows() and _is_under_default_managed_dir(path):
        for component in chain:
            try:
                state = directory_state(os.fspath(component))
            except OSError:
                return "a local user can replace it"
            if _untrusted_can_replace(state):
                return "a local user can replace it"
    return None
