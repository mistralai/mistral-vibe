from __future__ import annotations

import os
from pathlib import Path

import pytest
import tomli_w

from vibe.core.vibe_code_project import (
    LegacyProjectLinks,
    LegacyProjectLinksUnparsable,
    LocalProjectLink,
    RemoteProjectLink,
)


def _write(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(tomli_w.dumps({"version": 1, "projects": entries}), "utf-8")


def test_reads_remote_and_local_links(tmp_path: Path) -> None:
    path = tmp_path / "projects.toml"
    repo, folder = tmp_path / "repo", tmp_path / "folder"
    _write(
        path,
        [
            {
                "kind": "remote",
                "repo_root": str(repo),
                "repo_url": "https://github.com/mistralai/mistral-vibe.git",
                "project_id": "project-1",
                "project_name": "Mistral Vibe",
            },
            {
                "kind": "local",
                "directory_path": str(folder),
                "project_id": "project-2",
                "project_name": "Notes",
            },
        ],
    )

    assert LegacyProjectLinks(path).read() == [
        RemoteProjectLink(
            repo_root=repo.resolve(),
            repo_url="https://github.com/mistralai/mistral-vibe.git",
            project_id="project-1",
            project_name="Mistral Vibe",
        ),
        LocalProjectLink(
            directory_path=folder.resolve(),
            project_id="project-2",
            project_name="Notes",
        ),
    ]


def test_skips_entries_it_cannot_parse(tmp_path: Path) -> None:
    path = tmp_path / "projects.toml"
    folder = tmp_path / "folder"
    _write(
        path,
        [
            {"kind": "future"},
            {
                "kind": "local",
                "directory_path": str(folder),
                "project_id": "project-1",
                "project_name": "Notes",
            },
        ],
    )

    assert LegacyProjectLinks(path).read() == [
        LocalProjectLink(
            directory_path=folder.resolve(),
            project_id="project-1",
            project_name="Notes",
        )
    ]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"{not-toml", id="corrupt"),
        pytest.param(b'x = "\xff"\n', id="invalid-utf8"),
    ],
)
def test_an_unparsable_file_raises(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "projects.toml"
    path.write_bytes(content)

    with pytest.raises(LegacyProjectLinksUnparsable):
        LegacyProjectLinks(path).read()


@pytest.mark.parametrize(
    "content",
    [pytest.param(b"", id="empty"), pytest.param(b"version = 1\n", id="no-projects")],
)
def test_a_file_without_links_reads_as_none(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "projects.toml"
    path.write_bytes(content)

    assert LegacyProjectLinks(path).read() == []


def test_a_missing_file_reads_as_none(tmp_path: Path) -> None:
    assert LegacyProjectLinks(tmp_path / "projects.toml").read() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_an_unreadable_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "projects.toml"
    _write(path, [])
    path.chmod(0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running with permission to read any file")
        with pytest.raises(OSError):
            LegacyProjectLinks(path).read()
    finally:
        path.chmod(0o600)
