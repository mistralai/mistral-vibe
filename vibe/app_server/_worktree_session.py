"""The worktree lifecycle, in the app server's vocabulary.

The lifecycle itself is `vibe.core.session.worktrees`, which speaks paths. This
translates: a `worktree` off the wire becomes a request the core understands,
the directory it resolves to becomes rewritten `SessionOptions`, and a request
that cannot be honoured becomes a protocol error.

Kept apart because the lifecycle has callers with no protocol anywhere near them
-- the CLI raises and holds worktrees for a session it runs in-process -- and
because `protocol.py` already holds the same line from the other side: the wire
contract does not import core.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._http_pool import utility_completion_backend_for
from vibe.app_server._worktree_housekeeping import WorktreeHousekeeping
from vibe.app_server.protocol import ProtocolErrorCode, SessionOptions
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.errors import GitError
from vibe.core.git.worktree import (
    ManagedWorktree,
    PendingSessionHold,
    PreparedWorktree,
    RetainedRepositoryMapping,
    WorktreeProgressCallback,
    WorktreeRepository,
    access_roots_at,
)
from vibe.core.git.worktree.naming import worktree_name_from_text
from vibe.core.git.worktree.naming_model import CompletionBackendInput
from vibe.core.llm.utility_credentials import UtilityCredentialsFactory
from vibe.core.paths import dedup_paths
from vibe.core.session.worktrees import (
    CreateNamedWorktree,
    CreateWorktreeForPrompt,
    ResolvedWorktree,
    SessionWorktrees as WorktreeLifecycle,
    UseExistingWorktree,
    WorktreeRequest,
)
from vibe.core.telemetry.types import LaunchContext
from vibe.core.trusted_folders import TrustedFoldersManager, is_in_scratch_dir
from vibe.core.utils.slug import create_slug
from vibe.utils.session_environment import current_session_environment, fallback_cwd

if TYPE_CHECKING:
    from vibe.app_server._http_pool import SharedHttpTransportPool
    from vibe.core.config import VibeConfigSchema
    from vibe.core.llm.completion import UtilityCompletionBackend


def worktree_completion_backend_for_config(
    config: VibeConfigSchema, *, http_pool: SharedHttpTransportPool | None = None
) -> UtilityCompletionBackend | None:
    if (
        getattr(config, "experimental_target_runtime", False)
        and current_session_environment() is None
    ):
        return utility_completion_backend_for("target", http_pool)
    return None


type MoveSession = Callable[[SessionOptions], Awaitable[None]]
type AnnounceWorktree = Callable[
    [SessionOptions, PreparedWorktree | None], Awaitable[None]
]


@dataclass(frozen=True, slots=True)
class WorktreeResolution:
    """Rewritten options, and what a failed start would have to undo.

    The directory travels as options rather than beside them, because that is
    the only channel it has: every backend builds its context from
    `SessionOptions`, and one told a path separately would have two answers to
    the same question.
    """

    options: SessionOptions
    prepared_worktree: PreparedWorktree | None = None
    pending_hold: PendingSessionHold | None = None


class SessionWorktrees:
    """The worktree lifecycle as the app server's backends call it.

    Holds a lifecycle rather than extending one: the two speak different
    languages, and inheritance would put `SessionOptions` in the signatures the
    CLI has to call.
    """

    def __init__(
        self,
        launch_context_getter: Callable[[], LaunchContext | None] | None = None,
        *,
        housekeeping: WorktreeHousekeeping | None = None,
        naming_credentials: UtilityCredentialsFactory | None = None,
    ) -> None:
        self._lifecycle = WorktreeLifecycle(
            launch_context_getter=launch_context_getter,
            naming_credentials=naming_credentials,
        )
        # None reaps nothing: a released worktree waits for the next sweep.
        self._housekeeping = housekeeping

    # -- where a session starts -------------------------------------------

    @staticmethod
    def resolve(
        options: SessionOptions,
        suggested_name: str | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> WorktreeResolution:
        """Turn a `worktree` request into the directory the session will run in."""
        request = _requested(options)
        if request is None:
            managed = ManagedWorktree.at(_base_cwd(options))
            return WorktreeResolution(
                options=options,
                pending_hold=(
                    None if managed is None else managed.hold_for_attachment()
                ),
            )
        resolved = WorktreeLifecycle.resolve(
            request, _base_cwd(options), suggested_name, trust_store=trust_store
        )
        return _rewritten(options, resolved)

    async def resolve_for_start(
        self,
        options: SessionOptions,
        on_progress: WorktreeProgressCallback | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
        completion_backend: CompletionBackendInput = None,
    ) -> WorktreeResolution:
        """Resolve off the event loop, cleaning up if the start is cancelled."""
        request = _requested(options)
        if request is None:
            managed = ManagedWorktree.at(_base_cwd(options))
            if managed is None:
                return WorktreeResolution(options=options)
            acquire_hold = asyncio.create_task(
                asyncio.to_thread(managed.hold_for_attachment)
            )
            try:
                return WorktreeResolution(
                    options=options, pending_hold=await asyncio.shield(acquire_hold)
                )
            except asyncio.CancelledError:
                with suppress(BaseException):
                    pending_hold = await acquire_hold
                    if pending_hold is not None:
                        pending_hold.release()
                raise
        resolved = await self._lifecycle.resolve_for_start(
            request,
            _base_cwd(options),
            on_progress,
            trust_store=trust_store,
            copy_on_write=copy_on_write,
            completion_backend=completion_backend,
        )
        return _rewritten(options, resolved)

    async def resolve_for_fork(
        self,
        options: SessionOptions,
        *,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
    ) -> WorktreeResolution:
        """Isolate a managed source while retaining an unmanaged workspace."""
        resolved = await self._lifecycle.resolve_fork(
            _base_cwd(options), trust_store=trust_store, copy_on_write=copy_on_write
        )
        if resolved.prepared is None:
            return WorktreeResolution(options=options)
        return _rewritten(options, resolved)

    async def raise_behind(
        self,
        session_id: str,
        session_dir: Path | None,
        move: MoveSession,
        requested: SessionOptions,
        started_in: SessionOptions,
        announce: AnnounceWorktree | None = None,
        on_progress: WorktreeProgressCallback | None = None,
        *,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
        completion_backend: CompletionBackendInput = None,
    ) -> WorktreeResolution:
        """Raise the worktree the session asked for and move it in.

        Raises rather than logging: the caller holds the session's turns behind
        this, and a session that asked to be isolated and is still standing in
        the project must refuse to run rather than quietly write it.
        """
        previous = _base_cwd(started_in)
        resolution = await self.resolve_for_start(
            requested,
            on_progress,
            trust_store=trust_store,
            copy_on_write=copy_on_write,
            completion_backend=completion_backend,
        )
        cwd = _base_cwd(resolution.options)
        announced = False
        try:
            self.hold(cwd, session_id, resolution.pending_hold, session_dir)
            # Announced before the move, not after it: a client waiting out the
            # preparation (the CLI's pre-TUI gate) can proceed the moment the
            # worktree exists, while the context rebuild that retargets the
            # tools still runs. Turns are held behind that rebuild, so nothing
            # runs in the wrong place. Best effort: a lost announce costs an
            # early footer, not the session.
            if announce is not None:
                with suppress(Exception):
                    await announce(resolution.options, resolution.prepared_worktree)
                announced = True
            await move(resolution.options)
        except BaseException as exc:
            # A cancellation that lands once the settle was announced is a
            # teardown, not a failed start: the worktree was already handed to
            # a client, and a replacing session (a resume rebinds, shutting
            # the start backend down) may be standing in it. Release the
            # claim, keep the directory, and let retention reap it if nobody
            # holds it. Anything that fails before the announce, or fails on
            # its own, unwinds the start it created.
            with suppress(BaseException):
                self.release(cwd, session_id, trust_store=trust_store)
            if not (announced and isinstance(exc, asyncio.CancelledError)):
                await self.cleanup(resolution)
            raise
        # The session is standing in the worktree by now. Letting go of where it
        # was is bookkeeping, and must not be the reason its turns are refused.
        # A session that started in the worktree it joins was never elsewhere.
        if not _same_directory(previous, cwd):
            with suppress(Exception):
                self.release(previous, session_id, trust_store=trust_store)
        return resolution

    async def raise_for_agent(
        self,
        base_cwd: Path,
        name: str | None,
        *,
        branch: str | None = None,
        prompt: str | None = None,
        trust_store: TrustedFoldersManager | None = None,
        copy_on_write: bool = False,
        completion_backend: CompletionBackendInput = None,
    ) -> ResolvedWorktree:
        """Raise a worktree the agent asked for.

        On ``branch`` when given, else on a fresh branch named after ``name``,
        or after ``prompt`` by the naming model when the agent gave no name.
        """
        request: WorktreeRequest = (
            CreateNamedWorktree(
                name=worktree_name_from_text(name or branch) or create_slug(),
                branch=branch,
                branch_off_in_use=True,
            )
            if branch is not None
            else CreateWorktreeForPrompt(prompt=prompt, name=name)
        )
        return await self._lifecycle.resolve_for_start(
            request,
            base_cwd,
            trust_store=trust_store,
            copy_on_write=copy_on_write,
            completion_backend=completion_backend,
        )

    async def discard(self, resolved: ResolvedWorktree) -> None:
        """Undo a ``raise_for_agent`` nobody came to hold."""
        await self._lifecycle.cleanup(resolved.prepared, resolved.pending_hold)

    async def cleanup(self, resolution: WorktreeResolution) -> None:
        """Undo what this start did, and only that."""
        await self._lifecycle.cleanup(
            resolution.prepared_worktree, resolution.pending_hold
        )

    async def restore(
        self, cwd: Path, *, trust_store: TrustedFoldersManager | None = None
    ) -> bool:
        try:
            return await self._lifecycle.restore(cwd, trust_store=trust_store)
        except GitError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc

    @staticmethod
    def retained_repository_mapping(cwd: Path) -> RetainedRepositoryMapping | None:
        managed = ManagedWorktree.at(cwd)
        if managed is None:
            return None
        return managed.retained_repository_mapping(cwd)

    @staticmethod
    def is_managed(cwd: Path) -> bool:
        return ManagedWorktree.at(cwd) is not None

    @staticmethod
    def relocation_target(requested: str, previous_cwd: Path) -> tuple[Path, bool]:
        """Resolve a move and report whether it transfers a managed-worktree hold."""
        target = Path(requested).expanduser().resolve()
        changes_worktree = WorktreeLifecycle.root(target) != WorktreeLifecycle.root(
            previous_cwd
        )
        return target, changes_worktree

    @staticmethod
    def relocation_checkout(previous_cwd: Path, target: Path) -> Path | None:
        """Return the counterpart checkout containing the destination, if any."""
        try:
            with WorktreeRepository.open(previous_cwd) as repository:
                for worktree in repository.linked():
                    if worktree.path.resolve() == target:
                        return worktree.root.resolve()
                if repository.repository_counterpart == target:
                    return repository.root.resolve()
        except GitError:
            return None
        return None

    @staticmethod
    def reject_input(options: SessionOptions) -> None:
        """Refuse a `worktree` on anything but a start.

        A resumed session already has a directory, and honouring one here would
        move it out from under a transcript that names the old paths. Enforced
        here rather than in the lifecycle because it is a rule about which
        requests are valid, which is the wire contract's to state.
        """
        if options.worktree is None:
            return
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "worktree is only supported when starting a session",
        )

    # -- who is standing in it, and the ones nobody is ----------------------
    #
    # Already path-shaped, so these hand straight through. Kept on this class
    # rather than asking every caller to reach for the lifecycle, so a backend
    # holds one object for all of it.

    @staticmethod
    def hold(
        cwd: Path,
        session_id: str,
        pending_hold: PendingSessionHold | None = None,
        session_dir: Path | None = None,
    ) -> None:
        WorktreeLifecycle.hold(cwd, session_id, pending_hold, session_dir)

    @staticmethod
    def root(cwd: Path) -> Path | None:
        return WorktreeLifecycle.root(cwd)

    def release(
        self,
        cwd: Path,
        session_id: str,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> None:
        WorktreeLifecycle.release(cwd, session_id)
        self.schedule_reap(cwd, trust_store=trust_store)

    def schedule_reap(
        self, cwd: Path, *, trust_store: TrustedFoldersManager | None = None
    ) -> None:
        if self._housekeeping is not None:
            self._housekeeping.schedule_reap(cwd, trust_store=trust_store)


def _requested(options: SessionOptions) -> WorktreeRequest | None:
    """The wire's `worktree` in the lifecycle's vocabulary, or None for neither.

    The match is here rather than in the lifecycle so that the protocol's three
    shapes stay the protocol's: a caller with no wire format states what it
    wants directly.
    """
    worktree = options.worktree
    if worktree is None:
        return None
    match worktree.kind:
        case "existing":
            return UseExistingWorktree(cwd=Path(worktree.cwd))
        case "create":
            return CreateNamedWorktree(name=worktree.name, branch=worktree.branch)
        case "auto":
            return CreateWorktreeForPrompt(prompt=worktree.prompt)
        case _:
            raise TypeError(f"Unsupported worktree input: {worktree!r}")


def _base_cwd(options: SessionOptions) -> Path:
    return Path(options.cwd or fallback_cwd())


def _same_directory(left: Path, right: Path) -> bool:
    return left.expanduser().resolve() == right.expanduser().resolve()


def session_harness_files(
    harness_files: HarnessFilesManager,
    cwd: Path,
    roots: Iterable[Path],
    access_roots: Iterable[Path] = (),
) -> HarnessFilesManager:
    """The manager for a session at ``cwd`` with ``roots`` open beside it.

    The cwd is never listed: a listed root's project files are read even when
    untrusted, which the cwd's are not. A worktree the agent entered may be on
    anyone's branch, and a scratch folder holds what a projectless session
    wrote, so both are writable but their hooks, skills and AGENTS.md are not
    read either. Nor are those of ``access_roots``.
    """
    here = cwd.expanduser().resolve()
    listed: list[Path] = []
    writable: list[Path] = []
    for root in roots:
        resolved = root.expanduser().resolve()
        if resolved == here:
            continue
        unread = ManagedWorktree.at(resolved) is not None or is_in_scratch_dir(resolved)
        (writable if unread else listed).append(resolved)
    return replace(
        harness_files.for_session(cwd, workspace_roots=listed),
        writable_roots=tuple(writable),
        access_roots=access_roots_at(
            here, (root.expanduser() for root in access_roots)
        ),
    )


def worktree_source_checkout(path: Path) -> Path | None:
    """The repository checkout ``path`` is a managed worktree of, if any."""
    try:
        managed = ManagedWorktree.at(path)
    except (OSError, ValueError):
        return None
    if managed is None:
        return None
    if (record := managed.claim.read()) is not None:
        return record.repo_root
    if (mapping := managed.retained_repository_mapping(path)) is not None:
        return mapping.root
    return None


def overlaps(root: Path, checkout: Path) -> bool:
    """Whether ``root``, expanded and resolved, is ``checkout`` or a folder
    inside or around it: one that would hand a worktree session that checkout
    back. Fails closed when ``root`` cannot be resolved.
    """
    try:
        resolved = root.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    return resolved.is_relative_to(checkout) or checkout.is_relative_to(resolved)


def _rewritten(
    options: SessionOptions, resolved: ResolvedWorktree
) -> WorktreeResolution:
    """Options that start where the lifecycle decided, with the request spent."""
    cwd = str(resolved.cwd)
    previous_cwd = _base_cwd(options).expanduser().resolve()
    # Moving replaces the checkout root, not extra directories the caller
    # authorized, such as Desktop's attachment cache. A folder inside or
    # around the checkout would hand it back, so it goes too.
    workspace_roots = [
        cwd,
        *(
            str(root)
            for root in dedup_paths(
                Path(root).expanduser() for root in options.workspace_roots
            )
            if root != resolved.cwd and not overlaps(root, previous_cwd)
        ),
    ]
    return WorktreeResolution(
        options=options.model_copy(
            update={"cwd": cwd, "workspace_roots": workspace_roots, "worktree": None}
        ),
        prepared_worktree=resolved.prepared,
        pending_hold=resolved.pending_hold,
    )
