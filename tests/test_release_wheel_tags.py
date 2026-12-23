from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

_WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
_PLATFORMS = [
    "manylinux_2_28_x86_64",
    "manylinux_2_28_aarch64",
    "musllinux_1_2_x86_64",
    "macosx_11_0_x86_64",
    "macosx_11_0_arm64",
    "win_amd64",
]


def _run_validation(
    tmp_path: Path, replacement: str | None, ref_type: str, ref_name: str
) -> subprocess.CompletedProcess[str]:
    dist = tmp_path / "dist"
    dist.mkdir()
    for index, platform in enumerate(_PLATFORMS):
        tag = replacement if index == 0 and replacement else f"cp312-abi3-{platform}"
        (dist / f"mistral_vibe-1.0.0-{tag}.whl").touch()
    (dist / "mistral_vibe-1.0.0.tar.gz").touch()
    validation_directory = tmp_path / "scripts" / "ci"
    validation_directory.mkdir(parents=True)
    shutil.copy2(
        _WORKFLOW.parents[2] / "scripts" / "ci" / "validate-release-tags.py",
        validation_directory,
    )
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    steps = workflow["jobs"]["release-pypi"]["steps"]
    validation = next(
        (step["run"] for step in steps if step["name"] == "List distributions"), None
    )
    assert validation is not None, "List distributions step missing from release.yml"

    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", validation],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_REF_TYPE": ref_type, "GITHUB_REF_NAME": ref_name},
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    "replacement,accepted",
    [
        (None, True),
        ("cp312-abi3-linux_x86_64", False),
        ("cp312-abi3-manylinux_2_35_x86_64", False),
        ("cp312-cp312-manylinux_2_28_x86_64", False),
        ("py3-none-any", False),
    ],
)
def test_release_rejects_unexpected_wheel_tags(
    tmp_path: Path, replacement: str | None, accepted: bool
) -> None:
    result = _run_validation(tmp_path, replacement, "tag", "v1.0.0")

    assert (result.returncode == 0) == accepted, result.stdout + result.stderr


@pytest.mark.parametrize(
    "ref_type,ref_name", [("branch", "main"), ("tag", "v1.0.1"), ("tag", "1.0.0")]
)
def test_release_publishes_only_from_the_matching_version_tag(
    tmp_path: Path, ref_type: str, ref_name: str
) -> None:
    result = _run_validation(tmp_path, None, ref_type, ref_name)

    assert result.returncode != 0
    assert "publish only from tag v1.0.0" in result.stderr


@pytest.mark.parametrize("mutation", ["missing-musl", "extra", "wrong-version"])
def test_release_rejects_incomplete_or_mixed_version_set(
    tmp_path: Path, mutation: str
) -> None:
    script = _WORKFLOW.parents[2] / "scripts" / "ci" / "validate-release-tags.py"
    spec = importlib.util.spec_from_file_location("release_tags", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for platform in _PLATFORMS:
        version = (
            "2.0.0"
            if mutation == "wrong-version" and platform == "musllinux_1_2_x86_64"
            else "1.0.0"
        )
        if mutation == "missing-musl" and platform == "musllinux_1_2_x86_64":
            continue
        (tmp_path / f"mistral_vibe-{version}-cp312-abi3-{platform}.whl").touch()
    if mutation == "extra":
        (tmp_path / "mistral_vibe-1.0.0-cp312-abi3-linux_x86_64.whl").touch()
    (tmp_path / "mistral_vibe-1.0.0.tar.gz").touch()
    with pytest.raises(ValueError):
        module.validate(tmp_path, sdist=True)


def test_public_release_cannot_select_legacy_wheel_policy(tmp_path: Path) -> None:
    script = _WORKFLOW.parents[2] / "scripts" / "ci" / "validate-release-tags.py"
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "python",
            str(script),
            str(tmp_path),
            "--no-musl",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert (
        "--no-musl is only supported for historical internal wheel releases"
        in result.stderr
    )
