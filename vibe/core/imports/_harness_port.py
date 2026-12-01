"""Ports shared by import harness adapters."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ImportDiscoverySummary:
    """Counts of the projects and sessions an import would bring in."""

    project_count: int
    session_count: int


class ImportSkipReason(StrEnum):
    FOLDER_MISSING = auto()
    UNREADABLE = auto()


@dataclass(frozen=True, slots=True)
class SkippedImportSession:
    source_session_id: str
    source_cwd: Path
    reason: ImportSkipReason


@dataclass(frozen=True, slots=True)
class ImportRunResult:
    imported_session_count: int
    skipped_sessions: list[SkippedImportSession]


@dataclass(frozen=True, slots=True)
class ImportProject:
    """One source project that needs a visible Vibe project destination."""

    name: str
    cwd: Path
    source_cwd: Path | None = None
    # The folder's saved link or local project, if any.
    project_id: str | None = None


class ImportProjectProvisioner(Protocol):
    """Makes source project directories visible as Vibe projects."""

    async def ensure_projects(
        self, projects: list[ImportProject]
    ) -> list[ImportProject]: ...


class ImportHarnessPort(Protocol):
    """Provides discovery and import behavior for one external harness."""

    def discover(self) -> ImportDiscoverySummary: ...

    async def run(self) -> ImportRunResult: ...
