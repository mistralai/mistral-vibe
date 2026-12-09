"""The build id of a Vibe install: which CLIs may share one app server.

Every install of one version reports the same version, so the shared app
server is keyed by this id instead (ADR 0023):

- a release (wheel, Homebrew): ``<version>+r.<12 hex>``, from the SHA-256 of
  the install's ``dist-info/RECORD``, which lists every installed file with
  its hash;
- a source checkout: ``<version>+dev.<12 hex>``, from the SHA-256 of the
  checkout's real path, ``HEAD``, ``git diff HEAD`` and the untracked files
  of the paths a build depends on, and the interpreter's real path.

The module imports only the stdlib: the ``vibe`` launcher, which must stay
import-free, will compute the id with it before it execs the CLI, and the
app server recomputes its own to refuse a mismatch.
"""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tomllib

_DISTRIBUTION = "mistral_vibe"
_ID_HEX_LENGTH = 12
_GIT_TIMEOUT_S = 10.0
# What a source build depends on, besides the ``[tool.uv] cache-keys`` files
# of ``pyproject.toml``: the package (with the Rust CLI) and the lock file.
_DEV_PATHS = ("vibe", "pyproject.toml", "uv.lock")


def release_build_id(version: str, record: bytes) -> str:
    """The id of a release install whose ``dist-info/RECORD`` is ``record``."""
    return f"{version}+r.{hashlib.sha256(record).hexdigest()[:_ID_HEX_LENGTH]}"


def dev_build_id(version: str, parts: Iterable[bytes]) -> str:
    """The id of a source checkout described by ``parts``, in order."""
    digest = hashlib.sha256()
    for part in parts:
        # Length-prefixed, so no two part lists hash alike.
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return f"{version}+dev.{digest.hexdigest()[:_ID_HEX_LENGTH]}"


def compute_build_id(package_root: Path, version: str) -> str | None:
    """The build id of the install whose ``vibe`` package is ``package_root``;
    None when it cannot be told (no ``RECORD``, or a checkout git cannot read),
    which means no sharing.
    """
    record = release_record(package_root, version)
    if record is None:
        parts = _dev_parts(package_root.parent)
        return None if parts is None else dev_build_id(version, parts)
    try:
        return release_build_id(version, record.read_bytes())
    except OSError:
        return None


def release_record(package_root: Path, version: str) -> Path | None:
    """The ``dist-info/RECORD`` a release install's id comes from; None for a
    source checkout, which has none.
    """
    if _is_source_checkout(package_root):
        return None
    return package_root.parent / f"{_DISTRIBUTION}-{version}.dist-info" / "RECORD"


def _is_source_checkout(package_root: Path) -> bool:
    return (package_root.parent / "pyproject.toml").is_file() and (
        package_root / "cli-rust" / "Cargo.toml"
    ).is_file()


def _dev_parts(project_root: Path) -> list[bytes] | None:
    pathspecs = [*_DEV_PATHS, *_cache_key_pathspecs(project_root)]
    try:
        head = _git(project_root, "rev-parse", "HEAD")
        diff = _git(project_root, "diff", "--binary", "HEAD", "--", *pathspecs)
        untracked = _git(
            project_root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *pathspecs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = [os.fsencode(os.path.realpath(project_root)), head.strip(), diff]
    for name in sorted(filter(None, untracked.split(b"\0"))):
        parts.append(name)
        # Its SHA-256, streamed: an untracked file may be large.
        try:
            with (project_root / os.fsdecode(name)).open("rb") as file:
                parts.append(hashlib.file_digest(file, "sha256").digest())
        except OSError:
            parts.append(b"")
    parts.append(os.fsencode(os.path.realpath(sys.executable)))
    return parts


def _cache_key_pathspecs(project_root: Path) -> list[str]:
    """The files of ``[tool.uv] cache-keys``, as git glob pathspecs."""
    try:
        with (project_root / "pyproject.toml").open("rb") as file:
            pyproject = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    keys = pyproject.get("tool", {}).get("uv", {}).get("cache-keys", [])
    return [
        f":(glob){key['file']}"
        for key in keys
        if isinstance(key, dict) and isinstance(key.get("file"), str)
    ]


def _git(cwd: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        check=True,
        timeout=_GIT_TIMEOUT_S,
        stdin=subprocess.DEVNULL,
    ).stdout


def current_build_id() -> str | None:
    """The build id of the running ``vibe`` package."""
    from vibe import VIBE_ROOT, __version__

    return compute_build_id(VIBE_ROOT.resolve(), __version__)


__all__ = [
    "compute_build_id",
    "current_build_id",
    "dev_build_id",
    "release_build_id",
    "release_record",
]
