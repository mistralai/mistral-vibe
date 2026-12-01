"""The folder links older servers saved in ``~/.vibe/projects.toml``; read once, never written."""

from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from vibe.core.paths import PROJECTS_FILE
from vibe.core.vibe_code_project.selection import (
    LocalProjectLink,
    ProjectLink,
    RemoteProjectLink,
)
from vibe.observability.logging import logger


class _RemoteProjectEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["remote"]
    repo_root: str
    repo_url: str
    project_id: str
    project_name: str

    def to_link(self) -> RemoteProjectLink:
        return RemoteProjectLink(
            repo_root=Path(self.repo_root).expanduser().resolve(),
            repo_url=self.repo_url,
            project_id=self.project_id,
            project_name=self.project_name,
        )


class _LocalProjectEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["local"]
    directory_path: str
    project_id: str
    project_name: str

    def to_link(self) -> LocalProjectLink:
        return LocalProjectLink(
            directory_path=Path(self.directory_path).expanduser().resolve(),
            project_id=self.project_id,
            project_name=self.project_name,
        )


class LegacyProjectLinksUnparsable(Exception):
    """The file is there but is not TOML: it may be fixed by hand, so it is read again."""


class LegacyProjectLinks:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else PROJECTS_FILE.path

    def read(self) -> list[ProjectLink]:
        """The links it can parse; raises ``OSError`` or ``LegacyProjectLinksUnparsable`` when it can't be read now."""
        try:
            with self._path.open("rb") as file:
                data = tomllib.load(file)
        except FileNotFoundError:
            return []
        except IsADirectoryError:
            logger.warning("Ignoring the project links file %s: a folder", self._path)
            return []
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise LegacyProjectLinksUnparsable(
                f"Cannot parse the project links file {self._path}: {exc}"
            ) from exc
        entries = data.get("projects")
        if not isinstance(entries, list):
            return []
        return [
            link
            for entry in entries
            if isinstance(entry, dict) and (link := _parse_project_link(entry))
        ]


def _parse_project_link(entry: dict[str, object]) -> ProjectLink | None:
    try:
        if entry.get("kind") == "local":
            return _LocalProjectEntry.model_validate(entry).to_link()
        return _RemoteProjectEntry.model_validate(entry).to_link()
    except (ValidationError, OSError, RuntimeError):
        return None
