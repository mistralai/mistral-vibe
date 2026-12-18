from __future__ import annotations

from pathlib import Path
from typing import Literal
import unicodedata

import pytest

from vibe.core.tools.utils import is_path_within_workdir
from vibe.core.workspace import Workspace
import vibe.permissions as permissions_module


def test_the_working_directory_is_authorised_without_being_a_project_root(
    tmp_path: Path,
) -> None:
    # What keeps an untrusted or unconfigured directory usable: the working
    # directory joins the set rather than being checked beside it.
    workspace = Workspace.for_session(tmp_path)

    assert workspace.authorized_roots == (tmp_path.resolve(),)


def test_project_roots_join_the_working_directory_without_duplicating_it(
    tmp_path: Path,
) -> None:
    other = tmp_path / "other"
    other.mkdir()

    workspace = Workspace.for_session(tmp_path, [tmp_path, other])

    assert workspace.authorized_roots == (tmp_path.resolve(), other.resolve())


def test_a_path_under_the_working_directory_is_refused_when_it_is_not_authorised(
    tmp_path: Path,
) -> None:
    # The point of the change. The boundary is the authorised set alone, so a
    # session whose directory is not in that set does not get to write there
    # merely by sitting in it. Before, anything under cwd was allowed outright.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    workspace = Workspace(cwd=tmp_path, authorized_roots=(elsewhere.resolve(),))

    assert not is_path_within_workdir("inside.txt", workspace=workspace)
    assert is_path_within_workdir(str(elsewhere / "ok.txt"), workspace=workspace)


def test_relative_paths_still_resolve_against_the_working_directory(
    tmp_path: Path,
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    workspace = Workspace.for_session(nested)

    assert is_path_within_workdir("file.txt", workspace=workspace)
    assert not is_path_within_workdir("../file.txt", workspace=workspace)


_Form = Literal["NFC", "NFD"]


@pytest.mark.parametrize(("root_form", "path_form"), [("NFD", "NFC"), ("NFC", "NFD")])
def test_an_accented_working_directory_allows_either_unicode_form_of_its_paths(
    tmp_path: Path, root_form: _Form, path_form: _Form, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(permissions_module, "FOLDS_UNICODE_FORMS", True)
    folder = "Veille s\u00e9curitaire"
    root = tmp_path / unicodedata.normalize(root_form, folder)
    workspace = Workspace(cwd=root, authorized_roots=(root,))
    path = tmp_path / unicodedata.normalize(path_form, folder) / "a.md"

    assert is_path_within_workdir(str(path), workspace=workspace)


@pytest.mark.parametrize(("root_form", "path_form"), [("NFD", "NFC"), ("NFC", "NFD")])
def test_the_other_unicode_form_is_outside_where_the_file_system_keeps_them_apart(
    tmp_path: Path, root_form: _Form, path_form: _Form, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(permissions_module, "FOLDS_UNICODE_FORMS", False)
    folder = "Veille s\u00e9curitaire"
    root = tmp_path / unicodedata.normalize(root_form, folder)
    workspace = Workspace(cwd=root, authorized_roots=(root,))
    path = tmp_path / unicodedata.normalize(path_form, folder) / "a.md"

    assert not is_path_within_workdir(str(path), workspace=workspace)
