from __future__ import annotations

from pathlib import Path

import pytest


@pytest.mark.xdist_group("fixture_dirs")  # Both cases must share the worker's basetemp.
@pytest.mark.parametrize("contents", ["first test", "second test"])
def test_keeps_fixture_files_in_a_fresh_directory_per_test(
    tmp_working_directory: Path,
    config_dir: Path,
    tmp_path_factory: pytest.TempPathFactory,
    contents: str,
) -> None:
    base = tmp_path_factory.getbasetemp()
    fixture_dir = tmp_working_directory.parent
    assert fixture_dir.parent == base
    assert config_dir.is_relative_to(fixture_dir)
    assert fixture_dir.name.startswith("t-")
    assert not (base / "tcurrent").exists(follow_symlinks=False)

    # Both cases use the same relative path. Exclusive creation fails if it is reused.
    with (tmp_working_directory / "sentinel").open("x", encoding="utf-8") as file:
        file.write(contents)
