"""Local projects, stored in ``~/.vibe/local_projects.toml``; the app server is its only writer."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import tempfile
import tomllib

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from uuid_utils import uuid7

from vibe.app_server._time import now_ms
from vibe.app_server.protocol import LocalProjectCloudState
from vibe.core.paths import LOCAL_PROJECTS_FILE
from vibe.core.vibe_code_project import (
    LegacyProjectLinks,
    LegacyProjectLinksUnparsable,
    ProjectLink,
    project_link_path,
)
from vibe.observability.logging import logger
from vibe.observability.sentry import capture_sentry_exception
from vibe.utils.file_lock import exclusive_file_lock
from vibe.utils.toml_writer import dump_toml

__all__ = [
    "CloudBacking",
    "CloudOwner",
    "LocalProject",
    "LocalProjectConflict",
    "LocalProjectError",
    "LocalProjectNotFound",
    "LocalProjectStore",
    "LocalProjectStoreUnreadable",
    "stamped_project",
]

_VERSION = 1
# Set once the folder links of ``projects.toml`` are imported: that file is never read again.
_LINKS_IMPORTED = "links_imported"
# Retried on every read until fixed by hand: reported once per process, not on every read.
_reported_unparsable_links: set[str] = set()


class LocalProjectError(Exception):
    """A request the store refuses, such as an empty name."""


class LocalProjectNotFound(LocalProjectError):
    pass


class LocalProjectConflict(LocalProjectError):
    """The folder's project is already backed by another cloud project."""


class LocalProjectStoreUnreadable(Exception):
    """The file exists but cannot be parsed, so it is never overwritten."""


@dataclass(frozen=True, slots=True)
class CloudOwner:
    organization_id: str
    workspace_id: str
    user_id: str


@dataclass(frozen=True, slots=True)
class CloudBacking:
    project_id: str
    state: LocalProjectCloudState
    # None for a backing made before owners were kept, or imported from a folder link.
    owner: CloudOwner | None = None


@dataclass(frozen=True, slots=True)
class LocalProject:
    id: str
    name: str
    # The first root is the session working folder; the others are context folders.
    root_paths: tuple[Path, ...]
    created_at: int
    updated_at: int
    cloud: CloudBacking | None = None
    # The projects merged into this one: their sessions follow it.
    merged_ids: tuple[str, ...] = ()


def stamped_project(
    projects: Sequence[LocalProject], kind: str, project_id: str
) -> LocalProject | None:
    """Mirrors the runner's ``stampedProjectId``: a cloud stamp names the project its cloud project backs."""
    for project in projects:
        if kind == "local" and project.id == project_id:
            return project
        cloud = project.cloud
        if (
            kind == "cloud"
            and cloud is not None
            and cloud.state == "backed"
            and cloud.project_id == project_id
        ):
            return project
    return None


class _OwnerEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    organization_id: str = Field(min_length=1)
    workspace_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)


class _CloudEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    project_id: str
    state: LocalProjectCloudState
    owner: _OwnerEntry | None = None

    def to_backing(self) -> CloudBacking:
        return CloudBacking(
            project_id=self.project_id,
            state=self.state,
            owner=CloudOwner(**self.owner.model_dump()) if self.owner else None,
        )


class _ProjectEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    name: str
    root_paths: list[str] = Field(min_length=1)
    created_at: int
    updated_at: int
    cloud: _CloudEntry | None = None
    merged_ids: list[str] = []

    def to_project(self) -> LocalProject:
        return LocalProject(
            id=self.id,
            name=self.name,
            root_paths=tuple(Path(root) for root in self.root_paths),
            created_at=self.created_at,
            updated_at=self.updated_at,
            cloud=self.cloud.to_backing() if self.cloud is not None else None,
            merged_ids=tuple(self.merged_ids),
        )


class LocalProjectStore:
    """Mutations rewrite raw entries, so fields a newer server wrote survive them."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path if path is not None else LOCAL_PROJECTS_FILE.path

    def list_projects(self) -> list[LocalProject]:
        return [
            project
            for entry in _entries(self._read_prepared())
            if (project := _parse(entry)) is not None
        ]

    def project_ids(self) -> set[str]:
        # Raw, so an entry this server can't parse still counts as existing.
        return {
            project_id
            for entry in _entries(self._read_prepared())
            if isinstance(project_id := entry.get("id"), str)
        }

    def create(self, *, name: str, root_path: Path) -> LocalProject:
        entry = _new_entry(_clean_name(name), root_path, now_ms())
        with self._prepared_lock():
            data = self._read()
            self._write(data, [*_entries(data), entry])
        return _ProjectEntry.model_validate(entry).to_project()

    def rename(self, project_id: str, name: str) -> LocalProject:
        clean = _clean_name(name)
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            entry = _find(entries, project_id)
            entry["name"] = clean
            entry["updated_at"] = now_ms()
            self._write(data, entries)
        return _ProjectEntry.model_validate(entry).to_project()

    def set_roots(self, project_id: str, root_paths: Sequence[Path]) -> LocalProject:
        """Replaces the project's folders; the first becomes its working folder."""
        roots = list(dict.fromkeys(root_paths))
        if not roots:
            raise LocalProjectError("A project needs at least one folder")
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            entry = _find(entries, project_id)
            current = _raw_roots(entry)
            for root in roots:
                # Unlike a folder it has, a new one or a new working folder must be there.
                is_new = root not in current or (root == roots[0] != current[0])
                if is_new and not os.path.isdir(root):
                    raise LocalProjectError(f"Not a folder: {str(root)!r}")
            entry["root_paths"] = [str(root) for root in roots]
            entry["updated_at"] = now_ms()
            self._write(data, entries)
        return _ProjectEntry.model_validate(entry).to_project()

    def remove(self, project_id: str) -> None:
        """Drops the project; its folders, sessions and worktrees stay."""
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            _drop(entries, [_find(entries, project_id)])
            self._write(data, entries)

    def set_cloud(self, project_id: str, cloud: CloudBacking) -> LocalProject:
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            entry = _find(entries, project_id)
            if cloud.state == "backed" and any(
                other is not entry and _backing_id(other) == cloud.project_id
                for other in entries
            ):
                raise LocalProjectError(
                    f"Cloud project {cloud.project_id!r} already backs a local project"
                )
            _set_cloud(entry, _next_backing(entry, cloud), now_ms())
            self._write(data, entries)
        return _ProjectEntry.model_validate(entry).to_project()

    def link_cloud(
        self,
        *,
        root_path: Path,
        cloud_project_id: str,
        name: str,
        owner: CloudOwner | None,
    ) -> LocalProject:
        """Adds the folder to the cloud project's local project, created from the folder's if none."""
        clean = _clean_name(name)
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            own: dict[str, object] | None = None
            holder: LocalProject | None = None
            for entry in entries:
                project = _parse(entry)
                if project is None or root_path not in project.root_paths:
                    continue
                active = _active_backing(project)
                if active == cloud_project_id:
                    return project
                # Refused rather than moved: the folder's sessions would follow it to the new cloud project.
                if active is not None:
                    raise LocalProjectConflict(
                        f"{root_path} is already linked to another cloud project"
                    )
                if project.root_paths[0] != root_path:
                    holder = holder or project
                elif own is None:
                    own = entry
            # A folder has one project: another project's context folder is not taken from it.
            if own is None and holder is not None:
                raise LocalProjectConflict(
                    f"{root_path} is a folder of the local project {holder.name!r}"
                )
            now = now_ms()
            backing = next(
                (entry for entry in entries if _backing_id(entry) == cloud_project_id),
                None,
            )
            if backing is not None:
                # One local project per cloud project: the folder joins it as a context folder.
                if own is None:
                    _add_roots(backing, [root_path])
                else:
                    _absorb(backing, own)
                    _drop(entries, [own])
                backing["updated_at"] = now
                entry = backing
            else:
                if own is None:
                    entry = _new_entry(clean, root_path, now)
                    entries.append(entry)
                else:
                    entry = own
                    entry["name"] = clean
                _set_cloud(
                    entry,
                    CloudBacking(
                        project_id=cloud_project_id, state="backed", owner=owner
                    ),
                    now,
                )
            self._write(data, entries)
        return _ProjectEntry.model_validate(entry).to_project()

    def retire_cloud(self, cloud_project_id: str) -> None:
        """Retires the backing by a cloud project that is gone; the local project stays."""
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            entry = next(
                (entry for entry in entries if _backing_id(entry) == cloud_project_id),
                None,
            )
            if entry is None:
                return
            project = _parse(entry)
            retired = CloudBacking(
                project_id=cloud_project_id,
                state="retired",
                owner=project.cloud.owner if project and project.cloud else None,
            )
            _set_cloud(entry, retired, now_ms())
            self._write(data, entries)

    def unlink_cloud(self, root_path: Path) -> bool:
        """Drops the cloud backing of the projects holding the folder; they stay, under their own id. Returns whether any project holds it."""
        with self._prepared_lock():
            data = self._read()
            entries = _entries(data)
            holders = [
                entry
                for entry in entries
                if _parse(entry) is not None and root_path in _raw_roots(entry)
            ]
            unlinked = [entry for entry in holders if _backing_id(entry) is not None]
            if not unlinked:
                return bool(holders)
            now = now_ms()
            for entry in unlinked:
                del entry["cloud"]
                entry["updated_at"] = now
            self._write(data, entries)
            return True

    def _import_links_once(self) -> None:
        """Imports, once, the folder links older servers saved in ``projects.toml``."""
        with exclusive_file_lock(self._path):
            data = self._read()
            if not _is_supported(data) or data.get(_LINKS_IMPORTED) is True:
                return
            entries = _raw_entries(data)
            _import_links(entries, LegacyProjectLinks().read())
            data[_LINKS_IMPORTED] = True
            self._write(data, entries)

    @contextmanager
    def _prepared_lock(self) -> Iterator[None]:
        # A write imports first too: a link imported after it could undo it.
        self._read_prepared()
        with exclusive_file_lock(self._path):
            yield

    def _read_prepared(self) -> dict[str, object]:
        # Every read goes through here, so no reader sees the store before the import.
        data = self._read()
        if not _is_supported(data) or _is_imported(data):
            return data
        # Best effort: a failed import must not hide the projects already stored.
        try:
            self._import_links_once()
        except LocalProjectStoreUnreadable:
            raise
        except OSError:
            # Left for the next read, unreported: the file may stay unreadable for a while.
            logger.warning("Could not read project links to import", exc_info=True)
        except LegacyProjectLinksUnparsable as exc:
            # Left for the next read: the user may fix the file by hand.
            if str(exc) in _reported_unparsable_links:
                logger.warning("Could not parse project links to import: %s", exc)
            else:
                _reported_unparsable_links.add(str(exc))
                _report_failure(exc, "Could not parse project links to import")
        except Exception as exc:
            _report_failure(exc, "Could not import project links")
        return self._read()

    def _read(self) -> dict[str, object]:
        try:
            with self._path.open("rb") as file:
                return tomllib.load(file)
        except FileNotFoundError:
            return {"version": _VERSION, "projects": []}
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise LocalProjectStoreUnreadable(
                f"Cannot read the local projects file {self._path}: {exc}"
            ) from exc

    def _check_supported(self, data: dict[str, object]) -> None:
        if not _is_supported(data):
            raise LocalProjectStoreUnreadable(
                f"Unsupported local projects file {self._path}, left untouched"
            )

    def _write(self, data: dict[str, object], entries: list[dict[str, object]]) -> None:
        self._check_supported(data)
        data["version"] = _VERSION
        data["projects"] = entries
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp creates the file owner-only: it names every local project.
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self._path.name}.", suffix=".tmp", dir=self._path.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as file:
                dump_toml(data, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def _is_supported(data: dict[str, object]) -> bool:
    projects = data.get("projects", [])
    return (
        data.get("version", _VERSION) == _VERSION
        and isinstance(projects, list)
        and all(isinstance(entry, dict) for entry in projects)
    )


def _is_imported(data: dict[str, object]) -> bool:
    return _is_supported(data) and data.get(_LINKS_IMPORTED) is True


def _report_failure(exc: Exception, message: str) -> None:
    logger.warning(message, exc_info=True)
    capture_sentry_exception(
        exc,
        fatal=False,
        tags={"vibe_boundary": "local_projects", "error_type": type(exc).__name__},
    )


def _new_entry(name: str, root_path: Path, now: int) -> dict[str, object]:
    return {
        # Lowercase RFC 9562 UUIDv7: time-ordered and matches the cloud project id shape.
        "id": str(uuid7()),
        "name": name,
        "root_paths": [str(root_path)],
        "created_at": now,
        "updated_at": now,
    }


def _next_backing(entry: dict[str, object], cloud: CloudBacking) -> CloudBacking:
    """``cloud``, unless it would take a backed project from its cloud project or its account."""
    project = _parse(entry)
    current = project.cloud if project is not None else None
    if current is None or current.state != "backed" or cloud.state != "backed":
        return cloud
    if current.project_id != cloud.project_id:
        raise LocalProjectError(
            f"Local project is already backed by cloud project {current.project_id!r}"
        )
    if current.owner is None:
        return cloud
    if cloud.owner is not None and cloud.owner != current.owner:
        raise LocalProjectError(
            f"Cloud project {cloud.project_id!r} backs this project for another account"
        )
    return CloudBacking(
        project_id=cloud.project_id, state=cloud.state, owner=current.owner
    )


def _active_backing(project: LocalProject) -> str | None:
    cloud = project.cloud
    return cloud.project_id if cloud is not None and cloud.state != "retired" else None


def _set_cloud(entry: dict[str, object], cloud: CloudBacking, now: int) -> None:
    stored: dict[str, object] = {"project_id": cloud.project_id, "state": cloud.state}
    if cloud.owner is not None:
        stored["owner"] = asdict(cloud.owner)
    entry["cloud"] = stored
    entry["updated_at"] = now


def _import_links(
    entries: list[dict[str, object]], links: Sequence[ProjectLink]
) -> None:
    """Gives each linked folder's cloud project a local project backed by it, in place."""
    now = now_ms()
    _merge_backings(entries)
    names = _cloud_names(entries)
    # Read raw so an entry this server can't parse still counts as imported.
    linked: set[tuple[Path, str]] = set()
    # A cloud project some backing retired is gone: no other folder's link backs a project with it.
    retired_ids: set[str] = set()
    backed_roots: set[Path] = set()
    unbacked: dict[Path, dict[str, object]] = {}
    for entry in entries:
        roots = _raw_roots(entry)
        cloud = entry.get("cloud")
        cloud_id = cloud.get("project_id") if isinstance(cloud, dict) else None
        if isinstance(cloud_id, str):
            linked.update((root, cloud_id) for root in roots)
            if isinstance(cloud, dict) and cloud.get("state") == "retired":
                retired_ids.add(cloud_id)
        if not roots:
            continue
        if isinstance(cloud, dict) and cloud.get("state") != "retired":
            backed_roots.add(roots[0])
        elif _parse(entry) is not None:
            unbacked.setdefault(roots[0], entry)
    backings = {
        cloud_id: entry
        for entry in entries
        if (cloud_id := _backing_id(entry)) is not None
    }
    for link in _present_first([
        link for link in links if link.project_id not in retired_ids
    ]):
        root = project_link_path(link)
        key = (root, link.project_id)
        if (
            not link.project_id.strip()
            or key in linked
            or root in backed_roots
            or root.parent == root
        ):
            continue
        backing = backings.get(link.project_id)
        # A missing folder is mostly deleted, maybe unmounted: it joins its cloud project's project, never makes one.
        if backing is None and not os.path.isdir(root):
            logger.info(
                "Not importing the link of missing folder %s to %s",
                root,
                link.project_id,
            )
            continue
        entry = unbacked.pop(root, None)
        if backing is not None:
            # One local project per cloud project: the folder joins it as a context folder.
            if entry is None:
                _add_roots(backing, [root])
            else:
                _absorb(backing, entry)
                _drop(entries, [entry])
            backing["updated_at"] = now
        else:
            name = names.setdefault(link.project_id, _link_name(link, root))
            if entry is None:
                entry = _new_entry(name, root, now)
                entries.append(entry)
            else:
                entry["name"] = name
            _set_cloud(
                entry, CloudBacking(project_id=link.project_id, state="backed"), now
            )
            backings[link.project_id] = entry
            backed_roots.add(root)
        linked.add(key)


def _present_first(links: Sequence[ProjectLink]) -> list[ProjectLink]:
    """Links to a folder that is there first, so a missing one finds the project they back."""
    present = {root for link in links if os.path.isdir(root := project_link_path(link))}
    return sorted(links, key=lambda link: project_link_path(link) not in present)


def _merge_backings(entries: list[dict[str, object]]) -> None:
    """Keeps one backing per cloud project: a later one's folders join the first as context folders."""
    backings: dict[str, dict[str, object]] = {}
    merged: list[dict[str, object]] = []
    for entry in entries:
        cloud_id = _backing_id(entry)
        if cloud_id is None:
            continue
        backing = backings.setdefault(cloud_id, entry)
        if backing is not entry:
            _absorb(backing, entry)
            merged.append(entry)
    _drop(entries, merged)


def _absorb(backing: dict[str, object], entry: dict[str, object]) -> None:
    """Merges ``entry`` into ``backing``: its folders, and its id for the sessions stamped with it."""
    _add_roots(backing, _raw_roots(entry))
    own_id = entry.get("id")
    absorbed = [*_raw_merged_ids(backing), own_id, *_raw_merged_ids(entry)]
    backing["merged_ids"] = list(
        dict.fromkeys(merged for merged in absorbed if isinstance(merged, str))
    )


def _raw_merged_ids(entry: dict[str, object]) -> list[object]:
    merged_ids = entry.get("merged_ids")
    return merged_ids if isinstance(merged_ids, list) else []


def _add_roots(entry: dict[str, object], roots: Sequence[Path]) -> None:
    entry["root_paths"] = [
        str(root) for root in dict.fromkeys([*_raw_roots(entry), *roots])
    ]


def _drop(
    entries: list[dict[str, object]], dropped: Sequence[dict[str, object]]
) -> None:
    dropped_ids = {id(entry) for entry in dropped}
    entries[:] = [entry for entry in entries if id(entry) not in dropped_ids]


def _backing_id(entry: dict[str, object]) -> str | None:
    project = _parse(entry)
    cloud = project.cloud if project is not None else None
    return cloud.project_id if cloud is not None and cloud.state == "backed" else None


def _cloud_names(entries: list[dict[str, object]]) -> dict[str, str]:
    """The name each cloud project goes by: its backing's."""
    names: dict[str, str] = {}
    for entry in entries:
        cloud_id = _backing_id(entry)
        project = _parse(entry)
        if cloud_id is not None and project is not None:
            names.setdefault(cloud_id, project.name)
    return names


def _link_name(link: ProjectLink, root: Path) -> str:
    return link.project_name.strip() or root.name


def _raw_roots(entry: dict[str, object]) -> list[Path]:
    roots = entry.get("root_paths")
    if not isinstance(roots, list):
        return []
    return [Path(root) for root in roots if isinstance(root, str)]


def _entries(data: dict[str, object]) -> list[dict[str, object]]:
    # Older servers backed a cloud project once per linked folder.
    entries = _raw_entries(data)
    _merge_backings(entries)
    return entries


def _raw_entries(data: dict[str, object]) -> list[dict[str, object]]:
    entries = data.get("projects")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _parse(entry: dict[str, object]) -> LocalProject | None:
    try:
        return _ProjectEntry.model_validate(entry).to_project()
    except ValidationError:
        return None


def _find(entries: list[dict[str, object]], project_id: str) -> dict[str, object]:
    for entry in entries:
        if entry.get("id") == project_id and _parse(entry) is not None:
            return entry
    raise LocalProjectNotFound(f"No local project {project_id!r}")


def _clean_name(name: str) -> str:
    clean = name.strip()
    if not clean:
        raise LocalProjectError("A project name cannot be empty")
    return clean
