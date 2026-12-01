from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from mistralai_vibe_local_harness.vibe._storage import SessionLease
from vibe.core.session import session_lease
from vibe.core.session.session_lease import held_session_ids, lease_directory_lock

HELD = "held-session"

# Holds a lease the Runtime's way, in a process of its own, until stdin closes.
_HOLDER = """
import sys
from pathlib import Path
from mistralai_vibe_local_harness.vibe._storage import SessionLease
leases = [SessionLease(Path(sys.argv[1]), name).acquire() for name in sys.argv[2:]]
print("held", flush=True)
sys.stdin.read()
"""


@contextmanager
def _held_elsewhere(root: Path, *session_ids: str) -> Iterator[None]:
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(root), *session_ids],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "held"
        yield
    finally:
        assert process.stdin is not None
        process.stdin.close()
        process.wait(timeout=30)


def _snapshot(directory: Path) -> dict[str, int]:
    return {entry.name: entry.stat().st_mtime_ns for entry in os.scandir(directory)}


def test_a_lease_held_by_the_runtime_in_another_process_is_seen(tmp_path: Path) -> None:
    """*Prepare*: A lease the Runtime's ``SessionLease`` holds in another
    process, and one it released.
    *Do*: Read the held session ids.
    *Assert*: Only the held one.
    """
    # Prepare
    SessionLease(tmp_path, "released").acquire().release()

    with _held_elsewhere(tmp_path, HELD):
        # Do
        held = held_session_ids(tmp_path)

    # Assert
    assert held == frozenset({HELD})


def test_only_held_leases_count_and_nothing_on_disk_changes(tmp_path: Path) -> None:
    """*Prepare*: A held lease, an unheld leftover, an orphan diagnostic, a
    lease file whose name is no session id, and the registry.
    *Do*: Read the held session ids.
    *Assert*: Only the held one; no file is created, removed or touched.
    """
    # Prepare
    active = tmp_path / "active"
    with _held_elsewhere(tmp_path, HELD):
        (active / "leftover.lock").write_bytes(b"\0")
        (active / "orphan.lock.json").write_text("{}")
        (active / "..bad name.lock").write_bytes(b"\0")
        before = _snapshot(active)

        # Do
        held = held_session_ids(tmp_path)
        after = _snapshot(active)

    # Assert
    assert held == frozenset({HELD})
    assert after == before


def test_a_lease_path_that_cannot_be_opened_counts_as_held(tmp_path: Path) -> None:
    """*Prepare*: A lease path that is a folder, so it cannot be opened.
    *Do*: Read the held session ids, then only that one.
    *Assert*: Held both times: a lease that cannot be probed is never
    treated as free.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    (active / "odd.lock").mkdir()

    # Do
    every = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"odd"})

    # Assert
    assert every == frozenset({"odd"})
    assert only == frozenset({"odd"})


def test_without_a_lease_folder_nothing_is_held_and_nothing_is_made(
    tmp_path: Path,
) -> None:
    """*Prepare*: A store with no ``active`` folder.
    *Do*: Read the held session ids, all of them and some by name.
    *Assert*: None, and no folder was created.
    """
    # Do
    every = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"a"})

    # Assert
    assert every == frozenset()
    assert only == frozenset()
    assert not (tmp_path / "active").exists()


def test_a_registry_that_cannot_be_opened_counts_every_lease_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two unheld leases and a bad name, and a registry that
    cannot be opened.
    *Do*: Read the held session ids.
    *Assert*: Every lease with a session id name, as held.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    for name in ("a.lock", "b.lock", "..bad.lock"):
        (active / name).write_bytes(b"\0")

    @contextmanager
    def broken(_directory: Path) -> Iterator[None]:
        raise PermissionError("registry")
        yield

    monkeypatch.setattr(session_lease, "lease_directory_lock", broken)

    # Do
    held = held_session_ids(tmp_path)
    only = held_session_ids(tmp_path, only={"a", "missing"})

    # Assert
    assert held == frozenset({"a", "b"})
    assert only == frozenset({"a"})


def test_one_listing_and_one_probe_per_lease_or_per_named_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Ten unheld leases, listings and lease opens counted.
    *Do*: Read every held session id, then three by name.
    *Assert*: One listing and ten opens; then no listing and three opens.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    for index in range(10):
        (active / f"s{index}.lock").write_bytes(b"\0")
    listings: list[str] = []
    opens: list[str] = []
    real_listdir = os.listdir
    real_open = os.open

    def listdir(path: str) -> list[str]:
        listings.append(os.fspath(path))
        return real_listdir(path)

    def counted_open(path: str, flags: int, mode: int = 0o777) -> int:
        if os.fspath(path).endswith(".lock"):
            opens.append(os.path.basename(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(session_lease.os, "listdir", listdir)
    monkeypatch.setattr(session_lease.os, "open", counted_open)

    # Do
    every = held_session_ids(tmp_path)
    every_cost = (len(listings), len(opens))
    listings.clear()
    opens.clear()
    some = held_session_ids(tmp_path, only={"s1", "s2", "missing"})
    some_cost = (len(listings), len(opens))

    # Assert
    assert every == frozenset()
    assert some == frozenset()
    assert every_cost == (1, 10)
    assert some_cost == (0, 3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_lease_registry_is_created_owner_only_and_never_touched(
    tmp_path: Path,
) -> None:
    """*Prepare*: A lease folder with no registry yet.
    *Do*: Take the registry lock twice.
    *Assert*: The registry is created owner-only, and the second lock leaves
    its modification time unchanged, for readers polling it.
    """
    # Prepare
    active = tmp_path / "active"
    active.mkdir()
    registry = active / ".registry"

    # Do
    with lease_directory_lock(active):
        pass
    os.utime(registry, (1_000_000, 1_000_000))
    with lease_directory_lock(active):
        pass

    # Assert
    assert stat.S_IMODE(registry.stat().st_mode) & 0o077 == 0
    assert registry.stat().st_mtime == 1_000_000


def test_the_lease_registry_lock_never_creates_the_lease_folder(tmp_path: Path) -> None:
    """*Prepare*: A store with no lease folder.
    *Do*: Take its registry lock.
    *Assert*: Refused as missing, and the folder is still absent.
    """
    # Do
    with pytest.raises(FileNotFoundError), lease_directory_lock(tmp_path / "active"):
        pass

    # Assert
    assert not (tmp_path / "active").exists()
