from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from vibe.core.checkpoints.models import (
    FileState,
    OpaqueChange,
    Owner,
    Region,
    RegionId,
)


@dataclass(slots=True)
class _TurnMark:
    """A turn boundary. ``pre`` holds each touched file's pre-edit state,
    populated live as the turn records edits.
    """

    seq: int
    turn_id: int
    pre: dict[str, FileState] = field(default_factory=dict)


@dataclass(slots=True)
class _Edit:
    """One file's ``before -> after`` change with its ``owner``.

    ``changes``, ``deps`` and ``chain_style`` are pure functions of this edit's
    immutable ``before``/``after`` and its log prefix, computed lazily on first
    read and memoized on the edit object so later ``History`` views never
    re-diff or re-scan it.
    """

    seq: int
    owner: Owner
    path: str
    before: FileState
    after: FileState
    deps: dict[int, tuple[RegionId, ...]] | None = field(
        default=None, compare=False, repr=False
    )
    changes: tuple[tuple[int, Region | OpaqueChange], ...] | None = field(
        default=None, compare=False, repr=False
    )
    chain_style: str | Literal[False] | None = field(
        default=None, compare=False, repr=False
    )


@dataclass(slots=True)
class _Decide:
    """A keep/revert on a hunk. Reverting dependents is derived at read, not stored."""

    seq: int
    path: str
    hunk: RegionId
    keep: bool


_Event = _TurnMark | _Edit | _Decide


def _rid_key(rid: RegionId) -> tuple[int, int]:
    return (rid.version_index, rid.ordinal)
