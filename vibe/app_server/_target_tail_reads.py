"""Reopening a target Session with only its newest history loaded, when the harness can.

The harness this app server runs with is any release the project allows, so the reopen with
only the newest history needs the harness to offer it: ``cold_history`` (entries left on
disk), a residency policy with a history budget and a lazy Runtime restore, a read of the
saved record's tail, and a journal read without the Core checkpoint. ``TAIL_READS`` says, once
at import, whether the installed harness has all of them. With a harness that lacks any,
everything here does what a reopen did before: no residency policy, a whole read of the saved
record and journal, and no cold entries.

Nothing outside this module imports those names from the harness, so the app server imports
with any harness.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, fields, is_dataclass
import importlib
import inspect
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol, cast

from mistralai.vibe.harness.app_server.session.local_saved import load_saved_journal
from mistralai.vibe.harness.app_server.session.local_store import load_saved_snapshot
from mistralai.vibe.harness.runtime.hosts.local.journal import JsonFileSessionJournal
from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session.local_record import (
        LocalSessionRecord,
    )
    from mistralai.vibe.harness.app_server.session.local_store import (
        LocalSessionSnapshot,
    )

_COLD_HISTORY = "mistralai.vibe.harness.app_server.session.cold_history"
_LOCAL_STORE = "mistralai.vibe.harness.app_server.session.local_store"
_LOCAL_SAVED = "mistralai.vibe.harness.app_server.session.local_saved"
_LOCAL_RECORD = "mistralai.vibe.harness.app_server.session.local_record"
_RESIDENCY = "mistralai.vibe.harness.runtime.hosts.local.residency"

# A reopened Session keeps about 1 MiB of its newest saved history in memory, and older
# entries stay in its file for the pages that reach them; an idle root with nothing to resume
# restores its Runtime at its first command. The reads before a reopen use the same budget.
RESIDENT_HISTORY_BYTES = 1 << 20


class ColdEntries(Protocol):
    """The saved history entries a reopened Session left on disk."""

    @property
    def count(self) -> int: ...

    def entries(self, start: int = 0, stop: int | None = None) -> Sequence[Any]: ...


class ColdHistoryRetiredError(Exception):
    """Stands for the harness's error of the same name when the harness has none."""


type ResidentSnapshotLoader = Callable[
    [Path, str, int], Awaitable[tuple[LocalSessionSnapshot | None, ColdEntries | None]]
]


@dataclass(frozen=True)
class TailReads:
    residency_policy: Any
    cold_history: type
    retired_error: type[Exception]
    load_resident_snapshot: ResidentSnapshotLoader


def probe_tail_reads(
    import_module: Callable[[str], ModuleType] = importlib.import_module,
) -> TailReads | None:
    """What ``import_module`` offers of the reopen with only the newest history, all or nothing.

    A harness whose pieces are not what the store calls, in whatever way, offers nothing: the
    app server must import with every harness the project allows.
    """
    try:
        return _probe(import_module)
    except (ImportError, AttributeError, TypeError, ValueError):
        return None


def _has_fields(cls: Any, *names: str) -> bool:
    return is_dataclass(cls) and set(names) <= {field.name for field in fields(cls)}


def _probe(import_module: Callable[[str], ModuleType]) -> TailReads | None:
    cold_history = import_module(_COLD_HISTORY)
    local_store = import_module(_LOCAL_STORE)
    local_saved = import_module(_LOCAL_SAVED)
    local_record = import_module(_LOCAL_RECORD)
    residency = import_module(_RESIDENCY)
    policy_class = residency.LocalSessionResidencyPolicy
    record_class = local_record.LocalSessionRecord
    cold_class = cold_history.ColdHistory
    retired = cold_history.ColdHistoryRetiredError
    loader = local_store.load_saved_resident_snapshot
    journal_loader = local_saved.load_saved_journal
    if not (
        _has_fields(policy_class, "resident_history_bytes", "restore_runtime_on_reopen")
        and _has_fields(record_class, "cold")
        and all(hasattr(cold_class, name) for name in ("count", "entries"))
        and "without_checkpoint" in inspect.signature(journal_loader).parameters
    ):
        return None
    return TailReads(
        residency_policy=policy_class(
            resident_history_bytes=RESIDENT_HISTORY_BYTES,
            restore_runtime_on_reopen=False,
        ),
        cold_history=cold_class,
        retired_error=retired,
        load_resident_snapshot=loader,
    )


TAIL_READS: TailReads | None = probe_tail_reads()


def manager_residency_kwargs() -> dict[str, Any]:
    """The residency policy a target session manager is given: none, to keep its default."""
    if TAIL_READS is None:
        return {}
    return {"residency_policy": TAIL_READS.residency_policy}


def retired_error() -> type[Exception]:
    return ColdHistoryRetiredError if TAIL_READS is None else TAIL_READS.retired_error


def cold_of(record: LocalSessionRecord) -> ColdEntries | None:
    """The saved entries an open Session left on disk; none without the feature."""
    return None if TAIL_READS is None else getattr(record, "cold", None)


async def load_reopen_snapshot(
    journal_path: Path, session_id: str
) -> tuple[LocalSessionSnapshot | None, ColdEntries | None]:
    """The saved record of a Session about to be reopened: its newest history, and the
    entries left on disk, or the whole record without the feature.
    """
    if TAIL_READS is None:
        return await load_saved_snapshot(journal_path, session_id), None
    return await TAIL_READS.load_resident_snapshot(
        journal_path, session_id, TAIL_READS.residency_policy.resident_history_bytes
    )


async def load_reopen_state(
    journal_path: Path, session_id: str
) -> RuntimeSessionState | None:
    """The saved Runtime state of a Session about to be reopened, without its Core
    checkpoint when the harness can read it so.
    """
    journal = JsonFileSessionJournal(journal_path)
    if TAIL_READS is None:
        return await load_saved_journal(journal, session_id)
    read = cast(
        Callable[..., Awaitable[RuntimeSessionState | None]], load_saved_journal
    )
    return await read(journal, session_id, without_checkpoint=True)
