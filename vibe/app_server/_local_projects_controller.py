"""The ``projects/*`` API over the local project store."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any

from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._local_projects import (
    CloudBacking,
    CloudOwner,
    LocalProject,
    LocalProjectConflict,
    LocalProjectError,
    LocalProjectNotFound,
    LocalProjectStore,
    LocalProjectStoreUnreadable,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import (
    EmptyResponse,
    LocalProjectCloudOwner,
    LocalProjectCloudView,
    LocalProjectView,
    ProjectMutationResponse,
    ProjectsCreateParams,
    ProjectsLinkParams,
    ProjectsListParams,
    ProjectsListResponse,
    ProjectsRemoveParams,
    ProjectsRenameParams,
    ProjectsRetireCloudParams,
    ProjectsSetCloudParams,
    ProjectsSetRootsParams,
    ProtocolErrorCode,
)
from vibe.core.git.errors import GitError
from vibe.core.git.repo import GitRepo
from vibe.core.utils import AsyncExecutor

__all__ = ["LOCAL_PROJECT_METHODS", "LocalProjectsController"]

LOCAL_PROJECT_METHODS = frozenset({
    "projects/create",
    "projects/link",
    "projects/list",
    "projects/remove",
    "projects/rename",
    "projects/retireCloud",
    "projects/setCloud",
    "projects/setRoots",
})

# One per process, for every channel's controller, ended by the process's exit:
# a list never waits behind the work other sessions queue on the default
# executor.
_THREADS = AsyncExecutor(max_workers=8, timeout=None, name="local-projects")


class LocalProjectsController:
    def __init__(self, store: LocalProjectStore | None = None) -> None:
        self._store = store

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> ProtocolModel:
        # Resolved per call so the store follows the current Vibe home.
        store = self._store or LocalProjectStore()
        try:
            match method:
                case "projects/list":
                    validate_params(ProjectsListParams, raw_params)
                    projects = await _THREADS.run(store.list_projects)
                    views = await asyncio.gather(
                        *(_THREADS.run(_view, project) for project in projects)
                    )
                    return ProjectsListResponse(projects=list(views))
                case "projects/create":
                    params = validate_params(ProjectsCreateParams, raw_params)
                    root = _root_path(params.root_path)
                    project = await _THREADS.run(
                        lambda: store.create(
                            name=params.name if params.name is not None else root.name,
                            root_path=root,
                        )
                    )
                case "projects/link":
                    params = validate_params(ProjectsLinkParams, raw_params)
                    root = _root_path(params.root_path)
                    project = await _THREADS.run(
                        lambda: store.link_cloud(
                            root_path=root,
                            cloud_project_id=params.cloud_project_id,
                            name=params.name,
                            owner=_cloud_owner(params.owner),
                        )
                    )
                case "projects/rename":
                    params = validate_params(ProjectsRenameParams, raw_params)
                    project = await _THREADS.run(store.rename, params.id, params.name)
                case "projects/setRoots":
                    params = validate_params(ProjectsSetRootsParams, raw_params)
                    roots = [_project_path(root) for root in params.root_paths]
                    project = await _THREADS.run(store.set_roots, params.id, roots)
                case "projects/remove":
                    params = validate_params(ProjectsRemoveParams, raw_params)
                    await _THREADS.run(_remove_local_project, store, params.id)
                    return EmptyResponse()
                case "projects/retireCloud":
                    params = validate_params(ProjectsRetireCloudParams, raw_params)
                    await _THREADS.run(store.retire_cloud, params.cloud_project_id)
                    return EmptyResponse()
                case "projects/setCloud":
                    params = validate_params(ProjectsSetCloudParams, raw_params)
                    project = await _THREADS.run(
                        store.set_cloud,
                        params.id,
                        CloudBacking(
                            project_id=params.cloud_project_id,
                            state="backed",
                            owner=_cloud_owner(params.owner),
                        ),
                    )
                case _:
                    raise method_not_found(method)
            return ProjectMutationResponse(project=await _THREADS.run(_view, project))
        except LocalProjectNotFound as exc:
            raise RequestFailure(ProtocolErrorCode.NOT_FOUND, str(exc)) from exc
        except LocalProjectConflict as exc:
            raise RequestFailure(ProtocolErrorCode.CONFLICT, str(exc)) from exc
        except LocalProjectError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc
        except LocalProjectStoreUnreadable as exc:
            raise RequestFailure(ProtocolErrorCode.INTERNAL_ERROR, str(exc)) from exc


def _cloud_owner(owner: LocalProjectCloudOwner | None) -> CloudOwner | None:
    return CloudOwner(**owner.model_dump(by_alias=False)) if owner is not None else None


def _remove_local_project(store: LocalProjectStore, project_id: str) -> None:
    try:
        store.remove(project_id)
    except LocalProjectNotFound:
        # Merged into the project backed by its cloud project: it is gone already.
        if not any(
            project_id in project.merged_ids for project in store.list_projects()
        ):
            raise


def _root_path(value: str) -> Path:
    if not Path(value).expanduser().is_dir():
        raise LocalProjectError(f"Not a folder: {value!r}")
    return _project_path(value)


def _project_path(value: str) -> Path:
    """An absolute path, resolved; the store checks that a new folder is there."""
    root = Path(value).expanduser()
    if not root.is_absolute():
        raise LocalProjectError(f"Not a folder: {value!r}")
    resolved = root.resolve()
    if resolved.parent == resolved:
        raise LocalProjectError(f"A disk root can't be a project: {value!r}")
    return resolved


def _folder_has_commits(folder: Path) -> bool:
    try:
        with GitRepo.open(folder) as repository:
            # From the ref files: Desktop keeps a list in flight, and asking
            # git each time forked the whole app server once per project. The
            # files do not show what git refuses, a repository of another
            # owner: git answers for those.
            if repository.owned_by_this_user():
                return repository.has_commits_on_disk()
            return repository.has_commits()
    except GitError:
        return False


def _view(project: LocalProject) -> LocalProjectView:
    cloud = project.cloud
    return LocalProjectView(
        id=project.id,
        name=project.name,
        root_paths=[str(root) for root in project.root_paths],
        has_commits=_folder_has_commits(project.root_paths[0]),
        created_at=project.created_at,
        updated_at=project.updated_at,
        cloud=(
            LocalProjectCloudView(
                project_id=cloud.project_id,
                state=cloud.state,
                owner=(
                    LocalProjectCloudOwner(**asdict(cloud.owner))
                    if cloud.owner is not None
                    else None
                ),
            )
            if cloud is not None
            else None
        ),
        merged_ids=list(project.merged_ids),
    )
