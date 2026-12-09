from __future__ import annotations

from collections.abc import Callable
import hashlib
from pathlib import Path
import subprocess

import pytest

from vibe.core.build_id import compute_build_id, dev_build_id, release_build_id


def _release_install(tmp_path: Path, record: bytes) -> Path:
    site = tmp_path / "site-packages"
    package = site / "vibe"
    package.mkdir(parents=True)
    dist_info = site / "mistral_vibe-3.2.0.dist-info"
    dist_info.mkdir()
    (dist_info / "RECORD").write_bytes(record)
    return package


def test_a_release_id_is_the_version_and_its_record_hash(tmp_path: Path) -> None:
    record = b"vibe/__init__.py,sha256=abc,12\n"
    package = _release_install(tmp_path, record)

    build = compute_build_id(package, "3.2.0")

    assert build == f"3.2.0+r.{hashlib.sha256(record).hexdigest()[:12]}"
    assert build == release_build_id("3.2.0", record)


def test_two_installs_of_one_version_have_two_ids(tmp_path: Path) -> None:
    uv = _release_install(tmp_path / "uv", b"vibe/a.py,sha256=1,1\n")
    brew = _release_install(tmp_path / "brew", b"vibe/a.py,sha256=2,1\n")

    assert compute_build_id(uv, "3.2.0") != compute_build_id(brew, "3.2.0")


def test_an_install_without_record_has_no_id(tmp_path: Path) -> None:
    package = tmp_path / "site-packages" / "vibe"
    package.mkdir(parents=True)

    assert compute_build_id(package, "3.2.0") is None


def test_dev_parts_are_length_prefixed() -> None:
    assert dev_build_id("1", [b"ab", b"c"]) != dev_build_id("1", [b"a", b"bc"])


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "vibe" / "cli-rust").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[tool.uv]\ncache-keys = [{ file = "native/**/*.rs" }, { env = "X" }]\n'
    )
    (root / "vibe" / "cli-rust" / "Cargo.toml").write_text("[package]\n")
    (root / "vibe" / "app.py").write_text("A = 1\n")
    (root / "native").mkdir()
    (root / "native" / "lib.rs").write_text("fn a() {}\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_a_checkout_id_is_stable_and_marked_dev(checkout: Path) -> None:
    first = compute_build_id(checkout / "vibe", "3.2.0")

    assert first is not None
    assert first.startswith("3.2.0+dev.")
    assert compute_build_id(checkout / "vibe", "3.2.0") == first


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(
            lambda root: (root / "vibe" / "app.py").write_text("A = 2\n"), id="package"
        ),
        pytest.param(
            lambda root: (root / "vibe" / "new.py").write_text("B = 1\n"),
            id="untracked",
        ),
        pytest.param(
            lambda root: (root / "native" / "lib.rs").write_text("fn b() {}\n"),
            id="cache-key",
        ),
    ],
)
def test_a_checkout_edit_a_build_depends_on_changes_its_id(
    checkout: Path, edit: Callable[[Path], object]
) -> None:
    before = compute_build_id(checkout / "vibe", "3.2.0")

    edit(checkout)

    assert compute_build_id(checkout / "vibe", "3.2.0") != before


def test_a_checkout_edit_outside_the_build_keeps_its_id(checkout: Path) -> None:
    before = compute_build_id(checkout / "vibe", "3.2.0")

    (checkout / "tests" / "test_app.py").write_text("x = 1\n")

    assert compute_build_id(checkout / "vibe", "3.2.0") == before


def test_a_checkout_git_cannot_read_has_no_id(tmp_path: Path) -> None:
    root = tmp_path / "not-git"
    (root / "vibe" / "cli-rust").mkdir(parents=True)
    (root / "pyproject.toml").write_text("")
    (root / "vibe" / "cli-rust" / "Cargo.toml").write_text("")

    assert compute_build_id(root / "vibe", "3.2.0") is None


def test_editing_an_untracked_file_changes_the_checkout_id(checkout: Path) -> None:
    untracked = checkout / "vibe" / "new.py"
    untracked.write_text("B = 1\n")
    before = compute_build_id(checkout / "vibe", "3.2.0")

    untracked.write_text("B = 2\n")

    assert compute_build_id(checkout / "vibe", "3.2.0") != before
