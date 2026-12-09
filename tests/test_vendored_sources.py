"""Vendored crates under `vibe/cli-rust/vendor` match their upstream package, except the patches each `VIBE.md` lists."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "vibe" / "cli-rust" / "vendor"
MANIFEST = "UPSTREAM.sha256"
OWN_FILES = {"VIBE.md", MANIFEST}
PATCH = re.compile(r"^- `([^`]+)`")


def vendored_crates() -> list[Path]:
    return sorted(path.parent for path in VENDOR.glob("*/VIBE.md"))


def upstream_sums(crate: Path) -> dict[str, str]:
    sums = {}
    for line in (crate / MANIFEST).read_text(encoding="utf-8").splitlines():
        digest, path = line.split("  ", 1)
        sums[path] = digest
    return sums


def listed_patches(crate: Path) -> set[str]:
    """The paths the `## Patches` section of `VIBE.md` opens its bullets with."""
    section = (crate / "VIBE.md").read_text(encoding="utf-8").split("## Patches", 1)[1]
    section = section.split("\n## ", 1)[0]
    return {match[1] for line in section.splitlines() if (match := PATCH.match(line))}


def vendored_files(crate: Path) -> dict[str, str]:
    return {
        path.relative_to(crate).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in crate.rglob("*")
        if path.is_file() and path.relative_to(crate).as_posix() not in OWN_FILES
    }


def test_every_vendored_crate_has_an_upstream_manifest():
    crates = vendored_crates()
    assert crates, f"no VIBE.md under {VENDOR}"
    for crate in crates:
        assert (crate / MANIFEST).is_file(), f"{crate.name} has no {MANIFEST}"


@pytest.mark.parametrize("crate", vendored_crates(), ids=lambda crate: crate.name)
def test_vendored_files_match_upstream_except_listed_patches(crate: Path):
    upstream = upstream_sums(crate)
    patches = listed_patches(crate)
    vendored = vendored_files(crate)

    assert sorted(vendored.keys() - upstream.keys()) == [], (
        "files upstream does not ship"
    )
    assert sorted(upstream.keys() - vendored.keys()) == [], "upstream files missing"
    assert sorted(patches - upstream.keys()) == [], (
        "VIBE.md lists files upstream does not ship"
    )
    changed = {path for path, digest in vendored.items() if upstream[path] != digest}
    assert sorted(changed - patches) == [], (
        "changed files VIBE.md does not list as patches"
    )
    assert sorted(patches - changed) == [], "VIBE.md lists patches that match upstream"
