from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._local_projects import CloudBacking, LocalProjectStore
from vibe.app_server._model import ProtocolModel
from vibe.app_server._process_services import ProcessServices
import vibe.app_server._project_links as project_links
from vibe.app_server._project_links import (
    PROJECT_LINK_METHODS,
    ProjectLinksController,
    _read_inspected_directory,
)
from vibe.app_server.protocol import (
    SERVER_METHODS,
    ProjectLinksDirectoryGit,
    ProjectLinksInspectedDirectory,
    ProtocolErrorCode,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.errors import GitError, GitRepositoryError

REPO_URL = "https://github.com/acme/widgets.git"
REPO_ROOT = Path("/tmp/widgets")


class FutureGitRepositoryError(GitRepositoryError):
    pass


@pytest.fixture
def controller() -> ProjectLinksController:
    return ProjectLinksController()


def _inspected_directory(path: Path = REPO_ROOT) -> ProjectLinksInspectedDirectory:
    return ProjectLinksInspectedDirectory(
        directory_path=str(path),
        directory_name=path.name,
        git=ProjectLinksDirectoryGit(
            github_repo_url=REPO_URL,
            current_branch="main",
            default_branch="main",
            has_commits=True,
        ),
    )


def _wire(response: ProtocolModel) -> dict[str, Any]:
    return response.model_dump(mode="json")


def test_git_inspection_failure_is_not_a_plain_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _raise(path: Path) -> None:
        raise GitError("git unavailable")

    monkeypatch.setattr(project_links, "GitRepo", SimpleNamespace(open=_raise))
    with pytest.raises(GitRepositoryError, match="git unavailable"):
        _read_inspected_directory(tmp_path)


class TestResolveRoot:
    @pytest.mark.asyncio
    async def test_eligible_root(
        self, controller: ProjectLinksController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _inspect(root_path: Path) -> ProjectLinksInspectedDirectory:
            return _inspected_directory()

        monkeypatch.setattr(controller, "_inspect_directory", _inspect)
        result = _wire(await controller.resolve_root(str(REPO_ROOT)))
        assert result["eligible"] is True
        assert result["root"] == {
            "directoryPath": str(REPO_ROOT),
            "directoryName": "widgets",
            "git": {
                "currentBranch": "main",
                "defaultBranch": "main",
                "githubRepoUrl": REPO_URL,
                "hasCommits": True,
            },
        }

    @pytest.mark.asyncio
    async def test_plain_directory_is_eligible(
        self, controller: ProjectLinksController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _inspect(root_path: Path) -> ProjectLinksInspectedDirectory:
            return ProjectLinksInspectedDirectory(
                directory_path=str(REPO_ROOT), directory_name="widgets", git=None
            )

        monkeypatch.setattr(controller, "_inspect_directory", _inspect)
        result = _wire(await controller.resolve_root(str(REPO_ROOT)))
        assert result == {
            "eligible": True,
            "rejectReason": None,
            "root": {
                "directoryPath": str(REPO_ROOT),
                "directoryName": "widgets",
                "git": None,
            },
        }

    @pytest.mark.asyncio
    async def test_nested_unresolvable(
        self, controller: ProjectLinksController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _raise(root_path: Path) -> ProjectLinksInspectedDirectory:
            raise GitRepositoryError("some other failure")

        monkeypatch.setattr(controller, "_inspect_directory", _raise)
        result = _wire(await controller.resolve_root(str(REPO_ROOT)))
        assert result["rejectReason"] == "nested_unresolvable"

    @pytest.mark.asyncio
    async def test_disk_root_is_not_eligible(
        self, controller: ProjectLinksController, tmp_path: Path
    ) -> None:
        result = _wire(await controller.resolve_root(tmp_path.anchor))

        assert result == {"eligible": False, "rejectReason": "disk_root", "root": None}


class TestInspectRootWithoutGit:
    @pytest.fixture(autouse=True)
    def _no_git(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("GIT_PYTHON_GIT_EXECUTABLE", str(tmp_path / "no-git"))

    @pytest.mark.asyncio
    async def test_plain_directory_is_eligible(
        self, controller: ProjectLinksController, tmp_path: Path
    ) -> None:
        directory = tmp_path / "notes"
        directory.mkdir()

        result = _wire(await controller.inspect_root(str(directory)))

        assert result["eligible"] is True
        assert result["rejectReason"] is None
        assert result["root"] == {
            "directoryPath": str(directory.resolve()),
            "directoryName": "notes",
            "git": None,
        }

    @pytest.mark.asyncio
    async def test_disk_root_is_not_eligible(
        self, controller: ProjectLinksController, tmp_path: Path
    ) -> None:
        # Windows users pick `C:\`; projects/create refuses a disk root.
        result = _wire(await controller.inspect_root(tmp_path.anchor))

        assert result["eligible"] is False
        assert result["rejectReason"] == "disk_root"
        assert result["root"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("marker_is_file", [False, True])
    async def test_directory_inside_a_checkout_asks_for_git(
        self, controller: ProjectLinksController, tmp_path: Path, marker_is_file: bool
    ) -> None:
        checkout = tmp_path / "widgets"
        chosen = checkout / "src"
        chosen.mkdir(parents=True)
        if marker_is_file:
            (checkout / ".git").write_text("gitdir: /elsewhere/.git/worktrees/w\n")
        else:
            (checkout / ".git").mkdir()

        result = _wire(await controller.inspect_root(str(chosen)))

        assert result["eligible"] is False
        assert result["rejectReason"] == "git_unavailable"
        assert result["root"] is None


class TestInspectRoot:
    @pytest.mark.asyncio
    async def test_git_repository_error_subclass_is_nested_unresolvable(
        self, controller: ProjectLinksController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _raise(root_path: Path) -> ProjectLinksInspectedDirectory:
            raise FutureGitRepositoryError("future git metadata failure")

        monkeypatch.setattr(controller, "_inspect_directory", _raise)
        result = _wire(await controller.inspect_root(str(REPO_ROOT)))
        assert result == {
            "eligible": False,
            "rejectReason": "nested_unresolvable",
            "root": None,
            "savedLink": None,
        }


class TestFolderLinks:
    @pytest.fixture
    def store(self, tmp_path: Path) -> LocalProjectStore:
        return LocalProjectStore(tmp_path / "local_projects.toml")

    @pytest.fixture
    def folder(self, tmp_path: Path) -> Path:
        folder = tmp_path / "notes"
        folder.mkdir()
        return folder.resolve()

    @pytest.mark.asyncio
    async def test_a_backed_project_is_its_folders_saved_link(
        self, store: LocalProjectStore, folder: Path
    ) -> None:
        project = store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )

        result = _wire(await ProjectLinksController(store).inspect_root(str(folder)))

        # Named by its store id, as the runner names every local project.
        assert result["savedLink"] == {"projectId": project.id, "projectName": "Notes"}

    @pytest.mark.asyncio
    async def test_a_local_only_project_has_no_saved_link(
        self, store: LocalProjectStore, folder: Path
    ) -> None:
        store.create(name="Notes", root_path=folder)

        result = _wire(await ProjectLinksController(store).inspect_root(str(folder)))

        assert result["savedLink"] is None

    @pytest.mark.asyncio
    async def test_a_retired_backing_is_no_saved_link(
        self, store: LocalProjectStore, folder: Path
    ) -> None:
        store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )
        store.retire_cloud("cloud-1")

        result = _wire(await ProjectLinksController(store).inspect_root(str(folder)))

        assert result["savedLink"] is None

    @pytest.mark.asyncio
    async def test_unlink_keeps_the_project_local(
        self, store: LocalProjectStore, folder: Path
    ) -> None:
        linked = store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )

        result = _wire(await ProjectLinksController(store).unlink(str(folder)))

        assert result == {"unlinked": True}
        [project] = store.list_projects()
        assert (project.id, project.cloud) == (linked.id, None)

    @pytest.mark.asyncio
    async def test_unlink_finds_a_folder_that_is_gone(
        self, store: LocalProjectStore, folder: Path
    ) -> None:
        store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )
        folder.rmdir()

        await ProjectLinksController(store).unlink(str(folder))

        [project] = store.list_projects()
        assert project.cloud is None

    @pytest.mark.asyncio
    async def test_unlink_keeps_the_backing_of_the_checkout_project(
        self, store: LocalProjectStore, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sub = folder / "sub"
        sub.mkdir()
        store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )
        store.link_cloud(
            root_path=sub, cloud_project_id="cloud-2", name="Sub", owner=None
        )
        controller = ProjectLinksController(store)

        async def checkout(_: Path) -> ProjectLinksInspectedDirectory:
            return _inspected_directory(path=folder)

        monkeypatch.setattr(controller, "_inspect_directory", checkout)

        await controller.unlink(str(sub))

        assert {
            project.root_paths[0]: project.cloud for project in store.list_projects()
        } == {folder: CloudBacking(project_id="cloud-1", state="backed"), sub: None}

    @pytest.mark.asyncio
    async def test_unlink_of_an_unbacked_folder_keeps_the_checkout_backing(
        self, store: LocalProjectStore, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sub = folder / "sub"
        sub.mkdir()
        store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )
        store.create(name="Sub", root_path=sub)
        controller = ProjectLinksController(store)

        async def checkout(_: Path) -> ProjectLinksInspectedDirectory:
            return _inspected_directory(path=folder)

        monkeypatch.setattr(controller, "_inspect_directory", checkout)

        await controller.unlink(str(sub))

        assert {
            project.root_paths[0]: project.cloud for project in store.list_projects()
        } == {folder: CloudBacking(project_id="cloud-1", state="backed"), sub: None}

    @pytest.mark.asyncio
    async def test_unlink_falls_back_to_the_checkout_of_an_unheld_folder(
        self, store: LocalProjectStore, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store.link_cloud(
            root_path=folder, cloud_project_id="cloud-1", name="Notes", owner=None
        )
        controller = ProjectLinksController(store)

        async def checkout(_: Path) -> ProjectLinksInspectedDirectory:
            return _inspected_directory(path=folder)

        monkeypatch.setattr(controller, "_inspect_directory", checkout)

        await controller.unlink(str(folder / "nested"))

        [project] = store.list_projects()
        assert project.cloud is None

    @pytest.mark.asyncio
    async def test_unlink_leaves_other_projects(
        self, store: LocalProjectStore, folder: Path, tmp_path: Path
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        store.link_cloud(
            root_path=other.resolve(),
            cloud_project_id="cloud-2",
            name="Other",
            owner=None,
        )

        await ProjectLinksController(store).unlink(str(folder))

        [project] = store.list_projects()
        assert project.cloud == CloudBacking(project_id="cloud-2", state="backed")


@pytest.fixture
def host(process_services: ProcessServices) -> HostRequestHandler:
    return HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )


class TestProjectLinksJsonRpc:
    def test_methods_are_advertised(self) -> None:
        assert PROJECT_LINK_METHODS.issubset(SERVER_METHODS)

    @pytest.mark.parametrize(
        "method",
        [
            "projectLinks/create",
            "projectLinks/link",
            "projectLinks/list",
            "projectLinks/picker/load",
            "projectLinks/picker/loadMore",
            "projectLinks/save",
        ],
    )
    def test_cloud_project_methods_are_gone(self, method: str) -> None:
        assert method not in SERVER_METHODS

    @pytest.mark.asyncio
    async def test_dispatches_without_attached_session(
        self, monkeypatch: pytest.MonkeyPatch, host: HostRequestHandler
    ) -> None:
        inspected: list[Path] = []

        async def _inspect(path: Path) -> ProjectLinksInspectedDirectory:
            inspected.append(path)
            return _inspected_directory()

        monkeypatch.setattr(host._project_links, "_inspect_directory", _inspect)

        result = await host.dispatch("projectLinks/resolveRoot", {"rootPath": "/repo"})

        assert inspected == [Path("/repo")]
        assert result.response.model_dump(mode="json", by_alias=True) == {
            "eligible": True,
            "rejectReason": None,
            "root": {
                "directoryPath": str(REPO_ROOT),
                "directoryName": "widgets",
                "git": {
                    "currentBranch": "main",
                    "defaultBranch": "main",
                    "githubRepoUrl": REPO_URL,
                    "hasCommits": True,
                },
            },
        }

    @pytest.mark.asyncio
    async def test_dispatches_inspect_root_without_attached_session(
        self, monkeypatch: pytest.MonkeyPatch, host: HostRequestHandler, tmp_path: Path
    ) -> None:
        folder = (tmp_path / "widgets").resolve()
        folder.mkdir()
        store = LocalProjectStore(tmp_path / "local_projects.toml")
        project = store.link_cloud(
            root_path=folder, cloud_project_id="p1", name="Widgets", owner=None
        )
        controller = ProjectLinksController(store)

        async def _inspect(path: Path) -> ProjectLinksInspectedDirectory:
            return _inspected_directory(folder)

        monkeypatch.setattr(controller, "_inspect_directory", _inspect)
        monkeypatch.setattr(host, "_project_links", controller)

        result = await host.dispatch(
            "projectLinks/inspectRoot", {"rootPath": str(folder)}
        )

        assert result.response.model_dump(mode="json", by_alias=True) == {
            "eligible": True,
            "rejectReason": None,
            "root": {
                "directoryPath": str(folder),
                "directoryName": "widgets",
                "git": {
                    "currentBranch": "main",
                    "defaultBranch": "main",
                    "githubRepoUrl": REPO_URL,
                    "hasCommits": True,
                },
            },
            "savedLink": {"projectId": project.id, "projectName": "Widgets"},
        }

    @pytest.mark.asyncio
    async def test_unlink_with_an_unreadable_store_is_an_internal_error(
        self, monkeypatch: pytest.MonkeyPatch, host: HostRequestHandler, tmp_path: Path
    ) -> None:
        store_file = tmp_path / "local_projects.toml"
        store_file.write_text("not = [toml")
        monkeypatch.setattr(
            host,
            "_project_links",
            ProjectLinksController(LocalProjectStore(store_file)),
        )

        with pytest.raises(RequestFailure) as excinfo:
            await host.dispatch("projectLinks/unlink", {"rootPath": str(tmp_path)})

        assert excinfo.value.code is ProtocolErrorCode.INTERNAL_ERROR
