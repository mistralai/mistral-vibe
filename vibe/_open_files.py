"""Raise the open-file soft limit before app-server startup on POSIX hosts."""

from __future__ import annotations

from typing import Any

OPEN_FILES_CAP = 65536
OPEN_FILES_FALLBACK = 10240


def _import_resource() -> Any | None:
    try:
        import resource
    except ImportError:
        return None
    return resource


def raise_open_file_limit() -> tuple[int, int] | None:
    """Raise a low ``RLIMIT_NOFILE`` soft limit toward ``OPEN_FILES_CAP``.

    On macOS, ``launchd`` defaults to a 256-descriptor soft limit with an
    unlimited hard limit. A shared app server hosting multiple sessions with
    subagents can exceed 256 descriptors and hit ``EMFILE``.

    Returns the resulting ``(soft, hard)`` pair on POSIX, or ``None`` when
    ``resource.RLIMIT_NOFILE`` is unavailable (such as Windows). Never lowers
    the soft limit, never requests ``RLIM_INFINITY``, and never raises on
    startup if every candidate fails.
    """
    resource = _import_resource()
    if resource is None or (nofile := getattr(resource, "RLIMIT_NOFILE", None)) is None:
        return None
    try:
        soft, hard = resource.getrlimit(nofile)
    except (ValueError, OSError):
        return None
    if soft == resource.RLIM_INFINITY or soft >= OPEN_FILES_CAP:
        return (soft, hard)
    if hard == resource.RLIM_INFINITY:
        raw_candidates: tuple[int, ...] = (OPEN_FILES_CAP, OPEN_FILES_FALLBACK)
    else:
        raw_candidates = (
            min(hard, OPEN_FILES_CAP),
            min(hard, OPEN_FILES_FALLBACK),
            hard,
        )
    candidates = [target for target in dict.fromkeys(raw_candidates) if target > soft]
    for target in candidates:
        try:
            resource.setrlimit(nofile, (target, hard))
        except (ValueError, OSError):
            continue
        return (target, hard)
    return (soft, hard)
