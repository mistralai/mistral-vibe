"""Crash reports captured before the config gate is known, kept on disk per
working directory until a launch there sends or deletes them. Mirrors
vibe-rs's ``observability/held_reports.rs``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import hashlib
import os
from pathlib import Path
import shutil
import time
import uuid

# Bounds the disk a directory whose config never loads can fill; the oldest go
# first. Matches vibe-rs, whose cap stays below its SDK's 30-envelope send queue.
MAX_HELD = 20
# Reports and directories older than this are deleted unsent.
MAX_AGE_SECONDS = 30 * 24 * 60 * 60
# A write or send still unfinished after this long was cut off by a crash.
ABANDONED_AGE_SECONDS = 60 * 60
# Set by the launchers, never an opt-out: keying on them would strand reports.
_LAUNCHER_ENV = (
    "VIBE_SETUP_ENTRYPOINT",
    "VIBE_INVOCATION_BIN",
    "VIBE_CRASH_REPORT_DSN",
)
_LAUNCHER_ENV_PREFIX = "VIBE_APP_SERVER_"
_HELD = ".envelope"
_PARTIAL = ".partial"
_SENDING = ".sending"


def _keys_held_reports(name: str) -> bool:
    name = name.upper()
    return (
        name.startswith("VIBE_")
        and name not in _LAUNCHER_ENV
        and not name.startswith(_LAUNCHER_ENV_PREFIX)
    )


def held_reports_dir(root: Path, cwd: str, environ: Mapping[str, str]) -> Path:
    """Keyed by what can turn telemetry off for this launch alone: the working
    directory and the ``VIBE_*`` environment, so only a launch with the same
    ones sends what it held.
    """
    env = sorted(
        f"{name.lower()}={value}"
        for name, value in environ.items()
        if _keys_held_reports(name)
    )
    key = "\0".join([cwd, "", *env])
    # `surrogateescape`: a value that is not UTF-8 reaches `os.environ` as surrogates.
    return (
        root / hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    )


def hold(directory: Path, envelope: bytes) -> None:
    try:
        _make_private_dirs(directory)
        held = held_files(directory)
        for oldest in held[: max(0, len(held) - MAX_HELD + 1)]:
            oldest.unlink(missing_ok=True)
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex}"
        # Renamed once complete, so a concurrent release never reads half a file.
        partial = directory / f"{name}{_PARTIAL}"
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(envelope)
        partial.replace(directory / f"{name}{_HELD}")
    except OSError:
        pass


def _make_private_dirs(directory: Path) -> None:
    missing: list[Path] = []
    while not directory.exists():
        missing.append(directory)
        directory = directory.parent
    for path in reversed(missing):
        path.mkdir(mode=0o700, exist_ok=True)


def held_files(directory: Path) -> list[Path]:
    """Oldest first."""
    try:
        return sorted(directory.glob(f"*{_HELD}"))
    except OSError:
        return []


def release(directory: Path, send: Callable[[bytes], None]) -> None:
    """Passes each of *directory*'s held reports to *send*."""
    for path in held_files(directory):
        # Claimed by rename, so two launches releasing at once never both send it.
        claimed = path.with_suffix(_SENDING)
        try:
            path.rename(claimed)
        except OSError:
            continue
        try:
            if not _older_than(claimed, MAX_AGE_SECONDS):
                send(claimed.read_bytes())
        except Exception:
            pass  # Unreadable or malformed: dropped rather than retried forever.
        with contextlib.suppress(OSError):
            claimed.unlink()
    _remove_abandoned(directory)
    _prune_stale(directory)


def discard(root: Path) -> None:
    """Deletes every held report under *root*: the gate does not say which
    opt-out refused it, and the user's and the org's hold for every folder.
    """
    shutil.rmtree(root, ignore_errors=True)


def _older_than(path: Path, age_seconds: float) -> bool:
    return path.stat().st_mtime < time.time() - age_seconds


def _remove_abandoned(directory: Path) -> None:
    with contextlib.suppress(OSError):
        for path in directory.iterdir():
            with contextlib.suppress(OSError):
                if path.suffix in {_PARTIAL, _SENDING} and _older_than(
                    path, ABANDONED_AGE_SECONDS
                ):
                    path.unlink()


def _prune_stale(current: Path) -> None:
    try:
        siblings = list(current.parent.iterdir())
    except OSError:
        return
    for path in siblings:
        try:
            stale = path != current and _older_than(path, MAX_AGE_SECONDS)
        except OSError:
            continue
        if stale:
            shutil.rmtree(path, ignore_errors=True)


__all__ = ["discard", "held_files", "held_reports_dir", "hold", "release"]
