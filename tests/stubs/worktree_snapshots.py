"""Finding a removed worktree's snapshot ref, which is named after the
worktree and its snapshot commit (``refs/vibe/reaped/<name>-<sha>``).
"""

from __future__ import annotations

import re

from git import Repo

from vibe.core.git.worktree import SNAPSHOT_REF_PREFIX

_SHA_SUFFIX = re.compile(r"-[0-9a-f]{12}")


def snapshot_refs(repo: Repo, name: str) -> list[str]:
    """Every snapshot ref of the worktree called ``name``: its
    ``<name>-<12 hex>`` refs, and a plain ``<name>`` one an older Vibe wrote.
    """
    plain = f"{SNAPSHOT_REF_PREFIX}/{name}"
    listed = repo.git.for_each_ref("--format=%(refname)", f"{SNAPSHOT_REF_PREFIX}/")
    return [
        ref
        for ref in listed.splitlines()
        if ref == plain
        or (
            ref.startswith(plain)
            and _SHA_SUFFIX.fullmatch(ref.removeprefix(plain)) is not None
        )
    ]


def snapshot_ref(repo: Repo, name: str) -> str:
    """The one snapshot ref of the worktree called ``name``."""
    refs = snapshot_refs(repo, name)
    assert len(refs) == 1, refs
    return refs[0]


__all__ = ["snapshot_ref", "snapshot_refs"]
