"""Resolving the Vibe project of each imported source directory."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import logging
from pathlib import Path
from typing import Protocol

from vibe.app_server._local_projects import LocalProjectStore
from vibe.app_server._project_links import ProjectLinksController
from vibe.app_server.protocol import ProjectLinksResolveRootResponse
from vibe.core.imports._harness_port import ImportProject

logger = logging.getLogger(__name__)


class _ProjectRootResolver(Protocol):
    async def resolve_root(self, root_path: str) -> ProjectLinksResolveRootResponse: ...


type LocalProjectStoreFactory = Callable[[], Awaitable[LocalProjectStore]]


class VibeProjectService:
    """Reuses the local project holding a directory, or creates one; never a cloud project."""

    def __init__(
        self,
        project_links: _ProjectRootResolver | None = None,
        *,
        local_projects: LocalProjectStoreFactory,
    ) -> None:
        self._project_links = project_links or ProjectLinksController()
        self._local_projects = local_projects

    async def ensure_projects(
        self, projects: list[ImportProject]
    ) -> list[ImportProject]:
        store = await self._local_projects()
        resolved: list[ImportProject] = []
        for project in projects:
            try:
                resolved.append(await self._resolve(project, store))
            except Exception as exc:
                logger.warning(
                    "import_project_resolution_failed",
                    extra={
                        "project_name": project.name,
                        "project_path": str(project.cwd),
                    },
                    exc_info=exc,
                )
                resolved.append(project)
        return resolved

    async def _resolve(
        self, project: ImportProject, store: LocalProjectStore
    ) -> ImportProject:
        resolved = await self._project_links.resolve_root(str(project.cwd))
        if resolved.root is None:
            return project
        root = Path(resolved.root.directory_path)
        project_id = await asyncio.to_thread(
            _local_project_id, store, root, project.name
        )
        return replace(
            project,
            cwd=root,
            source_cwd=project.source_cwd or project.cwd,
            project_id=project_id,
        )


def _local_project_id(store: LocalProjectStore, root: Path, name: str) -> str:
    for local_project in store.list_projects():
        if root in local_project.root_paths:
            return local_project.id
    return store.create(name=name, root_path=root).id
