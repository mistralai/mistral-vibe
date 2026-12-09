"""Validate the exact combined Vibe wheel release set."""

from __future__ import annotations

import argparse
from pathlib import Path
import re

# Keep macosx_11_0 in sync with MACOSX_DEPLOYMENT_TARGET in build-wheels.
PLATFORMS = {
    "manylinux_2_28_x86_64",
    "manylinux_2_28_aarch64",
    "musllinux_1_2_x86_64",
    "macosx_11_0_x86_64",
    "macosx_11_0_arm64",
    "win_amd64",
}


def validate(directory: Path, *, sdist: bool, musl: bool = True) -> str:
    if sdist and not musl:
        raise ValueError("Public releases require the musl wheel")
    expected_platforms = PLATFORMS if musl else PLATFORMS - {"musllinux_1_2_x86_64"}
    versions: set[str] = set()
    platforms: list[str] = []
    for wheel in directory.glob("*.whl"):
        match = re.fullmatch(r"mistral_vibe-([^-]+)-cp312-abi3-(.+)\.whl", wheel.name)
        if match is None:
            raise ValueError(f"Unexpected wheel: {wheel.name}")
        versions.add(match[1])
        platforms.append(match[2])
    if (
        len(versions) != 1
        or set(platforms) != expected_platforms
        or len(platforms) != len(expected_platforms)
    ):
        raise ValueError("Release needs exactly one wheel per platform at one version")
    version = versions.pop()
    archives = sorted(path.name for path in directory.glob("*.tar.gz"))
    expected = [f"mistral_vibe-{version}.tar.gz"] if sdist else []
    if archives != expected:
        raise ValueError(f"Unexpected source distributions: {archives}")
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--no-sdist", action="store_true")
    parser.add_argument("--no-musl", action="store_true")
    args = parser.parse_args()
    if args.no_musl and not args.no_sdist:
        parser.error(
            "--no-musl is only supported for historical internal wheel releases"
        )
    print(validate(args.directory, sdist=not args.no_sdist, musl=not args.no_musl))
