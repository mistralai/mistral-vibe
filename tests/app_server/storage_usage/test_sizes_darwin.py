from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys

import pytest

from vibe.app_server._storage_usage import sizes_darwin
from vibe.app_server._storage_usage.sizes import Budget, SeenFiles
from vibe.app_server._storage_usage.sizes_portable import measure_portable

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="getattrlistbulk is macOS only"
)

_FILE_BYTES = 1_000_000


def _measure_darwin(root: Path, budget: Budget | None = None):
    measured = sizes_darwin.measure_darwin(root, budget or Budget(), SeenFiles())
    assert measured is not None, "this macOS has no bulk reader"
    return measured


def _tree(root: Path) -> Path:
    """A folder with one file of known content and a hard link to it."""
    folder = root / "tree"
    (folder / "nested").mkdir(parents=True)
    original = folder / "nested" / "data.bin"
    original.write_bytes(os.urandom(_FILE_BYTES))
    os.link(original, folder / "link.bin")
    return original


def test_the_bulk_reader_agrees_with_the_portable_walk_on_plain_files(
    tmp_path: Path,
) -> None:
    """*Prepare*: A file of known size and a hard link to it.
    *Do*: Measure the folder with the bulk reader and the portable walk.
    *Assert*: Both count the file once, and agree on its allocated size.
    """
    # Prepare
    _tree(tmp_path)
    folder = tmp_path / "tree"

    # Do
    darwin = _measure_darwin(folder)
    portable = measure_portable(folder, Budget(), SeenFiles())

    # Assert
    assert darwin.complete and portable.complete
    assert darwin.skipped == 0
    assert _FILE_BYTES <= darwin.bytes < 2 * _FILE_BYTES
    assert darwin.bytes == portable.bytes


def test_an_apfs_clone_adds_almost_nothing_to_the_private_size(tmp_path: Path) -> None:
    """*Prepare*: A file, then a copy-on-write clone of it (`cp -c`).
    *Do*: Measure the folder before and after the clone.
    *Assert*: The clone shares its blocks: the private size barely grows.
    """
    # Prepare
    original = _tree(tmp_path)
    folder = tmp_path / "tree"
    before = _measure_darwin(folder)
    clone = subprocess.run(
        ["cp", "-c", str(original), str(folder / "clone.bin")],
        capture_output=True,
        check=False,
    )
    if clone.returncode != 0:
        pytest.skip("this volume cannot clone files (not APFS)")

    # Do
    after = _measure_darwin(folder)

    # Assert
    assert after.private
    assert after.bytes - before.bytes < _FILE_BYTES // 10


def _wide_tree(root: Path, folders: int = 64) -> Path:
    """Many folders, each with a file and a hard link to the first folder's
    file, so the threads that read them race to count it.
    """
    folder = root / "wide"
    shared = folder / "shared.bin"
    folder.mkdir()
    shared.write_bytes(os.urandom(_FILE_BYTES))
    for index in range(folders):
        nested = folder / f"d{index}" / "inner"
        nested.mkdir(parents=True)
        (nested / "own.bin").write_bytes(os.urandom(4096))
        os.link(shared, nested / "link.bin")
    return folder


def test_the_parallel_walk_counts_every_file_and_each_hard_link_once(
    tmp_path: Path,
) -> None:
    """*Prepare*: 128 folders, each with its own file and a hard link to one
    shared file.
    *Do*: Measure the folder with the bulk reader and the portable walk.
    *Assert*: Both agree: every file counts, the shared one once.
    """
    # Prepare
    folder = _wide_tree(tmp_path)

    # Do
    darwin = _measure_darwin(folder)
    portable = measure_portable(folder, Budget(), SeenFiles())

    # Assert
    assert darwin.complete
    assert darwin.skipped == 0
    assert darwin.hard_links
    assert darwin.bytes == portable.bytes
    assert darwin.newest_mtime_ms == portable.newest_mtime_ms


def test_a_spent_budget_cuts_the_walk(tmp_path: Path) -> None:
    """*Prepare*: A tree of many folders, and a budget already spent.
    *Do*: Measure it with the bulk reader.
    *Assert*: The walk ends at once and reports itself incomplete.
    """
    # Prepare
    folder = _wide_tree(tmp_path)

    # Do
    measured = _measure_darwin(folder, Budget(deadline=0.0))

    # Assert
    assert not measured.complete
    assert measured.bytes == 0


def test_a_budget_that_runs_out_midway_cuts_the_parallel_walk(tmp_path: Path) -> None:
    """*Prepare*: A tree of many folders, and a budget that runs out after
    the walk has gone parallel and read some of them.
    *Do*: Measure it with the bulk reader.
    *Assert*: The walk returns, incomplete, having counted only part of it.
    """
    # Prepare
    folder = _wide_tree(tmp_path, sizes_darwin._PARALLEL_FROM + 64)
    full = _measure_darwin(folder)
    root_only = _measure_darwin(folder, _spent_after(1))

    # Do
    measured = _measure_darwin(folder, _spent_after(sizes_darwin._PARALLEL_FROM))

    # Assert
    assert not root_only.complete
    assert not measured.complete
    assert root_only.bytes < measured.bytes < full.bytes


def _spent_after(looks: int) -> Budget:
    """A budget that runs out after ``looks`` looks at the clock."""
    ticks = iter(range(looks))
    return Budget(
        deadline=1.0, clock=lambda: 0.0 if next(ticks, None) is not None else 2.0
    )


def test_a_small_folder_is_read_without_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A folder of a few subfolders; starting threads fails.
    *Do*: Measure it with the bulk reader.
    *Assert*: It measures in full: a small walk never starts threads.
    """
    # Prepare
    _tree(tmp_path)

    def no_threads(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a small walk started threads")

    monkeypatch.setattr(sizes_darwin, "ThreadPoolExecutor", no_threads)

    # Do
    measured = _measure_darwin(tmp_path / "tree")

    # Assert
    assert measured.complete
    assert measured.bytes >= _FILE_BYTES


def test_a_failing_thread_stops_the_parallel_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A tree wide enough to read in parallel; reading one of its
    folders fails.
    *Do*: Measure it with the bulk reader.
    *Assert*: The failure reaches the caller, and the other threads stop
    soon after instead of walking the rest of the tree.
    """
    # Prepare
    count = sizes_darwin._PARALLEL_FROM * 4
    folder = _wide_tree(tmp_path, count)
    real_read = sizes_darwin._read_folder
    reads: list[str] = []
    failed_at: list[int] = []

    def read(
        call: sizes_darwin._BulkCall,
        descriptor: int,
        path: str,
        buffer: ctypes.Array[ctypes.c_char],
        walk: sizes_darwin._Walk,
    ) -> None:
        reads.append(path)
        # The first folder read in parallel: the root is read before.
        if not failed_at and len(reads) > 1:
            failed_at.append(len(reads))
            raise OSError("cannot read")
        real_read(call, descriptor, path, buffer, walk)

    monkeypatch.setattr(sizes_darwin, "_read_folder", read)

    # Do
    with pytest.raises(OSError, match="cannot read"):
        _measure_darwin(folder)

    # Assert
    assert failed_at == [2]
    assert len(reads) <= 2 + 2 * sizes_darwin._THREADS < count
