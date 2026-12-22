"""The options a session's owner last opened it with, kept beside its store so
the app server can resume the session alone, after a restart, as that client
would have opened it.

Only what a client chooses per session is kept: the folders it names beside
its cwd (its attachments folder, say) and those it may read, whether its
project is trusted, its instructions, tools and budgets. A client's full open
replaces them whole, so naming fewer folders narrows the session.
What the session already pins (cwd, agent, approval policy), what needs the
client present (its tools, hooks, sandbox), any approval shortcut and MCP
servers, whose headers and env can hold secrets, are left out. The owner kept
with them is the client that chose them, matched against whoever resumes.
"""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import os
from pathlib import Path

from pydantic import JsonValue, ValidationError

from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._worktree_session import overlaps, worktree_source_checkout
from vibe.app_server.protocol import SessionOptions
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.utils.io import atomic_write_bytes

logger = logging.getLogger(__name__)

_FILE_NAME = "open_options.json"

_KEPT_FIELDS = frozenset({
    "workspace_roots",
    "access_roots",
    "trust_workspace",
    "instructions",
    "system_prompt",
    "enabled_tools",
    "disabled_tools",
    "max_turns",
    "max_price",
    "max_session_tokens",
    "headless",
    "todo_plan",
})

_DEFAULT_KEPT = SessionOptions().model_dump(
    mode="json", include=set(_KEPT_FIELDS), by_alias=False
)


def save_open_options(
    session_dir: Path, owner: JsonValue, options: SessionOptions
) -> None:
    """Keep ``options`` for ``owner``, or log why not: saving must never stop a
    turn. A session not stored yet is saved once its first turn stores it.
    """
    if owner is None:
        return
    kept = options.model_dump(mode="json", include=set(_KEPT_FIELDS), by_alias=False)
    target = session_dir / _FILE_NAME
    try:
        stored = (session_dir / "CURRENT").is_file() or (
            session_dir / TARGET_JOURNAL
        ).is_file()
        if not stored or (kept == _DEFAULT_KEPT and not target.exists()):
            return
        body: dict[str, JsonValue] = {"owner": owner, "options": kept}
        granted = options.cwd or options.workdir
        if granted is not None and (resolved := _resolved(granted)) is not None:
            body["cwd"] = str(resolved)
        payload = json.dumps(body, sort_keys=True).encode()
        if _holds(target, payload):
            return
        atomic_write_bytes(target, payload)
    except OSError:
        logger.warning("Could not save a session's open options", exc_info=True)


def _holds(target: Path, payload: bytes) -> bool:
    try:
        return target.read_bytes() == payload
    except FileNotFoundError:
        return False


def chosen_open_options(options: SessionOptions) -> SessionOptions:
    """``options`` as a client chose them for the session: the folders it
    names beside its cwd, with the resolved cwd recorded for trust scoping.
    """
    cwd = options.cwd or options.workdir
    if cwd is None:
        return options
    own = _resolved(cwd)
    return options.model_copy(
        update={
            "cwd": None if own is None else str(own),
            "workdir": None,
            "workspace_roots": [
                root for root in options.workspace_roots if _resolved(root) != own
            ],
        }
    )


def _same_trust_scope(
    granted_cwd: str | None, current_cwd: Path | None, checkouts: Iterable[str]
) -> bool:
    """Whether ``current_cwd`` stays within the folder or repository checkout
    that ``granted_cwd`` was trusted for.
    """
    if granted_cwd is None or current_cwd is None:
        return False
    granted = _resolved(granted_cwd)
    target = _resolved(str(current_cwd))
    if granted is None or target is None:
        return False
    if target.is_relative_to(granted):
        return True
    target_checkouts = [root for root in map(_resolved, checkouts) if root is not None]
    if (source := worktree_source_checkout(target)) is not None and (
        resolved_source := _resolved(str(source))
    ) is not None:
        target_checkouts.append(resolved_source)
    if not target_checkouts:
        return False
    granted_source = worktree_source_checkout(granted)
    granted_checkout = (
        None if granted_source is None else _resolved(str(granted_source))
    )
    return any(
        granted == checkout
        or (granted_checkout is not None and granted_checkout == checkout)
        for checkout in target_checkouts
    )


def admissible_open_options(
    options: SessionOptions,
    cwd: Path | None,
    trust_store: TrustedFoldersManager,
    *,
    checkouts: Iterable[str] = (),
    withdrawn: Iterable[str] = (),
) -> SessionOptions:
    """``options`` as still safe to open with. Folders gone or unreadable
    since are dropped, as are folders inside or around ``checkouts``, and
    folders that are or hold one the client ``withdrawn``. Trust and
    ``access_roots`` are kept only while ``cwd`` stays in the folder or
    repository checkout they were granted for, and is not marked untrusted.
    """
    checkouts = tuple(checkouts)
    withdrawn = tuple(withdrawn)
    granted_raw = options.cwd or options.workdir
    granted = None if granted_raw is None else _resolved(granted_raw)
    same_scope = _same_trust_scope(granted_raw, cwd, checkouts)
    trusted = (
        same_scope
        and options.trust_workspace
        and cwd is not None
        and os.path.isdir(cwd)
        and trust_store.is_trusted(cwd) is not False
        and (granted is None or trust_store.is_trusted(granted) is not False)
    )
    return options.model_copy(
        update={
            "cwd": None,
            "workdir": None,
            "workspace_roots": [
                str(root)
                for root in admissible_roots(
                    options.workspace_roots,
                    besides=[] if cwd is None else [str(cwd)],
                    apart_from=checkouts,
                    withdrawn=withdrawn,
                )
            ],
            "access_roots": (
                [
                    str(root)
                    for root in admissible_roots(
                        options.access_roots, apart_from=checkouts, withdrawn=withdrawn
                    )
                ]
                if same_scope
                else []
            ),
            "trust_workspace": trusted,
        }
    )


def load_open_options(
    session_dir: Path,
    owner: JsonValue,
    cwd: Path | None,
    trust_store: TrustedFoldersManager,
    *,
    checkouts: Iterable[str] = (),
    withdrawn: Iterable[str] = (),
) -> SessionOptions | None:
    """The options ``owner`` saved, as still safe to open with; None when
    another owner, or none, saved them.
    """
    options = open_options_as_saved(session_dir, owner)
    if options is None:
        return None
    return admissible_open_options(
        options, cwd, trust_store, checkouts=checkouts, withdrawn=withdrawn
    )


def open_options_as_saved(session_dir: Path, owner: JsonValue) -> SessionOptions | None:
    """The options ``owner`` saved, as it chose them, for another session to
    keep; None when another owner, or none, saved them. Not checked against
    the file system: open with ``load_open_options`` instead.
    """
    saved = _saved_by(session_dir, owner)
    if saved is None:
        return None
    raw, granted_cwd = saved
    fields: dict[str, JsonValue] = {
        key: value for key, value in raw.items() if key in _KEPT_FIELDS
    }
    if granted_cwd is not None:
        fields["cwd"] = granted_cwd
    try:
        return SessionOptions.model_validate(fields)
    except ValidationError:
        logger.warning("Invalid session open options", exc_info=True)
        return None


def admissible_roots(
    paths: Iterable[str],
    *,
    besides: Iterable[str] = (),
    apart_from: Iterable[str] = (),
    withdrawn: Iterable[str] = (),
) -> tuple[Path, ...]:
    """The folders of ``paths`` a session may be given, resolved: those that
    exist and can be read, other than ``besides`` (where the client and the
    session stand, rather than folders reached out to), neither inside nor
    around any of ``apart_from`` (the checkouts a worktree session was
    isolated from), and neither one of ``withdrawn`` nor around one (folders
    the client gives no session any more; those inside are kept). Never
    raises.
    """
    own = {_resolved(path) for path in besides}
    fenced = [root for root in map(_resolved, apart_from) if root is not None]
    taken_back = _withdrawn_folders(withdrawn)
    kept: dict[Path, None] = {}
    for path in paths:
        root = _resolved(path)
        if (
            root is not None
            and root not in own
            and not any(overlaps(root, other) for other in fenced)
            and not _withdraws(root, taken_back)
            and _readable_dir(root)
        ):
            kept[root] = None
    return tuple(kept)


def without_withdrawn_roots(
    options: SessionOptions, withdrawn: Iterable[str]
) -> SessionOptions:
    """``options`` without the workspace and access roots that are or hold a
    folder the client ``withdrawn``, for a record saved anew (a fork's).
    Other roots stay as saved, unchecked: each open checks them.
    """
    taken_back = _withdrawn_folders(withdrawn)
    if not taken_back:
        return options

    def kept(paths: list[str]) -> list[str]:
        return [
            path
            for path in paths
            if (root := _resolved(path)) is None or not _withdraws(root, taken_back)
        ]

    return options.model_copy(
        update={
            "workspace_roots": kept(options.workspace_roots),
            "access_roots": kept(options.access_roots),
        }
    )


def overlay_kept_open_options(
    base: SessionOptions, overrides: SessionOptions, explicit: Iterable[str]
) -> SessionOptions:
    """``base`` with any kept fields that ``explicit`` names taken from ``overrides``."""
    kept = {
        field: getattr(overrides, field) for field in explicit if field in _KEPT_FIELDS
    }
    return base.model_copy(update=kept) if kept else base


def overlay_other_open_options(
    base: SessionOptions,
    overrides: SessionOptions,
    explicit: Iterable[str],
    *,
    exclude: Iterable[str] = (),
) -> SessionOptions:
    """``base`` with any non-kept fields that ``explicit`` names taken from
    ``overrides``, leaving kept fields as already checked on ``base``.
    """
    skip = _KEPT_FIELDS | set(exclude)
    other = {
        field: getattr(overrides, field) for field in explicit if field not in skip
    }
    return base.model_copy(update=other) if other else base


def opens_with_options(options: SessionOptions) -> bool:
    """Whether ``options`` are a client's full open: one that says where it
    stands (a cwd) states every kept option, defaults included, so an
    explicit ``trustWorkspace: false`` takes saved trust back. A request
    without a cwd (the server's own resume, a bare resume) states none.
    """
    return (options.cwd or options.workdir) is not None


def _saved_by(
    session_dir: Path, owner: JsonValue
) -> tuple[dict[str, JsonValue], str | None] | None:
    if owner is None:
        return None
    try:
        saved = json.loads((session_dir / _FILE_NAME).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Unreadable session open options", exc_info=True)
        return None
    if not isinstance(saved, dict) or saved.get("owner") != owner:
        return None
    options = saved.get("options")
    if not isinstance(options, dict):
        return None
    granted_cwd = saved.get("cwd")
    return options, granted_cwd if isinstance(granted_cwd, str) else None


def _withdrawn_folders(withdrawn: Iterable[str]) -> list[Path]:
    """The absolute folders of ``withdrawn``, resolved. A relative or empty
    entry would resolve against the server's own cwd: it is ignored.
    """
    return [
        root
        for path in withdrawn
        if os.path.isabs(os.path.expanduser(path))
        and (root := _resolved(path)) is not None
    ]


def _withdraws(root: Path, taken_back: Iterable[Path]) -> bool:
    """Whether ``root`` is, or holds, one of the withdrawn folders."""
    return any(other.is_relative_to(root) for other in taken_back)


def _resolved(path: str) -> Path | None:
    try:
        return Path(os.path.realpath(os.path.expanduser(path)))
    except (OSError, ValueError):
        return None


def _readable_dir(path: Path) -> bool:
    return os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)
