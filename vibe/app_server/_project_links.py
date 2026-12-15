"""Session-less projectLinks controller: folder inspection, and folder links kept in the local project store."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._local_projects import (
    LocalProjectStore,
    LocalProjectStoreUnreadable,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import (
    ProjectLinksDirectoryGit,
    ProjectLinksInspectedDirectory,
    ProjectLinksInspectRootParams,
    ProjectLinksInspectRootResponse,
    ProjectLinksResolveRootParams,
    ProjectLinksResolveRootRejectReason,
    ProjectLinksResolveRootResponse,
    ProjectLinksSavedLink,
    ProjectLinksUnlinkParams,
    ProjectLinksUnlinkResponse,
    ProtocolErrorCode,
)
from vibe.core.git.errors import (
    GitError,
    GitRepositoryError,
    GitRepositoryNotFoundError,
    GitUnavailableError,
)
from vibe.core.git.remote import to_https_url
from vibe.core.git.repo import GitRepo
from vibe.observability.logging import logger

__all__ = ["PROJECT_LINK_METHODS", "ProjectLinksController"]

PROJECT_LINK_METHODS = frozenset({
    "projectLinks/inspectRoot",
    "projectLinks/resolveRoot",
    "projectLinks/unlink",
})


# A GitRepositoryError, rejected like any other; only the reject reason tells it apart.
class _GitUnavailableInCheckout(GitRepositoryError):
    pass


# Likewise: projects/create refuses a disk root (`C:\`, `/`, a bare UNC share),
# so inspection rejects it before the client asks.
class _DiskRoot(GitRepositoryError):
    pass


def _reject_reason(error: GitRepositoryError) -> ProjectLinksResolveRootRejectReason:
    if isinstance(error, _GitUnavailableInCheckout):
        return "git_unavailable"
    if isinstance(error, _DiskRoot):
        return "disk_root"
    return "nested_unresolvable"


def _is_inside_git_checkout(directory: Path) -> bool:
    return any(
        os.path.lexists(candidate / ".git")
        for candidate in (directory, *directory.parents)
    )


def _read_inspected_directory(path: Path) -> ProjectLinksInspectedDirectory:
    try:
        directory_path = path.resolve(strict=True)
    except OSError as exc:
        raise GitRepositoryError(str(exc)) from exc
    if not directory_path.is_dir():
        raise GitRepositoryError("Not a directory")
    if directory_path.parent == directory_path:
        raise _DiskRoot("A disk root can't be a project")

    plain_directory = ProjectLinksInspectedDirectory(
        directory_path=str(directory_path), directory_name=directory_path.name, git=None
    )
    try:
        repository = GitRepo.open(directory_path)
        with repository:
            status = repository.status()
            github_remote = repository.github_remote()
            has_commits = repository.has_commits()
    except GitRepositoryNotFoundError:
        return plain_directory
    except GitUnavailableError as exc:
        # Git is optional for a directory outside any checkout, which links as
        # a plain one either way. A checkout's link needs what git reports.
        if _is_inside_git_checkout(directory_path):
            raise _GitUnavailableInCheckout(str(exc)) from exc
        return plain_directory
    except GitError as exc:
        raise GitRepositoryError(str(exc)) from exc

    repo_root = status.root.resolve()
    return ProjectLinksInspectedDirectory(
        directory_path=str(repo_root),
        directory_name=repo_root.name,
        git=ProjectLinksDirectoryGit(
            github_repo_url=(
                to_https_url(github_remote.owner, github_remote.repo)
                if github_remote is not None
                else None
            ),
            current_branch=status.branch,
            default_branch=status.base_branch,
            has_commits=has_commits,
        ),
    )


class ProjectLinksController:
    """Stateless projectLinks operations, resolved per absolute `root_path`."""

    def __init__(self, store: LocalProjectStore | None = None) -> None:
        self._store = store

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> ProtocolModel:
        match method:
            case "projectLinks/resolveRoot":
                params = validate_params(ProjectLinksResolveRootParams, raw_params)
                return await self.resolve_root(params.root_path)
            case "projectLinks/inspectRoot":
                params = validate_params(ProjectLinksInspectRootParams, raw_params)
                return await self.inspect_root(params.root_path)
            case "projectLinks/unlink":
                params = validate_params(ProjectLinksUnlinkParams, raw_params)
                try:
                    return await self.unlink(params.root_path)
                except LocalProjectStoreUnreadable as exc:
                    raise RequestFailure(
                        ProtocolErrorCode.INTERNAL_ERROR, str(exc)
                    ) from exc
            case _:
                raise method_not_found(method)

    async def resolve_root(self, root_path: str) -> ProjectLinksResolveRootResponse:
        path = Path(root_path).expanduser()
        try:
            root = await self._inspect_directory(path)
        except GitRepositoryError as exc:
            return ProjectLinksResolveRootResponse(
                eligible=False, reject_reason=_reject_reason(exc), root=None
            )
        return ProjectLinksResolveRootResponse(
            eligible=True, reject_reason=None, root=root
        )

    async def inspect_root(self, root_path: str) -> ProjectLinksInspectRootResponse:
        resolved = await self.resolve_root(root_path)
        root = resolved.root
        saved_link = (
            None
            if root is None
            else await asyncio.to_thread(self._saved_link, Path(root.directory_path))
        )
        return ProjectLinksInspectRootResponse(
            eligible=resolved.eligible,
            reject_reason=resolved.reject_reason,
            root=root,
            saved_link=saved_link,
        )

    async def unlink(self, root_path: str) -> ProjectLinksUnlinkResponse:
        store = self._local_projects()
        # The folder as given: a moved checkout no longer resolves.
        if await asyncio.to_thread(
            store.unlink_cloud, Path(root_path).expanduser().resolve()
        ):
            return ProjectLinksUnlinkResponse(unlinked=True)
        # Its checkout only when nothing holds it: a project on the checkout may be backed by another cloud project.
        root = (await self.resolve_root(root_path)).root
        if root is not None:
            await asyncio.to_thread(store.unlink_cloud, Path(root.directory_path))
        return ProjectLinksUnlinkResponse(unlinked=True)

    async def _inspect_directory(self, path: Path) -> ProjectLinksInspectedDirectory:
        return await asyncio.to_thread(_read_inspected_directory, path)

    def _saved_link(self, folder: Path) -> ProjectLinksSavedLink | None:
        try:
            projects = self._local_projects().list_projects()
        except LocalProjectStoreUnreadable:
            logger.warning(
                "Folder inspected without its link: local projects are unreadable"
            )
            return None
        for project in projects:
            cloud = project.cloud
            if (
                cloud is not None
                and cloud.state == "backed"
                and folder in project.root_paths
            ):
                return ProjectLinksSavedLink(
                    project_id=project.id, project_name=project.name
                )
        return None

    def _local_projects(self) -> LocalProjectStore:
        # Resolved per call so the store follows the current Vibe home.
        return self._store or LocalProjectStore()
