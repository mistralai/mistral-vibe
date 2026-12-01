"""App-server orchestration for importing Claude projects and sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
import logging
from pathlib import Path

from vibe.core.imports._harness_port import (
    ImportDiscoverySummary,
    ImportHarnessPort,
    ImportProject,
    ImportProjectProvisioner,
    ImportRunResult,
    ImportSkipReason,
    SkippedImportSession,
)
from vibe.core.imports._session import ImportedSessionWriter
from vibe.core.imports.adapters.claude_project import (
    ClaudeProjectSource,
    ProjectDirectoryStatus,
    is_accessible_dir,
)
from vibe.core.imports.adapters.claude_session import (
    ClaudeSessionSource,
    ClaudeSessionSummary,
    ClaudeTranscriptError,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ImportPlan:
    projects: list[ImportProject]
    sessions: list[ClaudeSessionSummary]
    missing_folder_sessions: list[ClaudeSessionSummary]


class ClaudeImportService(ImportHarnessPort):
    """Imports Claude source objects into Vibe project and session destinations."""

    def __init__(
        self,
        project_source: ClaudeProjectSource,
        session_source: ClaudeSessionSource,
        project_provisioner: ImportProjectProvisioner,
        session_writer_factory: Callable[[], Awaitable[ImportedSessionWriter]],
    ) -> None:
        self._project_source = project_source
        self._session_source = session_source
        self._project_provisioner = project_provisioner
        self._session_writer_factory = session_writer_factory

    def discover(self) -> ImportDiscoverySummary:
        plan = self._plan()
        return ImportDiscoverySummary(
            project_count=len(plan.projects), session_count=len(plan.sessions)
        )

    async def run(self) -> ImportRunResult:
        plan = await asyncio.to_thread(self._plan)
        logger.info(
            "claude_import_started project_count=%d session_count=%d missing_folder_session_count=%d",
            len(plan.projects),
            len(plan.sessions),
            len(plan.missing_folder_sessions),
        )
        projects = await self._project_provisioner.ensure_projects(plan.projects)

        writer = await self._session_writer_factory()
        imported_session_count = 0
        skipped = [
            SkippedImportSession(
                str(session.id), session.cwd, ImportSkipReason.FOLDER_MISSING
            )
            for session in plan.missing_folder_sessions
        ]
        for session in plan.sessions:
            try:
                transcript = await asyncio.to_thread(self._session_source.read, session)
                project = _project_containing(transcript.cwd, projects)
                if project is None:
                    raise ClaudeTranscriptError(
                        f"Claude transcript changed folder: {session.path}"
                    )
                payload = self._session_source.translate(transcript)
                payload = replace(
                    payload,
                    cwd=project.cwd,
                    source_cwd=transcript.cwd,
                    project_id=project.project_id,
                )
                await writer.write(payload)
            except (ClaudeTranscriptError, ValueError, OverflowError) as exc:
                skipped.append(
                    SkippedImportSession(
                        str(session.id), session.cwd, ImportSkipReason.UNREADABLE
                    )
                )
                logger.warning(
                    "claude_import_session_invalid source_session_id=%s source_path=%s error=%s",
                    session.id,
                    session.path,
                    exc,
                )
                continue
            imported_session_count += 1
        logger.info(
            "claude_import_completed imported_project_count=%d imported_session_count=%d skipped_session_count=%d",
            len(projects),
            imported_session_count,
            len(skipped),
        )
        return ImportRunResult(imported_session_count, skipped)

    def _plan(self) -> _ImportPlan:
        projects = [
            self._project_source.translate(project)
            for project in self._project_source.discover()
            if project.directory_status is ProjectDirectoryStatus.DIRECTORY_EXISTS
        ]
        sessions: list[ClaudeSessionSummary] = []
        missing_folder_sessions: list[ClaudeSessionSummary] = []
        for session in self._session_source.discover():
            if _project_containing(session.cwd, projects) is None:
                if not is_accessible_dir(session.cwd):
                    missing_folder_sessions.append(session)
                    continue
                # Import a session even when Claude's config no longer lists its folder.
                projects.append(
                    ImportProject(
                        name=session.cwd.name or str(session.cwd), cwd=session.cwd
                    )
                )
            sessions.append(session)
        return _ImportPlan(projects, sessions, missing_folder_sessions)


def _project_containing(
    session_cwd: Path, projects: list[ImportProject]
) -> ImportProject | None:
    """Returns the closest imported project directory containing a session."""
    candidates = [
        project
        for project in projects
        if session_cwd.is_relative_to(project.source_cwd or project.cwd)
    ]
    return max(
        candidates,
        key=lambda project: len((project.source_cwd or project.cwd).parts),
        default=None,
    )
