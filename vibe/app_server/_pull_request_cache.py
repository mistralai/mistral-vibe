"""The status of the pull requests the sessions refer to, read from GitHub/GitLab.

A cache of provider reads, not session state: a session's ``meta.json`` keeps
which PRs/MRs it refers to; their status lives here, one entry per PR/MR
(keyed by ``external_key``) for the whole machine. Each app-server process
loads the entries it needs, keeps them fresh, and tells its listeners when
one changes.

Freshness: every open or draft PR that a process watches is checked every
``REFRESH_SECONDS``. On GitHub, one cheap query checks up to 50 PRs
(``read_github_checks``), and only the PRs whose check fingerprint changed —
or whose last full read is older than ``FULL_READ_SECONDS`` (the merge state
moves with the base branch, which the fingerprint does not see) — get a full
read, a few PRs per query. GitLab MRs get a full read each. A merged PR is
not read again; a closed one is read when a session asks for it (turn end).

Subscriptions: a PR a session subscribes to is also checked for comments and
reviews, and its full read adds its review threads (``activity``). Activity is
not status: it never marks a read ``changed``.

Owners: an attached session, or a client's subscription to the sessions it
shows, watches PRs and is told of their reads; a subscription leaves the
sessions attached in this process to their own announcements. A PR no owner
watches is not refreshed.

Quota: a machine-wide file lock covers the choice of the PRs to read, and a
claim file per PR keeps two processes from reading the same PR; a PR read by
one process is fresh for the others. Background refreshes stop while the
provider's quota is under ``RESERVE_RATIO`` of its limit; reads a client or
a turn asked for may use the rest. A rate limit pauses the provider host
until its reset time.

Accounts: the pause and the quota are kept per client account (its forge
environment, tokens included), and only while a client owns watches with it:
a departed client's state is forgotten when it leaves, when a read on the
forge ends (even one its caller gave up on), at each refresh pass, or, for a
pause still running, when the pause ends. A lookup records nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
import contextvars
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Literal
import weakref

from pydantic import BaseModel, ValidationError
import watchfiles

from vibe.core.git.forge_sync import (
    GITHUB_CHECK_BATCH,
    GITHUB_FULL_READ_BATCH,
    GITHUB_SUBSCRIBED_FULL_READ_BATCH,
    ForgeSyncError,
    GitHubPullRequestRef,
    GitHubQuota,
    PullRequestFingerprint,
    PullRequestSnapshot,
    RateLimitedSyncError,
    fetch_gitlab_merge_request,
    read_github_checks,
    read_github_pull_requests,
    set_github_auto_merge,
)
from vibe.core.paths import VIBE_HOME
from vibe.core.session.artifact_detector import find_cli_binary
from vibe.core.session.artifacts import (
    GitHubPullRequestDetails,
    GitLabMergeRequestDetails,
)
from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock
from vibe.observability.logging import logger
from vibe.utils.session_environment import (
    SessionEnvironment,
    current_session_environment,
    using_session_environment,
)

__all__ = [
    "CachedPullRequest",
    "PullRequestCache",
    "PullRequestDetails",
    "Read",
    "ReadFailure",
    "close_pull_request_cache",
    "pull_request_cache",
]

PullRequestDetails = GitHubPullRequestDetails | GitLabMergeRequestDetails

REFRESH_SECONDS = 60.0
FULL_READ_SECONDS = 600.0
RESERVE_RATIO = 0.1
_RATE_LIMIT_PAUSE_SECONDS = 300.0
# A claim older than this is a crashed reader's: the PR is read again.
_CLAIM_SECONDS = 120.0
# When to ask again for a read another process had claimed.
_CLAIM_RETRY_SECONDS = 15.0
_WATCH_DEBOUNCE_MS = 200
_WATCH_RETRY_INITIAL_SECONDS = 1.0
_WATCH_RETRY_MAX_SECONDS = 60.0


class CachedPullRequest(BaseModel):
    """One PR/MR as last read from its provider."""

    external_key: str
    snapshot: PullRequestSnapshot
    # When the provider last confirmed the snapshot (ISO, UTC): the
    # artifact's ``provider_updated_at``.
    read_at: str
    # When the snapshot itself was read.
    full_read_at: str
    # On GitHub, the check fingerprint at the snapshot's read
    # (``read_github_checks``): a full read is due when it changes.
    fingerprint: str | None = None
    # The same for the comments and reviews of a subscribed PR.
    activity_fingerprint: str | None = None
    # Whether the snapshot's ``source_repository`` was read: ``None`` then
    # means GitHub has none (the fork was deleted).
    head_repository_read: bool = False


@dataclass(frozen=True)
class ReadFailure:
    """A read of a watched PR/MR that failed: its last status stands."""

    external_key: str
    error_type: str


@dataclass(frozen=True)
class Read:
    """A new read of a PR/MR that an owner watches."""

    session_id: str
    entry: CachedPullRequest | ReadFailure
    # Whether the status changed (more than its read times).
    changed: bool
    # Whether this process read it (another process's read arrives through
    # the cache files).
    local: bool


Listener = Callable[[Read], None]


@dataclass
class _Owner:
    """Who keeps PRs fresh and is told of their reads: an attached session,
    or a client's subscription to the sessions it shows.
    """

    listener: Listener
    # The PRs/MRs of each session the owner watches.
    sessions: dict[str, set[str]] = field(default_factory=dict)
    # Attached sessions announce their own PRs; a subscription leaves those
    # sessions to them.
    attached: bool = False
    # The environment of the client the owner serves, which its PRs are read
    # with (``gh``/``glab`` and their tokens); ``None``: the process's.
    environment: SessionEnvironment | None = None


# What a ``gh`` or ``glab`` read depends on in its environment: which program
# runs, where it keeps its config, the account it reads as and the network
# path it takes. Two clients that agree on all of these share one read.
_FORGE_VARIABLES = frozenset({
    "PATH",
    "HOME",
    "XDG_CONFIG_HOME",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
})
_FORGE_PREFIXES = ("GH_", "GITHUB_", "GITLAB_", "GLAB_", "GIT_")


def _is_forge_variable(name: str) -> bool:
    upper = name.upper()
    return upper in _FORGE_VARIABLES or upper.startswith(_FORGE_PREFIXES)


_EnvironmentKey = tuple[tuple[str, str], ...] | None


def _forge_environment_key(environment: SessionEnvironment | None) -> _EnvironmentKey:
    """What separates two environments' PR reads; ``None``: the process's."""
    if environment is None:
        return None
    variables: Mapping[str, str] = environment.vars
    return tuple(
        sorted(
            (name, value)
            for name, value in variables.items()
            if _is_forge_variable(name)
        )
    )


@dataclass(frozen=True)
class _FailedIn:
    """The environment a read failed in."""

    key: _EnvironmentKey


@dataclass
class _Host:
    paused_until: float = 0.0
    quota: GitHubQuota | None = None


# How a PR is due at a pass: by its age (background, keeps the reserve), now
# with the cheap check first (a client asked), or now in full (a turn end may
# have changed what the check does not see, like a reopened PR).
_Due = Literal["background", "check", "full"]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _iso_seconds(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


def _host_key(details: PullRequestDetails) -> str:
    provider = "github" if isinstance(details, GitHubPullRequestDetails) else "gitlab"
    return f"{provider}:{details.repo_host.lower()}"


def _github_ref(details: GitHubPullRequestDetails) -> GitHubPullRequestRef | None:
    if details.pull_request_number is None:
        return None
    return GitHubPullRequestRef(
        owner=details.repo_owner,
        repo=details.repo_name,
        number=details.pull_request_number,
    )


def _entry_file(directory: Path, external_key: str) -> Path:
    digest = hashlib.sha256(external_key.encode()).hexdigest()[:32]
    return directory / f"{digest}.json"


class PullRequestCache:
    """The PR/MR status cache and refresher of one app-server process."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._entries: dict[str, CachedPullRequest] = {}
        # How to read each watched PR/MR.
        self._details: dict[str, PullRequestDetails] = {}
        self._owners: dict[object, _Owner] = {}
        # A forge host's rate limit and quota, per environment: each reads
        # with its own account. Kept while an owner reads with it, or until
        # its pause ends (``_forget_departed``).
        self._hosts: dict[tuple[str, _EnvironmentKey], _Host] = {}
        # Reader threads record pauses while the loop forgets entries.
        self._hosts_lock = threading.Lock()
        # Forgets a departed account's pause when it ends.
        self._forget_timer: asyncio.TimerHandle | None = None
        self._due: dict[str, _Due] = {}
        self._subscribed: frozenset[str] = frozenset()
        # Each PR's head repository as last read: an older process rewrites
        # entries without it.
        self._head_repositories: dict[str, str | None] = {}
        self._wake = asyncio.Event()
        self._auto_merge_locks: dict[str, asyncio.Lock] = {}
        self._task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None

    # --- What sessions see -------------------------------------------------

    def get(self, external_key: str) -> CachedPullRequest | None:
        """The last read of the PR/MR, by this process or another one.

        A PR this process watches is kept current in memory (its refreshes,
        and the cache files' changes); another one is read from its file.
        """
        if external_key in self._details:
            return self._entries.get(external_key)
        return self._with_head_repository(_read_entry(self._directory, external_key))

    def own(
        self,
        owner: object,
        listener: Listener,
        *,
        attached: bool,
        environment: SessionEnvironment | None = None,
    ) -> None:
        """Register an owner of watches, told of each read of its PRs.

        Its PRs are read with ``environment``, by default the one in effect
        here: on a shared server, the client's that registers it.
        """
        self._owners[owner] = _Owner(
            listener=listener,
            attached=attached,
            environment=environment or current_session_environment(),
        )

    def release(self, owner: object) -> None:
        """Drop the owner and the watches no other owner holds."""
        self._owners.pop(owner, None)
        self._forget_unwatched()

    def watch(
        self,
        owner: object,
        session_id: str,
        artifacts: Iterable[tuple[str, PullRequestDetails]],
    ) -> None:
        """Keep the session's PRs/MRs fresh for ``owner``: all of them, in
        place of the ones it watched for that session before.
        """
        registered = self._owners.get(owner)
        if registered is None:
            return
        keys: set[str] = set()
        for external_key, details in artifacts:
            keys.add(external_key)
            if external_key not in self._details:
                self._details[external_key] = details
                self._load(external_key)
                # Read it now if it is stale, not at the next pass.
                self._wake.set()
        registered.sessions[session_id] = keys
        self._forget_unwatched()
        if self._details:
            self._ensure_running()

    def unwatch(self, owner: object, session_id: str) -> None:
        registered = self._owners.get(owner)
        if registered is not None:
            registered.sessions.pop(session_id, None)
        self._forget_unwatched()

    def unwatch_all(self, owner: object) -> None:
        """Drop every session ``owner`` watches; it stays registered."""
        registered = self._owners.get(owner)
        if registered is not None:
            registered.sessions.clear()
        self._forget_unwatched()

    def _forget_unwatched(self) -> None:
        watched = self._watched_keys()
        for external_key in list(self._details):
            if external_key not in watched:
                del self._details[external_key]
                self._entries.pop(external_key, None)
        if not self._details:
            self._stop_tasks()
        self._forget_departed()

    def set_subscribed(self, external_keys: Iterable[str]) -> None:
        """The PRs sessions subscribe to: their reads include their activity.

        A new one is read in full at once: its last status read, however
        fresh, carries no activity to derive events from.
        """
        subscribed = frozenset(external_keys)
        added = subscribed - self._subscribed
        self._subscribed = subscribed
        if added:
            self.refresh(added, full=True)

    def refresh(self, external_keys: Iterable[str], *, full: bool) -> None:
        """Read these PRs/MRs at once: the cheap check first, or in full."""
        for external_key in external_keys:
            if full or self._due.get(external_key) != "full":
                self._due[external_key] = "full" if full else "check"
        self._wake.set()

    async def read_now(
        self, external_key: str, details: PullRequestDetails
    ) -> CachedPullRequest | None:
        """Read one PR/MR now (a new artifact): its session waits for it.

        Returns the read, or ``None`` when it was skipped or failed.
        """
        environment = current_session_environment()
        if time.time() < self._known_host(details, environment).paused_until:
            return None
        # A failure is the calling client's: other environments' owners keep
        # their own reads.
        failed_in = _FailedIn(_forge_environment_key(environment))
        read: CachedPullRequest | None = None
        for entry in await self._in_forge_thread(
            self._read_and_write, {external_key: details}, {external_key: "full"}, {}
        ):
            if isinstance(entry, CachedPullRequest):
                self._store(entry, local=True)
                read = entry
            else:
                self._store(entry, local=True, failed_in=failed_in)
        return read

    def paused(self, details: PullRequestDetails) -> bool:
        """Whether the calling client's account is paused on the PR's host."""
        return (
            time.time()
            < self._known_host(details, current_session_environment()).paused_until
        )

    async def set_auto_merge(
        self, external_key: str, details: GitHubPullRequestDetails, *, enabled: bool
    ) -> CachedPullRequest | None:
        """Turn the PR's auto-merge on or off, then read it back.

        One change per PR at a time, so a later click never answers with a
        read taken before an earlier write; none while the host is paused
        after a rate limit. Returns the read, or ``None`` when it was skipped
        or failed. Raises :class:`ForgeSyncError` when the change was not
        made: :class:`RateLimitedSyncError` while the host is paused.
        """
        # The client's account: its own pause, not another client's.
        environment = current_session_environment()
        ref = _github_ref(details)
        if ref is None:
            raise ForgeSyncError("Pull request without a number")
        async with self._auto_merge_locks.setdefault(external_key, asyncio.Lock()):
            if time.time() < self._known_host(details, environment).paused_until:
                raise RateLimitedSyncError("GitHub rate limit: try again later")
            await self._in_forge_thread(self._set_auto_merge, details, ref, enabled)
            return await self.read_now(external_key, details)

    def _set_auto_merge(
        self,
        details: GitHubPullRequestDetails,
        ref: GitHubPullRequestRef,
        enabled: bool,
    ) -> None:
        gh_path = find_cli_binary("gh")
        if gh_path is None:
            raise ForgeSyncError("gh CLI not found (system or bundled)")
        try:
            set_github_auto_merge(gh_path, details.repo_host, ref, enabled=enabled)
        except RateLimitedSyncError as exc:
            self._pause(_host_key(details), exc)
            raise

    def _pause(self, host_key: str, exc: RateLimitedSyncError) -> None:
        """Pause the host for the account that hit the rate limit.

        That is the account in effect: the client's, as a thread copies the
        context.
        """
        paused_until = (
            exc.reset_at + 1.0
            if exc.reset_at is not None
            else time.time() + _RATE_LIMIT_PAUSE_SECONDS
        )
        # Under the lock: the loop must not forget the entry between its
        # creation and the pause.
        with self._hosts_lock:
            host = self._hosts.setdefault(
                (host_key, _forge_environment_key(current_session_environment())),
                _Host(),
            )
            host.paused_until = paused_until
        logger.warning(
            "Pull request reads paused after a rate limit",
            extra={"host": host_key, "paused_until": paused_until},
        )

    async def aclose(self) -> None:
        for task in (self._task, self._watch_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self._task = None
        self._watch_task = None
        # After the tasks: a pass's end arms the timer again.
        if self._forget_timer is not None:
            self._forget_timer.cancel()
            self._forget_timer = None

    # --- Bookkeeping -------------------------------------------------------

    def _watched_keys(self) -> set[str]:
        return {
            key
            for owner in self._owners.values()
            for keys in owner.sessions.values()
            for key in keys
        }

    def _attached_sessions(self) -> set[str]:
        return {
            session_id
            for owner in self._owners.values()
            if owner.attached
            for session_id in owner.sessions
        }

    def _known_host(
        self, details: PullRequestDetails, environment: SessionEnvironment | None
    ) -> _Host:
        """The account's state on the PR's host; a blank one, not recorded,
        when it has none: asking leaves nothing behind.
        """
        key = (_host_key(details), _forge_environment_key(environment))
        return self._hosts.get(key) or _Host()

    def _host_state(
        self, host_key: str, environment: SessionEnvironment | None
    ) -> _Host:
        """The account's state on the host, recorded for a read to update."""
        key = (host_key, _forge_environment_key(environment))
        with self._hosts_lock:
            return self._hosts.setdefault(key, _Host())

    async def _in_forge_thread[**P, R](
        self, read: Callable[P, R], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        """Run a read or change on the forge in a thread, in this context.

        The thread may record the account's quota or pause, and runs on when
        the caller is cancelled (a client that disconnected, the last owner's
        release): its end, not the caller's, forgets what the accounts no
        owner reads with left.
        """
        loop = asyncio.get_running_loop()

        def run() -> R:
            try:
                return read(*args, **kwargs)
            finally:
                # A closed loop: the process is stopping, its state with it.
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._forget_departed)

        return await asyncio.to_thread(run)

    def _forget_departed(self) -> None:
        """Forget the host state of the accounts no owner reads with.

        A departed client's tokens are part of its key: they leave with it.
        A pause still running stays until its end (the account would hit the
        limit again at once), when a timer forgets it. The process's own
        account (``None``) stays.
        """
        in_use = {None} | {
            _forge_environment_key(owner.environment) for owner in self._owners.values()
        }
        now = time.time()
        next_end: float | None = None
        with self._hosts_lock:
            for key, host in list(self._hosts.items()):
                if key[1] in in_use:
                    continue
                if host.paused_until > now:
                    if next_end is None or host.paused_until < next_end:
                        next_end = host.paused_until
                    continue
                del self._hosts[key]
        self._forget_at(next_end)

    def _forget_at(self, when: float | None) -> None:
        """Run ``_forget_departed`` at ``when`` (a ``time.time()``), in place
        of the run planned before. A timer handle never keeps the loop alive,
        and ``aclose`` cancels it.
        """
        if self._forget_timer is not None:
            self._forget_timer.cancel()
            self._forget_timer = None
        if when is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop (a synchronous caller): the next pass or release forgets it.
            return
        self._forget_timer = loop.call_later(
            max(when - time.time(), 0.0), self._forget_departed
        )

    def _readable_in(
        self, external_key: str, details: PullRequestDetails, now: float
    ) -> list[SessionEnvironment | None]:
        """The environments of the PR's owners whose host is not paused."""
        return [
            environment
            for environment in self._environments_of(external_key)
            if now >= self._known_host(details, environment).paused_until
        ]

    def _ensure_running(self) -> None:
        # Process-wide tasks: started from one client's request, they must not
        # inherit its context (its environment, its credentials).
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run(), name="vibe-pr-refresh", context=contextvars.Context()
            )
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(
                self._watch_files(),
                name="vibe-pr-cache-watch",
                context=contextvars.Context(),
            )

    def _stop_tasks(self) -> None:
        for task in (self._task, self._watch_task):
            if task is not None and not task.done():
                task.cancel()
        self._task = None
        self._watch_task = None

    def _load(self, external_key: str) -> None:
        if external_key in self._entries:
            return
        entry = self._with_head_repository(_read_entry(self._directory, external_key))
        if entry is not None:
            self._entries[external_key] = entry

    def _with_head_repository[E: CachedPullRequest | None](self, entry: E) -> E:
        if entry is None:
            return entry
        if entry.head_repository_read:
            self._head_repositories[entry.external_key] = (
                entry.snapshot.source_repository
            )
            return entry
        if entry.external_key not in self._head_repositories:
            return entry
        return entry.model_copy(
            update={
                "snapshot": replace(
                    entry.snapshot,
                    source_repository=self._head_repositories[entry.external_key],
                ),
                "head_repository_read": True,
            }
        )

    def _store(
        self,
        entry: CachedPullRequest | ReadFailure,
        *,
        local: bool,
        failed_in: _FailedIn | None = None,
    ) -> None:
        """Tell the owners watching the PR of a read.

        A failed read in a client's environment (``failed_in``) is that
        client's: only the owners of that environment hear it.
        """
        changed = False
        if isinstance(entry, CachedPullRequest):
            entry = self._with_head_repository(entry)
            previous = self._entries.get(entry.external_key)
            if previous is not None and previous.read_at >= entry.read_at:
                return
            self._entries[entry.external_key] = entry
            changed = previous is None or _status(previous) != _status(entry)
        attached = self._attached_sessions()
        for owner in list(self._owners.values()):
            for session_id, keys in owner.sessions.items():
                if entry.external_key not in keys:
                    continue
                if not owner.attached and session_id in attached:
                    continue
                if (
                    failed_in is not None
                    and _forge_environment_key(owner.environment) != failed_in.key
                ):
                    continue
                try:
                    owner.listener(Read(session_id, entry, changed, local))
                except Exception:
                    logger.warning("Pull request listener failed", exc_info=True)

    # --- Refresh -----------------------------------------------------------

    async def _run(self) -> None:
        while True:
            # Cleared before the pass: a wake during the pass runs another.
            self._wake.clear()
            try:
                await self._pass()
            except Exception:
                logger.warning("Pull request refresh pass failed", exc_info=True)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), REFRESH_SECONDS)

    async def _pass(self) -> None:
        try:
            await self._read_due()
        finally:
            # An owner may have left while its PRs were read.
            self._forget_departed()

    async def _read_due(self) -> None:
        asked = self._due
        self._due = {}
        now = time.time()
        due: dict[str, PullRequestDetails] = {}
        how: dict[str, _Due] = {}
        for external_key, details in self._details.items():
            asked_for = asked.get(external_key)
            readable = self._readable_in(external_key, details, now)
            if not readable:
                if asked_for is not None:
                    # Read once the pause ends.
                    self._due[external_key] = asked_for
                continue
            entry = self._entries.get(external_key)
            state = entry.snapshot.state if entry else details.state
            if state == "merged":
                continue
            if asked_for == "full" or (asked_for == "check" and state != "closed"):
                # Asked for by the user or a turn end: may use the reserve.
                due[external_key] = details
                how[external_key] = asked_for
            elif state != "closed" and any(
                self._quota_allows(details, environment) for environment in readable
            ):
                due[external_key] = details
                how[external_key] = "background"
        if not due:
            return
        try:
            reads, claimed = await self._read_in_environments(due, how)
        except BaseException:
            # Asked-for reads stay due.
            for external_key, asked_for in asked.items():
                self._due.setdefault(external_key, asked_for)
            raise
        for entry, failed_in in reads:
            self._store(entry, local=True, failed_in=failed_in)
        # A rate limit in this pass paused the host for every owner: the
        # asked-for reads wait for the end of the pause.
        now = time.time()
        for external_key, asked_for in how.items():
            if (
                asked_for != "background"
                and not self._readable_in(external_key, due[external_key], now)
                and self._due.get(external_key) != "full"
            ):
                self._due[external_key] = asked_for
        # Another process is reading these: its read may not be the one asked
        # for (a background check where a turn end wants a full read). Ask
        # again once its claim is likely over.
        retry: dict[str, _Due] = {
            key: how[key] for key in claimed if how[key] != "background"
        }
        if retry:
            asyncio.get_running_loop().call_later(
                _CLAIM_RETRY_SECONDS, self._ask_again, retry
            )

    async def _read_in_environments(
        self, due: dict[str, PullRequestDetails], how: dict[str, _Due]
    ) -> tuple[
        list[tuple[CachedPullRequest | ReadFailure, _FailedIn | None]], list[str]
    ]:
        """Read the due PRs, each with the environment of an owner watching it
        (a client's ``gh`` reads as that client), and with the next owner's
        only when that read fails: a PR's status is the same whoever reads it,
        and every owner hears it. A failure is dropped when another
        environment read the PR.

        Returns the reads with the environment each failure is in, and the
        PRs another process claimed.
        """
        reads: list[tuple[CachedPullRequest | ReadFailure, _FailedIn | None]] = []
        claimed: list[str] = []
        # The PRs read or claimed in an environment: not read in the next.
        settled: set[str] = set()
        for environment, keys in self._by_environment(due):
            now = time.time()
            group = {
                key: due[key]
                for key in keys
                if key not in settled
                and self._may_read(due[key], how[key], environment, now)
            }
            if not group:
                continue
            known = {key: self._entries[key] for key in group if key in self._entries}
            with using_session_environment(environment):
                group_reads, group_claimed = await self._in_forge_thread(
                    self._refresh, group, how, known
                )
            failed_in = _FailedIn(_forge_environment_key(environment))
            reads.extend(
                (entry, None if isinstance(entry, CachedPullRequest) else failed_in)
                for entry in group_reads
            )
            claimed.extend(group_claimed)
            settled.update(group_claimed)
            settled.update(
                entry.external_key
                for entry in group_reads
                if isinstance(entry, CachedPullRequest)
            )
        return [
            (entry, failed_in)
            for entry, failed_in in reads
            if failed_in is None or entry.external_key not in settled
        ], claimed

    def _by_environment(
        self, due: Mapping[str, PullRequestDetails]
    ) -> list[tuple[SessionEnvironment | None, list[str]]]:
        """The due PRs grouped by the environment they are read with.

        A PR watched by owners of different environments is in each group,
        in the order the owners registered.
        """
        groups: dict[_EnvironmentKey, tuple[SessionEnvironment | None, list[str]]] = {}
        for external_key in due:
            for environment in self._environments_of(external_key):
                key = _forge_environment_key(environment)
                keys = groups.setdefault(key, (environment, []))[1]
                if external_key not in keys:
                    keys.append(external_key)
        return list(groups.values())

    def _ask_again(self, asked: dict[str, _Due]) -> None:
        for external_key, asked_for in asked.items():
            if self._due.get(external_key) != "full":
                self._due[external_key] = asked_for
        self._wake.set()

    def _environments_of(self, external_key: str) -> list[SessionEnvironment | None]:
        """The environments of the PR's owners, in the order they registered."""
        return [
            owner.environment
            for owner in self._owners.values()
            if any(external_key in keys for keys in owner.sessions.values())
        ] or [None]

    def _may_read(
        self,
        details: PullRequestDetails,
        due: _Due,
        environment: SessionEnvironment | None,
        now: float,
    ) -> bool:
        """Whether to read the PR with this environment's account.

        Not while its host is paused for that account, nor in the background
        below that account's reserve.
        """
        if now < self._known_host(details, environment).paused_until:
            return False
        return due != "background" or self._quota_allows(details, environment)

    def _quota_allows(
        self, details: PullRequestDetails, environment: SessionEnvironment | None
    ) -> bool:
        quota = self._known_host(details, environment).quota
        if quota is None or time.time() >= quota.reset_at:
            return True
        return quota.remaining >= quota.limit * RESERVE_RATIO

    def _refresh(
        self,
        due: dict[str, PullRequestDetails],
        how: dict[str, _Due],
        known: dict[str, CachedPullRequest],
    ) -> tuple[list[CachedPullRequest | ReadFailure], list[str]]:
        """Read the due PRs that no process read or claimed within the refresh
        interval. Runs in a thread.

        The machine's lock covers the choice and the claim, not the reads: a
        PR another process claimed is left to it, and its read arrives
        through the cache files. Returns the reads and the claimed PRs.
        """
        claimed: list[str] = []
        with _directory_lock(self._directory):
            now = time.time()
            stale: dict[str, PullRequestDetails] = {}
            for external_key, details in due.items():
                on_disk = self._with_head_repository(
                    _read_entry(self._directory, external_key)
                )
                if on_disk is not None and (
                    external_key not in known
                    or on_disk.read_at > known[external_key].read_at
                ):
                    known[external_key] = on_disk
                entry = known.get(external_key)
                fresh = (
                    entry is not None
                    and now - _iso_seconds(entry.read_at) < REFRESH_SECONDS
                    # Another process may keep rewriting it without the head
                    # repository: auto-fix waits for one read of its own.
                    and (
                        entry.head_repository_read
                        or not isinstance(details, GitHubPullRequestDetails)
                    )
                )
                if how[external_key] == "background" and fresh:
                    continue
                if _claimed(self._directory, external_key, now):
                    claimed.append(external_key)
                    continue
                stale[external_key] = details
            for external_key in stale:
                _claim(self._directory, external_key, now)
        try:
            return self._read_and_write(stale, how, known), claimed
        finally:
            for external_key in stale:
                _release_claim(self._directory, external_key)

    def _read_and_write(
        self,
        stale: dict[str, PullRequestDetails],
        how: dict[str, _Due],
        known: dict[str, CachedPullRequest],
    ) -> list[CachedPullRequest | ReadFailure]:
        read = self._read(stale, how, known)
        for entry in read:
            if isinstance(entry, CachedPullRequest):
                _write_entry(self._directory, entry)
        return read

    def _read(
        self,
        stale: dict[str, PullRequestDetails],
        how: dict[str, _Due],
        known: dict[str, CachedPullRequest],
    ) -> list[CachedPullRequest | ReadFailure]:
        by_host: dict[str, dict[str, PullRequestDetails]] = {}
        for external_key, details in stale.items():
            by_host.setdefault(_host_key(details), {})[external_key] = details
        read: list[CachedPullRequest | ReadFailure] = []
        for host_key, prs in by_host.items():
            # Runs in the environment the PRs are read with (a thread copies
            # the context).
            host = self._host_state(host_key, current_session_environment())
            try:
                if host_key.startswith("github:"):
                    read.extend(self._read_github(host, prs, how, known))
                else:
                    read.extend(self._read_gitlab(prs))
            except RateLimitedSyncError as exc:
                self._pause(host_key, exc)
                read.extend(_failures(prs, exc))
            except ForgeSyncError as exc:
                logger.info(
                    "Pull request read failed; keeping the last status",
                    extra={"host": host_key, "reason": str(exc)},
                )
                read.extend(_failures(prs, exc))
        return read

    def _read_github(
        self,
        host: _Host,
        prs: dict[str, PullRequestDetails],
        how: dict[str, _Due],
        known: dict[str, CachedPullRequest],
    ) -> list[CachedPullRequest | ReadFailure]:
        """Check the PRs in batches, then read in full the ones that changed.

        A PR whose check fingerprint did not change keeps its snapshot with a
        new read time, unless its full read is older than
        ``FULL_READ_SECONDS`` or a full read was asked for. A subscribed PR is
        also read in full when its activity changed or was never read.
        """
        gh_path = find_cli_binary("gh")
        if gh_path is None:
            raise ForgeSyncError("gh CLI not found (system or bundled)")
        refs: dict[GitHubPullRequestRef, str] = {}
        repo_host = ""
        for external_key, details in prs.items():
            assert isinstance(details, GitHubPullRequestDetails)
            ref = _github_ref(details)
            if ref is not None:
                refs[ref] = external_key
                repo_host = details.repo_host
        subscribed = frozenset(
            ref for ref, key in refs.items() if key in self._subscribed
        )
        read: list[CachedPullRequest | ReadFailure] = []
        fingerprints: dict[GitHubPullRequestRef, PullRequestFingerprint | None] = {}
        checked_at = _now_iso()
        try:
            for batch in _batches(list(refs), GITHUB_CHECK_BATCH):
                checked, host.quota = read_github_checks(
                    gh_path, repo_host, batch, subscribed=subscribed
                )
                fingerprints.update(checked)
        except RateLimitedSyncError:
            raise
        except ForgeSyncError as exc:
            # A full read does not need the check: the asked-for ones go on.
            go_on = {
                ref: key
                for ref, key in refs.items()
                if ref in fingerprints or how[key] == "full"
            }
            if not go_on:
                raise
            logger.info(
                "Pull request check failed; reading the others",
                extra={"reason": str(exc)},
            )
            read.extend(
                ReadFailure(key, type(exc).__name__)
                for ref, key in refs.items()
                if ref not in go_on
            )
            refs = go_on
        to_read: list[GitHubPullRequestRef] = []
        for ref, external_key in refs.items():
            entry = known.get(external_key)
            fingerprint = fingerprints.get(ref)
            if fingerprint is None and how[external_key] != "full":
                # GitHub did not return it (deleted, or access lost): a full
                # read would fail the same way at every pass.
                read.append(ReadFailure(external_key, "NotFound"))
                continue
            if (
                how[external_key] == "full"
                or entry is None
                or fingerprint is None
                or _changed(entry, fingerprint, subscribed=ref in subscribed)
                or _full_read_due(entry, _iso_seconds(checked_at))
            ):
                to_read.append(ref)
                continue
            # Stamped when GitHub was asked, not when it answered: a read taken
            # meanwhile (an auto-merge read-back) saw a later state and wins.
            read.append(entry.model_copy(update={"read_at": checked_at}))
        batches = [
            *_batches(
                [ref for ref in to_read if ref not in subscribed],
                GITHUB_FULL_READ_BATCH,
            ),
            *_batches(
                [ref for ref in to_read if ref in subscribed],
                GITHUB_SUBSCRIBED_FULL_READ_BATCH,
            ),
        ]
        for batch in batches:
            read_at = _now_iso()
            results, host.quota = read_github_pull_requests(
                gh_path,
                repo_host,
                batch,
                read_at,
                subscribed=subscribed & frozenset(batch),
            )
            for ref, result in results.items():
                if isinstance(result, ForgeSyncError):
                    logger.info(
                        "Pull request read failed; keeping the last status",
                        extra={"reason": str(result)},
                    )
                    read.append(ReadFailure(refs[ref], type(result).__name__))
                    continue
                fingerprint = fingerprints.get(ref)
                read.append(
                    CachedPullRequest(
                        external_key=refs[ref],
                        snapshot=result,
                        read_at=read_at,
                        full_read_at=read_at,
                        fingerprint=None if fingerprint is None else fingerprint.status,
                        activity_fingerprint=None
                        if fingerprint is None
                        else fingerprint.activity,
                        head_repository_read=True,
                    )
                )
        return read

    def _read_gitlab(
        self, prs: dict[str, PullRequestDetails]
    ) -> list[CachedPullRequest | ReadFailure]:
        read: list[CachedPullRequest | ReadFailure] = []
        for external_key, details in prs.items():
            assert isinstance(details, GitLabMergeRequestDetails)
            read_at = _now_iso()
            try:
                snapshot = fetch_gitlab_merge_request(details, read_at)
            except RateLimitedSyncError:
                raise
            except ForgeSyncError as exc:
                logger.info(
                    "Merge request read failed; keeping the last status",
                    extra={"reason": str(exc)},
                )
                read.append(ReadFailure(external_key, type(exc).__name__))
                continue
            read.append(
                CachedPullRequest(
                    external_key=external_key,
                    snapshot=snapshot,
                    read_at=read_at,
                    full_read_at=read_at,
                )
            )
        return read

    # --- Other processes' reads --------------------------------------------

    async def _watch_files(self) -> None:
        """Retries a failed watch (inotify limit reached) with backoff."""
        delay = _WATCH_RETRY_INITIAL_SECONDS
        while True:
            try:
                await asyncio.to_thread(
                    self._directory.mkdir, parents=True, exist_ok=True
                )
                async for changes in watchfiles.awatch(
                    self._directory,
                    debounce=_WATCH_DEBOUNCE_MS,
                    recursive=False,
                    watch_filter=lambda _change, path: path.endswith(".json"),
                ):
                    delay = _WATCH_RETRY_INITIAL_SECONDS
                    await self._read_changed({Path(path).name for _, path in changes})
            except Exception:
                logger.warning(
                    "Pull request cache watch failed; retrying in %ss",
                    delay,
                    exc_info=True,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, _WATCH_RETRY_MAX_SECONDS)

    async def _read_changed(self, names: set[str]) -> None:
        for external_key in list(self._details):
            if _entry_file(self._directory, external_key).name not in names:
                continue
            entry = await asyncio.to_thread(_read_entry, self._directory, external_key)
            # Its own writes come back too: _store drops what it has.
            if entry is not None:
                self._store(entry, local=False)


def _failures(
    prs: dict[str, PullRequestDetails], error: Exception
) -> list[ReadFailure]:
    return [ReadFailure(key, type(error).__name__) for key in prs]


def _changed(
    entry: CachedPullRequest, fingerprint: PullRequestFingerprint, *, subscribed: bool
) -> bool:
    if entry.fingerprint != fingerprint.status:
        return True
    if not subscribed:
        return False
    # An older process rewrites the entry without activity: the PR is read in
    # full again. Only version skew costs that extra read.
    return (
        entry.snapshot.activity is None
        or entry.activity_fingerprint != fingerprint.activity
    )


def _status(entry: CachedPullRequest) -> PullRequestSnapshot:
    """The entry's snapshot without its read time and activity."""
    checks = entry.snapshot.checks
    return replace(
        entry.snapshot,
        checks=None if checks is None else checks.model_copy(update={"checked_at": ""}),
        activity=None,
    )


def _batches[T](items: list[T], size: int) -> Iterator[list[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _full_read_due(entry: CachedPullRequest, now: float) -> bool:
    return (
        now - _iso_seconds(entry.full_read_at) >= FULL_READ_SECONDS
        # Written without the head repository: auto-fix needs it.
        or not entry.head_repository_read
    )


def _read_entry(directory: Path, external_key: str) -> CachedPullRequest | None:
    path = _entry_file(directory, external_key)
    try:
        entry = CachedPullRequest.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValidationError):
        logger.debug("Unreadable pull request cache entry", exc_info=True)
        return None
    return entry if entry.external_key == external_key else None


def _write_entry(directory: Path, entry: CachedPullRequest) -> None:
    """Write an entry; a failed write (a reader holds the file open on
    Windows) leaves the read in memory only.
    """
    temporary: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tmp", dir=directory, delete=False, encoding="utf-8"
        ) as file:
            temporary = Path(file.name)
            file.write(entry.model_dump_json())
        os.replace(temporary, _entry_file(directory, entry.external_key))
    except OSError:
        logger.debug("Pull request cache entry not written", exc_info=True)
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _claim_file(directory: Path, external_key: str) -> Path:
    return _entry_file(directory, external_key).with_suffix(".claim")


def _claimed(directory: Path, external_key: str, now: float) -> bool:
    """Whether another process is reading the PR now."""
    try:
        claimed_at = float(_claim_file(directory, external_key).read_text())
    except (OSError, ValueError):
        return False
    return now - claimed_at < _CLAIM_SECONDS


def _claim(directory: Path, external_key: str, now: float) -> None:
    path = _claim_file(directory, external_key)
    temporary = path.with_suffix(".claim.tmp")
    with suppress(OSError):
        temporary.write_text(str(now))
        os.replace(temporary, path)


def _release_claim(directory: Path, external_key: str) -> None:
    with suppress(OSError):
        _claim_file(directory, external_key).unlink(missing_ok=True)


@contextmanager
def _directory_lock(directory: Path) -> Iterator[None]:
    """Serialize the choice of the PRs to read across the processes of this
    machine (held for file reads and writes only, never for a network read).
    """
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as file:
        acquire_file_lock(file, blocking=True)
        try:
            yield
        finally:
            release_file_lock(file)


# One cache per event loop: an app-server process serves every channel on
# one loop, so its sessions share the cache; test loops each get their own.
_CACHES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, PullRequestCache] = (
    weakref.WeakKeyDictionary()
)


def pull_request_cache() -> PullRequestCache:
    loop = asyncio.get_running_loop()
    cache = _CACHES.get(loop)
    if cache is None:
        cache = PullRequestCache(VIBE_HOME.path / "cache" / "pull-requests")
        _CACHES[loop] = cache
    return cache


async def close_pull_request_cache() -> None:
    """Stop the running loop's cache, if it has one: its refreshes and its
    timer. Its owners and entries stay for a later use on the loop.
    """
    cache = _CACHES.get(asyncio.get_running_loop())
    if cache is not None:
        await cache.aclose()
