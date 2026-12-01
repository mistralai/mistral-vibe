from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any

import pytest

from mistralai_vibe_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    IdleSessionStatus,
    PublicSession,
    PublicSessionState,
    TurnQueue,
)
from mistralai_vibe_local_harness.vibe._processes._output import ProcessOutputStore
from mistralai_vibe_local_harness.vibe._storage import (
    PluginLockV1,
    ProjectionAdvancedPayloadV1,
    ProjectionStateV1,
    UnifiedSessionStore,
    empty_runtime_state,
)
from tests.app_server.storage_usage._tree import NOW_MS, Tree, age, write
from vibe.app_server._storage_usage import histories, scan as scan_module
from vibe.app_server._storage_usage.scan import Previous, ScanRequest, scan
from vibe.app_server._storage_usage.sizes import Budget
from vibe.app_server.protocol import StorageUsageSnapshot

_SEGMENT = "00000000000000000000.bin"


def _request(tree: Tree, **overrides: Any) -> ScanRequest:
    fields: dict[str, Any] = {
        "home": tree.home,
        "worktrees_root": tree.worktrees_root,
        "session_roots": (tree.sessions_root,),
        "now_ms": NOW_MS,
        "time_limit_s": 600.0,
    }
    return ScanRequest(**(fields | overrides))


def _rescan(tree: Tree, document: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "previous": Previous.from_cache(document),
        "now_ms": NOW_MS + 60_000,
    }
    return scan(_request(tree, **(fields | overrides)))


def _history_bytes(document: dict[str, Any]) -> dict[str, int]:
    snapshot = StorageUsageSnapshot.model_validate(document["snapshot"], by_alias=True)
    return {row.session_id: row.history_bytes for row in snapshot.sessions}


def _store(tree: Tree, session_id: str) -> Path:
    """A session laid out as the session store writes one."""
    folder = tree.session(session_id, size=20_000)
    write(folder / "CURRENT", 200)
    write(folder / "chunks" / f"{'a' * 64}.json", 30_000)
    generation = folder / "generations" / "0000000000000002"
    write(generation / "manifest.json", 500)
    write(generation / "checkpoint.json", 9_000)
    process = folder / "processes" / "process-1"
    write(process / "output-state.json", 150)
    write(process / "segments" / _SEGMENT, 40_000)
    write(process / "segments" / "00000000000008388608.bin", 40_000)
    write(folder / "tool-results" / "bash-1.json", 12_000)
    write(folder / "scratchpad" / "notes" / "plan.md", 3_000)
    return folder


@pytest.fixture
def walked(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every folder the scan walks, in order."""
    real_measure = scan_module.measure
    roots: list[Path] = []

    def measure(root: Path, budget: Budget, seen: Any, **kwargs: Any) -> Any:
        roots.append(root)
        return real_measure(root, budget, seen, **kwargs)

    monkeypatch.setattr(scan_module, "measure", measure)
    return roots


@pytest.fixture
def no_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Files written just now count as settled: only the signature decides."""
    monkeypatch.setattr(histories, "SETTLE_NS", 0)


def test_an_unchanged_history_is_not_walked_again(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: Two sessions, one with a subagent child, scanned once, none
    written since.
    *Do*: Scan again, not full.
    *Assert*: No session or child folder is walked, and every history keeps
    its size.
    """
    # Prepare
    one = _store(tree, "one")
    two = _store(tree, "two")
    child = tree.child("child-0a1b2c", "one", size=7_000)
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    walked.clear()

    # Do
    second = _rescan(tree, first)

    # Assert
    assert not {one, two, child} & set(walked)
    assert _history_bytes(second) == _history_bytes(first)
    assert second["histories"] == first["histories"]


def _append(path: Path, size: int) -> None:
    with path.open("ab") as file:
        file.write(os.urandom(size))


def _replace(path: Path, size: int) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    write(temporary, size)
    temporary.replace(path)


def _prune_output(process: Path) -> None:
    """As the process output store prunes: segments moved aside, then removed."""
    aside = process / ".pruning-0a1b"
    (process / "segments").replace(aside)
    _replace(process / "output-state.json", 150)
    shutil.rmtree(aside)


def _padded_meta(folder: Path) -> str:
    meta = json.loads((folder / "meta.json").read_text())
    return json.dumps(meta | {"title": "x" * 30_000})


def _rewrite_meta(folder: Path) -> None:
    temporary = folder / ".meta.json.tmp"
    temporary.write_text(_padded_meta(folder))
    temporary.replace(folder / "meta.json")


_WRITES: dict[str, Callable[[Path, Tree], object]] = {
    "journal append": lambda folder, _tree: _append(
        folder / "journal" / "000001", 30_000
    ),
    "new journal segment": lambda folder, _tree: write(
        folder / "journal" / "000002", 30_000
    ),
    "new chunk": lambda folder, _tree: write(
        folder / "chunks" / f"{'b' * 64}.json", 30_000
    ),
    "collected chunk": lambda folder, _tree: (
        folder / "chunks" / f"{'a' * 64}.json"
    ).unlink(),
    "new generation": lambda folder, _tree: write(
        folder / "generations" / "0000000000000003" / "checkpoint.json", 30_000
    ),
    "generation file replaced": lambda folder, _tree: _replace(
        folder / "generations" / "0000000000000002" / "checkpoint.json", 40_000
    ),
    "process output appended": lambda folder, _tree: _append(
        folder / "processes" / "process-1" / "segments" / "00000000000008388608.bin",
        30_000,
    ),
    "process output pruned": lambda folder, _tree: _prune_output(
        folder / "processes" / "process-1"
    ),
    "oldest process segment removed": lambda folder, _tree: (
        folder / "processes" / "process-1" / "segments" / _SEGMENT
    ).unlink(),
    "new process": lambda folder, _tree: write(
        folder / "processes" / "process-2" / "segments" / _SEGMENT, 30_000
    ),
    "meta.json rewritten": lambda folder, _tree: _rewrite_meta(folder),
    "meta.json written in place": lambda folder, _tree: (
        folder / "meta.json"
    ).write_text(_padded_meta(folder)),
    "tool result saved": lambda folder, _tree: write(
        folder / "tool-results" / "bash-2.json", 30_000
    ),
    "scratchpad edited in place": lambda folder, _tree: _append(
        folder / "scratchpad" / "notes" / "plan.md", 30_000
    ),
    "new subagent child": lambda _folder, tree: tree.child(
        "child-0d0e0f", "s", size=30_000
    ),
}


@pytest.mark.usefixtures("no_settling")
@pytest.mark.parametrize("change", list(_WRITES))
def test_each_history_write_triggers_a_re_measure(
    tree: Tree, walked: list[Path], change: str
) -> None:
    """*Prepare*: A session as the store lays it out and an untouched one,
    scanned once.
    *Do*: Write the session's history one way, then scan again, not full.
    *Assert*: The written session is walked again and its size matches a
    scan from scratch; the untouched one is not walked.
    """
    # Prepare
    folder = _store(tree, "s")
    untouched = _store(tree, "untouched")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    _WRITES[change](folder, tree)
    walked.clear()

    # Do
    second = _rescan(tree, first)

    # Assert
    assert folder in walked
    assert untouched not in walked
    fresh = _history_bytes(scan(_request(tree)))
    assert _history_bytes(second) == fresh
    assert fresh["s"] != _history_bytes(first)["s"]


def test_a_full_scan_re_measures_every_history(tree: Tree, walked: list[Path]) -> None:
    """*Prepare*: A scanned session with a child, unchanged since.
    *Do*: Scan again with Refresh, then as the daily full scan.
    *Assert*: Both walk the session and its child again.
    """
    # Prepare
    folder = _store(tree, "s")
    child = tree.child("child-0a1b2c", "s")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))

    for overrides in ({"full": True}, {"now_ms": NOW_MS + 2 * 24 * 3600 * 1000}):
        walked.clear()

        # Do
        document = _rescan(tree, first, **overrides)

        # Assert
        assert document["fullScan"]
        assert {folder, child} <= set(walked)
        assert _history_bytes(document) == _history_bytes(first)


def test_a_cache_from_an_older_build_re_measures_every_history(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: A scanned session, and the cache as a build that kept no
    history sizes wrote it.
    *Do*: Scan from it, not full.
    *Assert*: The session is walked, its size is right, and the new cache
    keeps its size for the next scan.
    """
    # Prepare
    folder = _store(tree, "s")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    older = {key: value for key, value in first.items() if key != "histories"}
    walked.clear()

    # Do
    second = _rescan(tree, older)

    # Assert
    assert folder in walked
    assert _history_bytes(second) == _history_bytes(first)
    assert set(second["histories"]) == {"s"}


def test_a_malformed_history_entry_is_measured_again(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: Two scanned sessions, and a cache whose entry for one is not
    an object and whose entry for the other has a size that is no number.
    *Do*: Scan from it, not full.
    *Assert*: Both are walked again.
    """
    # Prepare
    one = _store(tree, "one")
    two = _store(tree, "two")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    broken = dict(first["histories"])
    broken["one"] = "x"
    broken["two"] = {**broken["two"], "bytes": "many"}
    walked.clear()

    # Do
    _rescan(tree, first | {"histories": broken})

    # Assert
    assert {one, two} <= set(walked)


def test_a_deleted_session_drops_out_of_the_cache(tree: Tree) -> None:
    """*Prepare*: Two scanned sessions, then one deleted.
    *Do*: Scan again, not full.
    *Assert*: Only the remaining session has a row and a cached size.
    """
    # Prepare
    _store(tree, "kept")
    gone = _store(tree, "gone")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    for path in sorted(gone.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    gone.rmdir()

    # Do
    second = _rescan(tree, first)

    # Assert
    assert set(first["histories"]) == {"kept", "gone"}
    assert set(second["histories"]) == {"kept"}
    assert set(_history_bytes(second)) == {"kept"}


def test_a_history_cut_by_the_time_limit_is_not_kept(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: A session, and a budget already spent.
    *Do*: Scan, then scan again from that cache with no time limit.
    *Assert*: The cut scan keeps no size for it; the next one walks it.
    """
    # Prepare
    folder = _store(tree, "s")
    age(tree.sessions_root, 60)

    # Do
    cut = scan(_request(tree), Budget(deadline=0.0))
    walked.clear()
    second = _rescan(tree, cut)

    # Assert
    assert cut["cutByTimeLimit"]
    assert cut["histories"] == {}
    assert folder in walked
    assert set(second["histories"]) == {"s"}


def test_a_history_written_just_now_is_measured_again(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: A session written just now, scanned once.
    *Do*: Scan again, not full.
    *Assert*: It is walked again: a write in the same tick as the first
    scan's look may not have moved any time.
    """
    # Prepare
    folder = _store(tree, "s")
    first = scan(_request(tree))
    walked.clear()

    # Do
    _rescan(tree, first)

    # Assert
    assert folder in walked


def test_a_history_holding_a_hard_link_is_measured_every_scan(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: Two sessions sharing one file through a hard link, scanned once.
    *Do*: Scan again, not full.
    *Assert*: Both are walked again, and the file counts once.
    """
    # Prepare
    one = _store(tree, "one")
    two = _store(tree, "two")
    write(one / "shared.bin", 100_000)
    os.link(one / "shared.bin", two / "shared.bin")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    walked.clear()

    # Do
    second = _rescan(tree, first)

    # Assert
    assert {one, two} <= set(walked)
    assert sum(_history_bytes(second).values()) == sum(_history_bytes(first).values())


def _spent_after(checks: int) -> Budget:
    """A budget that runs out after ``checks`` looks at the clock."""
    ticks = iter(range(checks))
    return Budget(
        deadline=1.0, clock=lambda: 0.0 if next(ticks, None) is not None else 2.0
    )


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every folder the signatures listed, in order."""
    real_read = histories._read
    folders: list[str] = []

    def read(folder: str, records: Any, budget: Budget) -> Any:
        entries = real_read(folder, records, budget)
        folders.append(folder)
        return entries

    monkeypatch.setattr(histories, "_read", read)
    return folders


def test_a_spent_budget_stops_the_signatures(tree: Tree, listed: list[str]) -> None:
    """*Prepare*: Scanned sessions, then a budget spent before the scan starts.
    *Do*: Scan again, not full.
    *Assert*: No signature lists a folder, and the scan reports itself cut.
    """
    # Prepare
    for name in ("one", "two", "three"):
        _store(tree, name)
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    listed.clear()

    # Do
    cut = scan(
        _request(tree, previous=Previous.from_cache(first)), Budget(deadline=0.0)
    )

    # Assert
    assert listed == []
    assert cut["cutByTimeLimit"]


def test_a_budget_running_out_mid_signature_stops_it(
    tree: Tree, listed: list[str]
) -> None:
    """*Prepare*: A scanned session with many folders, and a budget that runs
    out after two looks at the clock.
    *Do*: Scan again, not full.
    *Assert*: The signature stops listing folders once the budget is spent.
    """
    # Prepare
    folder = _store(tree, "s")
    for index in range(20):
        write(folder / "scratchpad" / f"notes-{index}" / "plan.md", 10)
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    listed.clear()

    # Do
    cut = scan(_request(tree, previous=Previous.from_cache(first)), _spent_after(2))

    # Assert
    assert len(listed) == 2
    assert cut["cutByTimeLimit"]


@pytest.mark.usefixtures("no_settling")
def test_a_cut_full_scan_keeps_the_sizes_of_unchanged_histories(
    tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two scanned sessions, then one written; every walk is cut.
    *Do*: Scan again with Refresh.
    *Assert*: The unchanged session keeps its cached size, both shown and
    for the next scan; the written one has none.
    """
    # Prepare
    _store(tree, "unchanged")
    written = _store(tree, "written")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    write(written / "journal" / "000002", 30_000)
    real_measure = scan_module.measure
    monkeypatch.setattr(
        scan_module,
        "measure",
        lambda root, _budget, seen, **kwargs: real_measure(
            root, Budget(deadline=0.0), seen, **kwargs
        ),
    )

    # Do
    cut = _rescan(tree, first, full=True)

    # Assert
    assert cut["cutByTimeLimit"]
    assert cut["histories"] == {"unchanged": first["histories"]["unchanged"]}
    assert _history_bytes(cut)["unchanged"] == _history_bytes(first)["unchanged"]


def test_a_scan_cut_before_a_signature_keeps_the_cached_size(tree: Tree) -> None:
    """*Prepare*: A scanned session, then a budget spent before the scan starts.
    *Do*: Scan again, not full.
    *Assert*: Its cached size is kept and shown: the next scan checks its
    signature before reusing it.
    """
    # Prepare
    _store(tree, "s")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))

    # Do
    cut = scan(
        _request(tree, previous=Previous.from_cache(first)), Budget(deadline=0.0)
    )

    # Assert
    assert cut["histories"] == first["histories"]
    assert _history_bytes(cut) == _history_bytes(first)


def test_the_scan_clock_decides_when_a_write_has_settled(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: A session written just now, scanned with a clock a minute
    ahead.
    *Do*: Scan again with the same clock, not full.
    *Assert*: The first scan kept its size and the second reused it.
    """
    # Prepare
    folder = _store(tree, "s")
    later = time.time_ns() + 60_000_000_000
    first = scan(_request(tree), wall_clock=lambda: later)
    walked.clear()

    # Do
    scan(
        _request(tree, previous=Previous.from_cache(first), now_ms=NOW_MS + 60_000),
        wall_clock=lambda: later,
    )

    # Assert
    assert set(first["histories"]) == {"s"}
    assert folder not in walked


_SESSION_ID = "019ffb1e-741d-7f90-84df-ef66011876ca"
_PROCESS_ID = "process-3f3af1ecebbd-5c94546f5e71482fc5a31702"


def _public_state() -> PublicSessionState:
    return PublicSessionState(
        session=PublicSession(
            id=_SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
        ),
        turn_queue=TurnQueue(items=[], paused=False, max_items=TURN_QUEUE_MAX_ITEMS),
    )


def _publish(store: UnifiedSessionStore, sequence: int) -> None:
    runtime = empty_runtime_state(
        _SESSION_ID, snapshot_sequence=sequence, plugin_lock=PluginLockV1(plugins=[])
    )
    projection = ProjectionStateV1(
        session_id=_SESSION_ID,
        snapshot_sequence=sequence,
        watermark=0,
        snapshot=_public_state(),
    )
    store.write_generation(
        checkpoint={
            "checkpoint_version": 1,
            "context": {"messages": []},
            "compaction_count": 0,
            "turn": {"type": "idle"},
            "notifications": [],
        },
        runtime_state=runtime,
        projection_state=projection,
    )


def _harness_session(tree: Tree) -> UnifiedSessionStore:
    """A session the harness session store wrote, with the metadata Vibe adds."""
    store = UnifiedSessionStore(tree.sessions_root, _SESSION_ID)
    _publish(store, 0)
    (store.session_root / "meta.json").write_text(
        json.dumps({"session_id": _SESSION_ID})
    )
    return store


def _assert_re_measured(
    tree: Tree, before: dict[str, Any], after: dict[str, Any], walked: list[Path]
) -> None:
    folder = tree.sessions_root / "unified" / _SESSION_ID
    assert folder in walked
    assert (
        after["histories"][_SESSION_ID]["signature"]
        != (before["histories"][_SESSION_ID]["signature"])
    )
    assert _history_bytes(after) == _history_bytes(scan(_request(tree)))


@pytest.mark.usefixtures("no_settling")
def test_a_generation_the_harness_publishes_triggers_a_re_measure(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: A session the harness store published once, scanned.
    *Do*: Publish the next generation through the store, then scan, not full.
    *Assert*: The signature moved, and the size matches a scan from scratch.
    """
    # Prepare
    store = _harness_session(tree)
    first = scan(_request(tree))
    walked.clear()

    # Do
    _publish(store, 1)
    second = _rescan(tree, first)

    # Assert
    _assert_re_measured(tree, first, second, walked)


@pytest.mark.usefixtures("no_settling")
def test_a_journal_record_the_harness_appends_triggers_a_re_measure(
    tree: Tree, walked: list[Path]
) -> None:
    """*Prepare*: A session the harness store published once, scanned.
    *Do*: Append a journal record through the store, then scan, not full.
    *Assert*: The signature moved, and the size matches a scan from scratch.
    """
    # Prepare
    store = _harness_session(tree)
    first = scan(_request(tree))
    walked.clear()

    # Do
    store.append_record(
        "projection_advanced",
        ProjectionAdvancedPayloadV1(watermark=1, snapshot=_public_state()),
    )
    second = _rescan(tree, first)

    # Assert
    _assert_re_measured(tree, first, second, walked)


_OUTPUT_WRITES: dict[str, Callable[[ProcessOutputStore], object]] = {
    "appended": lambda output: output.append(os.urandom(30_000)),
    "appended past a segment": lambda output: output.append(os.urandom(70_000)),
    "pruned": lambda output: (output.finalize(), output.prune()),
}


@pytest.mark.usefixtures("no_settling")
@pytest.mark.parametrize("change", list(_OUTPUT_WRITES))
def test_process_output_the_harness_writes_triggers_a_re_measure(
    tree: Tree, walked: list[Path], change: str
) -> None:
    """*Prepare*: A session with a running process's output written through
    the harness output store, scanned.
    *Do*: Write the output one way through the store, then scan, not full.
    *Assert*: The signature moved, and the size matches a scan from scratch.
    """
    # Prepare
    store = _harness_session(tree)
    output = ProcessOutputStore.create(
        store.session_root, _PROCESS_ID, segment_bytes=64 * 1024, retained_segments=2
    )
    output.append(os.urandom(20_000))
    first = scan(_request(tree))
    walked.clear()

    # Do
    _OUTPUT_WRITES[change](output)
    second = _rescan(tree, first)

    # Assert
    _assert_re_measured(tree, first, second, walked)


def test_a_hard_link_made_to_a_cached_history_file_counts_it_once(tree: Tree) -> None:
    """*Prepare*: A scanned session, then one of its journal segments hard
    linked from the logs, which a scan also measures.
    *Do*: Scan again, not full.
    *Assert*: The totals match a scan from scratch: the file counts once.
    """
    # Prepare
    folder = _store(tree, "s")
    age(tree.sessions_root, 60)
    first = scan(_request(tree))
    (tree.home / "logs").mkdir(exist_ok=True)
    os.link(folder / "journal" / "000001", tree.home / "logs" / "linked")

    # Do
    second = _rescan(tree, first)

    # Assert
    rescanned = StorageUsageSnapshot.model_validate(second["snapshot"], by_alias=True)
    fresh = StorageUsageSnapshot.model_validate(
        scan(_request(tree))["snapshot"], by_alias=True
    )
    assert rescanned.totals == fresh.totals
