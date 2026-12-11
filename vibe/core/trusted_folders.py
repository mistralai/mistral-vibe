from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
import os
from pathlib import Path
import shutil
import tempfile
import threading
import tomllib
from typing import NamedTuple

from vibe.core.paths import (
    AGENTS_MD_FILENAME,
    SCRATCH_DIR,
    TRUSTED_FOLDERS_FILE,
    find_local_config_dirs,
)
from vibe.core.utils.file_lock import file_lock
from vibe.observability.logging import logger
from vibe.utils.io import FileSignature, file_signature
from vibe.utils.toml_writer import dump_toml


class WorkspaceTrustDecision(StrEnum):
    TRUST_REPO = "trust_repo"
    TRUST_CWD = "trust_cwd"
    TRUST_SESSION = "trust_session"
    DECLINE = "decline"


class WorkspaceTrustStatus(StrEnum):
    TRUSTED = "trusted"
    SESSION = "session"
    UNTRUSTED = "untrusted"


@dataclass(frozen=True)
class WorkspaceTrustPrompt:
    cwd: Path
    repo_root: Path | None
    detected_files: list[str]
    repo_detected_files: list[str]
    offer_repo_trust: bool
    repo_explicitly_untrusted: bool


def has_agents_md_file(path: Path) -> bool:
    agents_md = path / AGENTS_MD_FILENAME
    try:
        return agents_md.is_file()
    except OSError as e:
        logger.warning("Skipping unreadable path=%s: %s", agents_md, e)
        return False


def _is_git_repo_root(path: Path) -> bool:
    git_dir = path / ".git"
    try:
        return git_dir.is_dir() and (git_dir / "HEAD").is_file()
    except OSError as e:
        logger.warning("Skipping unreadable git dir=%s: %s", git_dir, e)
        return False


def find_git_repo_ancestor(path: Path) -> Path | None:
    """Closest ancestor (or *path*) with a real ``.git/HEAD``.

    Excludes the home directory and the filesystem root.
    """
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    current = resolved
    while current not in {home, current.parent}:
        if _is_git_repo_root(current):
            return current
        current = current.parent
    return None


def find_trustable_files(path: Path) -> list[str]:
    """Relative paths of files/dirs under *path* that would modify agent behavior."""
    resolved = path.resolve()
    found: list[str] = []

    if has_agents_md_file(path):
        found.append(AGENTS_MD_FILENAME)

    for config_dir in find_local_config_dirs(path).config_dirs:
        label = f"{config_dir.relative_to(resolved)}/"
        if label not in found:
            found.append(label)

    return sorted(found)


def find_repo_trustable_files_for_cwd(cwd: Path, repo_root: Path | None) -> list[str]:
    """Repo-context files that influence *cwd* when inside a git repository.

    Includes:
    - all trustable files at ``repo_root``
    - all ``AGENTS.md`` files on ancestors between ``cwd`` and ``repo_root``
    """
    if repo_root is None:
        return []

    resolved_cwd = cwd.resolve()
    resolved_repo_root = repo_root.resolve()
    if resolved_repo_root not in resolved_cwd.parents:
        return []

    found = set(find_trustable_files(resolved_repo_root))

    current = resolved_cwd.parent
    while current != resolved_repo_root:
        if has_agents_md_file(current):
            relative_path = (current / AGENTS_MD_FILENAME).relative_to(
                resolved_repo_root
            )
            found.add(relative_path.as_posix())
        current = current.parent

    return sorted(found)


def find_untrusted_config_dirs(
    cwd: Path, *, manager: TrustedFoldersManager | None = None
) -> list[Path]:
    """Config dirs under a trusted *cwd* that are explicitly untrusted.

    These are the folders left in a broken state by the fixed bug where trusting
    a folder also marked its nested ``.vibe``/``.agents`` untrusted. Returns an
    empty list unless *cwd* itself is trusted.
    """
    manager = manager or trusted_folders_manager
    resolved_cwd = cwd.resolve()
    if manager.is_trusted(resolved_cwd) is not True:
        return []

    return sorted(
        config_dir
        for config_dir in find_local_config_dirs(resolved_cwd).config_dirs
        if manager.is_explicitly_untrusted(config_dir)
    )


def maybe_build_workspace_trust_prompt(
    cwd: Path,
    *,
    include_explicitly_untrusted: bool = False,
    manager: TrustedFoldersManager | None = None,
) -> WorkspaceTrustPrompt | None:
    manager = manager or trusted_folders_manager
    resolved_cwd = cwd.resolve()
    # Home trusts everything under it, and a scratch folder is never trusted.
    if resolved_cwd == Path.home().resolve() or is_in_scratch_dir(resolved_cwd):
        return None

    if manager.is_trusted(cwd) is True:
        return None
    if not include_explicitly_untrusted and manager.is_explicitly_untrusted(cwd):
        return None

    repo_root = find_git_repo_ancestor(cwd)
    detected_files = find_trustable_files(cwd)
    repo_detected_files = find_repo_trustable_files_for_cwd(cwd, repo_root)
    if not detected_files and not repo_detected_files:
        return None

    resolved_repo_root = repo_root.resolve() if repo_root else None
    offer_repo_trust = (
        resolved_repo_root is not None
        and resolved_repo_root in resolved_cwd.parents
        and manager.is_trusted(resolved_repo_root) is not True
        and (
            include_explicitly_untrusted
            or not manager.is_explicitly_untrusted(resolved_repo_root)
        )
    )
    repo_explicitly_untrusted = (
        resolved_repo_root is not None
        and manager.is_explicitly_untrusted(resolved_repo_root)
    )

    return WorkspaceTrustPrompt(
        cwd=cwd,
        repo_root=resolved_repo_root,
        detected_files=detected_files,
        repo_detected_files=repo_detected_files,
        offer_repo_trust=offer_repo_trust,
        repo_explicitly_untrusted=repo_explicitly_untrusted,
    )


def available_workspace_trust_decisions(
    prompt: WorkspaceTrustPrompt, *, include_session: bool = False
) -> list[WorkspaceTrustDecision]:
    decisions = [WorkspaceTrustDecision.TRUST_CWD, WorkspaceTrustDecision.DECLINE]
    if include_session:
        decisions.insert(1, WorkspaceTrustDecision.TRUST_SESSION)
    if prompt.offer_repo_trust:
        decisions.insert(0, WorkspaceTrustDecision.TRUST_REPO)
    return decisions


def apply_workspace_trust_decision(
    prompt: WorkspaceTrustPrompt,
    decision: WorkspaceTrustDecision,
    *,
    manager: TrustedFoldersManager | None = None,
) -> None:
    manager = manager or trusted_folders_manager
    match decision:
        case WorkspaceTrustDecision.TRUST_REPO if (
            prompt.offer_repo_trust and prompt.repo_root is not None
        ):
            manager.add_trusted(prompt.repo_root)
        case WorkspaceTrustDecision.TRUST_CWD:
            manager.add_trusted(prompt.cwd)
        case WorkspaceTrustDecision.TRUST_SESSION:
            manager.trust_for_session(prompt.cwd)
        case WorkspaceTrustDecision.DECLINE:
            manager.add_untrusted(prompt.cwd)
        case _:
            raise ValueError(f"Unsupported trust decision: {decision}")


class _Decisions(NamedTuple):
    """The trust file's two lists and the file they were checked against, as one value."""

    trusted: tuple[str, ...] = ()
    untrusted: tuple[str, ...] = ()
    # The file as these lists were last checked against it: read again only
    # once it changes. ``None`` until a read succeeds or finds no trust file.
    signature: FileSignature = None


class _PersistedDecisions:
    """The trust file's decisions, shared by a manager and its session copies.

    A long-lived process serves many terminals: a decision another process
    writes (Desktop, another CLI, an edit by hand) must reach it without a
    restart, so ``refresh`` reads the file again when it changed.

    ``value`` is replaced whole, in one assignment, and never edited in place.
    Trust checks also run on other threads (``asyncio.to_thread``), so a check
    reads ``value`` once and walks one version of the file: never a child
    against the old lists and its parent against the new ones.

    Every replacement built from the current ``value`` holds ``lock`` from
    that read to the assignment: a check storing the file it read, the trust
    prompt storing its answer. Neither then overwrites what the other just
    stored. A plain read of ``value`` takes no lock.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.value = _Decisions()
        # The file as a read last failed on it: warned about once.
        self.unreadable: FileSignature = None
        # Reentrant: ``_change`` holds it across its ``set``.
        self.lock = threading.RLock()

    def set(self, trusted: list[str], untrusted: list[str]) -> None:
        """Hold *trusted* and *untrusted*, still checked against the same file."""
        with self.lock:
            self.value = _Decisions(
                tuple(trusted), tuple(untrusted), self.value.signature
            )

    def load(self) -> None:
        """Read the file, creating it empty when missing.

        A file that cannot be read is left as it is, with no decision in
        memory: it may hold the user's decisions, and writing over it would
        lose them. One that is not a trust file is not read again until it
        changes; one that could not be opened is tried again at the next
        check (``refresh``).
        """
        current: FileSignature = None
        try:
            with ExitStack() as stack:
                locked = _try_lock(stack, self.path)
                if locked and not self.path.exists():
                    _write_lists(self.path, [], [])
                current = file_signature(self.path)
                trusted, untrusted = _read_lists(self.path)
        except TrustFileError as exc:
            logger.warning("Ignoring the trust store: %s", exc)
            self.value = _Decisions(signature=current)
        except OSError as exc:
            logger.warning("Ignoring the trust store: %s", exc)
            self.value = _Decisions()
        else:
            self.value = _Decisions(tuple(trusted), tuple(untrusted), current)

    def refresh(self) -> None:
        """Read the file again when it changed since it was last checked.

        A decision the file refused is kept until the file changes. A file
        that changed but cannot be read leaves the decisions in memory as they
        are: it may hold the user's own, and the prompt never forgets an
        answer it could not save. One that is not a trust file is not read
        again until it changes; one that could not be opened is tried again
        at the next check.
        """
        # Held from the signature check to the assignment, so an answer the
        # trust prompt stores meanwhile is neither overwritten nor stored
        # under the signature of a file it was not merged with. It never
        # waits on another process: the file read below takes no lock it
        # would wait for.
        with self.lock:
            self._refresh()

    def _refresh(self) -> None:
        # Taken before the read: a write meanwhile is read at the next check.
        current = file_signature(self.path)
        if current == self.value.signature:
            return
        # A trust check never waits on another process's write: writers swap a
        # whole file in, so a reader never sees half of one. On Windows, which
        # refuses a swap while a reader holds the file open, the reader still
        # takes the lock when it is free, and reads without it when it is not.
        try:
            with ExitStack() as stack:
                if _READERS_KEEP_OUT_OF_SWAPS:
                    _try_lock(stack, self.path, wait_seconds=0)
                trusted, untrusted = _read_lists(self.path)
        except TrustFileError as exc:
            self.value = self.value._replace(signature=current)
            logger.warning("Keeping the trust decisions in memory: %s", exc)
            return
        except OSError as exc:
            if self.unreadable != current:
                self.unreadable = current
                logger.warning("Keeping the trust decisions in memory: %s", exc)
            return
        self.value = _Decisions(tuple(trusted), tuple(untrusted), current)


class _HandedOverDecisions(_PersistedDecisions):
    """Decisions handed over whole (``from_decisions``): the file is never
    read again. Edits still write it through ``path`` (the trust prompt's
    answer, ``edit``); only reading is off.
    """

    def __init__(self, path: Path, trusted: list[str], untrusted: list[str]) -> None:
        super().__init__(path)
        self.set(trusted, untrusted)

    def load(self) -> None:
        raise RuntimeError("Handed-over trust decisions never read the trust file")

    def refresh(self) -> None:
        pass


class TrustedFoldersManager:
    def __init__(self, decisions: _PersistedDecisions | None = None) -> None:
        """A manager answering from *decisions*, with no grant of its own; by
        default, from the trust file, loaded now.
        """
        if decisions is None:
            decisions = _PersistedDecisions(TRUSTED_FOLDERS_FILE.path)
            decisions.load()
        self._decisions = decisions
        self._session_trusted: list[str] = []

    def for_session(self) -> TrustedFoldersManager:
        """Share persisted decisions without inheriting temporary grants."""
        return type(self)(self._decisions)

    def persisted_decisions(self) -> dict[str, list[str]]:
        """What ``for_session`` keeps, for another process: ``from_decisions``."""
        self._decisions.refresh()
        decisions = self._decisions.value
        return {
            "trusted": list(decisions.trusted),
            "untrusted": list(decisions.untrusted),
        }

    @classmethod
    def read_file(cls) -> TrustedFoldersManager:
        """A manager of its own over the trust file as it is now, for editing it.

        It shares nothing with the managers of running sessions: its edits
        reach them through the file, which they read again when it changed
        before their next answer. Unlike the first
        load, an unreadable file raises ``OSError`` or ``TrustFileError``
        and is left as it is: it may be another process's write in progress.
        A missing file means no decisions.
        """
        trusted, untrusted = _read_while_locked(TRUSTED_FOLDERS_FILE.path)
        return cls.from_decisions({"trusted": trusted, "untrusted": untrusted})

    @classmethod
    def from_decisions(cls, decisions: dict[str, list[str]]) -> TrustedFoldersManager:
        """Answers as the manager ``persisted_decisions`` came from: a trust
        check never reads the trust file again. Edits still go through it:
        ``add_trusted`` and ``add_untrusted`` merge the answer into it, and
        ``edit`` and ``trust`` read and write it.
        """
        return cls(
            _HandedOverDecisions(
                TRUSTED_FOLDERS_FILE.path, decisions["trusted"], decisions["untrusted"]
            )
        )

    def trust_for_session(self, path: Path) -> None:
        self._session_trusted.append(self._normalize_path(path))

    def session_trusted_paths(self) -> tuple[str, ...]:
        return tuple(sorted(set(self._session_trusted)))

    def revoke_session_trust(self, path: Path) -> None:
        """Undo one ``trust_for_session`` grant.

        Grants are counted rather than deduplicated, so revoking removes the
        one the caller made and leaves any other in place. Trust that came from
        the stored lists is untouched.
        """
        normalized = self._normalize_path(path)
        if normalized in self._session_trusted:
            self._session_trusted.remove(normalized)

    def _normalize_path(self, path: Path) -> str:
        return str(path.expanduser().resolve())

    def _change(self, entry: str, trusted: bool) -> None:
        """The trust prompt's answer: in memory, then merged into the file as it is now.

        Only this change is written, under a lock, so decisions another
        manager or process wrote since this one loaded survive. A file that
        cannot be read is never overwritten: it may hold the user's own
        decisions. Such a file or a failed write leaves the decision in
        memory only, as the trust prompt always did.
        """
        self._hold(entry, trusted)
        try:
            with _locked(self._decisions.path):
                on_disk = _read_lists(self._decisions.path)
                _move(*on_disk, entry, trusted)
                _write_lists(self._decisions.path, *on_disk)
        except (OSError, TrustFileError) as exc:
            logger.warning("Trust decision for %s not saved: %s", entry, exc)
            # A check may have stored a changed file while this one saved,
            # without the answer: hold it again over what it stored.
            self._hold(entry, trusted)

    def _hold(self, entry: str, trusted: bool) -> None:
        """Put the answer for *entry* into the decisions held in memory, over
        the file as it is now: held over an older version, a check would
        read the newer one and drop the answer it could not save.
        """
        # A check on another thread may store the file it read: not between
        # this read of the lists and the answer stored from them.
        with self._decisions.lock:
            self._decisions.refresh()
            in_memory = self._decisions.value
            lists = list(in_memory.trusted), list(in_memory.untrusted)
            _move(*lists, entry, trusted)
            self._decisions.set(*lists)

    def edit(self, entry: str, trusted: bool | None) -> bool:
        """Move or forget an entry the file stores, as it is now; false when it stores none.

        *entry* is taken as stored, without normalization, so an entry whose
        path no longer resolves to itself can still be edited. Checked and
        written under one lock, so an entry another process just forgot is
        never written back. This manager then holds the file as written.
        Raises ``OSError`` or ``TrustFileError`` when the file cannot be read
        or written, leaving it as it was.
        """
        with _locked(self._decisions.path):
            on_disk = _read_lists(self._decisions.path)
            if entry not in on_disk[0] and entry not in on_disk[1]:
                self._decisions.set(*on_disk)
                return False
            _move(*on_disk, entry, trusted)
            _write_lists(self._decisions.path, *on_disk)
        self._decisions.set(*on_disk)
        return True

    def trust(self, path: Path) -> None:
        """Trust *path* in the file as it is now; this manager then holds the file as written.

        Raises ``OSError`` or ``TrustFileError`` when the file cannot be read
        or written, leaving it as it was.
        """
        entry = self._normalize_path(path)
        with _locked(self._decisions.path):
            on_disk = _read_lists(self._decisions.path)
            _move(*on_disk, entry, True)
            _write_lists(self._decisions.path, *on_disk)
        self._decisions.set(*on_disk)

    def _closest_decision(
        self, path: Path, *, resolved: bool = False
    ) -> tuple[bool, Path] | None:
        """``(trusted, ancestor)`` for the closest decision, ``None`` if undecided."""
        self._decisions.refresh()
        decisions = self._decisions.value
        current = path if resolved else Path(self._normalize_path(path))
        if _resolved_in_scratch_dir(current):
            return False, current
        while True:
            s = str(current)
            if s in decisions.trusted or s in self._session_trusted:
                return True, current
            if s in decisions.untrusted:
                return False, current
            if current.parent == current:
                return None
            current = current.parent

    def is_trusted(self, path: Path, *, resolved: bool = False) -> bool | None:
        """Tri-state closest decision; ``None`` when no ancestor has one.

        ``resolved``: *path* is already absolute and resolved, so it is not
        resolved again.
        """
        match self._closest_decision(path, resolved=resolved):
            case (trusted, _):
                return trusted
            case None:
                return None

    def trust_status(self, path: Path) -> WorkspaceTrustStatus:
        self._decisions.refresh()
        decisions = self._decisions.value
        current = Path(self._normalize_path(path))
        if _resolved_in_scratch_dir(current):
            return WorkspaceTrustStatus.UNTRUSTED
        while True:
            s = str(current)
            if s in self._session_trusted:
                return WorkspaceTrustStatus.SESSION
            if s in decisions.trusted:
                return WorkspaceTrustStatus.TRUSTED
            if s in decisions.untrusted:
                return WorkspaceTrustStatus.UNTRUSTED
            if current.parent == current:
                return WorkspaceTrustStatus.UNTRUSTED
            current = current.parent

    def is_explicitly_untrusted(self, path: Path) -> bool:
        """*path* literally in the untrusted list (no ancestor walk)."""
        self._decisions.refresh()
        return self._normalize_path(path) in self._decisions.value.untrusted

    def find_trust_root(self, path: Path) -> Path | None:
        """Closest explicitly trusted ancestor; ``None`` if a closer untrust blocks."""
        match self._closest_decision(path):
            case (True, root):
                return root
            case _:
                return None

    def add_trusted(self, path: Path) -> None:
        self._change(self._normalize_path(path), True)

    def add_untrusted(self, path: Path) -> None:
        self._change(self._normalize_path(path), False)


def is_in_scratch_dir(path: Path) -> bool:
    # A scratch folder holds what its projectless session wrote, so no decision trusts it.
    return _resolved_in_scratch_dir(path.expanduser().resolve())


def _resolved_in_scratch_dir(resolved: Path) -> bool:
    # Only the scratch root is cached: a symlink in the checked path can move.
    return resolved.is_relative_to(_resolved_scratch_root(SCRATCH_DIR.path))


@lru_cache(maxsize=8)
def _resolved_scratch_root(scratch_root: Path) -> Path:
    return scratch_root.expanduser().resolve()


def _move(
    trusted: list[str], untrusted: list[str], entry: str, target: bool | None
) -> None:
    """Put *entry* in the list *target* names, once, and in no other."""
    for stored in (trusted, untrusted):
        while entry in stored:
            stored.remove(entry)
    if target is not None:
        (trusted if target else untrusted).append(entry)


class TrustFileError(ValueError):
    """The trust file is not the two lists of paths Vibe writes."""


def _read_lists(path: Path) -> tuple[list[str], list[str]]:
    """The trust file's ``(trusted, untrusted)``; a missing file holds none."""
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return [], []
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise TrustFileError(f"{path} is not valid TOML: {exc}") from exc
    lists = data.get("trusted", []), data.get("untrusted", [])
    for value in lists:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise TrustFileError(f"{path} must hold two lists of paths")
    return list(lists[0]), list(lists[1])


def _read_while_locked(path: Path) -> tuple[list[str], list[str]]:
    """``_read_lists`` under the lock when this user can take it."""
    with ExitStack() as stack:
        _try_lock(stack, path)
        return _read_lists(path)


def _try_lock(
    stack: ExitStack, path: Path, *, wait_seconds: float | None = None
) -> bool:
    """Hold the lock on *stack* for a reader; false when it cannot be taken.

    A reader only takes the lock to keep out of a writer's way, so one that
    cannot open it (left by a `sudo` run, a read-only home or disk) or wait
    for it reads without it. The file it reads is always whole, since writers
    swap it in. On Windows a slow writer's swap may then fail and be reported,
    but nothing is lost. A failed read is the caller's error, never swallowed.
    """
    try:
        stack.enter_context(_locked(path, wait_seconds=wait_seconds))
    except OSError:
        return False
    return True


_LOCK_WAIT_SECONDS = 5.0
# Whether a reader holding the file open makes a writer's swap fail.
_READERS_KEEP_OUT_OF_SWAPS = os.name == "nt"


@contextmanager
def _locked(path: Path, *, wait_seconds: float | None = None) -> Iterator[None]:
    """Hold the trust file's lock, a file beside it that is never removed.

    Every write holds it. Readers take it when they can (see ``_try_lock``),
    so they rarely hold the file open while a writer swaps it, which Windows
    refuses.
    """
    target = path.resolve()
    with ExitStack() as stack:
        try:
            stack.enter_context(
                file_lock(
                    target.with_name(f".{target.name}.lock"),
                    timeout=_LOCK_WAIT_SECONDS
                    if wait_seconds is None
                    else wait_seconds,
                )
            )
        except TimeoutError as exc:
            raise BlockingIOError(
                f"{target} is locked by another Vibe process"
            ) from exc
        yield


def _write_lists(path: Path, trusted: list[str], untrusted: list[str]) -> None:
    """Swap a complete new trust file in, so no reader ever sees half of one.

    A symlinked file is written through its link. The store is a
    security-decision record, so it is created owner-only; an existing file
    keeps its mode.
    """
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            dump_toml({"trusted": trusted, "untrusted": untrusted}, f)
            # On disk before the swap, so a crash never leaves an empty store.
            f.flush()
            os.fsync(f.fileno())
        with suppress(FileNotFoundError):
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


trusted_folders_manager = TrustedFoldersManager()
