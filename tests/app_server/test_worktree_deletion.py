from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import shutil
from typing import cast

from git import Repo
import pytest

from tests.stubs.worktree_snapshots import snapshot_ref, snapshot_refs
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import SessionBackendHost
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._storage_usage.live import delete_bytes
from vibe.app_server.protocol import (
    EmptyResponse,
    SessionDeleteParams,
    StorageSessionsDeleteResponse,
    StorageUsageRefreshParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.worktree import ManagedWorktree, WorktreeRepository
from vibe.core.paths import SESSION_LOG_DIR

_NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


class _DeletingHost:
    """Deletes a session by removing its folder, as the Runtime does."""

    async def delete(self, params: SessionDeleteParams) -> EmptyResponse:
        shutil.rmtree(_session_dir(params.session_id))
        return EmptyResponse()


def _server(process_services: ProcessServices) -> AppServer:
    _, transport = memory_transport_pair()
    return AppServer(
        transport,
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_backend_host_factory=lambda _: cast(
            SessionBackendHost, _DeletingHost()
        ),
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        storage_usage=process_services.storage_usage,
        session_hosts=NO_SESSION_HOSTS,
    )


def _session_dir(session_id: str) -> Path:
    return SESSION_LOG_DIR.path / "unified" / session_id


def _session(session_id: str, *, archived: bool = False) -> Path:
    folder = _session_dir(session_id)
    (folder / "journal").mkdir(parents=True)
    (folder / "journal" / "000001").write_bytes(b"x" * 1000)
    when = (_NOW - timedelta(days=40)).isoformat()
    (folder / "meta.json").write_text(
        json.dumps({
            "session_id": session_id,
            "start_time": when,
            "end_time": when,
            "bumped_at": when,
            "git_commit": None,
            "git_branch": None,
            "environment": {"working_directory": None},
            "username": "tester",
            "archived_at": _NOW.isoformat() if archived else None,
        })
    )
    return folder


def _set_archived(session_id: str, archived: bool) -> None:
    meta = _session_dir(session_id) / "meta.json"
    raw = json.loads(meta.read_text())
    raw["archived_at"] = _NOW.isoformat() if archived else None
    meta.write_text(json.dumps(raw))


def _repo(root: Path) -> Repo:
    root.mkdir()
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return repo


def _worktree(repo_root: Path, name: str, *session_ids: str) -> ManagedWorktree:
    """A worktree the sessions joined, then closed."""
    with WorktreeRepository.open(repo_root) as repository:
        worktree = repository.prepare_auto(suggested_name=name)
    managed = ManagedWorktree.at(worktree.root)
    assert managed is not None
    for session_id in session_ids:
        managed.hold(session_id, session_dir=_session_dir(session_id))
        managed.release_holder(session_id)
    return managed


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_deleting_the_only_session_removes_its_worktree_and_keeps_its_work(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A session alone in a worktree holding an uncommitted file.
    *Do*: ``session/delete`` it.
    *Assert*: The worktree is gone, its work saved at
    ``refs/vibe/reaped/<name>-<sha>``, and no recovery record reserves its name:
    no session is left to restore it.
    """
    # Prepare
    repo = _repo(tmp_path / "repo")
    _session("only")
    managed = _worktree(tmp_path / "repo", "solo", "only")
    (managed.root / "notes.txt").write_text("unsaved\n")
    server = _server(process_services)

    # Do
    result = await server._dispatch_request("session/delete", {"sessionId": "only"})

    # Assert
    assert isinstance(result.response, EmptyResponse)
    assert not managed.root.exists()
    assert "notes.txt" in repo.git.show(
        "--stat", snapshot_ref(repo, managed.claim.name)
    )
    assert not managed.claim.has_recovery()
    assert not managed.claim.directory.exists()


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_an_archived_co_claimant_does_not_keep_the_worktree_but_can_restore_it(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A worktree shared by the session to delete and an archived
    one.
    *Do*: ``session/delete`` the first, then unarchive the second and restore
    its worktree.
    *Assert*: The worktree goes on delete, with a recovery record kept for
    the archived session; the restore brings it back.
    """
    # Prepare
    _repo(tmp_path / "repo")
    _session("deleting")
    _session("archived", archived=True)
    managed = _worktree(tmp_path / "repo", "shared", "deleting", "archived")
    server = _server(process_services)

    # Do
    await server._dispatch_request("session/delete", {"sessionId": "deleting"})
    removed = not managed.root.exists()
    recorded = managed.claim.has_recovery()
    _set_archived("archived", False)
    restored = managed.restore(managed.root)

    # Assert
    assert removed
    assert recorded
    assert restored
    assert managed.root.is_dir()


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_an_active_co_claimant_keeps_the_worktree(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A worktree shared by the session to delete and an active
    one.
    *Do*: ``session/delete`` the first.
    *Assert*: The worktree stays.
    """
    # Prepare
    _repo(tmp_path / "repo")
    _session("deleting")
    _session("active")
    managed = _worktree(tmp_path / "repo", "busy", "deleting", "active")
    server = _server(process_services)

    # Do
    await server._dispatch_request("session/delete", {"sessionId": "deleting"})

    # Assert
    assert managed.root.is_dir()
    assert not managed.claim.has_recovery()


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_a_bulk_delete_removes_every_worktree_its_estimate_counted(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A session in two worktrees, one shared with an archived
    session; a measured scan.
    *Do*: Estimate deleting it from the scan, then ``storage/sessions/delete``
    it.
    *Assert*: Both worktrees go, and the estimate counted exactly those two
    worktrees and the history.
    """
    # Prepare
    _repo(tmp_path / "repo")
    _session("deleting")
    _session("archived", archived=True)
    first = _worktree(tmp_path / "repo", "first", "deleting")
    second = _worktree(tmp_path / "repo", "second", "deleting", "archived")
    service = process_services.storage_usage
    assert service is not None
    await service.refresh(StorageUsageRefreshParams(full=True))
    while service._running():
        await asyncio.sleep(0.05)
    read = await service.read()
    assert read.snapshot is not None
    snapshot = read.snapshot
    history = next(
        row.history_bytes for row in snapshot.sessions if row.session_id == "deleting"
    )
    sizes = {row.id: row.bytes for row in snapshot.worktrees}
    ids = [f"{item.claim.bucket}/{item.claim.name}" for item in (first, second)]
    estimate = delete_bytes(snapshot, "deleting")
    server = _server(process_services)

    # Do
    result = await server._dispatch_request(
        "storage/sessions/delete", {"sessionIds": ["deleting"]}
    )

    # Assert
    response = validate_wire(StorageSessionsDeleteResponse, result.response)
    assert sorted(response.removed_worktree_ids) == sorted(ids)
    assert not first.root.exists()
    assert not second.root.exists()
    assert all(sizes[item] is not None for item in ids)
    assert estimate == (history + sum(sizes[item] or 0 for item in ids), False)
    assert response.freed_bytes == estimate[0]


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_deleting_the_last_archived_session_frees_the_name_and_keeps_the_ref(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A worktree shared by two sessions; one is archived, then
    the other deleted, which removes the worktree and keeps a recovery record
    for the archived one.
    *Do*: Delete the archived session too, then create a worktree of the same
    name.
    *Assert*: The recovery record is gone, the snapshot ref stays, and the
    name is free again.
    """
    # Prepare
    repo = _repo(tmp_path / "repo")
    _session("a")
    _session("b", archived=True)
    managed = _worktree(tmp_path / "repo", "shared", "a", "b")
    (managed.root / "notes.txt").write_text("unsaved\n")
    server = _server(process_services)
    await server._dispatch_request("session/delete", {"sessionId": "a"})
    recovery = managed.claim.read_recovery()
    assert recovery is not None
    ref = recovery.snapshot_ref

    # Do
    await server._dispatch_request("session/delete", {"sessionId": "b"})
    with WorktreeRepository.open(tmp_path / "repo") as repository:
        again = repository.prepare_auto(suggested_name="shared")

    # Assert
    assert not managed.claim.has_recovery()
    assert "notes.txt" in repo.git.show("--stat", ref)
    assert again.name == managed.claim.name


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_a_worktree_an_active_session_keeps_is_not_reported_kept(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A session sharing a worktree with an active session, and
    alone in another; a measured scan.
    *Do*: ``storage/sessions/delete`` it.
    *Assert*: Its own worktree is removed; the shared one stays and is not
    in ``keptWorktrees``: another session using it is no anomaly.
    """
    # Prepare
    _repo(tmp_path / "repo")
    _session("deleting")
    _session("active")
    own = _worktree(tmp_path / "repo", "own", "deleting")
    shared = _worktree(tmp_path / "repo", "busy", "deleting", "active")
    server = _server(process_services)

    # Do
    result = await server._dispatch_request(
        "storage/sessions/delete", {"sessionIds": ["deleting"]}
    )

    # Assert
    response = validate_wire(StorageSessionsDeleteResponse, result.response)
    assert response.removed_worktree_ids == [f"{own.claim.bucket}/{own.claim.name}"]
    assert response.kept_worktrees == []
    assert shared.root.is_dir()


@pytest.mark.asyncio
@pytest.mark.timeout(120)
async def test_a_reused_worktree_name_never_overwrites_an_earlier_snapshot(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: A worktree a session leaves dirty, deleted with it; then a
    second worktree of the same name, dirty with other content.
    *Do*: Delete the second worktree's session.
    *Assert*: Both snapshots are reachable, under distinct refs, each with
    its own content.
    """
    # Prepare
    repo = _repo(tmp_path / "repo")
    server = _server(process_services)
    _session("first")
    earlier = _worktree(tmp_path / "repo", "fix-tests", "first")
    (earlier.root / "notes.txt").write_text("first\n")
    await server._dispatch_request("session/delete", {"sessionId": "first"})
    _session("second")
    later = _worktree(tmp_path / "repo", "fix-tests", "second")
    assert later.claim.name == earlier.claim.name
    (later.root / "notes.txt").write_text("second\n")

    # Do
    await server._dispatch_request("session/delete", {"sessionId": "second"})

    # Assert
    refs = snapshot_refs(repo, later.claim.name)
    assert len(refs) == 2
    contents = sorted(repo.git.show(f"{ref}:notes.txt") for ref in refs)
    assert contents == ["first", "second"]
